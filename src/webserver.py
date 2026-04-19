import json
import threading
import time
from pathlib import Path
from tempfile import gettempdir
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from calibre.utils.config import JSONConfig
from calibre_plugins.min_flask_ia import highlights_sync, progress_sync


class WebServerController:
    _LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
    _LOG_RETENTION_DAYS = 7
    _LOG_CLEANUP_INTERVAL_SEC = 3600

    def __init__(self):
        self._server = None
        self._thread = None
        self._lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._port = None
        self._bind_ip = "127.0.0.1"
        self._base_path = ""
        self._read_done_threshold = 0.98
        self._open_registrations = True
        self._receive_random_device_id = False
        self._log_requests = False
        self._log_path = None
        self._log_lock = threading.Lock()
        self._last_log_cleanup = 0.0
        self._db_getter = None
        self._mapping_getter = None
        self._prefs = JSONConfig("plugins/min_flask_ia")
        self._prefs.defaults["users"] = {}
        self._prefs.defaults["pending_sync_entries"] = []
        self._prefs.defaults["pending_highlight_entries"] = []

    def _get_prefs(self):
        p = JSONConfig("plugins/min_flask_ia")
        p.defaults["users"] = {}
        p.defaults["pending_sync_entries"] = []
        p.defaults["pending_highlight_entries"] = []
        return p

    def _read_json_body(self, handler):
        length = int(handler.headers.get("Content-Length", "0"))
        if length <= 0:
            if self._log_requests:
                self._log_debug(
                    f"[http_request] method={getattr(handler, 'command', '-')} "
                    f"path={getattr(handler, 'path', '-')} content_length=0 body=<empty>"
                )
            return None
        raw = handler.rfile.read(length)
        raw_text = raw.decode("utf-8", errors="replace")
        if self._log_requests:
            self._log_debug(
                f"[http_request] method={getattr(handler, 'command', '-')} "
                f"path={getattr(handler, 'path', '-')} content_length={length} body={raw_text}"
            )
        try:
            return json.loads(raw_text)
        except Exception:
            if self._log_requests:
                self._log_debug(
                    f"[http_request] invalid_json method={getattr(handler, 'command', '-')} "
                    f"path={getattr(handler, 'path', '-')} body={raw_text}"
                )
            return None

    def _send_json(self, handler, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
        self._log_request_line(handler, status, raw)
        if self._log_requests:
            try:
                resp_text = raw.decode("utf-8", errors="replace")
            except Exception:
                resp_text = "<decode-error>"
            self._log_debug(
                f"[http_response] method={getattr(handler, 'command', '-')} "
                f"path={getattr(handler, 'path', '-')} status={status} body={resp_text}"
            )

    def _resolve_log_path(self):
        base = None
        try:
            from calibre.constants import cache_dir

            base = cache_dir()
        except Exception:
            base = None
        if not base:
            base = gettempdir()
        path = Path(base) / "calibre_koreader_sync_server.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        return str(path)

    def _log_request_line(self, handler, status, response_bytes):
        if not self._log_requests:
            return
        if not self._log_path:
            return
        line = (
            f"{datetime.now().isoformat()} "
            f"{getattr(handler, 'command', '-')} "
            f"{getattr(handler, 'path', '-')} "
            f"status={status} "
            f"resp_bytes={len(response_bytes)}"
        )
        try:
            with self._log_lock:
                self._cleanup_logs_if_needed_locked()
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass

    def _log_debug(self, message):
        if not self._log_path:
            self._log_path = self._resolve_log_path()
        line = f"{datetime.now().isoformat()} DEBUG {message}"
        try:
            with self._log_lock:
                self._cleanup_logs_if_needed_locked()
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass

    def _cleanup_logs_if_needed_locked(self):
        if not self._log_path:
            return
        now = time.time()
        if now - float(self._last_log_cleanup or 0.0) < self._LOG_CLEANUP_INTERVAL_SEC:
            return
        self._last_log_cleanup = now

        try:
            p = Path(self._log_path)
            if p.exists() and p.stat().st_size >= self._LOG_MAX_BYTES:
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                rotated = p.with_name(f"{p.stem}.{ts}{p.suffix}")
                p.replace(rotated)
        except Exception:
            pass

        try:
            p = Path(self._log_path)
            parent = p.parent
            stem = p.stem
            suffix = p.suffix
            expire_before = now - self._LOG_RETENTION_DAYS * 86400
            for cand in parent.glob(f"{stem}.*{suffix}"):
                try:
                    if cand.is_file() and cand.stat().st_mtime < expire_before:
                        cand.unlink()
                except Exception:
                    pass
            if p.exists() and p.stat().st_mtime < expire_before:
                p.unlink()
        except Exception:
            pass

    @staticmethod
    def _normalize_base_path(base_path):
        value = str(base_path or "").strip()
        if not value:
            return ""
        if not value.startswith("/"):
            value = "/" + value
        while "//" in value:
            value = value.replace("//", "/")
        parts = [p for p in value.split("/") if p]
        deduped = []
        for part in parts:
            if not deduped or deduped[-1] != part:
                deduped.append(part)
        if not deduped:
            return ""
        return "/" + "/".join(deduped)

    def _route_path(self, raw_path):
        path = urlsplit(str(raw_path or "")).path or "/"
        base = self._base_path
        if not base:
            return path
        # Prefer prefixed path (direct access), e.g. /koreader/healthstatus -> /healthstatus
        if path == base:
            return "/"
        prefix = base + "/"
        if path.startswith(prefix):
            trimmed = path[len(base) :]
            return trimmed if trimmed.startswith("/") else "/" + trimmed
        # Also accept already-stripped path from reverse proxies, e.g. /healthstatus.
        return path

    def _auth(self, handler):
        username = handler.headers.get("x-auth-user") or handler.headers.get("X-Auth-User")
        password = handler.headers.get("x-auth-key") or handler.headers.get("X-Auth-Key")
        if not username or not password:
            return False, None, None
        return True, username, password

    def _get_users(self):
        users = self._get_prefs()["users"]
        if isinstance(users, dict):
            return users
        return {}

    def _verify_user(self, username, password):
        users = self._get_users()
        return users.get(username) == password

    def _register_user(self, username, password):
        users = dict(self._get_users())
        if username in users:
            return False
        users[username] = password
        p = self._get_prefs()
        p["users"] = users
        return True

    def _get_pending_entries(self):
        entries = self._get_prefs()["pending_sync_entries"]
        if isinstance(entries, list):
            return list(entries)
        return []

    def _set_pending_entries(self, entries):
        p = self._get_prefs()
        p["pending_sync_entries"] = list(entries)

    def _queue_pending_entry(self, username, body, reason):
        entries = self._get_pending_entries()
        entries.append(
            {
                "username": username,
                "document": body.get("document", ""),
                "progress": body.get("progress", ""),
                "percentage": body.get("percentage", 0.0),
                "device": body.get("device", ""),
                "device_id": body.get("device_id", ""),
                "timestamp": int(time.time()),
                "reason": reason,
            }
        )
        self._set_pending_entries(entries)

    def _find_pending_entry(self, username, document):
        target_user = self._normalize_field_value(username)
        target_doc = self._normalize_field_value(document)
        latest = None
        for item in self._get_pending_entries():
            if (
                self._normalize_field_value(item.get("username")) == target_user
                and self._normalize_field_value(item.get("document")) == target_doc
            ):
                if latest is None or int(item.get("timestamp", 0) or 0) >= int(latest.get("timestamp", 0) or 0):
                    latest = item
        return latest

    def _get_pending_highlight_entries(self):
        entries = self._get_prefs()["pending_highlight_entries"]
        if isinstance(entries, list):
            return list(entries)
        return []

    def _set_pending_highlight_entries(self, entries):
        p = self._get_prefs()
        p["pending_highlight_entries"] = list(entries)

    def _queue_pending_highlight_entry(self, username, body, reason):
        entries = self._get_pending_highlight_entries()
        entries.append(
            {
                "username": username,
                "document": body.get("document", ""),
                "highlights": body.get("highlights", []),
                "timestamp": int(time.time()),
                "reason": reason,
            }
        )
        self._set_pending_highlight_entries(entries)

    def _get_pending_highlights_for(self, username, document):
        target_user = self._normalize_field_value(username)
        target_doc = self._normalize_field_value(document)
        matched = []
        for item in self._get_pending_highlight_entries():
            if (
                self._normalize_field_value(item.get("username")) == target_user
                and self._normalize_field_value(item.get("document")) == target_doc
            ):
                matched.append(item)
        return matched

    @staticmethod
    def _normalize_field_value(value):
        if value is None:
            return ""
        if isinstance(value, (list, tuple, set)):
            return ", ".join(str(x) for x in value)
        return str(value)

    def _resolve_book_by_document(self, db, mapping, document_value):
        field = mapping["document"]
        ids = tuple(db.all_book_ids())
        values = db.all_field_for(field, ids)
        target = self._normalize_field_value(document_value)
        for book_id in ids:
            if self._normalize_field_value(values.get(book_id)) == target:
                return book_id
        return None

    def _get_field_value(self, db, book_id, field):
        mi = db.get_proxy_metadata(book_id)
        return mi.get(field)

    def _update_progress(self, mapping, book_id, body):
        db = self._db_getter()
        timestamp = int(time.time())
        percentage = float(body["percentage"])
        is_finished = percentage >= float(self._read_done_threshold)
        reading_status = "Read" if is_finished else "Reading"
        payload = {
            mapping["progress"]: body["progress"],
            mapping["percentage"]: percentage,
            mapping["device"]: body["device"],
            mapping["device_id"]: body["device_id"],
            mapping["timestamp"]: datetime.fromtimestamp(timestamp, tz=timezone.utc),
        }
        if mapping.get("is_finished"):
            payload[mapping["is_finished"]] = bool(is_finished)
        if mapping.get("reading_status"):
            payload[mapping["reading_status"]] = reading_status
        for field, value in payload.items():
            db.set_field(field, {book_id: value})
        return timestamp

    def _read_progress_payload(self, mapping, book_id):
        db = self._db_getter()
        progress = self._get_field_value(db, book_id, mapping["progress"])
        percentage = self._get_field_value(db, book_id, mapping["percentage"])
        device = self._get_field_value(db, book_id, mapping["device"])
        device_id = self._get_field_value(db, book_id, mapping["device_id"])
        ts_value = self._get_field_value(db, book_id, mapping["timestamp"])
        document_value = self._get_field_value(db, book_id, mapping["document"])
        if isinstance(ts_value, datetime):
            timestamp = int(ts_value.timestamp())
        else:
            timestamp = None
        if self._receive_random_device_id:
            device_id = f"{int(time.time() * 1000000):X}"
        return {
            "document": self._normalize_field_value(document_value),
            "progress": self._normalize_field_value(progress),
            "percentage": float(percentage) if percentage not in (None, "") else 0.0,
            "device": self._normalize_field_value(device),
            "device_id": self._normalize_field_value(device_id),
            "timestamp": timestamp or int(time.time()),
        }

    def get_pending_entries(self):
        with self._store_lock:
            return self._get_pending_entries()

    def get_pending_highlight_entries(self):
        with self._store_lock:
            return self._get_pending_highlight_entries()

    @staticmethod
    def read_pending_highlight_entries_from_disk():
        """Read highlight queue from plugin prefs (no running server required)."""
        p = JSONConfig("plugins/min_flask_ia")
        p.defaults["pending_highlight_entries"] = []
        entries = p["pending_highlight_entries"]
        return list(entries) if isinstance(entries, list) else []

    def retry_pending_entries(self, indices=None):
        with self._store_lock:
            entries = self._get_pending_entries()
            if not entries:
                return {"retried": 0, "imported": 0, "remaining": 0}
            if indices is None:
                target_indices = set(range(len(entries)))
            else:
                target_indices = {i for i in indices if isinstance(i, int) and 0 <= i < len(entries)}

            db = self._db_getter()
            mapping = self._mapping_getter()
            imported = 0
            new_entries = []
            for idx, entry in enumerate(entries):
                if idx not in target_indices:
                    new_entries.append(entry)
                    continue
                book_id = self._resolve_book_by_document(db, mapping, entry.get("document"))
                if book_id is None:
                    new_entries.append(entry)
                    continue
                body = {
                    "document": entry.get("document", ""),
                    "progress": entry.get("progress", ""),
                    "percentage": entry.get("percentage", 0.0),
                    "device": entry.get("device", ""),
                    "device_id": entry.get("device_id", ""),
                }
                try:
                    self._update_progress(mapping, book_id, body)
                    imported += 1
                except Exception:
                    new_entries.append(entry)
            self._set_pending_entries(new_entries)
            return {
                "retried": len(target_indices),
                "imported": imported,
                "remaining": len(new_entries),
            }

    def _make_handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.route_path = owner._route_path(self.path)
                if self.route_path is None:
                    owner._send_json(self, 404, {"error": "not found"})
                    return
                if progress_sync.handle_post(owner, self):
                    return
                owner._send_json(self, 404, {"error": "not found"})

            def do_PUT(self):
                self.route_path = owner._route_path(self.path)
                if self.route_path is None:
                    owner._send_json(self, 404, {"error": "not found"})
                    return
                if progress_sync.handle_put(owner, self):
                    return
                if highlights_sync.handle_put(owner, self):
                    return
                owner._send_json(self, 404, {"error": "not found"})

            def do_GET(self):
                self.route_path = owner._route_path(self.path)
                if self.route_path is None:
                    owner._send_json(self, 404, {"error": "not found"})
                    return
                if self.route_path == "/health":
                    payload = {
                        "status": "ok",
                        "service": "calibre-plugin-http",
                    }
                    owner._send_json(self, 200, payload)
                    return
                if self.route_path == "/healthstatus":
                    owner._send_json(self, 200, {"message": "healthy"})
                    return
                if progress_sync.handle_get(owner, self):
                    return
                if highlights_sync.handle_get(owner, self):
                    return
                owner._send_json(self, 404, {"error": "not found"})

            def log_message(self, format, *args):
                # Keep plugin server quiet in normal runs.
                return

        return Handler

    def start(
        self,
        port,
        db_getter,
        get_mapping,
        bind_ip="127.0.0.1",
        base_path="",
        read_done_threshold=0.98,
        open_registrations=True,
        receive_random_device_id=False,
        log_requests=False,
    ):
        with self._lock:
            if self.is_running:
                return False, "服务已在运行"

            self._db_getter = db_getter
            self._mapping_getter = get_mapping
            self._bind_ip = str(bind_ip or "127.0.0.1")
            self._base_path = self._normalize_base_path(base_path)
            self._read_done_threshold = max(0.0, min(1.0, float(read_done_threshold)))
            self._open_registrations = bool(open_registrations)
            self._receive_random_device_id = bool(receive_random_device_id)
            self._log_requests = bool(log_requests)
            self._log_path = self._resolve_log_path() if self._log_requests else None

            handler_cls = self._make_handler()
            self._server = ThreadingHTTPServer((self._bind_ip, int(port)), handler_cls)
            self._port = int(port)

            def _run():
                try:
                    self._server.serve_forever(poll_interval=0.2)
                finally:
                    pass

            self._thread = threading.Thread(target=_run, name="MinimalFlaskServer")
            self._thread.daemon = True
            self._thread.start()

            time.sleep(0.05)
            if not self.is_running:
                self._server = None
                self._thread = None
                self._port = None
                return False, "服务启动失败"

            return (
                True,
                f"服务已启动: http://{self._bind_ip}:{self._port}{self._base_path}/healthstatus",
            )

    def stop(self):
        with self._lock:
            if not self._server:
                return False, "服务未运行"

            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._port = None

        server.shutdown()
        server.server_close()
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        return True, "服务已停止"

    @property
    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def port(self):
        return self._port
