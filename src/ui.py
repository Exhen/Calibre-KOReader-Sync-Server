import json
from pathlib import Path
from tempfile import gettempdir
from urllib.error import URLError
from urllib.request import urlopen

from qt.core import (
    QDesktopServices,
    QDialog,
    QHBoxLayout,
    QListWidget,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QUrl,
    QVBoxLayout,
)

from calibre.gui2 import error_dialog, info_dialog
from calibre.gui2.actions import InterfaceAction

from calibre_plugins.min_flask_ia.config import normalize_base_path, prefs
from calibre_plugins.min_flask_ia.highlight_dedupe import dedupe_highlights_for_book
from calibre_plugins.min_flask_ia.webserver import WebServerController


class MinimalFlaskInterfaceAction(InterfaceAction):
    name = "calibre koreader sync server"
    action_spec = ("KOReader Sync", None, "Start/stop local KOReader sync service", None)
    action_add_menu = True

    def genesis(self):
        self.server = None
        self._auto_start_attempted = False
        self._read_settings()
        try:
            self.icon = get_icons("icon.svg", self.name)  # type: ignore
        except Exception:
            self.icon = get_icons("icon.svg")  # type: ignore

        menu = QMenu(self.gui)
        self.start_action = menu.addAction("启动服务")
        self.stop_action = menu.addAction("停止服务")
        self.health_action = menu.addAction("健康检查(/healthstatus)")
        self.pending_action = menu.addAction("未入库数据")
        self.pending_action.setToolTip("因找不到书目而暂存的阅读进度（sync）队列")
        self.pending_highlights_action = menu.addAction("未入库标注")
        self.pending_highlights_action.setToolTip("因找不到书目而暂存的高亮/笔记（PUT）队列")
        self.open_log_dir_action = menu.addAction("打开日志所在目录")
        self.dedupe_highlights_action = menu.addAction("选中书籍：笔记去重")
        menu.addSeparator()
        self.config_action = menu.addAction("插件设置")

        self.start_action.triggered.connect(self.start_server)
        self.stop_action.triggered.connect(self.stop_server)
        self.health_action.triggered.connect(self.health_check)
        self.pending_action.triggered.connect(self.open_pending_entries)
        self.pending_highlights_action.triggered.connect(self.open_pending_highlight_entries)
        self.open_log_dir_action.triggered.connect(self.open_log_dir)
        self.dedupe_highlights_action.triggered.connect(self.dedupe_selected_highlights)
        self.config_action.triggered.connect(self.open_config)

        self.qaction.setMenu(menu)
        self.qaction.setIcon(self.icon)
        self.start_action.setIcon(self.icon)
        self.stop_action.setIcon(self.icon)
        self.health_action.setIcon(self.icon)
        self.pending_action.setIcon(self.icon)
        self.pending_highlights_action.setIcon(self.icon)
        self.open_log_dir_action.setIcon(self.icon)
        self.dedupe_highlights_action.setIcon(self.icon)
        self.config_action.setIcon(self.icon)
        self.qaction.triggered.connect(self.start_server)
        self._refresh_actions()

    def initialization_complete(self):
        self._refresh_actions()
        if self.auto_start_server and not self._auto_start_attempted:
            self._auto_start_attempted = True
            self.start_server(silent=True)

    def apply_settings(self):
        self._read_settings()

    def _read_settings(self):
        self.port = int(prefs["port"])
        self.bind_ip = str(prefs["bind_ip"] or "127.0.0.1")
        self.base_path = normalize_base_path(prefs["base_path"])
        self.read_done_threshold = max(0.0, min(1.0, float(prefs["read_done_threshold"] or 0.98)))
        self.open_registrations = bool(prefs["open_registrations"])
        self.receive_random_device_id = bool(prefs["receive_random_device_id"])
        self.auto_start_server = bool(prefs["auto_start_server"])
        self.log_requests = bool(prefs["log_requests"])
        self.mapping = {
            "document": str(prefs["map_document"] or ""),
            "progress": str(prefs["map_progress"] or ""),
            "percentage": str(prefs["map_percentage"] or ""),
            "device": str(prefs["map_device"] or ""),
            "device_id": str(prefs["map_device_id"] or ""),
            "timestamp": str(prefs["map_timestamp"] or ""),
            "is_finished": str(prefs["map_is_finished"] or ""),
            "reading_status": str(prefs["map_reading_status"] or ""),
        }

    def _validate_mapping(self):
        required_keys = ("document", "progress", "percentage", "device", "device_id", "timestamp")
        missing = [k for k in required_keys if not self.mapping.get(k)]
        if missing:
            return False, f"字段映射未完成: {', '.join(missing)}"
        return True, ""

    def open_config(self):
        self.interface_action_base_plugin.do_user_config(parent=self.gui)
        self.apply_settings()
        info_dialog(
            self.gui,
            "配置已更新",
            (
                f"当前端口: {self.port}\n"
                f"绑定 IP: {self.bind_ip}\n"
                f"路径前缀: {self.base_path or '/'}\n"
                f"读完阈值: {self.read_done_threshold}\n"
                f"允许注册: {self.open_registrations}\n"
                f"随机 device_id: {self.receive_random_device_id}\n"
                f"自动启动服务: {self.auto_start_server}\n"
                f"记录请求日志: {self.log_requests}\n"
                f"document: {self.mapping['document']}\n"
                f"progress: {self.mapping['progress']}\n"
                f"percentage: {self.mapping['percentage']}\n"
                f"device: {self.mapping['device']}\n"
                f"device_id: {self.mapping['device_id']}\n"
                f"timestamp: {self.mapping['timestamp']}\n"
                f"is_finished: {self.mapping['is_finished']}\n"
                f"reading_status: {self.mapping['reading_status']}\n"
                "若服务正在运行，请先停止再重启。"
            ),
            show=True,
        )

    def start_server(self, silent=False):
        ok, msg = self._validate_mapping()
        if not ok:
            if not silent:
                error_dialog(self.gui, "启动失败", msg, show=True)
            return
        if self.server is None:
            self.server = WebServerController()

        ok, message = self.server.start(
            self.port,
            db_getter=lambda: self.gui.current_db.new_api,
            get_mapping=lambda: dict(self.mapping),
            bind_ip=self.bind_ip,
            base_path=self.base_path,
            read_done_threshold=self.read_done_threshold,
            open_registrations=self.open_registrations,
            receive_random_device_id=self.receive_random_device_id,
            log_requests=self.log_requests,
        )
        self._refresh_actions()
        if ok:
            if not silent:
                info_dialog(self.gui, "启动成功", message, show=True)
        else:
            error_dialog(self.gui, "启动失败", message, show=True)

    def stop_server(self):
        if self.server is None:
            error_dialog(self.gui, "停止失败", "服务未运行", show=True)
            return

        ok, message = self.server.stop()
        self._refresh_actions()
        if ok:
            info_dialog(self.gui, "停止成功", message, show=True)
        else:
            error_dialog(self.gui, "停止失败", message, show=True)

    def health_check(self):
        port = self.server.port if self.server and self.server.port else self.port
        bind_host = self.bind_ip
        if bind_host in ("0.0.0.0", "::", ""):
            bind_host = "127.0.0.1"
        base_path = normalize_base_path(self.base_path)
        url = f"http://{bind_host}:{port}{base_path}/healthstatus"
        try:
            with urlopen(url, timeout=2.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw)
            info_dialog(self.gui, "健康检查成功", json.dumps(payload, ensure_ascii=False), show=True)
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
            error_dialog(self.gui, "健康检查失败", f"{url}\n{err}", show=True)

    def _resolve_log_dir(self):
        base = None
        try:
            from calibre.constants import cache_dir

            base = cache_dir()
        except Exception:
            base = None
        if not base:
            base = gettempdir()
        path = Path(base)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def open_log_dir(self):
        try:
            log_dir = self._resolve_log_dir()
            ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir)))
            if not ok:
                error_dialog(self.gui, "打开失败", f"无法打开目录：{log_dir}", show=True)
        except Exception as err:
            error_dialog(self.gui, "打开失败", f"{err}", show=True)

    def dedupe_selected_highlights(self):
        ids = self.gui.library_view.get_selected_ids()
        if not ids:
            error_dialog(self.gui, "无法处理", "请先在书库中选中至少一本书。", show=True)
            return
        db = self.gui.current_db.new_api
        books_changed = 0
        books_failed = 0
        removed_total = 0
        details = []
        for book_id in ids:
            try:
                changed, skipped = dedupe_highlights_for_book(db, book_id, debug_log=None)
            except Exception:
                books_failed += 1
                continue
            if any(s.get("error") for s in skipped):
                books_failed += 1
            if not changed:
                continue
            books_changed += 1
            for g in changed:
                before = int(g.get("before") or 0)
                after = int(g.get("after") or 0)
                removed_total += max(0, before - after)
                details.append(
                    f"  id={book_id} fmt={g.get('format')} user={g.get('user_type')}/{g.get('user')} "
                    f"{before} → {after}"
                )
            try:
                self.gui.library_view.model().refresh_ids([book_id])
            except Exception:
                pass

        msg_lines = [
            f"处理书籍数: {len(ids)}",
            f"有变更的书籍: {books_changed}",
            f"估算合并减少的高亮条数: {removed_total}",
        ]
        if books_failed:
            msg_lines.append(f"失败或部分格式写入失败: {books_failed}")
        if details:
            msg_lines.append("明细:")
            msg_lines.extend(details[:50])
            if len(details) > 50:
                msg_lines.append(f"... 其余 {len(details) - 50} 条已省略")
        info_dialog(self.gui, "笔记去重完成", "\n".join(msg_lines), show=True)

    def shutting_down(self):
        if self.server and self.server.is_running:
            self.server.stop()

    def _pending_highlight_entries_for_ui(self):
        if self.server is not None and getattr(self.server, "is_running", False):
            return self.server.get_pending_highlight_entries()
        return WebServerController.read_pending_highlight_entries_from_disk()

    def open_pending_highlight_entries(self):
        entries = self._pending_highlight_entries_for_ui()
        dialog = QDialog(self.gui)
        dialog.setWindowTitle("未入库标注")
        dialog.resize(920, 560)
        layout = QVBoxLayout(dialog)
        splitter = QSplitter(dialog)
        list_widget = QListWidget(dialog)
        detail = QPlainTextEdit(dialog)
        detail.setReadOnly(True)
        detail.setPlaceholderText("在左侧选择一条队列记录，右侧显示该条目的完整 JSON。")
        splitter.addWidget(list_widget)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        layout.addWidget(splitter)

        def _entry_summary(entry, idx):
            user = entry.get("username") or ""
            doc = entry.get("document") or ""
            reason = entry.get("reason") or ""
            ts = entry.get("timestamp") or ""
            hs = entry.get("highlights")
            n = len(hs) if isinstance(hs, list) else 0
            first = ""
            if isinstance(hs, list) and hs:
                h0 = hs[0] if isinstance(hs[0], dict) else {}
                first = str(h0.get("text") or h0.get("chapter") or "").strip()
            if len(first) > 48:
                first = first[:48] + "…"
            return (
                f"[{idx}] user={user} document={doc} 原因={reason} "
                f"时间戳={ts} 高亮×{n}" + (f' 摘录「{first}」' if first else "")
            )

        def fill_list(items):
            list_widget.clear()
            for idx, item in enumerate(items):
                list_widget.addItem(_entry_summary(item, idx))

        def on_selection_changed():
            row = list_widget.currentRow()
            if row < 0 or row >= len(entries_ref[0]):
                detail.clear()
                return
            try:
                text = json.dumps(entries_ref[0][row], ensure_ascii=False, indent=2)
            except Exception as err:
                text = str(err)
            if len(text) > 120_000:
                text = text[:120_000] + "\n\n…（内容过长已截断）"
            detail.setPlainText(text)

        entries_ref = [entries]

        def refresh():
            entries_ref[0] = self._pending_highlight_entries_for_ui()
            fill_list(entries_ref[0])
            if list_widget.count() > 0:
                list_widget.setCurrentRow(0)
            else:
                detail.clear()

        btn_layout = QHBoxLayout()
        refresh_btn = QPushButton("刷新", dialog)
        close_btn = QPushButton("关闭", dialog)
        btn_layout.addWidget(refresh_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(close_btn)
        layout.addLayout(btn_layout)

        refresh_btn.clicked.connect(refresh)
        close_btn.clicked.connect(dialog.accept)
        list_widget.currentItemChanged.connect(lambda _c, _p: on_selection_changed())

        fill_list(entries_ref[0])
        if list_widget.count() > 0:
            list_widget.setCurrentRow(0)
        dialog.exec()

    def open_pending_entries(self):
        if self.server is None:
            error_dialog(self.gui, "无法查看", "请先启动服务。", show=True)
            return
        entries = self.server.get_pending_entries()
        dialog = QDialog(self.gui)
        dialog.setWindowTitle("未入库数据")
        dialog.resize(900, 500)
        layout = QVBoxLayout(dialog)
        list_widget = QListWidget(dialog)
        layout.addWidget(list_widget)
        btn_layout = QHBoxLayout()
        retry_selected_btn = QPushButton("重试选中", dialog)
        retry_all_btn = QPushButton("重试全部", dialog)
        refresh_btn = QPushButton("刷新", dialog)
        close_btn = QPushButton("关闭", dialog)
        btn_layout.addWidget(retry_selected_btn)
        btn_layout.addWidget(retry_all_btn)
        btn_layout.addWidget(refresh_btn)
        btn_layout.addWidget(close_btn)
        layout.addLayout(btn_layout)

        def fill_items(items):
            list_widget.clear()
            for idx, item in enumerate(items):
                list_widget.addItem(
                    f"[{idx}] user={item.get('username','')} "
                    f"document={item.get('document','')} "
                    f"percentage={item.get('percentage', 0)} "
                    f"device={item.get('device','')} "
                    f"timestamp={item.get('timestamp','')}"
                )

        def refresh():
            fill_items(self.server.get_pending_entries())

        def retry_selected():
            row = list_widget.currentRow()
            if row < 0:
                error_dialog(self.gui, "重试失败", "请先选择一条记录。", show=True)
                return
            result = self.server.retry_pending_entries(indices=[row])
            info_dialog(
                self.gui,
                "重试完成",
                f"已重试 {result['retried']} 条，成功导入 {result['imported']} 条，剩余 {result['remaining']} 条。",
                show=True,
            )
            refresh()

        def retry_all():
            result = self.server.retry_pending_entries(indices=None)
            info_dialog(
                self.gui,
                "重试完成",
                f"已重试 {result['retried']} 条，成功导入 {result['imported']} 条，剩余 {result['remaining']} 条。",
                show=True,
            )
            refresh()

        retry_selected_btn.clicked.connect(retry_selected)
        retry_all_btn.clicked.connect(retry_all)
        refresh_btn.clicked.connect(refresh)
        close_btn.clicked.connect(dialog.accept)

        fill_items(entries)
        dialog.exec()

    def _refresh_actions(self):
        running = bool(self.server and self.server.is_running)
        self.start_action.setEnabled(not running)
        self.stop_action.setEnabled(running)
