"""
KOReader 风格高亮（pos0/pos1）去重与区间合并，以及写回 calibre annotations 所需工具。

供 HTTP 导入（highlights_sync）与 GUI 菜单共用。
"""

from __future__ import annotations

import os
import re
import zipfile
from datetime import datetime, timezone
from uuid import uuid4

from lxml import etree
from xml.etree import ElementTree as ET

from calibre.utils.date import EPOCH
from calibre.utils.iso8601 import parse_iso8601
from calibre.ebooks.epub.cfi.parse import cfi_sort_key

from calibre_plugins.min_flask_ia.epub_cfi_koreader import (
    annotation_to_koreader_pos,
    koreader_pos_to_calibre_annotation_location,
    parse_koreader_docfragment_pos,
)
from calibre_plugins.min_flask_ia.position_convert import calibre_cfi_to_koreader_pos


def _local_name(el):
    if el is None:
        return ""
    tag = el.tag
    if isinstance(tag, str) and "}" in tag:
        return tag.split("}", 1)[1]
    return tag or ""


def _parse_container(zf):
    raw = zf.read("META-INF/container.xml")
    root = ET.fromstring(raw)
    ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
    rf = root.find(".//c:rootfile", ns)
    if rf is None:
        rf = root.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
    if rf is None:
        return None
    return rf.get("full-path")


def _parse_spine_hrefs(zf, opf_path):
    raw = zf.read(opf_path)
    root = ET.fromstring(raw)
    opf_dir = os.path.dirname(opf_path.replace("\\", "/"))
    ns = {"opf": "http://www.idpf.org/2007/opf"}
    manifest = root.find("opf:manifest", ns)
    spine = root.find("opf:spine", ns)
    if manifest is None:
        manifest = root.find("{http://www.idpf.org/2007/opf}manifest")
    if spine is None:
        spine = root.find("{http://www.idpf.org/2007/opf}spine")
    if manifest is None or spine is None:
        return []
    id_to_href = {}
    for item in manifest:
        if item.tag.endswith("item"):
            iid = item.get("id")
            href = item.get("href")
            if iid and href:
                id_to_href[iid] = href
    hrefs = []
    for item in spine:
        if item.tag.endswith("itemref"):
            idref = item.get("idref")
            if idref and idref in id_to_href:
                hrefs.append(id_to_href[idref])
    return [(os.path.normpath(os.path.join(opf_dir, h)).replace("\\", "/")) for h in hrefs]


def _read_opf_root(zf):
    opf_path = _parse_container(zf)
    if not opf_path:
        return None, None
    try:
        raw = zf.read(opf_path)
    except Exception:
        return None, None
    try:
        root = ET.fromstring(raw)
    except Exception:
        return None, None
    return root, opf_path


def _opf_dir(opf_path):
    return os.path.dirname(opf_path.replace("\\", "/"))


def _join_opf_path(opf_path, href):
    return os.path.normpath(os.path.join(_opf_dir(opf_path), href)).replace("\\", "/")


def _read_spine_xml(zf, spine_index):
    opf_path = _parse_container(zf)
    if not opf_path:
        return None, None
    hrefs = _parse_spine_hrefs(zf, opf_path)
    if spine_index < 0 or spine_index >= len(hrefs):
        return None, None
    path = hrefs[spine_index]
    try:
        raw = zf.read(path)
    except KeyError:
        return None, None
    try:
        root = etree.fromstring(raw, parser=etree.XMLParser(recover=True, huge_tree=True))
    except Exception:
        return None, None
    return root, path


def _find_body(html_root):
    if _local_name(html_root) == "body":
        return html_root
    for n in html_root.iter():
        if _local_name(n) == "body":
            return n
    return None


def _book_epub_path(db, book_id):
    try:
        fmt = db.prefers_formats(book_id, ("EPUB", "KEPUB"), "000")
    except Exception:
        fmt = None
    if not fmt:
        try:
            if db.has_format(book_id, "EPUB"):
                fmt = "EPUB"
            elif db.has_format(book_id, "KEPUB"):
                fmt = "KEPUB"
        except Exception:
            fmt = None
    if not fmt:
        return None
    try:
        path = db.format_abspath(book_id, fmt)
    except Exception:
        path = None
    if not path or not os.path.isfile(path):
        return None
    return path


def _normalize_href_no_frag(href):
    return str(href or "").split("#", 1)[0].replace("\\", "/")


def _collect_toc_pairs_from_ncx(zf, ncx_path):
    pairs = []
    try:
        raw = zf.read(ncx_path)
        root = ET.fromstring(raw)
    except Exception:
        return pairs
    ns = {"n": "http://www.daisy.org/z3986/2005/ncx/"}
    nav_points = root.findall(".//n:navPoint", ns)
    if not nav_points:
        nav_points = root.findall(".//{http://www.daisy.org/z3986/2005/ncx/}navPoint")
    for np in nav_points:
        text = ""
        src = ""
        label = np.find("n:navLabel/n:text", ns)
        if label is None:
            label = np.find(".//{http://www.daisy.org/z3986/2005/ncx/}text")
        if label is not None and label.text:
            text = label.text.strip()
        content = np.find("n:content", ns)
        if content is None:
            content = np.find("{http://www.daisy.org/z3986/2005/ncx/}content")
        if content is not None:
            src = content.get("src") or ""
        src = _normalize_href_no_frag(src)
        if text and src:
            pairs.append((src, text))
    return pairs


def _collect_toc_pairs_from_nav(zf, nav_path):
    pairs = []
    try:
        raw = zf.read(nav_path)
        root = etree.fromstring(raw, parser=etree.XMLParser(recover=True, huge_tree=True))
    except Exception:
        return pairs
    # Any <a href> under a <nav> (EPUB3 nav document)
    for nav in root.xpath('//*[local-name()="nav"]'):
        for a in nav.xpath('.//*[local-name()="a"]'):
            href = _normalize_href_no_frag(a.get("href") or "")
            text = "".join(a.itertext()).strip()
            if href and text:
                pairs.append((href, text))
    return pairs


def _toc_title_from_spine(epub_path, spine_name):
    if not epub_path or not spine_name:
        return ""
    spine_name = spine_name.replace("\\", "/")
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            opf_root, opf_path = _read_opf_root(zf)
            if opf_root is None or not opf_path:
                return ""

            ns = {"opf": "http://www.idpf.org/2007/opf"}
            manifest = opf_root.find("opf:manifest", ns) or opf_root.find("{http://www.idpf.org/2007/opf}manifest")
            spine = opf_root.find("opf:spine", ns) or opf_root.find("{http://www.idpf.org/2007/opf}spine")
            if manifest is None:
                return ""

            id_to_item = {}
            for it in manifest:
                if not it.tag.endswith("item"):
                    continue
                iid = it.get("id") or ""
                if iid:
                    id_to_item[iid] = it

            pairs = []
            # EPUB3 nav
            nav_item = None
            for it in manifest:
                if not it.tag.endswith("item"):
                    continue
                if "nav" in (it.get("properties") or "").split():
                    nav_item = it
                    break
            if nav_item is not None:
                nav_href = nav_item.get("href") or ""
                nav_path = _join_opf_path(opf_path, nav_href)
                pairs.extend(_collect_toc_pairs_from_nav(zf, nav_path))

            # EPUB2 NCX fallback
            if spine is not None:
                toc_id = spine.get("toc") or ""
                if toc_id and toc_id in id_to_item:
                    ncx_href = id_to_item[toc_id].get("href") or ""
                    ncx_path = _join_opf_path(opf_path, ncx_href)
                    pairs.extend(_collect_toc_pairs_from_ncx(zf, ncx_path))

            if not pairs:
                return ""

            # Build candidates: absolute normalized path and basename
            spine_base = os.path.basename(spine_name)
            for href, title in pairs:
                abs_href = _join_opf_path(opf_path, href)
                if abs_href == spine_name:
                    return title
            for href, title in pairs:
                abs_href = _join_opf_path(opf_path, href)
                if os.path.basename(abs_href) == spine_base:
                    return title
    except Exception:
        return ""
    return ""


def _parse_koreader_pos(pos):
    """Return (docfrag, inner_before_p, p_index, off) for paths ending in /p[k]/text()...."""
    parsed = parse_koreader_docfragment_pos(pos)
    if not parsed:
        return None
    docfrag, inner_full, _textidx, off = parsed
    inner_full = inner_full or ""
    m = re.search(r"/p\[(\d+)\]$", inner_full)
    if not m:
        return None
    try:
        p_index = int(m.group(1))
    except Exception:
        return None
    prefix = inner_full[: m.start()].strip()
    return docfrag, prefix, p_index, off


def _paragraph_text_for_pos(db, book_id, pos):
    parsed = _parse_koreader_pos(pos)
    if not parsed:
        return None
    docfrag, _inner, p_index, _off = parsed
    spine_index = max(0, docfrag - 1)
    epub = _book_epub_path(db, book_id)
    if not epub:
        return None
    try:
        with zipfile.ZipFile(epub, "r") as zf:
            html_root, _path = _read_spine_xml(zf, spine_index)
            if html_root is None:
                return None
            body = _find_body(html_root)
            if body is None:
                return None
            ps = [n for n in body.iter() if _local_name(n) == "p"]
            if p_index < 1 or p_index > len(ps):
                return None
            p_el = ps[p_index - 1]
            return "".join(p_el.itertext())
    except Exception:
        return None


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _normalize_toc_family_titles(value):
    if isinstance(value, (list, tuple)):
        out = []
        for x in value:
            s = str(x or "").strip()
            if s:
                out.append(s)
        return out
    s = str(value or "").strip()
    if not s:
        return []
    return [s]


def _first_toc_title(value):
    titles = _normalize_toc_family_titles(value)
    return titles[0] if titles else ""


def _infer_spine_index(item):
    pageno = int(item.get("pageno") or 0)
    if pageno > 0:
        return pageno - 1
    raw = str(item.get("pos0") or item.get("page") or "")
    m = re.search(r"/DocFragment\[(\d+)\]", raw)
    if m:
        try:
            return max(0, int(m.group(1)) - 1)
        except Exception:
            return 0
    return 0


def _build_epubcfi(spine_index, cfi_part):
    if not cfi_part:
        return ""
    step = 2 * (int(spine_index) + 1)
    return f"epubcfi(/{step}{cfi_part})"


def _fallback_pos_from_cfi(spine_index, cfi_part):
    """
    Stable fallback when EPUB-side resolution is unavailable.
    - DocFragment strictly follows spine index (1-based).
    - Paragraph index is derived from the last even step before text terminus.
    """
    if not cfi_part:
        return ""
    raw = str(cfi_part).strip()
    if ":" in raw:
        path_part, off_part = raw.rsplit(":", 1)
        try:
            offset = int(off_part)
        except Exception:
            offset = 0
    else:
        path_part = raw
        offset = 0

    nums = []
    for token in [p for p in path_part.split("/") if p]:
        token = re.sub(r"\[[^\]]+\]", "", token).replace("!", "")
        if token.isdigit():
            nums.append(int(token))
    if not nums:
        return ""

    # If path ends with odd text terminus (e.g. .../1:81), drop it first.
    if nums and nums[-1] % 2 == 1:
        nums = nums[:-1]
    even_steps = [n for n in nums if n % 2 == 0]
    last_even = even_steps[-1] if even_steps else 4
    p_index = max(1, last_even // 4)
    docfrag = max(1, int(spine_index) + 1)
    return f"/body/DocFragment[{docfrag}]/body/p[{p_index}]/text().{offset}"


def _normalize_incoming_highlights(items):
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "chapter": str(item.get("chapter") or item.get("title") or ""),
                "title": str(item.get("title") or item.get("chapter") or ""),
                "text": str(item.get("text") or ""),
                "note": str(item.get("note") or ""),
                "datetime": str(item.get("datetime") or ""),
                "datetime_updated": str(item.get("datetime_updated") or ""),
                "page": str(item.get("page") or ""),
                "pos0": str(item.get("pos0") or ""),
                "pos1": str(item.get("pos1") or ""),
                "pageno": int(item.get("pageno") or 0),
                "color": str(item.get("color") or "yellow"),
                "drawer": str(item.get("drawer") or "lighten"),
                "highlight_style": str(item.get("highlight_style") or item.get("drawer") or "lighten"),
                "note_mark": str(item.get("note_mark") or "none"),
                "uuid": str(item.get("uuid") or ""),
            }
        )
    return out


def _highlights_from_pending_entries(entries):
    merged = []
    for entry in entries:
        hs = entry.get("highlights")
        if isinstance(hs, list):
            merged.extend(_normalize_incoming_highlights(hs))
    return merged


def _map_highlight_style(item):
    """
    Map KOReader highlight_style / note_mark / color to calibre annotation style.

    KOReader (readerhighlight.lua):
      highlight_style: lighten | underscore | strikeout | invert
      note_mark: none | underline | sideline | sidemark

    Calibre builtin styles (subset used here):
      color: yellow | green | blue | red | purple
      decoration: wavy | strikeout
    """
    color = str(item.get("color") or "yellow").strip().lower()
    hl = str(item.get("highlight_style") or item.get("drawer") or "lighten").strip().lower()
    mark = str(item.get("note_mark") or "none").strip().lower()

    builtin_colors = {"yellow", "green", "blue", "red", "purple"}
    if color not in builtin_colors:
        color = "yellow"

    def color_style():
        return {"kind": "color", "type": "builtin", "which": color}

    def decoration_style(which):
        return {"kind": "decoration", "type": "builtin", "which": which}

    # Strikethrough highlight wins over note marks.
    if hl == "strikeout":
        return decoration_style("strikeout")

    # Note marks: only underline-like marks map to calibre's wavy underline decoration.
    if mark in {"underline", "sideline", "sidemark"}:
        return decoration_style("wavy")

    # Highlight body style: underscore -> wavy underline in calibre builtins.
    if hl == "underscore":
        return decoration_style("wavy")

    # lighten / invert -> color highlight (calibre has no invert builtin)
    if hl in {"lighten", "invert", "none", ""}:
        return color_style()

    return color_style()


def _calibre_style_to_koreader_fields(style):
    """
    将 calibre annotation 的 style 尽量还原为 KOReader 风格字段，供 _style_priority / 合并策略使用。
    无法唯一还原时采用保守默认值。
    """
    if not isinstance(style, dict) or style.get("type") != "builtin":
        return {
            "color": "yellow",
            "drawer": "lighten",
            "highlight_style": "lighten",
            "note_mark": "none",
        }
    kind = str(style.get("kind") or "")
    which = str(style.get("which") or "").strip().lower()
    if kind == "decoration":
        if which == "strikeout":
            return {
                "color": "yellow",
                "drawer": "strikeout",
                "highlight_style": "strikeout",
                "note_mark": "none",
            }
        if which == "wavy":
            return {
                "color": "yellow",
                "drawer": "underscore",
                "highlight_style": "underscore",
                "note_mark": "underline",
            }
    if kind == "color":
        c = which if which in {"yellow", "green", "blue", "red", "purple"} else "yellow"
        return {
            "color": c,
            "drawer": "lighten",
            "highlight_style": "lighten",
            "note_mark": "none",
        }
    return {
        "color": "yellow",
        "drawer": "lighten",
        "highlight_style": "lighten",
        "note_mark": "none",
    }


def _style_priority(item):
    hl = str(item.get("highlight_style") or item.get("drawer") or "lighten").strip().lower()
    mark = str(item.get("note_mark") or "none").strip().lower()
    if hl == "strikeout":
        return 40
    if hl == "underscore":
        return 30
    if mark in {"underline", "sideline", "sidemark"}:
        return 20
    return 10


def _pick_style_item(items):
    best = None
    best_p = -1
    for it in items:
        p = _style_priority(it)
        if p > best_p:
            best_p = p
            best = it
    return best or items[0]


def _join_unique_notes(notes):
    seen = set()
    parts = []
    for n in notes:
        s = str(n or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        parts.append(s)
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return "\n".join(f"- {p}" for p in parts)


def _rebuild_pos(docfrag, inner, p_index, off):
    inner = inner or ""
    return f"/body/DocFragment[{docfrag}]/body{inner}/p[{p_index}]/text().{int(off)}"


def _dedupe_identical_highlights(items):
    groups = {}
    order = []
    out_no_text = []
    for it in items:
        key = re.sub(r"\s+", " ", str(it.get("text") or "").strip())
        if not key:
            out_no_text.append(it)
            continue
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append(it)

    out = list(out_no_text)
    for key in order:
        grp = groups[key]
        if len(grp) == 1:
            out.append(grp[0])
            continue
        base = dict(grp[0])
        base["note"] = _join_unique_notes([x.get("note") for x in grp])
        style_src = _pick_style_item(grp)
        base["color"] = style_src.get("color", base.get("color"))
        base["drawer"] = style_src.get("drawer", base.get("drawer"))
        base["highlight_style"] = style_src.get("highlight_style", base.get("highlight_style"))
        base["note_mark"] = style_src.get("note_mark", base.get("note_mark"))
        out.append(base)
    return out


def _cfi_leq(a, b):
    return cfi_sort_key(a, only_path=False) <= cfi_sort_key(b, only_path=False)


def _cfi_lt(a, b):
    return cfi_sort_key(a, only_path=False) < cfi_sort_key(b, only_path=False)


def _normalize_cfi_interval(a, b):
    if not a:
        a = "/2/4/2/1:0"
    if not b:
        b = a
    if _cfi_leq(a, b):
        return a, b
    return b, a


def _pick_text_for_merged(items):
    text = ""
    for it in items:
        t = str(it.get("text") or "")
        if len(t) > len(text):
            text = t
    return text


def _item_debug_signature(item):
    if not isinstance(item, dict):
        return "invalid-item"
    return (
        f"uuid={item.get('uuid') or ''} "
        f"spine_index={item.get('spine_index', _infer_spine_index(item))} "
        f"spine_name={item.get('spine_name') or ''} "
        f"start_cfi={item.get('start_cfi') or ''} "
        f"end_cfi={item.get('end_cfi') or ''} "
        f"pos0={item.get('pos0') or item.get('page') or ''} "
        f"pos1={item.get('pos1') or ''} "
        f"text_len={len(str(item.get('text') or ''))} "
        f"note_len={len(str(item.get('note') or ''))}"
    )


def _log_items(debug_log, tag, items):
    if not debug_log:
        return
    debug_log(f"{tag} count={len(items or [])}")
    for idx, it in enumerate(items or []):
        debug_log(f"{tag}[{idx}] {_item_debug_signature(it)}")


def _build_merged_item_from_cfi_group(
    db, book_id, spine_index, spine_name, start_cfi, end_cfi, items, debug_log=None
):
    style_src = _pick_style_item(items)
    ts_candidates = [str(it.get("datetime_updated") or it.get("datetime") or "") for it in items]
    ts_candidates = [t for t in ts_candidates if t]
    ts = ""
    for cand in ts_candidates:
        if not ts or cand > ts:
            ts = cand
    if not ts:
        ts = _now_iso()
    notes = _join_unique_notes([it.get("note") for it in items])

    pos0 = annotation_to_koreader_pos(db, book_id, spine_index, start_cfi, debug_log=debug_log) or ""
    pos1 = annotation_to_koreader_pos(db, book_id, spine_index, end_cfi, debug_log=debug_log) or pos0
    if not pos0:
        pos0 = _fallback_pos_from_cfi(spine_index, start_cfi) or ""
        pos1 = _fallback_pos_from_cfi(spine_index, end_cfi) or pos0
    if not pos0:
        start_epubcfi = _build_epubcfi(spine_index, start_cfi)
        end_epubcfi = _build_epubcfi(spine_index, end_cfi)
        pos0 = calibre_cfi_to_koreader_pos(start_epubcfi) or ""
        pos1 = calibre_cfi_to_koreader_pos(end_epubcfi) or pos0

    return {
        "chapter": str(style_src.get("chapter") or style_src.get("title") or ""),
        "title": str(style_src.get("title") or style_src.get("chapter") or ""),
        "text": _pick_text_for_merged(items),
        "note": notes,
        "datetime": str(style_src.get("datetime") or ""),
        "datetime_updated": ts,
        "page": pos0,
        "pos0": pos0,
        "pos1": pos1,
        "pageno": spine_index + 1,
        # Preserve direct location fields for stable repeated dedupe/import.
        "spine_index": spine_index,
        "spine_name": str(spine_name or style_src.get("spine_name") or ""),
        "start_cfi": str(start_cfi or ""),
        "end_cfi": str(end_cfi or start_cfi or ""),
        "color": str(style_src.get("color") or "yellow"),
        "drawer": str(style_src.get("drawer") or "lighten"),
        "highlight_style": str(style_src.get("highlight_style") or style_src.get("drawer") or "lighten"),
        "note_mark": str(style_src.get("note_mark") or "none"),
        "uuid": str(style_src.get("uuid") or ""),
    }


def _merge_overlapping_highlights(db, book_id, items, debug_log=None):
    # Convert each incoming highlight to CFI interval first, then decide dedupe/overlap by CFI.
    _log_items(debug_log, f"[highlights_dedupe_merge] input book_id={book_id}", items or [])
    enriched = []
    fallback = []
    base_cfi = "/2/4/2/1:0"
    for it in items:
        ann = _build_db_highlight_annotation(db, book_id, it, debug_log=debug_log)
        spine_index = int(ann.get("spine_index", _infer_spine_index(it)) or 0)
        spine_name = str(ann.get("spine_name") or "")
        start_cfi, end_cfi = _normalize_cfi_interval(ann.get("start_cfi"), ann.get("end_cfi"))
        if not start_cfi:
            if debug_log:
                debug_log(
                    "[highlights_dedupe_merge] fallback reason=no_start_cfi "
                    + _item_debug_signature(it)
                )
            fallback.append(it)
            continue
        # CFI resolution failed -> placeholder value, do not dedupe/merge to avoid false deletion.
        if start_cfi == base_cfi and end_cfi == base_cfi:
            if debug_log:
                debug_log(
                    "[highlights_dedupe_merge] fallback reason=base_cfi "
                    + _item_debug_signature(it)
                )
            fallback.append(it)
            continue
        spine_key = spine_name or f"#{spine_index}"
        enriched.append((spine_key, spine_index, spine_name, start_cfi, end_cfi, it))
        if debug_log:
            debug_log(
                "[highlights_dedupe_merge] candidate "
                f"spine_key={spine_key} spine_index={spine_index} spine_name={spine_name} "
                f"start_cfi={start_cfi} end_cfi={end_cfi} "
                + _item_debug_signature(it)
            )

    groups = {}
    for spine_key, spine_index, spine_name, start_cfi, end_cfi, it in enriched:
        groups.setdefault(spine_key, []).append((spine_index, spine_name, start_cfi, end_cfi, it))

    merged = []
    for _spine_key, spans in groups.items():
        spans.sort(key=lambda x: cfi_sort_key(x[2], only_path=False))
        cur_spine_index, cur_spine_name = spans[0][0], spans[0][1]
        cur_start, cur_end, cur_items = spans[0][2], spans[0][3], [spans[0][4]]
        for spine_index, spine_name, start_cfi, end_cfi, it in spans[1:]:
            is_duplicate = (start_cfi == cur_start and end_cfi == cur_end)
            is_overlap = _cfi_lt(start_cfi, cur_end) and _cfi_lt(cur_start, end_cfi)
            if is_duplicate or is_overlap:
                if debug_log:
                    reason = "duplicate" if is_duplicate else "overlap"
                    debug_log(
                        "[highlights_dedupe_merge] merge-hit "
                        f"reason={reason} cur=({cur_start}..{cur_end}) incoming=({start_cfi}..{end_cfi}) "
                        + _item_debug_signature(it)
                    )
                if _cfi_lt(cur_end, end_cfi):
                    cur_end = end_cfi
                if _cfi_lt(start_cfi, cur_start):
                    cur_start = start_cfi
                if not cur_spine_name and spine_name:
                    cur_spine_name = spine_name
                cur_items.append(it)
                continue
            if debug_log:
                debug_log(
                    "[highlights_dedupe_merge] flush-segment "
                    f"segment=({cur_start}..{cur_end}) segment_items={len(cur_items)} "
                    f"next=({start_cfi}..{end_cfi})"
                )
            merged.append(
                _build_merged_item_from_cfi_group(
                    db,
                    book_id,
                    cur_spine_index,
                    cur_spine_name,
                    cur_start,
                    cur_end,
                    cur_items,
                    debug_log=debug_log,
                )
            )
            cur_spine_index, cur_spine_name = spine_index, spine_name
            cur_start, cur_end, cur_items = start_cfi, end_cfi, [it]
        merged.append(
            _build_merged_item_from_cfi_group(
                db,
                book_id,
                cur_spine_index,
                cur_spine_name,
                cur_start,
                cur_end,
                cur_items,
                debug_log=debug_log,
            )
        )

    out = merged + fallback
    _log_items(debug_log, f"[highlights_dedupe_merge] output book_id={book_id}", out)
    return out


def _build_db_highlight_annotation(db, book_id, item, debug_log=None):
    # Prefer existing annotation CFI directly if available.
    # This avoids round-tripping through pos (pos->CFI), which may fail for old rows
    # and makes repeated import/manual dedupe ineffective.
    raw_start_cfi = str(item.get("start_cfi") or "").strip()
    raw_end_cfi = str(item.get("end_cfi") or "").strip()
    raw_spine_name = str(item.get("spine_name") or "").strip()
    has_direct_cfi = bool(raw_start_cfi)

    if has_direct_cfi:
        start_cfi = raw_start_cfi
        end_cfi = raw_end_cfi or raw_start_cfi
        spine_index = int(item.get("spine_index", _infer_spine_index(item)) or 0)
        spine_name = raw_spine_name
    else:
        pos0 = item.get("pos0") or item.get("page")
        pos1 = item.get("pos1") or item.get("pos0") or item.get("page")
        spine_index0, spine_name0, start_cfi = koreader_pos_to_calibre_annotation_location(
            db, book_id, pos0, debug_log=debug_log
        )
        spine_index1, spine_name1, end_cfi = koreader_pos_to_calibre_annotation_location(
            db, book_id, pos1, debug_log=debug_log
        )
        spine_index = spine_index0 if spine_index0 is not None else _infer_spine_index(item)
        spine_name = spine_name0 or spine_name1 or ""
    toc_titles = _normalize_toc_family_titles(item.get("toc_family_titles"))
    if not toc_titles:
        fallback_title = str(item.get("chapter") or item.get("title") or "").strip()
        if fallback_title:
            toc_titles = [fallback_title]
    if not toc_titles:
        epub_path = _book_epub_path(db, book_id)
        chapter_title = _toc_title_from_spine(epub_path, spine_name) or ""
        if chapter_title:
            toc_titles = [chapter_title]
    ts = str(item.get("datetime_updated") or item.get("datetime") or _now_iso())
    base_cfi = "/2/4/2/1:0"
    return {
        "type": "highlight",
        "uuid": item.get("uuid") or str(uuid4()),
        "timestamp": ts,
        "spine_index": spine_index,
        "start_cfi": start_cfi or base_cfi,
        "end_cfi": end_cfi or start_cfi or base_cfi,
        "toc_family_titles": toc_titles,
        "notes": str(item.get("note") or ""),
        "highlighted_text": str(item.get("text") or ""),
        "spine_name": spine_name,
        "style": _map_highlight_style(item),
    }


def _annotation_timestamp_seconds(annot):
    ts = annot.get("timestamp")
    if not ts:
        return 0.0
    try:
        return (parse_iso8601(str(ts)) - EPOCH).total_seconds()
    except Exception:
        return 0.0


def _is_meaningful_highlight_annotation(annot):
    """
    Keep only highlights that carry meaningful payload.
    Drop historical dirty rows that have empty content.
    """
    if not isinstance(annot, dict):
        return False
    text = str(annot.get("highlighted_text") or "").strip()
    note = str(annot.get("notes") or "").strip()
    return bool(text or note)


def _parse_cfi_path_offset(cfi):
    raw = str(cfi or "").strip()
    if not raw:
        return "", 0
    if ":" not in raw:
        return raw, 0
    path, off = raw.rsplit(":", 1)
    # CFI offset may contain extra suffixes, e.g.:
    #   /2/4/8/1:120[assertion]
    #   /2/4/8/1:120;s=left
    # Parse only the leading integer part to avoid collapsing valid offsets to 0.
    m = re.match(r"^\s*(-?\d+)", off)
    if m:
        try:
            off_i = int(m.group(1))
        except Exception:
            off_i = 0
    else:
        off_i = 0
    return path, off_i


def _build_cfi(path, off):
    p = str(path or "").strip()
    if not p:
        return ""
    return f"{p}:{int(off)}"


def _annotation_merge_payload(base, incoming):
    out = dict(base)
    out["notes"] = _join_unique_notes([base.get("notes"), incoming.get("notes")])
    t0 = str(base.get("highlighted_text") or "")
    t1 = str(incoming.get("highlighted_text") or "")
    if len(t1) > len(t0):
        out["highlighted_text"] = t1
    return out


def _normalize_spine_index(annot):
    try:
        return int((annot or {}).get("spine_index"))
    except Exception:
        return None


def _dedupe_annotations_by_cfi(highlights, debug_log=None):
    """
    Dedupe/merge highlight annotations using only CFI strings:
    1) Exact duplicate: start_cfi/end_cfi both equal
    2) No overlap merge. Non-exact ranges are always kept as-is.
    """
    anns = [a for a in (highlights or []) if isinstance(a, dict) and a.get("type") == "highlight"]
    if not anns:
        return []

    # Step 1: exact-interval dedupe
    exact_map = {}
    order = []
    for idx, a in enumerate(anns):
        start_cfi = str(a.get("start_cfi") or "").strip()
        end_cfi = str(a.get("end_cfi") or start_cfi).strip()
        spine_index = _normalize_spine_index(a)
        # Precondition: only compare CFI when spine_index is known and equal.
        # Missing spine_index rows are kept as independent entries.
        key = (spine_index, start_cfi, end_cfi) if spine_index is not None else ("__no_spine__", idx)
        if key not in exact_map:
            exact_map[key] = dict(a)
            order.append(key)
            if debug_log:
                debug_log(
                    "[highlights_cfi_dedupe] exact-new "
                    f"uuid={a.get('uuid')} spine_index={spine_index} "
                    f"start_cfi={start_cfi} end_cfi={end_cfi}"
                )
        else:
            if debug_log:
                debug_log(
                    "[highlights_cfi_dedupe] exact-duplicate "
                    f"keep_uuid={exact_map[key].get('uuid')} drop_uuid={a.get('uuid')} "
                    f"spine_index={spine_index} start_cfi={start_cfi} end_cfi={end_cfi}"
                )
            exact_map[key] = _annotation_merge_payload(exact_map[key], a)

    deduped = [exact_map[k] for k in order]

    # Step 2 removed by design: keep non-exact intervals unchanged.
    out = deduped
    if debug_log:
        debug_log(
            f"[highlights_cfi_dedupe] done before={len(anns)} after_exact={len(deduped)} after_final={len(out)}"
        )
    return out


def import_and_dedupe_highlights_for_group(
    db, book_id, fmt, user_type, user, incoming_items, debug_log=None
):
    """
    Merge incoming highlights with existing highlights in the same (fmt, user_type, user),
    then overwrite that group with deduped/merged result.
    """
    existing_rows = ()
    try:
        existing_rows = db.all_annotations_for_book(book_id)
    except Exception:
        existing_rows = ()

    group_annots = []
    for row in existing_rows:
        if not isinstance(row, dict):
            continue
        r_fmt = str(row.get("format") or "").strip().upper()
        r_user_type = str(row.get("user_type") or "")
        r_user = str(row.get("user") or "")
        annot = row.get("annotation") or {}
        if r_fmt == str(fmt).upper() and r_user_type == user_type and r_user == user and isinstance(annot, dict):
            group_annots.append(annot)

    existing_highlights = [a for a in group_annots if a.get("type") == "highlight"]
    valid_existing_highlights = [a for a in existing_highlights if _is_meaningful_highlight_annotation(a)]
    dropped_existing_highlights = len(existing_highlights) - len(valid_existing_highlights)
    others = [a for a in group_annots if a.get("type") != "highlight"]
    before = len(valid_existing_highlights)
    incoming = len(incoming_items or [])

    # 1) Import first: append incoming annotations as-is (converted), then write once.
    incoming_annots = [_build_db_highlight_annotation(db, book_id, it, debug_log=debug_log) for it in (incoming_items or [])]
    imported_all = list(valid_existing_highlights) + incoming_annots
    all_annots = imported_all + others
    db.set_annotations_for_book(
        book_id,
        fmt,
        [(a, _annotation_timestamp_seconds(a)) for a in all_annots],
        user_type=user_type,
        user=user,
    )
    if debug_log:
        debug_log(
            f"[highlights_put_dedupe] import-step done book_id={book_id} fmt={fmt} "
            f"user_type={user_type} user={user} existing={len(valid_existing_highlights)} incoming={len(incoming_annots)}"
        )

    # 2) Dedupe after import using CFI strings only (no EPUB lookup).
    deduped_highlights = _dedupe_annotations_by_cfi(imported_all, debug_log=debug_log)
    final_annots = deduped_highlights + others
    db.set_annotations_for_book(
        book_id,
        fmt,
        [(a, _annotation_timestamp_seconds(a)) for a in final_annots],
        user_type=user_type,
        user=user,
    )
    if debug_log and dropped_existing_highlights:
        debug_log(
            f"[highlights_put] dropped empty existing highlights count={dropped_existing_highlights} "
            f"book_id={book_id} fmt={fmt} user_type={user_type} user={user}"
        )
    return {
        "before_highlights": before,
        "incoming_highlights": incoming,
        "after_highlights": len(deduped_highlights),
        "dropped_existing_highlights": dropped_existing_highlights,
    }


def highlight_annotation_to_koreader_item(db, book_id, annot, debug_log=None):
    """将 calibre highlight annotation 转为与 KOReader PUT 相同的中间结构。"""
    spine_index = int(annot.get("spine_index", 0) or 0)
    start_cfi = annot.get("start_cfi")
    end_cfi = annot.get("end_cfi") or start_cfi
    pos0 = annotation_to_koreader_pos(db, book_id, spine_index, start_cfi, debug_log=debug_log) or ""
    pos1 = annotation_to_koreader_pos(db, book_id, spine_index, end_cfi, debug_log=debug_log) or pos0
    if not pos0:
        pos0 = _fallback_pos_from_cfi(spine_index, start_cfi) or ""
        pos1 = _fallback_pos_from_cfi(spine_index, end_cfi) or pos0
    if not pos0:
        start_epubcfi = _build_epubcfi(spine_index, start_cfi)
        end_epubcfi = _build_epubcfi(spine_index, end_cfi)
        pos0 = calibre_cfi_to_koreader_pos(start_epubcfi) or ""
        pos1 = calibre_cfi_to_koreader_pos(end_epubcfi) or pos0

    style_fields = _calibre_style_to_koreader_fields(annot.get("style") or {})
    ts = str(annot.get("timestamp") or "")
    chapter_title = _first_toc_title(annot.get("toc_family_titles")) or str(annot.get("title") or "")
    item = {
        "chapter": chapter_title,
        "title": chapter_title,
        "text": str(annot.get("highlighted_text") or ""),
        "note": str(annot.get("notes") or ""),
        "datetime": ts,
        "datetime_updated": ts,
        "page": pos0,
        "pos0": pos0,
        "pos1": pos1,
        "pageno": spine_index + 1,
        "uuid": str(annot.get("uuid") or ""),
        # Keep original location fields from calibre rows so import dedupe compares
        # stable CFI directly (instead of re-deriving via pos round-trip).
        "spine_index": spine_index,
        "spine_name": str(annot.get("spine_name") or ""),
        "start_cfi": str(annot.get("start_cfi") or ""),
        "end_cfi": str(annot.get("end_cfi") or annot.get("start_cfi") or ""),
    }
    item.update(style_fields)
    return item


def dedupe_highlights_for_book(db, book_id, debug_log=None):
    """
    对单本书：在相同 (format, user_type, user) 下合并/去重 highlight，其它 annotation 原样保留。

    返回 (changed_groups, skipped_groups)。
    changed_groups / skipped_groups 为列表，元素为 dict:
      { 'format', 'user_type', 'user', 'before', 'after' }
    """
    try:
        rows = db.all_annotations_for_book(book_id)
    except Exception:
        rows = ()

    groups = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        fmt = str(row.get("format") or "").strip().upper()
        user_type = str(row.get("user_type") or "")
        user = str(row.get("user") or "")
        annot = row.get("annotation") or {}
        if not fmt or not isinstance(annot, dict):
            continue
        key = (fmt, user_type, user)
        groups.setdefault(key, []).append(annot)

    changed = []
    skipped = []

    for (fmt, user_type, user), annots in groups.items():
        highlights = [a for a in annots if isinstance(a, dict) and a.get("type") == "highlight"]
        if not highlights:
            continue
        others = [a for a in annots if not (isinstance(a, dict) and a.get("type") == "highlight")]
        valid_highlights = [a for a in highlights if _is_meaningful_highlight_annotation(a)]
        dropped_empty = len(highlights) - len(valid_highlights)
        before_n = len(valid_highlights)
        if debug_log:
            debug_log(
                f"[highlights_manual_dedupe] group_input book_id={book_id} fmt={fmt} user_type={user_type} user={user} "
                f"count={before_n}"
            )
            for idx, a in enumerate(valid_highlights):
                debug_log(
                    "[highlights_manual_dedupe] group_input"
                    f"[{idx}] uuid={a.get('uuid')} spine_index={a.get('spine_index')} "
                    f"spine_name={a.get('spine_name')} start_cfi={a.get('start_cfi')} end_cfi={a.get('end_cfi')} "
                    f"text_len={len(str(a.get('highlighted_text') or ''))} note_len={len(str(a.get('notes') or ''))}"
                )

        deduped_highlights = _dedupe_annotations_by_cfi(valid_highlights, debug_log=debug_log)
        after_n = len(deduped_highlights)
        # If this group only had empty/dirty highlight rows, force a rewrite to clean them.
        # Otherwise, unchanged groups can be skipped safely.
        if after_n == before_n and dropped_empty == 0:
            skipped.append(
                {
                    "format": fmt,
                    "user_type": user_type,
                    "user": user,
                    "before": before_n,
                    "after": after_n,
                }
            )
            continue

        merged_annots = deduped_highlights + others

        alist = []
        for a in merged_annots:
            alist.append((a, _annotation_timestamp_seconds(a)))

        try:
            db.set_annotations_for_book(book_id, fmt, alist, user_type=user_type, user=user)
        except Exception:
            skipped.append(
                {
                    "format": fmt,
                    "user_type": user_type,
                    "user": user,
                    "before": before_n,
                    "after": after_n,
                    "error": True,
                }
            )
            continue

        changed_row = {
            "format": fmt,
            "user_type": user_type,
            "user": user,
            "before": before_n,
            "after": after_n,
        }
        if dropped_empty:
            changed_row["dropped_empty_highlights"] = dropped_empty
            if debug_log:
                debug_log(
                    f"[highlights_dedupe] dropped empty highlights count={dropped_empty} "
                    f"book_id={book_id} fmt={fmt} user_type={user_type} user={user}"
                )
        changed.append(changed_row)

    return changed, skipped
