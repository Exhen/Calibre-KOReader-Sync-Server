"""
Resolve calibre EPUB CFI against the actual EPUB XHTML, then build KOReader
`pos` strings (/body/DocFragment[n]/body/p[i]/text().off or .../text()[k].off).

Uses calibre's CFI parser and decode_cfi (calibre/ebooks/epub/cfi/parse.py).
DocFragment index: one per spine item, 1-based (spine_index + 1), matching
KOReader's rolling EPUB view (see koreader issues on DocFragment numbering).
"""

from __future__ import annotations

import os
import re
import zipfile
from xml.etree import ElementTree as ET

from lxml import etree

from calibre.ebooks.epub.cfi.parse import decode_cfi, get_steps, parser


def _local_name(el):
    if el is None:
        return ""
    tag = el.tag
    if isinstance(tag, str) and "}" in tag:
        return tag.split("}", 1)[1]
    return tag or ""


def _find_body(html_root):
    if _local_name(html_root) == "body":
        return html_root
    for n in html_root.iter():
        if _local_name(n) == "body":
            return n
    return None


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


def _child_cfi_step(parent, child):
    index = 0
    for node in parent.iterchildren("*"):
        index |= 1
        index += 1
        if node is child:
            return index
    return 0


def _element_id_for_cfi_assertion(el):
    """
    Return an element id suitable for an EPUB CFI id-assertion (e.g. /2/4/2[pos1_1]/1:0).
    Calibre's decode_cfi matches via @id in the subtree; without an assertion, a bare
    numeric path can be ambiguous or fail in the viewer.
    """
    if el is None:
        return None
    eid = el.get("id") or el.get("{http://www.w3.org/XML/1998/namespace}id")
    if not eid:
        return None
    eid = str(eid).strip()
    if not eid:
        return None
    # Must be safe inside [...] and in an XPath literal for decode_cfi.
    if any(c in eid for c in '[]"\'<>&\n\r'):
        return None
    if not re.match(r"^[A-Za-z0-9_\-.:]+$", eid):
        return None
    return eid


def _cfi_path_segment_for_child(parent, child):
    step = _child_cfi_step(parent, child)
    if step <= 0:
        return None
    eid = _element_id_for_cfi_assertion(child)
    if eid:
        return f"{step}[{eid}]"
    return str(step)


def _resolve_pos_inner_node(body, inner_path):
    node = body
    for part in [p for p in inner_path.split("/") if p]:
        m = re.match(r"([a-zA-Z_][\w\-]*)(?:\[(\d+)\])?$", part)
        if not m:
            return None
        tag = m.group(1)
        idx = int(m.group(2) or 1)
        matches = [c for c in node.iterchildren("*") if _local_name(c) == tag]
        if idx < 1 or idx > len(matches):
            return None
        node = matches[idx - 1]
    return node


def _resolve_koreader_body_inner_path(body, inner_path):
    """
    Map KOReader `inner` path under <body> to an lxml element.

    For a lone `/p[N]` segment, N is the index among all <p> under body in document
    order — same as KOReader / epub_fragment_to_koreader_pos (`_list_body_ps`), not
    the N-th direct child of body.
    """
    inner_path = (inner_path or "").strip()
    if not inner_path:
        return None
    parts = [p for p in inner_path.split("/") if p]
    if len(parts) == 1:
        m = re.match(r"^p\[(\d+)\]$", parts[0], re.I)
        if m:
            try:
                idx = int(m.group(1))
            except Exception:
                return None
            ps = _list_body_ps(body)
            if 1 <= idx <= len(ps):
                return ps[idx - 1]
            return None
    return _resolve_pos_inner_node(body, inner_path)


def parse_koreader_docfragment_pos(pos):
    """
    Parse KOReader rolling-open document paths::

        /body/DocFragment[n]/body[/...]/text().off
        /body/DocFragment[n]/body[/...]/text()[k].off

    ``[k]`` is the 1-based XPath text-node index under the resolved element; ``off``
    is a character offset (local to that text node when k is given, otherwise treated
    as offset within the full concatenated text of the resolved element — both
    occur in the wild; we normalize to a single offset in itertext() order).

    Returns ``(docfrag, inner, text_node_1based, off)`` or ``None``.
    """
    raw = str(pos or "").strip()
    m = re.match(
        r"^/body/DocFragment\[(?P<docfrag>\d+)\]/body(?P<inner>.*)/text\(\)"
        r"(?:\[(?P<textidx>\d+)\])?"
        r"\.(?P<off>\d+)$",
        raw,
    )
    if not m:
        return None
    try:
        docfrag = int(m.group("docfrag"))
        off = int(m.group("off"))
    except Exception:
        return None
    inner = (m.group("inner") or "").strip()
    tix = m.group("textidx")
    text_node_1based = int(tix) if tix is not None else None
    return docfrag, inner, text_node_1based, off


def _iter_xpath_text_segments(elem):
    """Document-order text segments under elem (XPath //text() style)."""
    if elem is None:
        return
    if elem.text:
        yield elem.text
    for child in elem:
        yield from _iter_xpath_text_segments(child)
        if child.tail:
            yield child.tail


def _effective_text_offset_in_element(target_el, text_node_1based, raw_offset):
    """Turn KOReader text()[k].off into a single offset in ``''.join(target_el.itertext())``."""
    if target_el is None:
        return 0
    full = "".join(target_el.itertext())
    if not full:
        return 0
    try:
        off = int(raw_offset)
    except Exception:
        off = 0
    if off < 0:
        off = 0
    if text_node_1based is None or text_node_1based < 1:
        return min(off, len(full))
    segs = list(_iter_xpath_text_segments(target_el))
    if not segs or text_node_1based > len(segs):
        return min(off, len(full))
    leading = sum(len(s or "") for s in segs[: text_node_1based - 1])
    seg = segs[text_node_1based - 1] or ""
    # If offset already spans past this segment, treat as global (KOReader often uses global in p).
    if off > len(seg) and off <= len(full):
        return min(off, len(full))
    return min(leading + off, len(full))


def _build_cfi_fragment_for_element(html_root, target, text_offset):
    # Build path from document root (/2 -> html) then element steps.
    chain = []
    cur = target
    while cur is not None and cur is not html_root:
        parent = cur.getparent()
        if parent is None:
            break
        chain.append((parent, cur))
        cur = parent
    if cur is not html_root:
        return ""
    chain.reverse()
    segments = ["2"]  # document -> html
    for parent, child in chain:
        seg = _cfi_path_segment_for_child(parent, child)
        if seg is None:
            return ""
        segments.append(seg)
    try:
        toff = int(text_offset or 0)
    except Exception:
        toff = 0
    if toff < 0:
        toff = 0
    return "/" + "/".join(segments) + f"/1:{toff}"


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


def _steps_from_fragment(cfi_fragment):
    if not cfi_fragment:
        return None
    s = str(cfi_fragment).strip()
    if not s.startswith("/"):
        s = "/" + s
    pcfi, leftover = parser().parse_path(s)
    if not pcfi or leftover.strip():
        return None
    return get_steps(pcfi)


def _path_to_str(steps):
    if not steps:
        return None
    parts = []
    for step in steps:
        parts.append(f"/{step['num']}")
        if step.get("id"):
            parts.append(f"[{step['id']}]")
    return "".join(parts)


def _decode_cfi_element_only(root, steps):
    """Walk like decode_cfi but only element steps (calibre algorithm)."""
    ans = root
    for step in steps:
        num = step.get("num", 0)
        node_id = step.get("id")
        if node_id:
            try:
                match = ans.xpath(f'descendant::*[@id="{node_id}"]')
            except Exception:
                match = ()
            if match:
                ans = match[0]
                continue
            return None
        index = 0
        for child in ans.iterchildren("*"):
            index |= 1
            index += 1
            if index == num:
                ans = child
                break
        else:
            return None
    return ans


def _list_body_ps(body):
    return [n for n in body.iter() if _local_name(n) == "p"]


def _koreader_inner_path_body_to_element(body, target_el):
    """
    KOReader xpointer segment from <body> (exclusive) down to target_el (inclusive).

    Uses the same indexing as _resolve_pos_inner_node: at each level, index is 1-based
    among element children of that parent with the same local tag name.

    - For ``p`` always emit ``/p[n]`` (KOReader expects an explicit paragraph index).
    - For other tags, if n==1 emit ``/tag`` (e.g. ``/div``); if n>1 emit ``/tag[n]``.
    """
    if target_el is None or body is None:
        return ""
    chain = []
    cur = target_el
    while cur is not None and cur is not body:
        parent = cur.getparent()
        if parent is None:
            return ""
        chain.append((parent, cur))
        cur = parent
    if cur is not body:
        return ""
    chain.reverse()
    parts = []
    for parent, child in chain:
        tag = (_local_name(child) or "").lower()
        if not tag:
            return ""
        sibs = [c for c in parent.iterchildren("*") if (_local_name(c) or "").lower() == tag]
        try:
            idx = sibs.index(child) + 1
        except ValueError:
            return ""
        if tag == "p":
            parts.append(f"/p[{idx}]")
        elif idx == 1:
            parts.append(f"/{tag}")
        else:
            parts.append(f"/{tag}[{idx}]")
    return "".join(parts)


def _offset_in_p_for_global_subtree(p_el, inner_el, offset_in_inner_concat):
    inner_full = "".join(inner_el.itertext())
    if offset_in_inner_concat < 0:
        offset_in_inner_concat = 0
    if offset_in_inner_concat > len(inner_full):
        offset_in_inner_concat = len(inner_full)
    prefix = inner_full[:offset_in_inner_concat]
    p_text = "".join(p_el.itertext())
    idx = p_text.find(prefix)
    if idx >= 0:
        return idx + len(prefix)
    inner_stripped = inner_full.strip()
    if inner_stripped:
        j = p_text.find(inner_stripped[: min(32, len(inner_stripped))])
        if j >= 0:
            return min(j + offset_in_inner_concat, len(p_text))
    return min(offset_in_inner_concat, len(p_text))


def _resolve_cfi_to_inner_offset(body, html_root, fragment):
    """
    Returns (inner_element, offset_in_inner_itertext_concat) or (None, 0).
    """
    steps = _steps_from_fragment(fragment)
    if not steps:
        return None, 0

    last = steps[-1]
    toff = last.get("text_offset")
    odd_last = last.get("num", 0) % 2 == 1

    # Build a synthetic document root so /2 can select html exactly like
    # calibre's decode_cfi walking from document root.
    doc_root = etree.Element("_doc_root")
    doc_root.append(html_root)

    # decode_cfi fails on odd last step when text_offset is present (terminus into text)
    if odd_last and toff is not None:
        path_str = _path_to_str(steps[:-1])
        toff_i = int(toff)
        if path_str:
            el = decode_cfi(doc_root, path_str)
        else:
            el = doc_root

        if el is None:
            return None, 0

        # Terminus: first text segment (CFI child 1) with character offset
        if last.get("num") == 1:
            if el.text is not None and toff_i <= len(el.text):
                return el, toff_i
            full = "".join(el.itertext())
            if full:
                return el, min(toff_i, len(full) - 1)
            return el, 0
        sub = _decode_cfi_element_only(el, [last])
        if sub is not None:
            full = "".join(sub.itertext())
            return sub, min(toff_i, max(0, len(full) - 1))
        full = "".join(el.itertext())
        return el, min(toff_i, max(0, len(full) - 1))

    frag = str(fragment).strip()
    if not frag.startswith("/"):
        frag = "/" + frag
    el = decode_cfi(doc_root, frag)

    if el is None:
        return None, 0

    toff_i = int(toff) if toff is not None else 0
    full = "".join(el.itertext())
    if not full:
        return el, 0
    return el, min(toff_i, len(full) - 1)


def epub_fragment_to_koreader_pos(epub_abspath, spine_index, cfi_fragment, debug_log=None):
    def _dbg(msg):
        if callable(debug_log):
            try:
                debug_log(f"[epub_cfi_koreader] {msg}")
            except Exception:
                pass

    _dbg(f"start epub={epub_abspath} spine_index={spine_index} cfi_fragment={cfi_fragment}")
    if not epub_abspath or not os.path.isfile(epub_abspath):
        _dbg("epub path invalid or missing")
        return ""
    if cfi_fragment is None:
        _dbg("cfi_fragment is None")
        return ""
    try:
        spine_index = int(spine_index)
    except Exception:
        spine_index = 0

    try:
        zf = zipfile.ZipFile(epub_abspath, "r")
    except Exception:
        _dbg("failed to open epub zip")
        return ""
    try:
        html_root, spine_path = _read_spine_xml(zf, spine_index)
    finally:
        zf.close()

    if html_root is None:
        _dbg("failed to read spine xml")
        return ""
    _dbg(f"resolved spine_path={spine_path}")

    body = _find_body(html_root)
    if body is None:
        _dbg("body node not found in spine document")
        return ""

    inner_el, off_in_inner = _resolve_cfi_to_inner_offset(body, html_root, cfi_fragment)
    if inner_el is None:
        _dbg("failed to resolve CFI to inner element")
        return ""
    _dbg(f"inner_el={_local_name(inner_el)} off_in_inner={off_in_inner}")

    p_el = inner_el
    while p_el is not None and _local_name(p_el) != "p":
        p_el = p_el.getparent()
    if p_el is None:
        p_el = inner_el

    ps = _list_body_ps(body)
    if not ps:
        _dbg("no <p> elements found under body")
        return ""
    try:
        ps.index(p_el)
    except ValueError:
        for i, p in enumerate(ps):
            if inner_el in p.iterdescendants() or inner_el == p:
                p_el = p
                break

    off_in_p = _offset_in_p_for_global_subtree(p_el, inner_el, off_in_inner)
    if off_in_p < 0:
        off_in_p = 0
    p_len = len("".join(p_el.itertext()))
    if p_len and off_in_p > p_len:
        off_in_p = p_len

    docfrag = max(1, spine_index + 1)
    inner_suffix = _koreader_inner_path_body_to_element(body, p_el)
    if not inner_suffix:
        try:
            p_index = ps.index(p_el) + 1
        except ValueError:
            p_index = 1
        inner_suffix = f"/p[{p_index}]"
    pos = f"/body/DocFragment[{docfrag}]/body{inner_suffix}/text().{off_in_p}"
    _dbg(f"resolved pos={pos}")
    return pos


def annotation_to_koreader_pos(db, book_id, spine_index, cfi_fragment, debug_log=None):
    def _dbg(msg):
        if callable(debug_log):
            try:
                debug_log(f"[epub_cfi_koreader] {msg}")
            except Exception:
                pass

    _dbg(f"annotation_to_koreader_pos book_id={book_id} spine_index={spine_index} cfi_fragment={cfi_fragment}")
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
        _dbg("book has no EPUB/KEPUB format")
        return ""
    try:
        path = db.format_abspath(book_id, fmt)
    except Exception:
        path = None
    if not path:
        _dbg(f"format_abspath failed for fmt={fmt}")
        return ""
    _dbg(f"using fmt={fmt} path={path}")
    return epub_fragment_to_koreader_pos(path, spine_index, cfi_fragment, debug_log=debug_log)


def _book_epub_path_and_fmt(db, book_id):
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
        return None, None
    try:
        path = db.format_abspath(book_id, fmt)
    except Exception:
        path = None
    if not path or not os.path.isfile(path):
        return None, None
    return path, fmt


def annotation_spine_name(db, book_id, spine_index):
    path, _fmt = _book_epub_path_and_fmt(db, book_id)
    if not path:
        return ""
    try:
        spine_index = int(spine_index)
    except Exception:
        spine_index = 0
    try:
        with zipfile.ZipFile(path, "r") as zf:
            opf_path = _parse_container(zf)
            if not opf_path:
                return ""
            hrefs = _parse_spine_hrefs(zf, opf_path)
            if 0 <= spine_index < len(hrefs):
                return hrefs[spine_index]
    except Exception:
        return ""
    return ""


def koreader_pos_to_calibre_annotation_location(db, book_id, pos, debug_log=None):
    """
    Resolve KOReader pos in EPUB DOM and generate calibre-style annotation location:
    spine_index, spine_name, cfi_fragment (e.g. /2/4/6/1:0 or /2/4/2[pos1_1]/1:14)
    """
    def _dbg(msg):
        if callable(debug_log):
            try:
                debug_log(f"[epub_cfi_koreader] {msg}")
            except Exception:
                pass

    raw = str(pos or "").strip()
    parsed = parse_koreader_docfragment_pos(raw)
    if not parsed:
        _dbg(f"pos does not match format: {raw}")
        return None, "", ""
    docfrag, inner_path, text_node_1based, raw_text_offset = parsed
    spine_index = max(0, docfrag - 1)

    path, _fmt = _book_epub_path_and_fmt(db, book_id)
    if not path:
        _dbg("book has no readable EPUB/KEPUB path")
        return spine_index, "", ""

    try:
        with zipfile.ZipFile(path, "r") as zf:
            html_root, spine_name = _read_spine_xml(zf, spine_index)
            if html_root is None:
                _dbg(f"cannot read spine xml for index={spine_index}")
                return spine_index, "", ""
            body = _find_body(html_root)
            if body is None:
                _dbg("body not found while resolving pos")
                return spine_index, spine_name or "", ""
            target = _resolve_koreader_body_inner_path(body, inner_path)
            if target is None:
                _dbg(f"inner xpath not found: {inner_path}")
                return spine_index, spine_name or "", ""
            text_offset = _effective_text_offset_in_element(
                target, text_node_1based, raw_text_offset
            )
            cfi_fragment = _build_cfi_fragment_for_element(html_root, target, text_offset)
            _dbg(
                f"resolved pos -> spine_index={spine_index} spine_name={spine_name} "
                f"cfi_fragment={cfi_fragment}"
            )
            return spine_index, spine_name or "", cfi_fragment
    except Exception as err:
        _dbg(f"failed resolving pos with epub: {err}")
        return spine_index, "", ""
