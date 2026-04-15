from qt.core import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QDoubleSpinBox,
    QSpinBox,
    Qt,
    QVBoxLayout,
    QWidget,
)
import hashlib
import re

from calibre.gui2 import error_dialog
from calibre.utils.config import JSONConfig

prefs = JSONConfig("plugins/min_flask_ia")
prefs.defaults["port"] = 18999
prefs.defaults["bind_ip"] = "127.0.0.1"
prefs.defaults["base_path"] = ""
prefs.defaults["open_registrations"] = True
prefs.defaults["receive_random_device_id"] = False
prefs.defaults["auto_start_server"] = False
prefs.defaults["log_requests"] = False
prefs.defaults["map_document"] = ""
prefs.defaults["map_progress"] = ""
prefs.defaults["map_percentage"] = ""
prefs.defaults["map_device"] = ""
prefs.defaults["map_device_id"] = ""
prefs.defaults["map_timestamp"] = ""
prefs.defaults["map_is_finished"] = ""
prefs.defaults["map_reading_status"] = ""
prefs.defaults["read_done_threshold"] = 0.98
prefs.defaults["users"] = {}


def normalize_base_path(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    while "//" in raw:
        raw = raw.replace("//", "/")
    parts = [p for p in raw.split("/") if p]
    deduped = []
    for part in parts:
        if not deduped or deduped[-1] != part:
            deduped.append(part)
    if not deduped:
        return ""
    return "/" + "/".join(deduped)


KO_DOCUMENT_TEMPLATE = """python:
def evaluate(book, context):
    import hashlib
    isbn = book.identifiers.get('isbn')
    if isbn:
        return hashlib.md5(('isbn:' + isbn).encode()).hexdigest()
    else:
        return 'EMPTY'
"""


class ConfigWidget(QWidget):
    def __init__(self, gui=None):
        QWidget.__init__(self)
        self.gui = gui
        self._created_new_field = False
        layout = QFormLayout(self)

        self.port = QSpinBox(self)
        self.port.setMinimum(1024)
        self.port.setMaximum(65535)
        self.port.setValue(int(prefs["port"]))
        layout.addRow("服务监听端口", self.port)

        self.bind_ip = QLineEdit(self)
        self.bind_ip.setText(str(prefs["bind_ip"] or "127.0.0.1"))
        self.bind_ip.setPlaceholderText("例如: 127.0.0.1 / 0.0.0.0")
        layout.addRow("服务绑定 IP", self.bind_ip)

        self.base_path = QLineEdit(self)
        self.base_path.setText(normalize_base_path(prefs["base_path"]))
        self.base_path.setPlaceholderText("例如: /koreader (留空表示根路径)")
        layout.addRow("服务路径前缀", self.base_path)

        self.open_registrations = QCheckBox(self)
        self.open_registrations.setChecked(bool(prefs["open_registrations"]))
        layout.addRow("允许新用户注册", self.open_registrations)

        self.receive_random_device_id = QCheckBox(self)
        self.receive_random_device_id.setChecked(bool(prefs["receive_random_device_id"]))
        layout.addRow("返回随机 device_id", self.receive_random_device_id)

        self.auto_start_server = QCheckBox(self)
        self.auto_start_server.setChecked(bool(prefs["auto_start_server"]))
        layout.addRow("calibre 启动时自动运行服务", self.auto_start_server)

        self.log_requests = QCheckBox(self)
        self.log_requests.setChecked(bool(prefs["log_requests"]))
        layout.addRow("记录请求日志", self.log_requests)

        self._updating_combo = False
        self._mapping_definitions = [
            ("document", {"text", "composite"}, "ko_document", "map_document"),
            ("progress", {"text"}, "ko_progress", "map_progress"),
            ("percentage", {"float"}, "ko_percentage", "map_percentage"),
            ("device", {"text"}, "ko_device", "map_device"),
            ("device_id", {"text"}, "ko_device_id", "map_device_id"),
            ("timestamp", {"datetime"}, "ko_timestamp", "map_timestamp"),
            ("is_finished", {"bool"}, "ko_is_finished", "map_is_finished"),
            ("reading_status", {"text"}, "ko_reading_status", "map_reading_status"),
        ]

        columns = self._load_custom_columns()
        self.map_document = self._create_mapping_combo(
            columns, "document", {"text", "composite"}, prefs["map_document"], "ko_document"
        )
        self.map_progress = self._create_mapping_combo(
            columns, "progress", {"text"}, prefs["map_progress"], "ko_progress"
        )
        self.map_percentage = self._create_mapping_combo(
            columns, "percentage", {"float"}, prefs["map_percentage"], "ko_percentage"
        )
        self.map_device = self._create_mapping_combo(
            columns, "device", {"text"}, prefs["map_device"], "ko_device"
        )
        self.map_device_id = self._create_mapping_combo(
            columns, "device_id", {"text"}, prefs["map_device_id"], "ko_device_id"
        )
        self.map_timestamp = self._create_mapping_combo(
            columns, "timestamp", {"datetime"}, prefs["map_timestamp"], "ko_timestamp"
        )
        self.map_is_finished = self._create_mapping_combo(
            columns, "is_finished", {"bool"}, prefs["map_is_finished"], "ko_is_finished"
        )
        self.map_reading_status = self._create_mapping_combo(
            columns, "reading_status", {"text"}, prefs["map_reading_status"], "ko_reading_status"
        )
        layout.addRow("字段映射 - document(Text/Composite)", self.map_document)
        layout.addRow("字段映射 - progress(Text)", self.map_progress)
        layout.addRow("字段映射 - percentage(Float)", self.map_percentage)
        layout.addRow("字段映射 - device(Text)", self.map_device)
        layout.addRow("字段映射 - device_id(Text)", self.map_device_id)
        layout.addRow("字段映射 - timestamp(Date)", self.map_timestamp)
        layout.addRow("字段映射 - is_finished(Bool)", self.map_is_finished)
        layout.addRow("字段映射 - reading_status(Text)", self.map_reading_status)

        self.read_done_threshold = QDoubleSpinBox(self)
        self.read_done_threshold.setDecimals(4)
        self.read_done_threshold.setRange(0.0, 1.0)
        self.read_done_threshold.setSingleStep(0.01)
        self.read_done_threshold.setValue(float(prefs["read_done_threshold"] or 0.98))
        layout.addRow("读完阈值比例(>=该值判定读完)", self.read_done_threshold)

        self._users = self._load_users()
        self.user_list = QListWidget(self)
        self._refresh_user_list()

        user_buttons_layout = QHBoxLayout()
        self.add_user_btn = QPushButton("新增用户", self)
        self.delete_user_btn = QPushButton("删除用户", self)
        self.rename_user_btn = QPushButton("修改用户名", self)
        self.change_password_btn = QPushButton("修改密码", self)
        user_buttons_layout.addWidget(self.add_user_btn)
        user_buttons_layout.addWidget(self.delete_user_btn)
        user_buttons_layout.addWidget(self.rename_user_btn)
        user_buttons_layout.addWidget(self.change_password_btn)

        user_widget = QWidget(self)
        user_layout = QVBoxLayout(user_widget)
        user_layout.setContentsMargins(0, 0, 0, 0)
        user_layout.addWidget(self.user_list)
        user_layout.addLayout(user_buttons_layout)
        layout.addRow("用户管理", user_widget)

        self.add_user_btn.clicked.connect(self._add_user)
        self.delete_user_btn.clicked.connect(self._delete_user)
        self.rename_user_btn.clicked.connect(self._rename_user)
        self.change_password_btn.clicked.connect(self._change_password)

    def _load_users(self):
        # Read from a fresh JSONConfig instance to avoid stale in-memory cache
        # when users are created via HTTP API in another module instance.
        latest_prefs = JSONConfig("plugins/min_flask_ia")
        latest_prefs.defaults["users"] = {}
        users = latest_prefs["users"]
        if isinstance(users, dict):
            return dict(users)
        return {}

    def _refresh_user_list(self, selected_username=None):
        self.user_list.clear()
        names = sorted(self._users.keys(), key=lambda x: x.lower())
        for name in names:
            self.user_list.addItem(name)
        if selected_username:
            matches = self.user_list.findItems(
                selected_username, Qt.MatchFlag.MatchExactly
            )
            if matches:
                self.user_list.setCurrentItem(matches[0])

    def _selected_username(self):
        item = self.user_list.currentItem()
        if not item:
            return ""
        return str(item.text())

    def _add_user(self):
        username, ok = QInputDialog.getText(self, "新增用户", "用户名:")
        username = str(username or "").strip()
        if not ok:
            return
        if not username:
            error_dialog(self, "新增失败", "用户名不能为空。", show=True)
            return
        if username in self._users:
            error_dialog(self, "新增失败", "用户名已存在。", show=True)
            return
        password, ok = QInputDialog.getText(self, "新增用户", "密码:", QLineEdit.EchoMode.Password)
        if not ok:
            return
        password = str(password or "")
        if not password:
            error_dialog(self, "新增失败", "密码不能为空。", show=True)
            return
        self._users[username] = self._normalize_password(password)
        self._refresh_user_list(selected_username=username)

    def _delete_user(self):
        username = self._selected_username()
        if not username:
            error_dialog(self, "删除失败", "请先选择一个用户。", show=True)
            return
        ans = QMessageBox.question(self, "确认删除", f"确认删除用户 {username} ?")
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._users.pop(username, None)
        self._refresh_user_list()

    def _rename_user(self):
        username = self._selected_username()
        if not username:
            error_dialog(self, "修改失败", "请先选择一个用户。", show=True)
            return
        new_name, ok = QInputDialog.getText(self, "修改用户名", "新用户名:", text=username)
        new_name = str(new_name or "").strip()
        if not ok:
            return
        if not new_name:
            error_dialog(self, "修改失败", "新用户名不能为空。", show=True)
            return
        if new_name != username and new_name in self._users:
            error_dialog(self, "修改失败", "新用户名已存在。", show=True)
            return
        password = self._users.pop(username)
        self._users[new_name] = password
        self._refresh_user_list(selected_username=new_name)

    def _change_password(self):
        username = self._selected_username()
        if not username:
            error_dialog(self, "修改失败", "请先选择一个用户。", show=True)
            return
        new_password, ok = QInputDialog.getText(
            self, "修改密码", f"用户 {username} 的新密码:", QLineEdit.EchoMode.Password
        )
        if not ok:
            return
        new_password = str(new_password or "")
        if not new_password:
            error_dialog(self, "修改失败", "新密码不能为空。", show=True)
            return
        self._users[username] = self._normalize_password(new_password)

    @staticmethod
    def _normalize_password(raw_password):
        value = str(raw_password or "").strip()

        return hashlib.md5(value.encode("utf-8")).hexdigest()

    def _load_custom_columns(self):
        if self.gui is None:
            return []
        db = self.gui.current_db.new_api
        field_meta = db.field_metadata.custom_field_metadata(include_composites=True)
        cols = []
        for key, meta in field_meta.items():
            cols.append(
                {
                    "key": key,
                    "name": meta.get("name") or key,
                    "datatype": meta.get("datatype"),
                }
            )
        cols.sort(key=lambda c: c["name"].lower())
        return cols

    def _create_mapping_combo(self, columns, logical_name, allowed_types, current_value, create_label):
        combo = QComboBox(self)
        combo.addItem("未选择", "")
        combo.addItem(f"创建字段: {create_label}", f"__create__:{create_label}")
        for col in columns:
            if col["datatype"] in allowed_types:
                label = f'{col["name"]} ({col["key"]}, {col["datatype"]})'
                combo.addItem(label, col["key"])
        idx = combo.findData(current_value)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.currentIndexChanged.connect(
            lambda _idx, c=combo, l=logical_name: self._on_mapping_changed(c, l)
        )
        return combo

    def _populate_combo(self, combo, logical_name, allowed_types, create_label, selected_value):
        self._updating_combo = True
        combo.clear()
        combo.addItem("未选择", "")
        combo.addItem(f"创建字段: {create_label}", f"__create__:{create_label}")
        for col in self._load_custom_columns():
            if col["datatype"] in allowed_types:
                label = f'{col["name"]} ({col["key"]}, {col["datatype"]})'
                combo.addItem(label, col["key"])
        idx = combo.findData(selected_value)
        if idx < 0 and selected_value:
            # Calibre may require restart before the new custom column appears
            # in field metadata. Keep the mapping visible immediately.
            combo.addItem(f"{selected_value} (待重启后可见)", selected_value)
            idx = combo.findData(selected_value)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._updating_combo = False

    def _refresh_all_mapping_combos(self):
        self._refresh_all_mapping_combos_with_selected(
            {
                "document": str(self.map_document.currentData() or ""),
                "progress": str(self.map_progress.currentData() or ""),
                "percentage": str(self.map_percentage.currentData() or ""),
                "device": str(self.map_device.currentData() or ""),
                "device_id": str(self.map_device_id.currentData() or ""),
                "timestamp": str(self.map_timestamp.currentData() or ""),
                "is_finished": str(self.map_is_finished.currentData() or ""),
                "reading_status": str(self.map_reading_status.currentData() or ""),
            }
        )

    def _refresh_all_mapping_combos_with_selected(self, selected):
        combo_by_name = {
            "document": self.map_document,
            "progress": self.map_progress,
            "percentage": self.map_percentage,
            "device": self.map_device,
            "device_id": self.map_device_id,
            "timestamp": self.map_timestamp,
            "is_finished": self.map_is_finished,
            "reading_status": self.map_reading_status,
        }
        for logical_name, allowed_types, create_label, _pref_key in self._mapping_definitions:
            self._populate_combo(
                combo_by_name[logical_name],
                logical_name,
                allowed_types,
                create_label,
                selected.get(logical_name, ""),
            )

    def _on_mapping_changed(self, combo, logical_name):
        if self._updating_combo:
            return
        raw = str(combo.currentData() or "")
        if not raw.startswith("__create__:"):
            return
        create_tag = raw.split(":", 1)[1]
        created, is_new = self._ensure_custom_column(logical_name, create_tag)
        if is_new:
            self._created_new_field = True
        target_key = str(created or f"#{create_tag}")
        selected = {
            "document": str(self.map_document.currentData() or ""),
            "progress": str(self.map_progress.currentData() or ""),
            "percentage": str(self.map_percentage.currentData() or ""),
            "device": str(self.map_device.currentData() or ""),
            "device_id": str(self.map_device_id.currentData() or ""),
            "timestamp": str(self.map_timestamp.currentData() or ""),
            "is_finished": str(self.map_is_finished.currentData() or ""),
            "reading_status": str(self.map_reading_status.currentData() or ""),
        }
        selected[logical_name] = target_key
        self._refresh_all_mapping_combos_with_selected(selected)

    def _try_restart_calibre(self):
        if self.gui is None:
            return False
        restart = getattr(self.gui, "restart", None)
        if callable(restart):
            restart()
            return True
        quit_func = getattr(self.gui, "quit", None)
        if callable(quit_func):
            try:
                quit_func(restart=True)
                return True
            except TypeError:
                pass
        shutdown = getattr(self.gui, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown(restart=True)
                return True
            except TypeError:
                pass
        return False

    def _show_restart_prompt(self):
        parent = self.gui if self.gui is not None else self
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("需要重启 calibre")
        box.setText("配置已保存。必须重启 calibre 才能生效。")
        box.setInformativeText("请立即重启，或稍后手动重启后再使用同步服务。")
        restart_button = QPushButton("立即重启")
        box.addButton(restart_button, QMessageBox.ButtonRole.AcceptRole)
        later_button = box.addButton("稍后重启", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(later_button)
        box.exec()
        if box.clickedButton() == restart_button:
            if not self._try_restart_calibre():
                error_dialog(
                    parent,
                    "重启失败",
                    "未找到可用的重启入口，请手动重启 calibre。",
                    show=True,
                )

    def _ensure_custom_column(self, logical_name, create_tag):
        if self.gui is None:
            return "", False
        label = create_tag
        db = self.gui.current_db.new_api
        fm = db.field_metadata
        existing_key = fm.custom_label_to_key_map.get(label)
        if existing_key:
            return existing_key, False

        if logical_name == "document":
            db.create_custom_column(
                label=label,
                name=label,
                datatype="composite",
                is_multiple=False,
                editable=False,
                display={"composite_template": KO_DOCUMENT_TEMPLATE},
            )
        elif logical_name == "progress":
            db.create_custom_column(label=label, name=label, datatype="text", is_multiple=False)
        elif logical_name == "percentage":
            db.create_custom_column(label=label, name=label, datatype="float", is_multiple=False)
        elif logical_name == "device":
            db.create_custom_column(label=label, name=label, datatype="text", is_multiple=False)
        elif logical_name == "device_id":
            db.create_custom_column(label=label, name=label, datatype="text", is_multiple=False)
        elif logical_name == "timestamp":
            db.create_custom_column(label=label, name=label, datatype="datetime", is_multiple=False)
        elif logical_name == "is_finished":
            db.create_custom_column(label=label, name=label, datatype="bool", is_multiple=False)
        elif logical_name == "reading_status":
            db.create_custom_column(label=label, name=label, datatype="text", is_multiple=False)
        else:
            return "", False

        return db.field_metadata.custom_label_to_key_map.get(label, ""), True

    def save_settings(self):
        prefs["port"] = int(self.port.value())
        prefs["bind_ip"] = str(self.bind_ip.text() or "").strip() or "127.0.0.1"
        prefs["base_path"] = normalize_base_path(self.base_path.text())
        prefs["open_registrations"] = bool(self.open_registrations.isChecked())
        prefs["receive_random_device_id"] = bool(self.receive_random_device_id.isChecked())
        prefs["auto_start_server"] = bool(self.auto_start_server.isChecked())
        prefs["log_requests"] = bool(self.log_requests.isChecked())
        prefs["map_document"] = str(self.map_document.currentData() or "")
        prefs["map_progress"] = str(self.map_progress.currentData() or "")
        prefs["map_percentage"] = str(self.map_percentage.currentData() or "")
        prefs["map_device"] = str(self.map_device.currentData() or "")
        prefs["map_device_id"] = str(self.map_device_id.currentData() or "")
        prefs["map_timestamp"] = str(self.map_timestamp.currentData() or "")
        prefs["map_is_finished"] = str(self.map_is_finished.currentData() or "")
        prefs["map_reading_status"] = str(self.map_reading_status.currentData() or "")
        prefs["read_done_threshold"] = max(
            0.0, min(1.0, float(self.read_done_threshold.value()))
        )
        prefs["users"] = dict(self._users)
        if self._created_new_field:
            self._show_restart_prompt()
            self._created_new_field = False
