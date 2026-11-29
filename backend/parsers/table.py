"""PDF 与 PNG 共用的版面表格识别辅助函数。"""
from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from typing import Any

FIRST_HEADERS = {"品种", "合约", "标的"}
PERIOD_HEADERS = {"日内", "短期", "中期"}
STOP_ROW_WORDS = ("说明", "备注", "风险提示", "后市展望", "免责声明")
DIRECTION_WORDS = ("上涨", "下跌", "震荡", "看多", "看空", "偏强", "偏弱")
CONTRACT = re.compile(r"(?:[A-Za-z]{1,3})?\d{4}")


def build_column_edges(
    headers: list[dict[str, Any]],
    table_left: float,
    table_right: float,
) -> list[float]:
    """根据表头词框的横向中心生成列边界。"""
    if not headers:
        raise ValueError("Table headers are required")
    if table_left >= table_right:
        raise ValueError("Invalid table horizontal bounds")
    centers = sorted(
        (header["bbox"][0] + header["bbox"][2]) / 2
        for header in headers
    )
    if any(center <= table_left or center >= table_right for center in centers):
        raise ValueError("Table header outside horizontal bounds")
    if any(right <= left for left, right in zip(centers, centers[1:])):
        raise ValueError("Table header centers overlap")
    middle_edges = [
        (left + right) / 2
        for left, right in zip(centers, centers[1:])
    ]
    return [table_left, *middle_edges, table_right]


def group_words(
    words: list[dict[str, Any]],
    row_edges: list[float],
    column_edges: list[float],
) -> dict[tuple[int, int], list[dict[str, Any]]]:
    """按词框中心点，把词分配到表格的行列单元格。"""
    cells: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for word in words:
        left, top, right, bottom = word["bbox"]
        row = bisect_right(row_edges, (top + bottom) / 2)
        col = bisect_right(column_edges, (left + right) / 2)
        if 0 < row < len(row_edges) and 0 < col < len(column_edges):
            cells[row, col].append(word)
    return cells


def _center_x(word: dict[str, Any]) -> float:
    return (word["bbox"][0] + word["bbox"][2]) / 2


def _center_y(word: dict[str, Any]) -> float:
    return (word["bbox"][1] + word["bbox"][3]) / 2


def _typical_height(words: list[dict[str, Any]]) -> float:
    """取词框高度的中位数，作为当前坐标系的长度基准。

    PDF 词框单位是点，300 DPI 派生 PNG 的词框单位是像素，两者相差约
    4.17 倍，因此行距阈值不能写死成点值。
    """
    heights = sorted(
        word["bbox"][3] - word["bbox"][1]
        for word in words
        if word["bbox"][3] > word["bbox"][1]
    )
    if not heights:
        return 10.0
    return heights[len(heights) // 2]


def _join_text(words: list[dict[str, Any]]) -> str:
    """按从上到下、从左到右的顺序拼接单元格文字。"""
    pieces: list[str] = []
    previous = ""
    for word in sorted(
        words,
        key=lambda item: (
            round(_center_y(item), 1),
            item["bbox"][0],
            item.get("order", 0),
        ),
    ):
        text = str(word.get("text", "")).strip()
        if not text:
            continue
        if (
            pieces
            and previous.isascii()
            and text.isascii()
            and any(char.isalnum() for char in previous)
            and any(char.isalnum() for char in text)
            and not CONTRACT.search(previous + text)
        ):
            pieces.append(" ")
        pieces.append(text)
        previous = text
    return "".join(pieces)


def _bbox_union(words: list[dict[str, Any]]) -> list[float | int]:
    return [
        min(word["bbox"][0] for word in words),
        min(word["bbox"][1] for word in words),
        max(word["bbox"][2] for word in words),
        max(word["bbox"][3] for word in words),
    ]


def _table_right(
    headers: list[dict[str, Any]],
    anchors: list[dict[str, Any]],
) -> float:
    """取表头右边界与数据行右延展中的较大值。

    最右列的取值可能比表头文字更宽，或左对齐在表头文字右侧；只用表头
    文字的右边界会把这类值排除在表外，变成普通正文。
    """
    header_right = max(word["bbox"][2] for word in headers)
    last_center = max(_center_x(word) for word in headers)
    data_right = header_right
    for anchor in anchors:
        for word in anchor["row"]:
            if _center_x(word) > last_center:
                data_right = max(data_right, word["bbox"][2])
    return data_right


def _right_boundary(
    header_row: list[dict[str, Any]], last_header: dict[str, Any]
) -> float | None:
    """Use the next header on the same row to bound the final period column."""
    edge = last_header["bbox"][2]
    neighbor = next((word for word in header_row if word["bbox"][0] >= edge), None)
    if neighbor is None:
        return None
    return max(edge, (_center_x(last_header) + _center_x(neighbor)) / 2)


def _visual_rows(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """把不同 XML/OCR 行中的词按纵向位置重新组成视觉行。"""
    rows: list[list[dict[str, Any]]] = []
    centers: list[float] = []
    for word in sorted(words, key=lambda item: (_center_y(item), item["bbox"][0])):
        center = _center_y(word)
        height = max(1, word["bbox"][3] - word["bbox"][1])
        tolerance = max(3.0, height * 0.55)
        if rows and abs(center - centers[-1]) <= tolerance:
            rows[-1].append(word)
            centers[-1] = sum(_center_y(item) for item in rows[-1]) / len(rows[-1])
        else:
            rows.append([word])
            centers.append(center)
    for row in rows:
        row.sort(key=lambda item: (item["bbox"][0], item.get("order", 0)))
    return rows


def _row_label(
    row: list[dict[str, Any]],
    first_division: float,
) -> tuple[str, str | None, list[dict[str, Any]]] | None:
    label_words = [word for word in row if _center_x(word) < first_division]
    if not label_words:
        return None
    label = _join_text(label_words)
    compact = re.sub(r"\s+", "", label)
    if not compact or any(word in compact for word in STOP_ROW_WORDS):
        return None
    match = CONTRACT.search(compact)
    if match:
        product = (compact[: match.start()] + compact[match.end() :]).strip(" :-") or compact
        return product, match.group(0), label_words
    other_text = _join_text([word for word in row if word not in label_words])
    if (
        re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{1,12}", compact)
        and compact not in FIRST_HEADERS
        and any(word in other_text for word in DIRECTION_WORDS)
    ):
        return compact, None, label_words
    return None


def extract_strategy_table(
    words: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """从一组带坐标的词中还原品种 × 周期策略表。

    返回单元格、已消费词及源顺序；未找到可靠表格时返回 ``None``。
    只有首列包含品种/合约且周期列存在方向词时才接受数据行，降低误判。
    """
    rows = _visual_rows(words)
    unit = _typical_height(words)
    default_gap = unit * 2.5
    max_gap = max(unit * 8.0, default_gap * 3.0)
    best: dict[str, Any] | None = None
    for header_index, header_row in enumerate(rows):
        headers = [
            word
            for word in header_row
            if str(word.get("text", "")).strip() in FIRST_HEADERS | PERIOD_HEADERS
        ]
        if not any(word["text"].strip() in FIRST_HEADERS for word in headers):
            continue
        if not any(word["text"].strip() in PERIOD_HEADERS for word in headers):
            continue
        headers.sort(key=lambda item: item["bbox"][0])
        centers = [_center_x(word) for word in headers]
        if len(centers) < 2:
            continue
        first_division = (centers[0] + centers[1]) / 2
        right_boundary = _right_boundary(header_row, headers[-1])
        anchors: list[dict[str, Any]] = []
        for row in rows[header_index + 1 :]:
            if anchors:
                gap = _center_y(row[0]) - anchors[-1]["center"]
                if gap > max(max_gap, anchors[-1].get("row_gap", default_gap) * 3):
                    break
            label = _row_label(row, first_division)
            if label is None:
                continue
            product, contract, label_words = label
            period_words = [
                word for word in row
                if word not in label_words
                and (right_boundary is None or _center_x(word) <= right_boundary)
            ]
            if not any(
                direction in _join_text(period_words)
                for direction in DIRECTION_WORDS
            ):
                continue
            center = sum(_center_y(word) for word in label_words) / len(label_words)
            previous_center = anchors[-1]["center"] if anchors else None
            row_gap = center - previous_center if previous_center is not None else default_gap
            anchors.append(
                {
                    "row": row,
                    "center": center,
                    "product": product,
                    "contract": contract,
                    "label_words": label_words,
                    "row_gap": row_gap,
                }
            )
        if not anchors:
            continue
        header = headers[0]
        table_left = min(
            [header["bbox"][0]]
            + [word["bbox"][0] for anchor in anchors for word in anchor["label_words"]]
        )
        table_right = right_boundary if right_boundary is not None else _table_right(headers, anchors)
        try:
            column_edges = build_column_edges(headers, table_left, table_right)
        except ValueError:
            continue
        cells: list[dict[str, Any]] = []
        consumed: set[int] = {id(word) for word in headers}
        for index, anchor in enumerate(anchors):
            previous = anchors[index - 1]["center"] if index else anchor["center"] - anchor["row_gap"]
            following = anchors[index + 1]["center"] if index + 1 < len(anchors) else anchor["center"] + anchor["row_gap"]
            top = (previous + anchor["center"]) / 2
            bottom = (following + anchor["center"]) / 2
            row_words = [
                word
                for word in words
                if top < _center_y(word) <= bottom
                and table_left <= _center_x(word) <= table_right
            ]
            row_number = index + 2
            for column, period_header in enumerate(headers, start=1):
                if column == 1:
                    cell_words = list(anchor["label_words"])
                else:
                    left = column_edges[column - 1]
                    right = column_edges[column]
                    cell_words = [
                        word
                        for word in row_words
                        if left < _center_x(word) <= right
                        and word not in anchor["label_words"]
                    ]
                text = _join_text(cell_words)
                if not text:
                    continue
                consumed.update(id(word) for word in cell_words)
                cells.append(
                    {
                        "text": text,
                        "bbox": _bbox_union(cell_words),
                        "table": {
                            "row": row_number,
                            "col": column,
                            "headers": [str(period_header["text"]).strip()],
                            "row_label": anchor["product"],
                            "contract_text": anchor["contract"],
                        },
                        "source_order": min(
                            (word.get("order", 0) for word in cell_words),
                            default=0,
                        ),
                    }
                )
        if not cells:
            continue
        candidate = {
            "cells": cells,
            "consumed": consumed,
            "source_order": min(
                (word.get("order", 0) for word in headers),
                default=0,
            ),
        }
        if best is None or len(cells) > len(best["cells"]):
            best = candidate
    return best
