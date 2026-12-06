"""Card 2.0 builders and Markdown-to-card conversion for Lark/Feishu replies.

Pure standard library so every unit test and both standalone/gateway adapters can
import this module without heavy SDK dependencies.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Feishu interactive create/patch API limit is 30 KB; leave safety margin.
CARD_BYTE_LIMIT = 28_000
MAX_CARD_TABLES = 5
MAX_TABLE_COLUMNS = 20
MAX_TABLE_ROWS = 50
MAX_CARD_ELEMENTS = 180
LONG_STRUCTURED_CHARS = 380

LARK_STYLE_GUIDANCE = (
    "飞书回复排版指引（仅控制排版，不改变人设、权限或业务事实）：\n"
    "1. 短问答（1～3句）直接用简洁文字或短列表回复，不要硬凑大表格或长分节。\n"
    "2. 对比、状态汇总或多项清单优先用标准 Markdown 表格（发送层会自动转为飞书原生表格）。\n"
    "3. 次要细节、命令输出、完整日志或冗长路径放进 "
    "<details><summary>展开查看细节</summary>...</details>（发送层会渲染为默认收起的折叠区）。\n"
    "4. 正文不用 # / ## / ### 大标题（可用 **加粗小节名** 替代），不要输出 ```ui / ```app 代码块或 file:// 链接。"
)

_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})([^\n]*)$")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_BOLD_SUBHEADING_RE = re.compile(r"^\*\*([^*\n]{2,40})\*\*[:：]?\s*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\S")
_HR_RE = re.compile(r"^\s*(?:---+|___+|\*\*\*+)\s*$")
_DETAILS_OPEN_RE = re.compile(r"<details(?:\s+[^>]*)?>", re.IGNORECASE)
_DETAILS_CLOSE_RE = re.compile(r"</details\s*>", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"<summary\b[^>]*>(.*?)</summary\s*>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")

_APPROVAL_ACTION_STYLES = {
    "primary": "primary_filled",
    "danger": "danger",
    "": "default",
}

_APPROVAL_RESOLVED_META = {
    "once": ("已批准一次", "green", "green-50", "done_outlined", "已批准一次"),
    "session": ("本会话已批准", "green", "green-50", "done_outlined", "本会话已批准"),
    "always": ("已永久批准", "green", "green-50", "done_outlined", "已永久批准"),
    "deny": ("已拒绝执行", "red", "red-50", "close_outlined", "已拒绝"),
}


def card_byte_size(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def _split_fence_spans(text: str) -> list[tuple[bool, list[str]]]:
    """Split text lines into (in_code_fence, lines) segments."""
    lines = (text or "").splitlines()
    segments: list[tuple[bool, list[str]]] = []
    buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in lines:
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                if buf:
                    segments.append((False, buf))
                    buf = []
                marker = match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                in_fence = True
                buf.append(line)
                continue
            buf.append(line)
        else:
            buf.append(line)
            stripped = line.strip()
            if (
                stripped
                and len(stripped) >= fence_len
                and set(stripped) == {fence_char}
            ):
                segments.append((True, buf))
                buf = []
                in_fence = False
                fence_char = ""
                fence_len = 0

    if buf:
        segments.append((in_fence, buf))
    return segments


def _split_pipe_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if "|" not in stripped:
        return None
    # Reject escaped-only pipes with no unescaped pipe.
    raw = stripped
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|") and not raw.endswith("\\|"):
        raw = raw[:-1]

    cells: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in raw:
        if escaped:
            if ch == "|":
                cur.append("|")
            else:
                cur.append("\\" + ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if escaped:
        cur.append("\\")
    cells.append("".join(cur).strip())
    return cells


def _is_table_separator(line: str, expected_cols: int) -> bool:
    cells = _split_pipe_row(line)
    if not cells or len(cells) < 2:
        return False
    if expected_cols and len(cells) != expected_cols:
        return False
    return all(bool(_TABLE_SEP_CELL_RE.match(cell.strip())) for cell in cells)


def _match_table_at(lines: list[str], idx: int) -> tuple[int, list[str], list[list[str]]] | None:
    if idx + 2 >= len(lines):
        return None
    headers = _split_pipe_row(lines[idx])
    if not headers or len(headers) < 2:
        return None
    if not _is_table_separator(lines[idx + 1], len(headers)):
        return None

    rows: list[list[str]] = []
    pos = idx + 2
    while pos < len(lines):
        candidate = lines[pos]
        if not candidate.strip() or _HR_RE.match(candidate):
            break
        if _FENCE_OPEN_RE.match(candidate):
            break
        row = _split_pipe_row(candidate)
        if row is None or _is_table_separator(candidate, len(headers)):
            break
        if len(row) < len(headers):
            row = row + [""] * (len(headers) - len(row))
        elif len(row) > len(headers):
            row = row[: len(headers)]
        rows.append(row)
        pos += 1

    if not rows:
        return None
    return pos, headers, rows


def _extract_summary_and_body(raw_inner: str) -> tuple[str, str]:
    match = _SUMMARY_RE.search(raw_inner)
    if match:
        summary_raw = match.group(1)
        summary = _HTML_TAG_RE.sub("", summary_raw)
        summary = re.sub(r"\s+", " ", summary).strip()
        body = (raw_inner[: match.start()] + raw_inner[match.end() :]).strip()
    else:
        summary = "展开查看细节"
        body = raw_inner.strip()
    return (summary or "展开查看细节")[:80], body


def parse_reply_blocks(content: str) -> list[dict[str, Any]]:
    """Parse Markdown reply into ordered blocks while respecting fenced code blocks and <details>."""
    lines = (content or "").splitlines()
    raw_blocks: list[dict[str, Any]] = []
    md_buf: list[str] = []
    idx = 0
    total = len(lines)

    def _flush_md() -> None:
        if not md_buf:
            return
        text = "\n".join(md_buf).strip("\n")
        if text.strip():
            raw_blocks.append({"kind": "markdown", "text": text})
        md_buf.clear()

    def _fence_close(line: str, fence_char: str, fence_len: int) -> bool:
        stripped = line.strip()
        return bool(stripped) and len(stripped) >= fence_len and set(stripped) == {fence_char}

    while idx < total:
        line = lines[idx]

        # 1. Fenced code block at top level: emit verbatim as markdown block.
        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            _flush_md()
            marker = fence_match.group(1)
            f_char, f_len = marker[0], len(marker)
            fence_lines = [line]
            idx += 1
            while idx < total:
                fence_lines.append(lines[idx])
                if _fence_close(lines[idx], f_char, f_len):
                    idx += 1
                    break
                idx += 1
            raw_blocks.append({"kind": "markdown", "text": "\n".join(fence_lines)})
            continue

        # 2. <details>...</details> outside fences (may itself contain fenced code blocks).
        open_match = _DETAILS_OPEN_RE.search(line)
        if open_match:
            before = line[: open_match.start()]
            if before.strip():
                md_buf.append(before.rstrip())
            _flush_md()

            remainder = line[open_match.end() :]
            close_match = _DETAILS_CLOSE_RE.search(remainder)
            if close_match:
                inner = remainder[: close_match.start()]
                after = remainder[close_match.end() :]
                summary, body = _extract_summary_and_body(inner)
                raw_blocks.append({"kind": "details", "summary": summary, "body": body})
                idx += 1
                if after.strip():
                    lines = [*lines[:idx], after, *lines[idx:]]
                    total = len(lines)
                continue

            inner_lines = [remainder] if remainder else []
            end_idx = idx + 1
            after_tail = ""
            found_close = False
            inner_fence: tuple[str, int] | None = None
            while end_idx < total:
                cur_line = lines[end_idx]
                if inner_fence is not None:
                    inner_lines.append(cur_line)
                    if _fence_close(cur_line, inner_fence[0], inner_fence[1]):
                        inner_fence = None
                    end_idx += 1
                    continue
                inner_f_match = _FENCE_OPEN_RE.match(cur_line)
                if inner_f_match:
                    marker = inner_f_match.group(1)
                    inner_fence = (marker[0], len(marker))
                    inner_lines.append(cur_line)
                    end_idx += 1
                    continue
                c_match = _DETAILS_CLOSE_RE.search(cur_line)
                if c_match:
                    if c_match.start() > 0:
                        inner_lines.append(cur_line[: c_match.start()])
                    after_tail = cur_line[c_match.end() :]
                    found_close = True
                    break
                inner_lines.append(cur_line)
                end_idx += 1

            if found_close:
                summary, body = _extract_summary_and_body("\n".join(inner_lines))
                raw_blocks.append({"kind": "details", "summary": summary, "body": body})
                idx = end_idx + 1
                if after_tail.strip():
                    lines = [*lines[:idx], after_tail, *lines[idx:]]
                    total = len(lines)
                continue

            # Unclosed <details>: keep as markdown line.
            md_buf.append(line)
            idx += 1
            continue

        # 3. Top-level markdown pipe table.
        table_match = _match_table_at(lines, idx)
        if table_match is not None:
            _flush_md()
            next_idx, headers, rows = table_match
            raw_blocks.append({"kind": "table", "headers": headers, "rows": rows})
            idx = next_idx
            continue

        # 4. Top-level horizontal rule.
        if _HR_RE.match(line):
            _flush_md()
            raw_blocks.append({"kind": "hr"})
            idx += 1
            continue

        md_buf.append(line)
        idx += 1

    _flush_md()

    # Merge adjacent markdown blocks (e.g., prose before/after a fenced code block)
    # and strip leading/trailing/consecutive hr blocks.
    merged: list[dict[str, Any]] = []
    for block in raw_blocks:
        if block["kind"] == "hr":
            if not merged or merged[-1]["kind"] == "hr":
                continue
            merged.append(block)
            continue
        if block["kind"] == "markdown" and merged and merged[-1]["kind"] == "markdown":
            merged[-1] = {
                "kind": "markdown",
                "text": merged[-1]["text"] + "\n\n" + block["text"],
            }
            continue
        merged.append(block)

    while merged and merged[-1]["kind"] == "hr":
        merged.pop()
    return merged


def soften_headings(text: str) -> str:
    """Convert #..#### headings outside fenced code blocks to bold lines."""
    out_lines: list[str] = []
    for in_fence, seg_lines in _split_fence_spans(text or ""):
        if in_fence:
            out_lines.extend(seg_lines)
            continue
        for line in seg_lines:
            match = _HEADING_RE.match(line)
            if match:
                inner = match.group(2).strip()
                if inner.startswith("**") and inner.endswith("**") and len(inner) >= 4:
                    out_lines.append(inner)
                else:
                    out_lines.append(f"**{inner}**")
            else:
                out_lines.append(line)
    return "\n".join(out_lines)


def _table_to_bullet_lines(headers: list[str], rows: list[list[str]]) -> str:
    clean_headers = [h.strip() or f"列{i + 1}" for i, h in enumerate(headers)]
    rendered: list[str] = []
    for row in rows:
        parts = [f"**{h}**：{cell.strip() or '-'}" for h, cell in zip(clean_headers, row)]
        rendered.append("- " + " · ".join(parts))
    return "\n".join(rendered)


def markdown_tables_to_lists(text: str) -> str:
    """Convert Markdown tables outside fenced code blocks into readable bullet lists."""
    out_parts: list[str] = []
    for in_fence, seg_lines in _split_fence_spans(text or ""):
        if in_fence:
            out_parts.append("\n".join(seg_lines))
            continue
        idx = 0
        plain_buf: list[str] = []
        while idx < len(seg_lines):
            table_match = _match_table_at(seg_lines, idx)
            if table_match is not None:
                if plain_buf:
                    out_parts.append("\n".join(plain_buf))
                    plain_buf.clear()
                next_idx, headers, rows = table_match
                out_parts.append(_table_to_bullet_lines(headers, rows))
                idx = next_idx
            else:
                plain_buf.append(seg_lines[idx])
                idx += 1
        if plain_buf:
            out_parts.append("\n".join(plain_buf))
    return "\n".join(part for part in out_parts if part != "")


def should_use_reply_card(content: str) -> bool:
    """Decide whether a reply benefits from Card 2.0 vs lightweight post/text."""
    text = (content or "").strip()
    if not text:
        return False

    blocks = parse_reply_blocks(text)
    if any(b["kind"] in {"table", "details"} for b in blocks):
        return True

    if len(text) < LONG_STRUCTURED_CHARS:
        return False

    headings = 0
    list_items = 0
    hrs = 0
    non_empty_paragraphs = 0
    for in_fence, seg_lines in _split_fence_spans(text):
        if in_fence:
            continue
        para_open = False
        for line in seg_lines:
            stripped = line.strip()
            if not stripped:
                para_open = False
                continue
            if not para_open:
                non_empty_paragraphs += 1
                para_open = True
            if _HEADING_RE.match(line) or _BOLD_SUBHEADING_RE.match(stripped):
                headings += 1
            elif _LIST_ITEM_RE.match(line):
                list_items += 1
            elif _HR_RE.match(line):
                hrs += 1

    if headings >= 2:
        return True
    if headings >= 1 and list_items >= 4:
        return True
    if hrs >= 1 and non_empty_paragraphs >= 3:
        return True
    return False


def _summary_text(text: str, *, fallback: str = "新消息", max_chars: int = 80) -> str:
    cleaned = re.sub(r"```[\s\S]*?```", " [代码] ", text or "")
    cleaned = _DETAILS_OPEN_RE.sub(" ", cleaned)
    cleaned = _DETAILS_CLOSE_RE.sub(" ", cleaned)
    cleaned = _SUMMARY_RE.sub(r" \1 ", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"[#*_`>|]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return fallback
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


def _table_element(headers: list[str], rows: list[list[str]]) -> dict[str, Any]:
    columns = [
        {
            "name": f"c{idx}",
            "display_name": (header or "").strip() or f"列{idx + 1}",
            "data_type": "lark_md",
            "width": "auto",
        }
        for idx, header in enumerate(headers)
    ]
    formatted_rows = []
    for row in rows:
        item: dict[str, str] = {}
        for idx in range(len(columns)):
            val = row[idx] if idx < len(row) else ""
            item[f"c{idx}"] = re.sub(r"\s*\n+\s*", " ", str(val)).strip() or "-"
        formatted_rows.append(item)

    return {
        "tag": "table",
        "page_size": min(10, max(1, len(formatted_rows))),
        "row_height": "auto",
        "row_max_height": "160px",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": formatted_rows,
    }


def _details_element(summary: str, body: str) -> dict[str, Any]:
    inner_md = soften_headings(markdown_tables_to_lists(body or "")).strip() or "（无内容）"
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "background_color": "grey-50",
        "border": {"color": "grey-200", "corner_radius": "6px"},
        "padding": "8px 12px 8px 12px",
        "vertical_spacing": "8px",
        "header": {
            "title": {"tag": "plain_text", "content": (summary or "展开查看细节")[:80]},
            "width": "fill",
            "vertical_align": "center",
        },
        "elements": [{"tag": "markdown", "content": inner_md}],
    }


def build_simple_markdown_card(content: str) -> dict[str, Any]:
    """Minimal borderless Card 2.0 with one markdown block (safe patch fallback)."""
    rendered = soften_headings(markdown_tables_to_lists((content or "").strip())) or "（空消息）"
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(rendered)},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 12px 14px",
            "vertical_spacing": "8px",
            "elements": [{"tag": "markdown", "content": rendered}],
        },
    }


def build_reply_card(
    content: str, *, force: bool = False, max_card_bytes: int = CARD_BYTE_LIMIT,
) -> dict[str, Any] | None:
    """Build a borderless Card 2.0 payload for structured/table/collapsible replies."""
    text = (content or "").strip()
    if not text:
        return None
    if not force and not should_use_reply_card(text):
        return None

    blocks = parse_reply_blocks(text)
    if not blocks:
        blocks = [{"kind": "markdown", "text": text}]

    elements: list[dict[str, Any]] = []
    table_count = 0
    has_native_table = False

    def _append_markdown(md_text: str) -> None:
        cleaned = soften_headings(md_text).strip()
        if not cleaned:
            return
        if elements and elements[-1].get("tag") == "markdown":
            elements[-1]["content"] = elements[-1]["content"] + "\n\n" + cleaned
        else:
            elements.append({"tag": "markdown", "content": cleaned})

    for block in blocks:
        kind = block["kind"]
        if kind == "markdown":
            _append_markdown(block["text"])
        elif kind == "hr":
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
        elif kind == "details":
            elements.append(_details_element(block["summary"], block["body"]))
        elif kind == "table":
            headers = block["headers"]
            rows = block["rows"]
            can_native = (
                table_count < MAX_CARD_TABLES
                and 2 <= len(headers) <= MAX_TABLE_COLUMNS
                and 1 <= len(rows) <= MAX_TABLE_ROWS
            )
            if can_native:
                elements.append(_table_element(headers, rows))
                table_count += 1
                has_native_table = True
            else:
                _append_markdown(_table_to_bullet_lines(headers, rows))

    while elements and elements[-1].get("tag") == "hr":
        elements.pop()
    if not elements or len(elements) > MAX_CARD_ELEMENTS:
        return None

    card = {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "fill" if has_native_table else "default",
            "summary": {"content": _summary_text(text)},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 12px 14px",
            "vertical_spacing": "10px",
            "elements": elements,
        },
    }
    if card_byte_size(card) > max_card_bytes:
        return None
    return card


def _card_fits(piece: str, *, max_chars: int, max_card_bytes: int, allow_simple_fallback: bool = False) -> bool:
    if not piece or len(piece) > max_chars:
        return False
    card = build_reply_card(piece, force=True, max_card_bytes=max_card_bytes)
    if card is not None:
        return True
    if not allow_simple_fallback:
        return False
    simple = build_simple_markdown_card(piece)
    return card_byte_size(simple) <= max_card_bytes


def _blocks_to_units(content: str) -> list[str]:
    blocks = parse_reply_blocks(content)
    units: list[str] = []
    for block in blocks:
        kind = block["kind"]
        if kind == "markdown":
            units.extend(p.strip() for p in re.split(r"\n{2,}", block["text"]) if p.strip())
        elif kind == "table":
            lines = ["| " + " | ".join(block["headers"]) + " |", "| " + " | ".join(["---"] * len(block["headers"])) + " |"]
            for row in block["rows"]:
                lines.append("| " + " | ".join(row) + " |")
            units.append("\n".join(lines))
        elif kind == "details":
            units.append(f"<details><summary>{block['summary']}</summary>\n\n{block['body']}\n</details>")
        elif kind == "hr":
            units.append("---")
    return units or [content]


def _split_oversized_unit(unit: str, *, max_chars: int, max_card_bytes: int) -> list[str]:
    """Split one oversized markdown/code/details/table unit without exceeding limits."""
    # Preserve markdown table headers across splits when possible.
    lines = unit.splitlines()
    if len(lines) >= 3 and _match_table_at(lines, 0) is not None:
        header_pair = lines[:2]
        data_rows = lines[2:]
        out: list[str] = []
        cur_rows: list[str] = []
        for row in data_rows:
            candidate = "\n".join([*header_pair, *cur_rows, row])
            if cur_rows and not _card_fits(candidate, max_chars=max_chars, max_card_bytes=max_card_bytes):
                out.append("\n".join([*header_pair, *cur_rows]))
                cur_rows = [row]
            else:
                cur_rows.append(row)
        if cur_rows:
            piece = "\n".join([*header_pair, *cur_rows])
            if _card_fits(piece, max_chars=max_chars, max_card_bytes=max_card_bytes):
                out.append(piece)
                return out

    # Generic line-by-line then char-by-char fallback.
    chunks: list[str] = []
    cur: list[str] = []
    for line in lines:
        candidate = "\n".join([*cur, line]) if cur else line
        if _card_fits(candidate, max_chars=max_chars, max_card_bytes=max_card_bytes):
            cur.append(line)
            continue
        if cur:
            chunks.append("\n".join(cur))
            cur = []
        if _card_fits(line, max_chars=max_chars, max_card_bytes=max_card_bytes):
            cur.append(line)
            continue
        step = 0
        # Single line too long: binary search max prefix fitting card byte budget.
        start = 0
        while start < len(line):
            lo, hi = 1, min(len(line) - start, max(1, max_chars))
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _card_fits(
                    line[start : start + mid],
                    max_chars=max_chars,
                    max_card_bytes=max_card_bytes,
                    allow_simple_fallback=True,
                ):
                    lo = mid
                else:
                    hi = mid - 1
            chunks.append(line[start : start + lo])
            start += lo
    if cur:
        chunks.append("\n".join(cur))
    return chunks or [unit]


def split_reply_for_cards(
    content: str, *, max_chars: int = 8000, max_card_bytes: int = CARD_BYTE_LIMIT,
) -> list[str]:
    """Split a reply so every chunk fits both character and Card 2.0 byte budgets."""
    text = content or ""
    if not text:
        return []
    limit = max(1, int(max_chars or 8000))
    if _card_fits(text, max_chars=limit, max_card_bytes=max_card_bytes):
        return [text]

    units = _blocks_to_units(text)
    chunks: list[str] = []
    cur = ""

    for unit in units:
        if not cur:
            candidate = unit
        else:
            candidate = cur + "\n\n" + unit

        if _card_fits(candidate, max_chars=limit, max_card_bytes=max_card_bytes):
            cur = candidate
            continue

        if cur:
            chunks.append(cur)
            cur = ""

        if _card_fits(unit, max_chars=limit, max_card_bytes=max_card_bytes):
            cur = unit
        else:
            split_units = _split_oversized_unit(unit, max_chars=limit, max_card_bytes=max_card_bytes)
            chunks.extend(split_units[:-1])
            cur = split_units[-1]

    if cur:
        chunks.append(cur)
    return chunks


def build_progress_card(text: str) -> dict[str, Any]:
    """Build a minimal borderless Card 2.0 progress bubble (updated via patch)."""
    body_text = (text or "").strip() or "正在处理…"
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(body_text, fallback="正在处理…")},
        },
        "body": {
            "direction": "vertical",
            "padding": "10px 14px 10px 14px",
            "vertical_spacing": "6px",
            "elements": [
                {
                    "tag": "markdown",
                    "content": "<text_tag color='neutral'>处理中</text_tag>",
                    "text_size": "notation",
                },
                {
                    "tag": "markdown",
                    "content": body_text,
                    "text_size": "notation",
                },
            ],
        },
    }


def build_status_card(text: str, outcome: str) -> dict[str, Any]:
    """Build a Card 2.0 status closure card when an unfinished turn cancels or fails."""
    body_text = (text or "").strip() or "这次没做完。请再试一次。"
    if outcome == "cancelled":
        tag_line = "<text_tag color='orange'>已停止</text_tag>"
    else:
        tag_line = "<text_tag color='red'>未完成</text_tag>"
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(body_text)},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 12px 14px",
            "vertical_spacing": "8px",
            "elements": [
                {"tag": "markdown", "content": tag_line, "text_size": "notation"},
                {"tag": "markdown", "content": body_text},
            ],
        },
    }


def _fenced_code(code: str, lang: str = "bash") -> str:
    raw = (code or "").rstrip("\n") or "(空)"
    max_run = 2
    for match in re.finditer(r"`+", raw):
        max_run = max(max_run, len(match.group(0)))
    fence = "`" * max(3, max_run + 1)
    return f"{fence}{lang}\n{raw}\n{fence}"


def build_exec_approval_card(
    *,
    title: str,
    command: str,
    reason: str,
    deadline_text: str,
    actions: list[tuple[str, str, str]],
    approval_id: int,
    smart_denied: bool = False,
) -> dict[str, Any]:
    """Build a Card 2.0 interactive exec-approval card."""
    mode_text = "智能拦截（仅限本次）" if smart_denied else "需管理员确认"
    reason_text = (reason or "").strip() or "该操作触发安全执行审批。"
    deadline_clean = (deadline_text or "").strip()

    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "12px",
            "background_style": "orange-50",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 2,
                    "padding": "8px 10px 8px 10px",
                    "elements": [
                        {
                            "tag": "markdown",
                            "content": f"**拦截原因**\n{reason_text}",
                        }
                    ],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "8px 10px 8px 10px",
                    "elements": [
                        {
                            "tag": "markdown",
                            "content": f"**审批范围**\n{mode_text}",
                        }
                    ],
                },
            ],
        },
        {
            "tag": "markdown",
            "content": f"**待执行命令**\n{_fenced_code(command)}",
        },
    ]

    if deadline_clean:
        elements.append({
            "tag": "markdown",
            "content": deadline_clean,
            "text_size": "notation",
        })

    if actions:
        btn_columns = []
        for label, action_name, style in actions:
            btn_type = _APPROVAL_ACTION_STYLES.get(style or "", "default")
            btn_columns.append({
                "tag": "column",
                "width": "auto",
                "elements": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": label},
                        "type": btn_type,
                        "behaviors": [
                            {
                                "type": "callback",
                                "value": {
                                    "hermes_action": action_name,
                                    "approval_id": approval_id,
                                },
                            }
                        ],
                    }
                ],
            })
        elements.append({
            "tag": "column_set",
            "flex_mode": "flow",
            "horizontal_spacing": "8px",
            "columns": btn_columns,
        })

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(f"{title}: {command}", fallback="命令执行审批")},
        },
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": "仅管理员可操作 · 超时未点击自动取消"},
            "template": "orange",
            "icon": {"tag": "standard_icon", "token": "approval_colorful"},
            "text_tag_list": [
                {"tag": "text_tag", "text": {"tag": "plain_text", "content": "待确认"}, "color": "orange"}
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 14px 14px",
            "vertical_spacing": "10px",
            "elements": elements,
        },
    }


def _detail_panel_for_command(*, command: str = "", reason: str = "", prompt_text: str = "") -> dict[str, Any] | None:
    parts: list[str] = []
    if reason.strip():
        parts.append(f"**拦截原因**\n{reason.strip()}")
    if command.strip():
        parts.append(f"**原命令**\n{_fenced_code(command)}")
    if not parts and prompt_text.strip():
        parts.append(prompt_text.strip())
    if not parts:
        return None
    return _details_element("查看原命令与原因", "\n\n".join(parts))


def build_resolved_approval_card(
    *,
    choice: str,
    user_name: str,
    command: str = "",
    reason: str = "",
    prompt_text: str = "",
) -> dict[str, Any]:
    """Build a locked Card 2.0 receipt while preserving command/reason details."""
    title_label, template, bg_style, icon_token, tag_label = _APPROVAL_RESOLVED_META.get(
        choice, ("审批已处理", "green", "green-50", "done_outlined", "已处理")
    )
    operator = (user_name or "").strip() or "管理员"

    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "12px",
            "background_style": bg_style,
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "8px 10px 8px 10px",
                    "elements": [{"tag": "markdown", "content": f"**处理结果**\n{title_label}"}],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "8px 10px 8px 10px",
                    "elements": [{"tag": "markdown", "content": f"**操作人**\n{operator}"}],
                },
            ],
        }
    ]
    detail_panel = _detail_panel_for_command(command=command, reason=reason, prompt_text=prompt_text)
    if detail_panel is not None:
        elements.append(detail_panel)

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(f"{title_label}（{operator}）")},
        },
        "header": {
            "title": {"tag": "plain_text", "content": title_label},
            "template": template,
            "icon": {"tag": "standard_icon", "token": icon_token, "color": "white"},
            "text_tag_list": [
                {"tag": "text_tag", "text": {"tag": "plain_text", "content": tag_label}, "color": template}
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 14px 14px",
            "vertical_spacing": "10px",
            "elements": elements,
        },
    }


def build_expired_approval_card(*, command: str = "", reason: str = "", prompt_text: str = "") -> dict[str, Any]:
    """Build an expired/settled Card 2.0 notice while keeping original details collapsible."""
    message = "这个批准请求已过期或已被处理。本次点击没有批准或执行任何命令，请查看本话题中的任务结果。"
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": message}]
    detail_panel = _detail_panel_for_command(command=command, reason=reason, prompt_text=prompt_text)
    if detail_panel is not None:
        elements.append(detail_panel)

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": "批准已失效（本次点击未执行命令）"},
        },
        "header": {
            "title": {"tag": "plain_text", "content": "批准已失效"},
            "template": "grey",
            "icon": {"tag": "standard_icon", "token": "info_outlined", "color": "grey"},
            "text_tag_list": [
                {"tag": "text_tag", "text": {"tag": "plain_text", "content": "未执行"}, "color": "neutral"}
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 14px 14px",
            "vertical_spacing": "10px",
            "elements": elements,
        },
    }


def build_update_prompt_card(
    *,
    title: str,
    prompt: str,
    default: str,
    prompt_id: int,
    yes_label: str,
    no_label: str,
) -> dict[str, Any]:
    """Build a Card 2.0 Yes/No update confirmation card."""
    body_text = (prompt or "").strip() or "确认是否继续？"
    if default:
        body_text = f"{body_text}\n\n默认选项：`{default}`"

    def _btn(label: str, answer: str, btn_type: str) -> dict[str, Any]:
        return {
            "tag": "column",
            "width": "auto",
            "elements": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": label},
                    "type": btn_type,
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                "hermes_update_prompt_action": answer,
                                "update_prompt_id": prompt_id,
                            },
                        }
                    ],
                }
            ],
        }

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(f"{title}: {body_text}")},
        },
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "orange",
            "icon": {"tag": "standard_icon", "token": "warning_outlined", "color": "white"},
            "text_tag_list": [
                {"tag": "text_tag", "text": {"tag": "plain_text", "content": "待确认"}, "color": "orange"}
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 14px 14px",
            "vertical_spacing": "10px",
            "elements": [
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "background_style": "orange-50",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "padding": "8px 10px 8px 10px",
                            "elements": [{"tag": "markdown", "content": body_text}],
                        }
                    ],
                },
                {
                    "tag": "column_set",
                    "flex_mode": "flow",
                    "horizontal_spacing": "8px",
                    "columns": [
                        _btn(yes_label, "y", "primary_filled"),
                        _btn(no_label, "n", "danger"),
                    ],
                },
            ],
        },
    }


def build_resolved_update_prompt_card(
    *,
    title: str,
    answer: str,
    user_name: str,
    prompt: str = "",
) -> dict[str, Any]:
    """Build a locked Card 2.0 update-prompt receipt preserving original details."""
    yes = answer == "y"
    template = "green" if yes else "red"
    bg_style = "green-50" if yes else "red-50"
    icon_token = "done_outlined" if yes else "close_outlined"
    tag_text = "已确认" if yes else "已取消"
    operator = (user_name or "").strip() or "管理员"

    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "12px",
            "background_style": bg_style,
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "8px 10px 8px 10px",
                    "elements": [{"tag": "markdown", "content": f"**确认结果**\n{tag_text}"}],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "8px 10px 8px 10px",
                    "elements": [{"tag": "markdown", "content": f"**操作人**\n{operator}"}],
                },
            ],
        }
    ]
    if prompt.strip():
        elements.append(_details_element("查看原确认说明", prompt.strip()))

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": _summary_text(f"{title}（{operator}）")},
        },
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
            "icon": {"tag": "standard_icon", "token": icon_token, "color": "white"},
            "text_tag_list": [
                {"tag": "text_tag", "text": {"tag": "plain_text", "content": tag_text}, "color": template}
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 14px 14px 14px",
            "vertical_spacing": "10px",
            "elements": elements,
        },
    }
