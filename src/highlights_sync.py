from urllib.parse import unquote

from calibre_plugins.min_flask_ia.epub_cfi_koreader import annotation_to_koreader_pos
from calibre_plugins.min_flask_ia.highlight_dedupe import (
    _build_db_highlight_annotation,
    _build_epubcfi,
    _fallback_pos_from_cfi,
    _highlights_from_pending_entries,
    _merge_overlapping_highlights,
    _normalize_incoming_highlights,
    import_and_dedupe_highlights_for_group,
)
from calibre_plugins.min_flask_ia.position_convert import calibre_cfi_to_koreader_pos


def _fmt_datetime(ts):
    if not ts:
        return ""
    try:
        # calibre annotation timestamps are ISO8601
        from datetime import datetime

        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def handle_put(owner, handler):
    req_path = getattr(handler, "route_path", handler.path)
    if req_path not in ("/syncs/highlights", "/syncs/highlights/"):
        return False
    ok, username, password = owner._auth(handler)
    if not ok:
        owner._send_json(handler, 401, {"message": "Unauthorized"})
        return True
    body = owner._read_json_body(handler)
    if not body:
        owner._send_json(handler, 400, {"message": "Invalid request"})
        return True
    document = body.get("document")
    highlights = _normalize_incoming_highlights(body.get("highlights"))
    if not document or not isinstance(document, str):
        owner._send_json(handler, 400, {"message": "Invalid request"})
        return True
    if not highlights:
        owner._send_json(handler, 400, {"message": "No highlights provided"})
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
            owner._queue_pending_highlight_entry(
                username,
                {"document": document, "highlights": highlights},
                "document_not_found",
            )
            owner._log_debug(
                f"[highlights_put] queued pending highlights user={username} document={document} count={len(highlights)}"
            )
            owner._send_json(
                handler,
                200,
                {"message": "Document not found in calibre, queued for later import."},
            )
            return True

        incoming_n = len(highlights)
        highlights = _merge_overlapping_highlights(
            db, book_id, highlights, debug_log=owner._log_debug
        )
        owner._log_debug(
            f"[highlights_put] cfi-merge incoming={incoming_n} outgoing={len(highlights)} book_id={book_id}"
        )

        for a in [
            _build_db_highlight_annotation(
                db, book_id, item, debug_log=owner._log_debug
            )
            for item in highlights
        ]:
            owner._log_debug(
                "[highlights_put] mapped "
                f"spine_index={a.get('spine_index')} spine_name={a.get('spine_name')} "
                f"start_cfi={a.get('start_cfi')} end_cfi={a.get('end_cfi')} style={a.get('style')}"
            )
        try:
            fmt = db.prefers_formats(book_id, ("EPUB", "KEPUB"), "000")
        except Exception:
            fmt = None
        if not fmt:
            fmt = "EPUB"
        try:
            result = import_and_dedupe_highlights_for_group(
                db,
                book_id,
                fmt,
                user_type="local",
                user="viewer",
                incoming_items=highlights,
                debug_log=owner._log_debug,
            )
            owner._log_debug(
                f"[highlights_put] imported highlights to annotations book_id={book_id} document={document} "
                f"fmt={fmt} user_type=local user=viewer "
                f"before={result.get('before_highlights')} incoming={result.get('incoming_highlights')} "
                f"after={result.get('after_highlights')}"
            )
        except Exception as err:
            owner._send_json(
                handler, 500, {"message": f"Failed to store highlights: {err}"}
            )
            return True

    owner._send_json(handler, 200, {"document": document, "imported": len(highlights)})
    return True


def handle_get(owner, handler):
    req_path = getattr(handler, "route_path", handler.path)
    if not req_path.startswith("/syncs/highlights/"):
        return False
    ok, username, password = owner._auth(handler)
    if not ok:
        owner._send_json(handler, 401, {"message": "Unauthorized"})
        return True
    document = unquote(req_path.replace("/syncs/highlights/", "", 1))
    if not document:
        owner._send_json(handler, 400, {"message": "Invalid request"})
        return True

    with owner._store_lock:
        owner._log_debug(f"[highlights] request document={document}")
        if not owner._verify_user(username, password):
            users = owner._get_users()
            if username in users:
                owner._send_json(handler, 401, {"message": "Unauthorized"})
            else:
                owner._send_json(handler, 403, {"message": "Forbidden"})
            return True
        db = owner._db_getter()
        mapping = owner._mapping_getter()
        highlights = []
        book_id = owner._resolve_book_by_document(db, mapping, document)
        if book_id is not None:
            owner._log_debug(f"[highlights] resolved book_id={book_id}")
            try:
                rows = db.all_annotations_for_book(book_id)
            except Exception:
                rows = ()

            for row in rows:
                annot = row.get("annotation", {}) if isinstance(row, dict) else {}
                if annot.get("type") != "highlight":
                    continue
                spine_index = int(annot.get("spine_index", 0) or 0)
                start_cfi = annot.get("start_cfi")
                end_cfi = annot.get("end_cfi") or start_cfi
                owner._log_debug(
                    f"[highlights] input spine_index={spine_index} spine_name={annot.get('spine_name','')} "
                    f"start_cfi={start_cfi} end_cfi={end_cfi}"
                )
                pos0 = (
                    annotation_to_koreader_pos(
                        db,
                        book_id,
                        spine_index,
                        start_cfi,
                        debug_log=owner._log_debug,
                    )
                    or ""
                )
                pos1 = (
                    annotation_to_koreader_pos(
                        db,
                        book_id,
                        spine_index,
                        end_cfi,
                        debug_log=owner._log_debug,
                    )
                    or pos0
                )
                if not pos0:
                    pos0 = _fallback_pos_from_cfi(spine_index, start_cfi) or ""
                    pos1 = _fallback_pos_from_cfi(spine_index, end_cfi) or pos0
                    owner._log_debug(
                        f"[highlights] used fallback_pos_from_cfi pos0={pos0} pos1={pos1}"
                    )
                if not pos0:
                    start_epubcfi = _build_epubcfi(spine_index, start_cfi)
                    end_epubcfi = _build_epubcfi(spine_index, end_cfi)
                    pos0 = calibre_cfi_to_koreader_pos(start_epubcfi) or ""
                    pos1 = calibre_cfi_to_koreader_pos(end_epubcfi) or pos0
                    owner._log_debug(
                        f"[highlights] used legacy calibre_cfi_to_koreader_pos start={start_epubcfi} "
                        f"end={end_epubcfi} pos0={pos0} pos1={pos1}"
                    )
                owner._log_debug(f"[highlights] final pos0={pos0} pos1={pos1}")

                text = owner._normalize_field_value(annot.get("highlighted_text"))
                note = owner._normalize_field_value(annot.get("notes"))
                chapter = owner._normalize_field_value(
                    annot.get("toc_family_titles") or annot.get("title") or ""
                )
                datetime_str = _fmt_datetime(annot.get("timestamp"))
                datetime_updated = _fmt_datetime(annot.get("timestamp"))

                highlights.append(
                    {
                        "chapter": chapter,
                        "title": chapter,
                        "color": "yellow",
                        "datetime": datetime_str,
                        "datetime_updated": datetime_updated,
                        "drawer": "lighten",
                        "note": note,
                        "page": pos0,
                        "pageno": spine_index + 1,
                        "pos0": pos0,
                        "pos1": pos1,
                        "text": text,
                    }
                )
        else:
            owner._log_debug(
                f"[highlights] book not found for document={document}, will return pending only"
            )

        pending_entries = owner._get_pending_highlights_for(username, document)
        pending_highlights = _highlights_from_pending_entries(pending_entries)
        if pending_highlights:
            owner._log_debug(
                f"[highlights] append pending highlights count={len(pending_highlights)} document={document}"
            )
            highlights.extend(pending_highlights)

        # Fallback: if no highlight annotations exist, expose comments as one note item.
        if not highlights:
            if book_id is not None:
                mi = db.get_proxy_metadata(book_id)
                comments = owner._normalize_field_value(mi.get("comments"))
                if comments:
                    highlights.append(
                        {
                            "chapter": "",
                            "title": "",
                            "color": "yellow",
                            "datetime": "",
                            "datetime_updated": "",
                            "drawer": "lighten",
                            "note": comments,
                            "page": "",
                            "pageno": 0,
                            "pos0": "",
                            "pos1": "",
                            "text": "",
                        }
                    )
    owner._send_json(
        handler,
        200,
        {
            "username": username,
            "document": document,
            "highlights": highlights,
        },
    )
    return True
