import re


_POS_RE = re.compile(
    r"^/body/DocFragment\[(?P<docfrag>\d+)\]/body(?P<inner>(?:/[a-zA-Z_]+(?:\[\d+\])?)*)/text\(\)"
    r"(?:\[(?P<textidx>\d+)\])?"
    r"\.(?P<offset>\d+)$"
)


def _safe_int(value, default):
    try:
        return int(value)
    except Exception:
        return default


def calibre_cfi_to_koreader_pos(cfi):
    """
    Convert a calibre-style epubcfi string to a KOReader `pos` string.

    Notes:
    - EPUB CFI and KOReader XPath/pos are not fully equivalent, so this method is
      a best-effort structural conversion.
    - It preserves spine/docfragment relation and text offset.
    """
    if not cfi:
        return ""
    raw = str(cfi).strip()
    if not raw.startswith("epubcfi(") or not raw.endswith(")"):
        return ""
    inner_raw = raw[len("epubcfi(") : -1]
    first_range = inner_raw.split(",", 1)[0].strip()
    if ":" in first_range:
        path_part, offset_part = first_range.rsplit(":", 1)
        offset = _safe_int(offset_part, 0)
    else:
        path_part, offset = first_range, 0

    numeric_steps = []
    for token in [p for p in path_part.split("/") if p]:
        token = re.sub(r"\[[^\]]+\]", "", token).replace("!", "")
        if token.isdigit():
            numeric_steps.append(int(token))
    if not numeric_steps:
        return ""

    terminal = numeric_steps[-1]
    terminal_is_odd = terminal % 2 == 1
    docfrag_steps = numeric_steps[:-1] if terminal_is_odd else numeric_steps
    # First CFI step can be the spine step (e.g. /10 in epubcfi(/10...)).
    # It should not be used to compute KOReader DocFragment.
    if len(docfrag_steps) > 1 and docfrag_steps[0] > 2:
        docfrag_steps = docfrag_steps[1:]
    even_steps = [s for s in docfrag_steps if s % 2 == 0]

    # Heuristic tuned for KOReader/Calibre sync:
    # /2/4/6/1:0 -> DocFragment[5], p[1], text().0
    docfrag = max(1, sum(s // 2 for s in even_steps) - 1)
    p_index = max(1, (terminal + 1) // 2) if terminal_is_odd else 1
    return f"/body/DocFragment[{docfrag}]/body/p[{p_index}]/text().{offset}"


def koreader_pos_to_calibre_cfi(pos):
    """
    Convert a KOReader `pos` string to calibre-style epubcfi.

    Notes:
    - XPath node names in KOReader are not available in CFI output. We map indexes
      back to generic even CFI steps.
    - Returned CFI keeps spine/docfragment mapping and text offset.
    """
    if not pos:
        return ""
    raw = str(pos).strip()
    m = _POS_RE.match(raw)
    if not m:
        return ""

    docfrag = _safe_int(m.group("docfrag"), 1)
    offset = _safe_int(m.group("offset"), 0)
    inner = m.group("inner") or ""

    p_index = 1
    for node in [p for p in inner.split("/") if p]:
        m_idx = re.search(r"\[(\d+)\]$", node)
        if m_idx:
            p_index = max(1, _safe_int(m_idx.group(1), 1))
            break

    # Canonical output shape for sync compatibility:
    # DocFragment[n], p[m], off -> /2/4/<2*(n-2)>/<2*m-1>:off
    step3 = max(2, 2 * max(1, docfrag - 2))
    terminal = max(1, 2 * p_index - 1)
    return f"epubcfi(/2/4/{step3}/{terminal}:{offset})"


def convert_annotation_position(value):
    """
    Auto-detect and convert a position string.
    - If input looks like epubcfi(...) -> returns KOReader pos.
    - If input looks like KOReader pos -> returns epubcfi(...).
    - Otherwise returns empty string.
    """
    s = str(value or "").strip()
    if s.startswith("epubcfi("):
        return calibre_cfi_to_koreader_pos(s)
    if s.startswith("/body/DocFragment"):
        return koreader_pos_to_calibre_cfi(s)
    return ""
