"""PDF 正文、策略表与扫描页解析。

优先使用 Poppler 的 bbox-layout XHTML 保留页码和词框；策略表按品种行、
周期列还原。文字层为空或异常字符过多的页面才进入 OCR，避免同一页重复计数。
"""
from __future__ import annotations

import re
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
from typing import Any

from backend.models import Block, ExtractionResult, Issue, RawArticle
from backend.parsers.table import (
    build_column_edges,
    extract_strategy_table,
    group_words,
)
from backend.textutil import normalize_text

PDF_LAYOUT_COMMAND = ["pdftotext", "-bbox-layout", "-enc", "UTF-8", "-", "-"]
PDF_TEXT_COMMAND = ["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"]
WHITESPACE_PATTERN = re.compile(r"\s+")
PAGE_NUMBER = re.compile(r"^(?:第\s*)?\d+(?:\s*页)?$")
__all__ = [
    "PDF_LAYOUT_COMMAND",
    "PDF_TEXT_COMMAND",
    "build_column_edges",
    "extract_pdf",
    "group_words",
]


def _local_name(tag: Any) -> str:
    """取得忽略命名空间后的元素名。"""
    text = str(tag)
    return text.rsplit("}", 1)[1] if "}" in text else text


def _is_ascii_word(text: str) -> bool:
    return bool(text) and text.isascii() and any(char.isalnum() for char in text)


def _join_words(words: list[str]) -> str:
    """按中英文混排规则拼接词。"""
    pieces: list[str] = []
    previous = ""
    for word in words:
        if not word:
            continue
        if pieces and _is_ascii_word(previous) and _is_ascii_word(word):
            pieces.append(" ")
        pieces.append(word)
        previous = word
    return "".join(pieces)


def _number_attr(element: ET.Element, name: str) -> float | None:
    value = element.get(name)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _word_bbox(word: ET.Element) -> list[float] | None:
    values = [_number_attr(word, name) for name in ("xMin", "yMin", "xMax", "yMax")]
    return values if None not in values else None  # type: ignore[return-value]


def _line_bbox(word_boxes: list[list[float]]) -> list[float] | None:
    if not word_boxes:
        return None
    return [
        min(box[0] for box in word_boxes),
        min(box[1] for box in word_boxes),
        max(box[2] for box in word_boxes),
        max(box[3] for box in word_boxes),
    ]


def _new_block(
    article: RawArticle,
    text: str,
    location: dict[str, Any],
    *,
    kind: str = "paragraph",
    table: dict[str, Any] | None = None,
) -> Block:
    return Block(
        block_id="",
        order=0,
        raw_article_id=article.article_id,
        content_hash=article.content_hash,
        kind=kind,
        text=text,
        heading_path=[],
        location=location,
        table=table,
    )


def _layout_pages(root: ET.Element) -> list[dict[str, Any]]:
    """把 XHTML 转为页、原始行和带稳定源顺序的词。"""
    pages: list[dict[str, Any]] = []
    source_order = 0
    for page_element in root.iter():
        if _local_name(page_element.tag) != "page":
            continue
        page_size = [
            _number_attr(page_element, "width"),
            _number_attr(page_element, "height"),
        ]
        lines: list[dict[str, Any]] = []
        for line_element in page_element.iter():
            if _local_name(line_element.tag) != "line":
                continue
            words: list[dict[str, Any]] = []
            all_text: list[str] = []
            for descendant in line_element.iter():
                if _local_name(descendant.tag) != "word":
                    continue
                text = "".join(descendant.itertext()).strip()
                if not text:
                    continue
                source_order += 1
                all_text.append(text)
                box = _word_bbox(descendant)
                if box is not None:
                    words.append(
                        {
                            "text": text,
                            "bbox": box,
                            "line": len(lines) + 1,
                            "order": source_order,
                        }
                    )
            text = _join_words(all_text)
            if not text:
                text = WHITESPACE_PATTERN.sub(
                    " ", "".join(line_element.itertext())
                ).strip()
            if not text:
                continue
            lines.append(
                {
                    "text": text,
                    "words": words,
                    "bbox": _line_bbox([word["bbox"] for word in words]),
                    "order": min((word["order"] for word in words), default=source_order),
                }
            )
        pages.append(
            {
                "page": len(pages) + 1,
                "page_size": page_size,
                "lines": lines,
                "words": [word for line in lines for word in line["words"]],
            }
        )
    return pages


def _join_lines(blocks: list[Block]) -> list[Block]:
    """Join wrapped body text while keeping the original page coordinates."""
    result: list[Block] = []
    previous: Block | None = None
    for block in blocks:
        left = previous.location.get("bbox") if previous else None
        right = block.location.get("bbox")
        if previous is not None and left and right:
            height = left[3] - left[1]
            gap = right[1] - left[3]
            if (
                previous.kind == block.kind == "paragraph"
                and len(previous.text) >= 18
                and not previous.text.endswith(("。", "！", "？", "；", "：", "!", "?", ";", ":", "."))
                and not re.match(r"^(?:[■●◆【]|\d{1,2}[、.]|[一二三四五六七八九十]+、)", block.text)
                and abs(left[0] - right[0]) <= height * 0.45
                and -height * 0.15 <= gap <= height * (
                    1.05 if left[2] - left[0] >= 22 * height else 0.75
                )
                and height * 0.75 <= right[3] - right[1] <= height * 1.25
                and right[2] <= left[2] + height * 2
            ):
                joined = result[-1]
                joined.text = _join_words([joined.text, block.text])
                joined.normalized = normalize_text(joined.text)
                joined.location["bbox"] = _line_bbox([joined.location["bbox"], right])
                previous = block
                continue
        result.append(block)
        previous = block
    return result


def _page_blocks(page: dict[str, Any], article: RawArticle) -> list[Block]:
    """还原本页策略表，并保留未属于表格的正文行。"""
    table = extract_strategy_table(page["words"])
    consumed: set[int] = table["consumed"] if table else set()
    entries: list[tuple[int, int, Block]] = []

    def location(bbox: list[float] | None) -> dict[str, Any]:
        return {
            "format": "pdf",
            "page": page["page"],
            "bbox": bbox,
            "page_size": list(page["page_size"]),
        }

    if table:
        for index, cell in enumerate(
            sorted(table["cells"], key=lambda item: (item["table"]["row"], item["table"]["col"]))
        ):
            block = _new_block(
                article,
                cell["text"],
                location(cell["bbox"]),
                kind="table_cell",
                table=cell["table"],
            )
            entries.append((cell["source_order"], index, block))

    for line in page["lines"]:
        remaining = [word for word in line["words"] if id(word) not in consumed]
        if line["words"] and not remaining:
            continue
        if remaining:
            text = _join_words([word["text"] for word in remaining])
            bbox = _line_bbox([word["bbox"] for word in remaining])
            order = min(word["order"] for word in remaining)
        else:
            text = line["text"]
            bbox = line["bbox"]
            order = line["order"]
        if text:
            entries.append((order, 0, _new_block(article, text, location(bbox))))
    blocks = [block for _order, _index, block in sorted(entries, key=lambda item: (item[0], item[1]))]
    return _join_lines(blocks)


def _parse_layout_xhtml(root: ET.Element, article: RawArticle) -> list[Block]:
    """从 bbox-layout XHTML 提取正文和表格块。"""
    return [
        block
        for page in _layout_pages(root)
        for block in _page_blocks(page, article)
    ]


def _stdout_bytes(completed: subprocess.CompletedProcess[Any]) -> bytes:
    output = completed.stdout
    if output is None:
        return b""
    return output if isinstance(output, bytes) else str(output).encode("utf-8")


def _parse_text_pages(output: bytes, article: RawArticle) -> list[Block]:
    blocks: list[Block] = []
    text = output.decode("utf-8", errors="replace")
    for page_number, page_text in enumerate(text.split("\f"), start=1):
        for raw_line in page_text.splitlines():
            line = raw_line.strip()
            if line:
                blocks.append(
                    _new_block(
                        article,
                        line,
                        {
                            "format": "pdf",
                            "page": page_number,
                            "bbox": None,
                            "page_size": None,
                        },
                    )
                )
    return blocks


def _command_issue(error: BaseException, *, fallback: bool = False) -> Issue:
    prefix = "纯文本回退" if fallback else "PDF 版面提取"
    if isinstance(error, FileNotFoundError):
        return Issue("pdf_tool_missing", None, f"{prefix}失败：未找到 pdftotext，请安装 Poppler")
    if isinstance(error, subprocess.TimeoutExpired):
        return Issue("pdf_timeout", None, f"{prefix}超时：pdftotext 未在限定时间内完成")
    return Issue("pdf_command_failed", None, f"{prefix}失败：pdftotext 返回非零状态")


def _run_fallback(
    article: RawArticle,
    timeout: float,
    issues: list[Issue],
) -> ExtractionResult:
    issues.append(Issue("pdf_text_fallback", None, "版面解析失败，已回退到纯文本提取"))
    try:
        completed = subprocess.run(
            PDF_TEXT_COMMAND,
            input=article.content,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        issues.append(_command_issue(error, fallback=True))
        return ExtractionResult(blocks=[], issues=issues)
    blocks = _parse_text_pages(_stdout_bytes(completed), article)
    if not blocks:
        issues.append(Issue("pdf_text_empty", None, "PDF 没有可读取的文字层"))
    return ExtractionResult(blocks=blocks, issues=issues)


def _page_needs_ocr(page: dict[str, Any]) -> bool:
    if not page["words"]:
        return True
    text = "".join(line["text"] for line in page["lines"])
    if not text:
        return True
    bad = sum(
        character == "\ufffd"
        or unicodedata.category(character) == "Co"
        or (unicodedata.category(character) == "Cc" and not character.isspace())
        for character in text
    )
    return bad / len(text) >= 0.05


def _ocr_pdf_page(
    article: RawArticle,
    page: dict[str, Any],
    timeout: float,
) -> tuple[list[Block], list[Issue]]:
    """只渲染并识别当前扫描页，再把像素框映射回 PDF 点坐标。"""
    number = page["page"]
    issues = [Issue("pdf_ocr_fallback", number, "当前页文字层为空或异常，已尝试 OCR")]
    command = [
        "pdftoppm",
        "-f",
        str(number),
        "-l",
        str(number),
        "-r",
        "300",
        "-png",
        "-singlefile",
        "-",
    ]
    try:
        completed = subprocess.run(
            command,
            input=article.content,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        if isinstance(error, FileNotFoundError):
            issues.append(Issue("pdf_render_missing", number, "未找到 pdftoppm，请安装 Poppler"))
        elif isinstance(error, subprocess.TimeoutExpired):
            issues.append(Issue("pdf_render_timeout", number, "扫描页渲染超时"))
        else:
            issues.append(Issue("pdf_render_failed", number, "扫描页渲染失败"))
        return [], issues

    from backend.parsers.png import extract_png

    derived = RawArticle(
        article_id=article.article_id,
        relative_path=article.relative_path,
        content_hash=article.content_hash,
        format="png",
        content=_stdout_bytes(completed),
    )
    result = extract_png(derived, timeout=timeout)
    for issue in result.issues:
        issue.page = number
    issues.extend(result.issues)
    page_size = page["page_size"]
    for block in result.blocks:
        old = block.location
        image_size = old.get("image_size") or [None, None]
        bbox = old.get("bbox")
        mapped: list[float] | None = None
        if (
            bbox
            and all(image_size)
            and all(page_size)
        ):
            mapped = [
                bbox[0] * page_size[0] / image_size[0],
                bbox[1] * page_size[1] / image_size[1],
                bbox[2] * page_size[0] / image_size[0],
                bbox[3] * page_size[1] / image_size[1],
            ]
        block.location = {
            "format": "pdf",
            "page": number,
            "bbox": mapped,
            "page_size": list(page_size),
        }
    return result.blocks, issues


def _clean_page_furniture(blocks: list[Block]) -> list[Block]:
    """删除跨页重复且位于页边的页眉页脚，以及页脚页码。"""
    candidates: dict[str, list[Block]] = {}
    for block in blocks:
        if block.kind != "paragraph":
            continue
        key = WHITESPACE_PATTERN.sub(" ", block.text).strip()
        if key:
            candidates.setdefault(key, []).append(block)
    repeated_ids: set[int] = set()
    for group in candidates.values():
        pages = {block.location.get("page") for block in group}
        if len(pages) < 2:
            continue
        for block in group:
            bbox = block.location.get("bbox")
            size = block.location.get("page_size")
            if not bbox or not size or not size[1]:
                continue
            if bbox[1] <= size[1] * 0.08 or bbox[3] >= size[1] * 0.92:
                repeated_ids.add(id(block))
    return [
        block
        for block in blocks
        if id(block) not in repeated_ids
        and not (
            block.kind == "paragraph"
            and PAGE_NUMBER.match(block.text.strip())
            and block.location.get("bbox")
            and block.location.get("page_size")
            and block.location["page_size"][1]
            and block.location["bbox"][3] >= block.location["page_size"][1] * 0.9
        )
    ]


def extract_pdf(
    article: RawArticle,
    *,
    timeout: float = 60,
    allow_ocr: bool = True,
) -> ExtractionResult:
    """提取 PDF 正文、策略表和扫描页文本块。"""
    issues: list[Issue] = []
    try:
        completed = subprocess.run(
            PDF_LAYOUT_COMMAND,
            input=article.content,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        issues.append(_command_issue(error))
        return _run_fallback(article, timeout, issues)
    try:
        root = ET.fromstring(_stdout_bytes(completed))
        pages = _layout_pages(root)
    except (ET.ParseError, TypeError, ValueError):
        issues.append(Issue("pdf_layout_failed", None, "PDF 版面解析失败：版面 XML 无效"))
        return _run_fallback(article, timeout, issues)

    blocks: list[Block] = []
    for page in pages:
        needs_ocr = allow_ocr and _page_needs_ocr(page)
        if needs_ocr:
            ocr_blocks, ocr_issues = _ocr_pdf_page(article, page, timeout)
            issues.extend(ocr_issues)
            if ocr_blocks:
                blocks.extend(ocr_blocks)
                continue
        fallback_blocks = _page_blocks(page, article)
        if needs_ocr and fallback_blocks:
            issues.append(
                Issue(
                    "pdf_text_fallback",
                    page["page"],
                    "OCR 未返回文本，保留可读的文字层",
                )
            )
        blocks.extend(fallback_blocks)
    blocks = _clean_page_furniture(blocks)
    if not blocks:
        issues.append(Issue("pdf_text_empty", None, "PDF 没有可读取的文字层"))
    return ExtractionResult(blocks=blocks, issues=issues)
