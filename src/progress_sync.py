import time
from urllib.parse import unquote


def handle_post(owner, handler):
    req_path = getattr(handler, "route_path", handler.path)
    if req_path != "/users/create":
        return False
    body = owner._read_json_body(handler)
    if not body:
        owner._send_json(handler, 400, {"message": "Invalid request"})
        return True
    username = body.get("username")
    password = body.get("password")
    if not username or not password:
        owner._send_json(handler, 400, {"message": "Invalid request"})
        return True
    if not owner._open_registrations:
        owner._send_json(handler, 403, "This server is currently not accepting new registrations.")
        return True
    with owner._store_lock:
        if not owner._register_user(username, password):
            owner._send_json(handler, 409, "Username is already registered.")
            return True
    owner._send_json(handler, 201, {"username": username})
    return True


def handle_put(owner, handler):
    req_path = getattr(handler, "route_path", handler.path)
    if req_path not in ("/syncs/progress", "/syncs/progress/"):
        return False
    ok, username, password = owner._auth(handler)
    if not ok:
        owner._send_json(handler, 401, {"message": "Unauthorized"})
        return True
    body = owner._read_json_body(handler)
    if not body:
        owner._send_json(handler, 400, {"message": "Invalid request"})
        return True
    required = ("document", "progress", "percentage", "device", "device_id")
    if any(body.get(k) is None for k in required):
        owner._send_json(handler, 500, "Unknown server error")
        return True
    with owner._store_lock:
        if not owner._verify_user(username, password):
            users = owner._get_users()
            if username in users:
                owner._send_json(handler, 401, {"message": "Unauthorized"})
            else:
                owner._send_json(handler, 403, {"message": "Forbidden"})
            return True
        db = owner._db_getter()
        mapping = owner._mapping_getter()
        book_id = owner._resolve_book_by_document(db, mapping, body["document"])
        if book_id is None:
            owner._queue_pending_entry(username, body, "document_not_found")
            owner._send_json(
                handler,
                200,
                {"message": "Document not found in calibre, queued for later import."},
            )
            return True
        try:
            timestamp = owner._update_progress(mapping, book_id, body)
        except Exception as err:
            owner._send_json(handler, 500, {"message": f"Failed to store progress: {err}"})
            return True
    owner._send_json(handler, 200, {"document": body["document"], "timestamp": timestamp})
    return True


def handle_get(owner, handler):
    req_path = getattr(handler, "route_path", handler.path)
    if req_path == "/users/auth":
        ok, username, password = owner._auth(handler)
        if not ok:
            owner._send_json(handler, 401, {"message": "Unauthorized"})
            return True
        if owner._verify_user(username, password):
            owner._send_json(handler, 200, {"authorized": "OK"})
            return True
        users = owner._get_users()
        if username in users:
            owner._send_json(handler, 401, {"message": "Unauthorized"})
        else:
            owner._send_json(handler, 403, {"message": "Forbidden"})
        return True

    if req_path.startswith("/syncs/progress/"):
        ok, username, password = owner._auth(handler)
        if not ok:
            owner._send_json(handler, 401, {"message": "Unauthorized"})
            return True
        document = unquote(req_path.replace("/syncs/progress/", "", 1))
        if not document:
            owner._send_json(handler, 400, {"message": "Invalid request"})
            return True
        with owner._store_lock:
            if not owner._verify_user(username, password):
                users = owner._get_users()
                if username in users:
                    owner._send_json(handler, 401, {"message": "Unauthorized"})
                else:
                    owner._send_json(handler, 403, {"message": "Forbidden"})
                return True
            db = owner._db_getter()
            mapping = owner._mapping_getter()
            book_id = owner._resolve_book_by_document(db, mapping, document)
            if book_id is None:
                pending = owner._find_pending_entry(username, document)
                if pending is not None:
                    payload = {
                        "username": username,
                        "document": owner._normalize_field_value(pending.get("document")),
                        "progress": owner._normalize_field_value(pending.get("progress")),
                        "percentage": float(pending.get("percentage") or 0.0),
                        "device": owner._normalize_field_value(pending.get("device")),
                        "device_id": owner._normalize_field_value(pending.get("device_id")),
                        "timestamp": int(pending.get("timestamp") or int(time.time())),
                    }
                    if owner._receive_random_device_id:
                        payload["device_id"] = f"{int(time.time() * 1000000):X}"
                    owner._send_json(handler, 200, payload)
                    return True
                owner._send_json(handler, 404, {"message": "Unauthorized"})
                return True
            payload = owner._read_progress_payload(mapping, book_id)
            payload["username"] = username
        owner._send_json(handler, 200, payload)
        return True
    return False
