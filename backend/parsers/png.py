"""PNG 图片 OCR 正文与策略表解析。

校验 PNG 签名、IHDR 和尺寸后调用 Tesseract TSV；保留原图坐标，按行输出
正文，并在表头与品种行可靠时还原品种 × 周期表格。
"""
from __future__ import annotations

import csv
import io
import struct
import subprocess
from typing import Any

from backend.models import Block, ExtractionResult, Issue, RawArticle
from backend.parsers.table import extract_strategy_table

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TESSERACT_COMMAND = [
    "tesseract",
    "stdin",
    "stdout",
    "-l",
    "chi_sim+eng",
    "--psm",
    "3",
    "tsv",
]
LOW_CONFIDENCE = 60.0


def _is_ascii_word(text: str) -> bool:
    return bool(text) and text.isascii() and any(char.isalnum() for char in text)


def _join_words(words: list[str]) -> str:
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


def _stdout_bytes(completed: subprocess.CompletedProcess[Any]) -> bytes:
    output = completed.stdout
    if output is None:
        return b""
    return output if isinstance(output, bytes) else str(output).encode("utf-8")


def _int_field(row: dict[str, str | None], name: str) -> int:
    raw = (row.get(name) or "").strip()
    try:
        return int(float(raw))
    except ValueError:
        return 0


def _confidence(row: dict[str, str | None]) -> float:
    raw = (row.get("conf") or "").strip()
    try:
        return float(raw)
    except ValueError:
        return 100.0


def _new_block(
    article: RawArticle,
    text: str,
    bbox: list[int],
    image_size: list[int],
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
        location={"format": "png", "bbox": bbox, "image_size": image_size},
        table=table,
    )


def _bbox(words: list[dict[str, Any]]) -> list[int]:
    return [
        min(word["bbox"][0] for word in words),
        min(word["bbox"][1] for word in words),
        max(word["bbox"][2] for word in words),
        max(word["bbox"][3] for word in words),
    ]


def _parse_ocr_tsv(
    output: bytes,
    article: RawArticle,
    image_size: list[int],
) -> tuple[list[Block], list[Issue]]:
    """把 Tesseract TSV 转为带像素坐标的正文和表格块。"""
    text = output.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    groups: dict[tuple[int, int, int, int], list[dict[str, Any]]] = {}
    words: list[dict[str, Any]] = []
    source_order = 0
    for row in reader:
        if (row.get("level") or "").strip() != "5":
            continue
        word_text = (row.get("text") or "").strip()
        if not word_text:
            continue
        source_order += 1
        key = tuple(
            _int_field(row, name)
            for name in ("page_num", "block_num", "par_num", "line_num")
        )
        left = _int_field(row, "left")
        top = _int_field(row, "top")
        width = _int_field(row, "width")
        height = _int_field(row, "height")
        word = {
            "line_key": key,
            "text": word_text,
            "bbox": [left, top, left + width, top + height],
            "confidence": _confidence(row),
            "order": source_order,
        }
        groups.setdefault(key, []).append(word)
        words.append(word)

    issues: list[Issue] = []
    for key, line_words in groups.items():
        low_words = [word["text"] for word in line_words if word["confidence"] < LOW_CONFIDENCE]
        if low_words:
            issues.append(Issue("ocr_review", key[0], "OCR 低置信度词：" + "、".join(low_words)))

    table = extract_strategy_table(words)
    consumed: set[int] = table["consumed"] if table else set()
    entries: list[tuple[int, int, Block]] = []
    if table:
        ordered_cells = sorted(
            table["cells"],
            key=lambda item: (item["table"]["row"], item["table"]["col"]),
        )
        for index, cell in enumerate(ordered_cells):
            block = _new_block(
                article,
                cell["text"],
                cell["bbox"],
                list(image_size),
                kind="table_cell",
                table=cell["table"],
            )
            entries.append((cell["source_order"], index, block))

    for key, line_words in groups.items():
        remaining = [word for word in line_words if id(word) not in consumed]
        if not remaining:
            continue
        text_line = _join_words([word["text"] for word in remaining])
        if not text_line:
            continue
        block = _new_block(article, text_line, _bbox(remaining), list(image_size))
        entries.append((min(word["order"] for word in remaining), 0, block))
    return [block for _order, _index, block in sorted(entries, key=lambda item: (item[0], item[1]))], issues


def _command_issue(error: BaseException) -> Issue:
    if isinstance(error, FileNotFoundError):
        return Issue("ocr_tool_missing", None, "未找到 tesseract，请安装 Tesseract OCR")
    if isinstance(error, subprocess.TimeoutExpired):
        return Issue("ocr_timeout", None, "OCR 超时：tesseract 未在限定时间内完成")
    return Issue("ocr_failed", None, "OCR 失败：tesseract 返回非零状态")


def extract_png(article: RawArticle, *, timeout: float = 60) -> ExtractionResult:
    """提取 PNG 图片中的文本行和可确认的策略表。"""
    content = article.content
    if (
        len(content) < 24
        or not content.startswith(PNG_SIGNATURE)
        or content[12:16] != b"IHDR"
    ):
        return ExtractionResult(issues=[Issue("png_corrupt", None, "PNG 签名或 IHDR 数据无效")])
    width, height = struct.unpack(">II", content[16:24])
    if width <= 0 or height <= 0:
        return ExtractionResult(issues=[Issue("png_corrupt", None, "PNG 图片尺寸无效")])
    try:
        completed = subprocess.run(
            TESSERACT_COMMAND,
            input=content,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return ExtractionResult(issues=[_command_issue(error)])
    try:
        blocks, issues = _parse_ocr_tsv(
            _stdout_bytes(completed), article, [width, height]
        )
    except (csv.Error, KeyError, TypeError, ValueError):
        return ExtractionResult(issues=[Issue("ocr_parse_failed", None, "OCR TSV 输出无法解析")])
    return ExtractionResult(blocks=blocks, issues=issues)
