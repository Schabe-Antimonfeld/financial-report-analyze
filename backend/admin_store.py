"""管理端数据录入与清洗的读写层。

本模块只做三件事：

1. **录入**：把上传的字节按 ``backend.store`` 的规则登记成原文版本，复用
   ``store.detect_format``、``store.SourceFile``、``store.store_source``，不重写
   指纹、去重与版本链逻辑；解析入库仍然交给 ``backend.pipeline.analyze_article``。
2. **清洗**：列出需要人工确认的报告元数据、观点、格式问题、失败分析与旧版本证据，
   并提供受控的修正操作（元数据、观点方向／陈述类型／复核状态、删除误抽观点）。
3. **证据回查**：按证据 ID 取回**完整源文件**（PDF／PNG 字节、HTML 原文），
   而不是只给摘录；返回值带相对路径、指纹与版本是否仍为当前版本。

所有写操作都在显式事务里完成；每次改动另记一条 ``admin_audit_log``（审计写失败只
记日志，不影响主流程，便于尚未执行 003 迁移的环境继续使用）。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from backend.analysis_store import compute_report_group_key
from backend.api_queries import UNKNOWN_SORT_DAY, _json_value
from backend.config import Settings, get_settings
from backend.db import open_connection
from backend.errors import (
    AdminConflictError,
    AdminValidationError,
    ArticleNotFoundError,
    QueryLimitError,
)

LOGGER = logging.getLogger(__name__)

QUEUE_KINDS: tuple[str, ...] = (
    "report_metadata",
    "opinion_review",
    "article_format",
    "failed_attempts",
    "stale_evidence",
)

DIRECTIONS: tuple[str, ...] = ("bullish", "bearish", "range")
STATEMENT_TYPES: tuple[str, ...] = ("unconditional", "conditional", "scenario", "none")
REVIEW_STATES: tuple[str, ...] = ("recognized", "unresolved", "review")
DATE_SOURCES: tuple[str, ...] = ("publication", "title", "directory", "manual")
UPLOAD_SUFFIXES: tuple[str, ...] = (".pdf", ".html", ".htm", ".png")
MEDIA_TYPES: dict[str, str] = {
    "pdf": "application/pdf",
    "png": "image/png",
    "html": "text/html",
}
SUPPORTED_FORMATS: tuple[str, ...] = ("pdf", "png", "html")

MAX_RELATIVE_PATH = 400
MAX_INSTITUTION = 128
MAX_TITLE = 2000
MAX_PERIOD_TEXT = 128
MAX_PERIOD_DEFINITION = 128
MAX_OUTLOOK_TEXT = 5000
MAX_CONTRACT = 24

# 未传与显式传 None 是两种语义，用哨兵区分。
_UNSET: Any = object()

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_STEM = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")
_WINDOWS_RESERVED = frozenset(
    {
        "con", "prn", "aux", "nul",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)


@dataclass(frozen=True)
class QueueSpec:
    """复核队列的一种口径：计数 SQL 与明细 SQL。"""

    count_sql: str
    items_sql: str


def _queue_specs() -> dict[str, QueueSpec]:
    """返回复核队列的 SQL 定义。

    :return: 队列名到 SQL 的映射。
    """
    return {
        "report_metadata": QueueSpec(
            count_sql="""
                SELECT COUNT(*) AS total FROM reports
                WHERE metadata_review = 1 OR published_on IS NULL OR date_source IS NULL
            """,
            items_sql="""
                SELECT r.id AS report_id, r.raw_article_id, r.institution, r.title,
                       r.published_on, r.date_source, r.metadata_review,
                       LOWER(HEX(r.report_group_key)) AS report_group_key,
                       a.relative_path, c.file_format, c.byte_size,
                       (SELECT COUNT(*) FROM opinions o WHERE o.report_id = r.id)
                           AS opinion_count
                FROM reports AS r
                JOIN raw_articles AS a ON a.id = r.raw_article_id
                JOIN raw_contents AS c ON c.content_hash = r.content_hash
                WHERE r.metadata_review = 1 OR r.published_on IS NULL OR r.date_source IS NULL
                ORDER BY r.metadata_review DESC, (r.published_on IS NULL) DESC, r.id DESC
                LIMIT %s OFFSET %s
            """,
        ),
        "opinion_review": QueueSpec(
            count_sql="""
                SELECT COUNT(*) AS total FROM opinions
                WHERE review_state IN ('review', 'unresolved')
            """,
            items_sql="""
                SELECT o.id AS opinion_id, o.report_id, o.product_id, o.contract_key,
                       o.period_key, o.period_text, o.period_definition, o.direction,
                       o.source, o.statement_type, o.review_state, o.reason_code,
                       o.sort_day, r.institution, r.title, r.published_on,
                       r.raw_article_id,
                       (SELECT COUNT(*) FROM opinion_evidence e WHERE e.opinion_id = o.id)
                           AS evidence_count
                FROM opinions AS o
                JOIN reports AS r ON r.id = o.report_id
                WHERE o.review_state IN ('review', 'unresolved')
                ORDER BY o.sort_day DESC, o.id DESC
                LIMIT %s OFFSET %s
            """,
        ),
        "article_format": QueueSpec(
            count_sql="""
                SELECT COUNT(*) AS total
                FROM raw_articles AS a
                JOIN raw_contents AS c ON c.content_hash = a.content_hash
                WHERE c.format_issue IS NOT NULL OR a.extension_mismatch = 1
            """,
            items_sql="""
                SELECT a.id AS article_id, a.relative_path, a.collected_on,
                       a.institution_hint, a.declared_extension, a.extension_mismatch,
                       c.file_format, c.format_issue, c.byte_size,
                       (SELECT COUNT(*) FROM reports r WHERE r.raw_article_id = a.id)
                           AS report_count
                FROM raw_articles AS a
                JOIN raw_contents AS c ON c.content_hash = a.content_hash
                WHERE c.format_issue IS NOT NULL OR a.extension_mismatch = 1
                ORDER BY a.id DESC
                LIMIT %s OFFSET %s
            """,
        ),
        "failed_attempts": QueueSpec(
            count_sql="""
                SELECT COUNT(*) AS total
                FROM analysis_attempts AS t
                WHERE t.status IN ('failed', 'stale')
                  AND t.id = (
                      SELECT MAX(t2.id) FROM analysis_attempts AS t2
                      WHERE t2.article_id = t.article_id
                  )
            """,
            items_sql="""
                SELECT t.id AS attempt_id, t.article_id, t.status, t.error_code,
                       t.started_at, t.finished_at, a.relative_path,
                       c.file_format, c.format_issue
                FROM analysis_attempts AS t
                JOIN raw_articles AS a ON a.id = t.article_id
                JOIN raw_contents AS c ON c.content_hash = a.content_hash
                WHERE t.status IN ('failed', 'stale')
                  AND t.id = (
                      SELECT MAX(t2.id) FROM analysis_attempts AS t2
                      WHERE t2.article_id = t.article_id
                  )
                ORDER BY t.id DESC
                LIMIT %s OFFSET %s
            """,
        ),
        "stale_evidence": QueueSpec(
            count_sql="""
                SELECT COUNT(*) AS total
                FROM opinion_evidence AS e
                JOIN raw_articles AS a ON a.id = e.raw_article_id
                WHERE e.content_hash <> a.content_hash
            """,
            items_sql="""
                SELECT e.id AS evidence_id, e.opinion_id, e.kind, e.quote,
                       e.raw_article_id,
                       LOWER(HEX(e.content_hash)) AS content_hash,
                       LOWER(HEX(a.content_hash)) AS current_hash,
                       a.relative_path, c.file_format,
                       o.report_id, o.product_id, o.period_key, o.direction,
                       r.institution, r.published_on
                FROM opinion_evidence AS e
                JOIN raw_articles AS a ON a.id = e.raw_article_id
                JOIN raw_contents AS c ON c.content_hash = e.content_hash
                JOIN opinions AS o ON o.id = e.opinion_id
                JOIN reports AS r ON r.id = o.report_id
                WHERE e.content_hash <> a.content_hash
                ORDER BY e.id DESC
                LIMIT %s OFFSET %s
            """,
        ),
    }


def _store_module() -> Any:
    """延迟导入 ``backend.store``。

    ``store.py`` 在模块级导入 MySQL 驱动，延迟导入才能让未装驱动的环境继续
    运行本模块的纯逻辑与测试。

    :return: ``backend.store`` 模块。
    """
    from backend import store

    return store


def _extension_mismatch(extension: str, file_format: str) -> bool:
    """判断识别格式与声明扩展名是否不一致。

    :param extension: 归一后不含点的扩展名。
    :param file_format: 识别出的格式。
    :return: 不一致时为 ``True``；未知格式不算不一致。
    """
    expected = "html" if extension == "htm" else extension
    return file_format != "unknown" and file_format != expected


def _text_or_none(value: Any, *, limit: int, field: str) -> str | None:
    """把提交值整理成受长度限制的纯文本。

    :param value: 提交值，``None`` 表示清空。
    :param limit: 最大字符数。
    :param field: 字段名，用于错误信息。
    :return: 去首尾空白后的文本，空串折算为 ``None``。
    :raises AdminValidationError: 类型非法、含控制字符或超长。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise AdminValidationError(f"{field} 必须是字符串")
    if _CONTROL_CHARS.search(value):
        raise AdminValidationError(f"{field} 含有控制字符")
    text = value.strip()
    if not text:
        return None
    if len(text) > limit:
        raise AdminValidationError(f"{field} 不能超过 {limit} 个字符")
    return text


def _choice(value: Any, options: Iterable[str], *, field: str) -> str:
    """校验枚举取值。

    :param value: 提交值。
    :param options: 允许的取值。
    :param field: 字段名。
    :return: 原值。
    :raises AdminValidationError: 不在允许集合内。
    """
    allowed = tuple(options)
    if value not in allowed:
        raise AdminValidationError(
            f"{field} 只能是 {'、'.join(allowed)} 之一"
        )
    return str(value)


def _page_bounds(
    page: int | None, page_size: int | None, settings: Settings
) -> tuple[int, int]:
    """归一页码与页大小。

    :param page: 页码，从 1 开始。
    :param page_size: 每页条数。
    :param settings: 运行配置，提供默认值与上限。
    :return: ``(页码, 页大小)``。
    :raises AdminValidationError: 页码或页大小不是正整数。
    """
    try:
        current = 1 if page is None else int(page)
        size = settings.admin.page_size if page_size is None else int(page_size)
    except (TypeError, ValueError) as error:
        raise AdminValidationError("页码与每页条数必须是整数") from error
    if current < 1:
        raise AdminValidationError("页码必须从 1 开始")
    if current > 100_000:
        raise AdminValidationError("页码过大")
    if size < 1:
        raise AdminValidationError("每页条数必须大于 0")
    return current, min(size, settings.admin.max_page_size)


def _json_text(value: Any) -> str | None:
    """把任意结构编码成可写入 JSON 列的文本。

    :param value: 待编码对象。
    :return: JSON 文本；``None`` 原样返回。
    """
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _iso(value: Any) -> Any:
    """把日期、时间转成 ISO 文本，其余值原样返回。

    :param value: 数据库列值。
    :return: 字符串或原值。
    """
    if isinstance(value, datetime.datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


def _row(row: dict[str, Any]) -> dict[str, Any]:
    """把一行字典里的日期、JSON 与布尔列整理成 JSON 友好结构。

    :param row: 数据库行。
    :return: 新字典。
    """
    result: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, (bytes, bytearray)):
            result[key] = bytes(value).hex()
        elif isinstance(value, (datetime.date, datetime.datetime)):
            result[key] = _iso(value)
        else:
            result[key] = value
    for key in (
        "location",
        "attachment_chain",
        "input_parts",
        "conditions",
        "before_json",
        "after_json",
    ):
        if key in result:
            result[key] = _json_value(result[key])
    for key in ("metadata_review", "extension_mismatch", "is_current_version"):
        if key in result and result[key] is not None:
            result[key] = bool(int(result[key]))
    return result


# --------------------------------------------------------------------------- #
# 录入：路径归一、字节入库
# --------------------------------------------------------------------------- #


def normalize_relative_path(raw: str, *, fallback_suffix: str = "") -> str:
    """校验并归一上传文件的相对路径。

    拒绝绝对路径、盘符、UNC、``..`` 越界、控制字符与不支持的扩展名，反斜杠统一
    转成正斜杠，保证入库的 ``relative_path`` 不受操作系统影响。

    :param raw: 调用方提交的路径。
    :param fallback_suffix: 路径缺少扩展名时补上的扩展名（含点号）。
    :return: POSIX 风格相对路径。
    :raises AdminValidationError: 路径非法或扩展名不受支持。
    """
    if not isinstance(raw, str):
        raise AdminValidationError("相对路径必须是字符串")
    text = unicodedata.normalize("NFKC", raw).strip().replace("\\", "/")
    if not text:
        raise AdminValidationError("相对路径不能为空")
    if _CONTROL_CHARS.search(text):
        raise AdminValidationError("相对路径含有控制字符")
    if len(text) > MAX_RELATIVE_PATH:
        raise AdminValidationError(f"相对路径不能超过 {MAX_RELATIVE_PATH} 个字符")
    if text.startswith("/") or text.startswith("//"):
        raise AdminValidationError("相对路径不能是绝对路径")
    if re.match(r"^[A-Za-z]:", text):
        raise AdminValidationError("相对路径不能包含盘符")
    parts: list[str] = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise AdminValidationError("相对路径不能包含 ..")
        if segment != segment.strip() or segment.endswith("."):
            raise AdminValidationError("路径片段不能以空格或点结尾")
        if segment.split(".")[0].lower() in _WINDOWS_RESERVED:
            raise AdminValidationError("路径片段是系统保留名")
        parts.append(segment)
    if not parts:
        raise AdminValidationError("相对路径不能为空")
    normalized = "/".join(parts)
    suffix = PurePosixPath(normalized).suffix
    if not suffix and fallback_suffix:
        suffix = fallback_suffix
        normalized = f"{normalized}{suffix}"
    if suffix.lower() not in UPLOAD_SUFFIXES:
        raise AdminValidationError(
            f"只接受 {'、'.join(UPLOAD_SUFFIXES)} 结尾的文件"
        )
    return normalized


def _safe_stem(value: str) -> str:
    """把文件名主干压成可安全入库的片段。

    :param value: 原始主干。
    :return: 只含中英文、数字、点、下划线与短横线的主干。
    """
    text = unicodedata.normalize("NFKC", value).strip()
    text = _UNSAFE_STEM.sub("-", text)
    text = re.sub(r"[-_]{2,}", "-", text).strip(" .-_")
    if not text:
        return ""
    if len(text) > 100:
        text = text[:100].rstrip(" .-_")
    if text.split(".")[0].lower() in _WINDOWS_RESERVED:
        text = f"file-{text}"
    return text


def upload_relative_path(
    *,
    filename: str,
    content: bytes,
    collected_on: datetime.date | None = None,
    today: datetime.date | None = None,
) -> str:
    """为未指定路径的上传生成唯一相对路径。

    路径形如 ``uploads/20240301/宝城期货_210703-3f9a1b2c.pdf``：日期目录让
    ``store._path_metadata`` 能推出采集日，内容指纹后缀保证同名不同内容不会互相
    覆盖（同内容重复上传则天然命中 ``skipped``）。

    :param filename: 上传文件名。
    :param content: 文件字节，用于取指纹后缀。
    :param collected_on: 采集日期，缺省取 ``today`` 或当天。
    :param today: 注入的当天日期，测试用。
    :return: 归一后的相对路径。
    :raises AdminValidationError: 扩展名不受支持。
    """
    raw_name = unicodedata.normalize("NFKC", filename or "").replace("\\", "/")
    suffix = PurePosixPath(raw_name).suffix.lower()
    if suffix not in UPLOAD_SUFFIXES:
        raise AdminValidationError(
            f"只接受 {'、'.join(UPLOAD_SUFFIXES)} 结尾的文件"
        )
    day = collected_on or today or datetime.date.today()
    stem = _safe_stem(PurePosixPath(raw_name).stem) or "upload"
    digest = hashlib.sha256(content).hexdigest()[:8]
    return f"uploads/{day:%Y%m%d}/{stem}-{digest}{suffix}"


def source_from_bytes(relative_path: str, content: bytes) -> Any:
    """把上传字节包装成 ``store.SourceFile``。

    与 ``store.read_file`` 保持同一口径：整篇 SHA-256 作为内容指纹，首 8192 字节
    识别格式，扩展名不一致单独标记。

    :param relative_path: 归一后的相对路径。
    :param content: 文件字节。
    :return: ``store.SourceFile`` 实例。
    """
    store = _store_module()
    digest = hashlib.sha256(content)
    file_format, format_issue = store.detect_format(content[:8192])
    extension = PurePosixPath(relative_path).suffix.lower().removeprefix(".")
    return store.SourceFile(
        relative_path=relative_path,
        path_key=hashlib.sha256(relative_path.encode("utf-8")).digest(),
        content_hash=digest.digest(),
        content=content,
        file_format=file_format,
        format_issue=format_issue,
        declared_extension=extension,
        extension_mismatch=_extension_mismatch(extension, file_format),
    )


def ingest_upload(
    *,
    filename: str,
    content: bytes,
    relative_path: str | None = None,
    institution: str | None = None,
    collected_on: datetime.date | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """登记一份上传原文。

    :param filename: 上传文件名，用于判断扩展名。
    :param content: 文件字节。
    :param relative_path: 指定相对路径；同名再次上传会登记为新版本。
    :param institution: 机构名，写入 ``raw_articles.institution_hint``。
    :param collected_on: 采集日期，写入 ``raw_articles.collected_on``。
    :param settings: 运行配置。
    :return: 含文章 ID、动作、指纹、格式的字典。
    :raises AdminValidationError: 文件为空、超限、格式无法识别或路径非法。
    """
    active_settings = settings or get_settings()
    if not content:
        raise AdminValidationError("文件为空")
    if len(content) > active_settings.admin.max_upload_bytes:
        raise QueryLimitError("上传文件超过大小上限", code="source_too_large")

    name = (filename or "").strip() or "upload"
    if relative_path:
        path = normalize_relative_path(
            relative_path, fallback_suffix=PurePosixPath(name).suffix
        )
    else:
        path = upload_relative_path(filename=name, content=content, collected_on=collected_on)

    source = source_from_bytes(path, content)
    if source.file_format not in SUPPORTED_FORMATS:
        raise AdminValidationError(
            f"无法识别文件格式（{source.format_issue or 'unknown_signature'}），"
            "只接受 PDF、HTML、PNG",
            code="unsupported_format",
        )

    store = _store_module()
    clean_institution = _text_or_none(institution, limit=MAX_INSTITUTION, field="机构名")
    with open_connection(active_settings) as connection:
        article_id, status = store.store_source(connection, source)
        if clean_institution or collected_on:
            cursor = connection.cursor(prepared=True)
            try:
                cursor.execute(
                    """
                    UPDATE raw_articles
                    SET institution_hint = COALESCE(%s, institution_hint),
                        collected_on = COALESCE(%s, collected_on)
                    WHERE id = %s
                    """,
                    (clean_institution, collected_on, article_id),
                )
                connection.commit()
            finally:
                cursor.close()

    return {
        "article_id": int(article_id),
        "status": status,
        "relative_path": source.relative_path,
        "content_hash": source.content_hash.hex(),
        "format": source.file_format,
        "format_issue": source.format_issue,
        "byte_size": len(content),
        "extension_mismatch": source.extension_mismatch,
        "institution_hint": clean_institution,
        "collected_on": _iso(collected_on),
    }


# --------------------------------------------------------------------------- #
# 审计
# --------------------------------------------------------------------------- #


def record_audit(
    *,
    action: str,
    target_kind: str,
    target_id: int | None,
    reviewer: str,
    before: Any = None,
    after: Any = None,
    settings: Settings | None = None,
) -> None:
    """记录一条管理员改动。

    审计表缺失（未执行 003 迁移）或写入失败时只记警告，不影响已提交的业务改动。

    :param action: 动作名，例如 ``update_report_metadata``。
    :param target_kind: 目标类型，例如 ``report``。
    :param target_id: 目标 ID。
    :param reviewer: 操作人标识。
    :param before: 改动前快照。
    :param after: 改动后快照。
    :param settings: 运行配置。
    """
    active_settings = settings or get_settings()
    try:
        with open_connection(active_settings) as connection:
            cursor = connection.cursor()
            try:
                cursor.execute(
                    """
                    INSERT INTO admin_audit_log
                        (action, target_kind, target_id, reviewer, before_json, after_json)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        action,
                        target_kind,
                        target_id,
                        reviewer,
                        _json_text(before),
                        _json_text(after),
                    ),
                )
                connection.commit()
            finally:
                cursor.close()
    except Exception as error:  # noqa: BLE001 - 审计失败不影响业务改动
        if getattr(error, "errno", None) == 1146:
            LOGGER.warning(
                "审计表不存在，已跳过审计写入；请执行 backend/database/003_admin_audit.sql"
            )
        else:
            LOGGER.warning("写审计日志失败：%s", error)


# --------------------------------------------------------------------------- #
# 概览与队列
# --------------------------------------------------------------------------- #


def summary(*, settings: Settings | None = None) -> dict[str, Any]:
    """返回管理页概览所需的计数。

    :param settings: 运行配置。
    :return: 含原文、报告、观点、证据、失败分析与各队列计数的字典。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT (SELECT COUNT(*) FROM raw_articles) AS articles,
                       (SELECT COUNT(*) FROM raw_contents) AS contents,
                       (SELECT COUNT(*) FROM reports) AS reports,
                       (SELECT COUNT(*) FROM opinions) AS opinions,
                       (SELECT COUNT(*) FROM opinion_evidence) AS evidence,
                       (SELECT COUNT(*) FROM raw_article_versions) AS versions
                """
            )
            totals = _row(cursor.fetchone() or {})
            queues: dict[str, int] = {}
            for kind, spec in _queue_specs().items():
                cursor.execute(spec.count_sql)
                queues[kind] = int((cursor.fetchone() or {}).get("total") or 0)
        finally:
            cursor.close()
    return {"totals": totals, "queues": queues}


def list_review_queue(
    kind: str,
    *,
    page: int | None = None,
    page_size: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """分页取一类待清洗记录。

    :param kind: 队列名，取值见 :data:`QUEUE_KINDS`。
    :param page: 页码，从 1 开始。
    :param page_size: 每页条数。
    :param settings: 运行配置。
    :return: ``{"kind", "items", "total", "page", "page_size", "pages"}``。
    :raises AdminValidationError: 队列名非法。
    """
    specs = _queue_specs()
    if kind not in specs:
        raise AdminValidationError(
            f"未知队列 {kind}，可选：{'、'.join(QUEUE_KINDS)}", code="unknown_queue"
        )
    active_settings = settings or get_settings()
    current, size = _page_bounds(page, page_size, active_settings)
    spec = specs[kind]
    offset = (current - 1) * size
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(spec.count_sql)
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(spec.items_sql, (size, offset))
            items = [_row(row) for row in cursor.fetchall()]
        finally:
            cursor.close()
    pages = (total + size - 1) // size if total else 0
    return {
        "kind": kind,
        "items": items,
        "total": total,
        "page": current,
        "page_size": size,
        "pages": pages,
    }


def list_articles(
    *,
    query: str | None = None,
    file_format: str | None = None,
    issue_only: bool = False,
    page: int | None = None,
    page_size: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """分页列出原文，供「原文库」核对完整源文件。

    :param query: 相对路径片段，按 ``LIKE`` 匹配。
    :param file_format: 限定格式。
    :param issue_only: 只看格式问题或扩展名不一致的记录。
    :param page: 页码。
    :param page_size: 每页条数。
    :param settings: 运行配置。
    :return: 与 :func:`list_review_queue` 相同的分页结构。
    :raises AdminValidationError: 格式或路径片段非法。
    """
    active_settings = settings or get_settings()
    current, size = _page_bounds(page, page_size, active_settings)
    conditions: list[str] = []
    parameters: list[Any] = []
    if query:
        text = _text_or_none(query, limit=200, field="查询关键字")
        if text:
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append("a.relative_path LIKE %s")
            parameters.append(f"%{escaped}%")
    if file_format:
        conditions.append("c.file_format = %s")
        parameters.append(_choice(file_format, SUPPORTED_FORMATS, field="格式"))
    if issue_only:
        conditions.append("(c.format_issue IS NOT NULL OR a.extension_mismatch = 1)")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    base = f"""
        FROM raw_articles AS a
        JOIN raw_contents AS c ON c.content_hash = a.content_hash
        {where}
    """
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(f"SELECT COUNT(*) AS total {base}", tuple(parameters))
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                f"""
                SELECT a.id AS article_id, a.relative_path, a.collected_on,
                       a.institution_hint, a.declared_extension, a.extension_mismatch,
                       c.file_format, c.format_issue, c.byte_size,
                       (SELECT COUNT(*) FROM reports r WHERE r.raw_article_id = a.id)
                           AS report_count
                {base}
                ORDER BY a.id DESC
                LIMIT %s OFFSET %s
                """,
                tuple(parameters) + (size, (current - 1) * size),
            )
            items = [_row(row) for row in cursor.fetchall()]
        finally:
            cursor.close()
    pages = (total + size - 1) // size if total else 0
    return {
        "items": items,
        "total": total,
        "page": current,
        "page_size": size,
        "pages": pages,
    }


def list_audit(
    *, limit: int | None = None, settings: Settings | None = None
) -> dict[str, Any]:
    """列出最近的管理员操作。

    :param limit: 最多条数，默认取配置。
    :param settings: 运行配置。
    :return: ``{"items": [...], "table_ready": bool}``。
    """
    active_settings = settings or get_settings()
    count = min(limit or active_settings.admin.audit_limit, 1000)
    try:
        with open_connection(active_settings, autocommit=True) as connection:
            cursor = connection.cursor(dictionary=True)
            try:
                cursor.execute(
                    """
                    SELECT id, action, target_kind, target_id, reviewer,
                           before_json, after_json, created_at
                    FROM admin_audit_log
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (count,),
                )
                items = [_row(row) for row in cursor.fetchall()]
            finally:
                cursor.close()
    except Exception as error:  # noqa: BLE001 - 未迁移时页面提示执行 003
        if getattr(error, "errno", None) == 1146:
            return {"items": [], "table_ready": False}
        raise
    return {"items": items, "table_ready": True}


# --------------------------------------------------------------------------- #
# 报告与观点
# --------------------------------------------------------------------------- #


def get_report_detail(
    report_id: int, *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """读取一份报告及其观点、证据与最近分析记录。

    :param report_id: 报告 ID。
    :param settings: 运行配置。
    :return: ``{"report", "opinions", "attempts"}``；不存在时为 ``None``。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT r.id AS report_id, r.raw_article_id, r.institution, r.title,
                       r.published_on, r.date_source, r.analyzer_version,
                       r.metadata_review, r.committed_attempt_id, r.input_parts,
                       LOWER(HEX(r.content_hash)) AS content_hash,
                       LOWER(HEX(r.report_group_key)) AS report_group_key,
                       a.relative_path, a.collected_on, a.institution_hint,
                       c.file_format, c.byte_size, c.format_issue,
                       a.extension_mismatch
                FROM reports AS r
                JOIN raw_articles AS a ON a.id = r.raw_article_id
                JOIN raw_contents AS c ON c.content_hash = r.content_hash
                WHERE r.id = %s
                """,
                (report_id,),
            )
            report_row = cursor.fetchone()
            if report_row is None:
                return None
            cursor.execute(
                """
                SELECT o.id AS opinion_id, o.report_id, o.product_id, o.contract_key,
                       o.period_key, o.period_text, o.period_definition, o.direction,
                       o.source, o.statement_type, o.review_state, o.reason_code,
                       o.outlook_text, o.conditions, o.inference_reason, o.sort_day
                FROM opinions AS o
                WHERE o.report_id = %s
                ORDER BY o.sort_day, o.id
                """,
                (report_id,),
            )
            opinion_rows = cursor.fetchall()
            opinion_ids = [int(row["opinion_id"]) for row in opinion_rows]
            evidence_by_opinion: dict[int, list[dict[str, Any]]] = {
                opinion_id: [] for opinion_id in opinion_ids
            }
            if opinion_ids:
                placeholders = ", ".join(["%s"] * len(opinion_ids))
                cursor.execute(
                    f"""
                    SELECT e.id AS evidence_id, e.opinion_id, e.kind, e.rule_id,
                           e.grade, e.quote, e.block_id, e.raw_article_id,
                           LOWER(HEX(e.content_hash)) AS content_hash, e.location,
                           e.attachment_chain, e.contract,
                           a.relative_path, c.file_format,
                           (e.content_hash = a.content_hash) AS is_current_version
                    FROM opinion_evidence AS e
                    JOIN raw_articles AS a ON a.id = e.raw_article_id
                    JOIN raw_contents AS c ON c.content_hash = e.content_hash
                    WHERE e.opinion_id IN ({placeholders})
                    ORDER BY e.id
                    """,
                    tuple(opinion_ids),
                )
                for row in cursor.fetchall():
                    evidence_by_opinion[int(row["opinion_id"])].append(_row(row))
            cursor.execute(
                """
                SELECT id AS attempt_id, status, error_code, started_at,
                       finished_at, result_count
                FROM analysis_attempts
                WHERE article_id = %s
                ORDER BY id DESC
                LIMIT 5
                """,
                (int(report_row["raw_article_id"]),),
            )
            attempts = [_row(row) for row in cursor.fetchall()]
        finally:
            cursor.close()

    opinions = []
    for row in opinion_rows:
        item = _row(row)
        item["evidence"] = evidence_by_opinion.get(int(row["opinion_id"]), [])
        opinions.append(item)
    return {"report": _row(report_row), "opinions": opinions, "attempts": attempts}


def update_report_metadata(
    report_id: int,
    *,
    institution: Any = _UNSET,
    title: Any = _UNSET,
    published_on: Any = _UNSET,
    date_source: Any = _UNSET,
    metadata_review: Any = _UNSET,
    reviewer: str = "admin",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """修正报告元数据，并同步观点的排序日。

    发布日期变化时同一事务内把该报告全部观点的 ``sort_day`` 改成新日期，否则
    趋势图仍按旧日期统计。任一元数据字段变化都会重算 ``report_group_key``，
    保证「同机构同标题同日」去重口径不因人工修正而失真。

    :param report_id: 报告 ID。
    :param institution: 机构名；传 ``None`` 表示清空。
    :param title: 标题。
    :param published_on: 发布日期。
    :param date_source: 日期来源，取值见 :data:`DATE_SOURCES`。
    :param metadata_review: 是否仍需复核。
    :param reviewer: 操作人。
    :param settings: 运行配置。
    :return: 修正后的报告摘要。
    :raises ArticleNotFoundError: 报告不存在。
    :raises AdminValidationError: 字段非法或日期来源与日期矛盾。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            connection.start_transaction()
            cursor.execute(
                """
                SELECT id, raw_article_id, institution, title, published_on,
                       date_source, metadata_review,
                       LOWER(HEX(report_group_key)) AS report_group_key
                FROM reports WHERE id = %s FOR UPDATE
                """,
                (report_id,),
            )
            current = cursor.fetchone()
            if current is None:
                raise ArticleNotFoundError(f"报告不存在：{report_id}")

            new_institution = (
                current["institution"]
                if institution is _UNSET
                else _text_or_none(institution, limit=MAX_INSTITUTION, field="机构名")
            )
            new_title = (
                current["title"]
                if title is _UNSET
                else _text_or_none(title, limit=MAX_TITLE, field="标题")
            )
            new_date = current["published_on"] if published_on is _UNSET else published_on
            if new_date is not None and not isinstance(new_date, datetime.date):
                raise AdminValidationError("发布日期必须是 YYYY-MM-DD")
            new_source = current["date_source"] if date_source is _UNSET else date_source
            if new_source is not None:
                new_source = _choice(new_source, DATE_SOURCES, field="日期来源")
            if new_date is None:
                if new_source not in (None, "manual"):
                    raise AdminValidationError(
                        "没有发布日期时，日期来源只能是 manual 或留空"
                    )
            elif new_source is None:
                new_source = "manual"
            new_review = (
                bool(current["metadata_review"])
                if metadata_review is _UNSET
                else bool(metadata_review)
            )

            before = _row(current)
            group_key = compute_report_group_key(
                new_institution, new_date, new_title, int(current["raw_article_id"])
            )
            cursor.execute(
                """
                UPDATE reports
                SET institution = %s, title = %s, published_on = %s,
                    date_source = %s, report_group_key = %s, metadata_review = %s
                WHERE id = %s
                """,
                (
                    new_institution,
                    new_title,
                    new_date,
                    new_source,
                    group_key,
                    new_review,
                    report_id,
                ),
            )
            if new_date != current["published_on"]:
                cursor.execute(
                    "UPDATE opinions SET sort_day = %s WHERE report_id = %s",
                    (new_date or UNKNOWN_SORT_DAY, report_id),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()

    after = {
        "report_id": report_id,
        "institution": new_institution,
        "title": new_title,
        "published_on": _iso(new_date),
        "date_source": new_source,
        "metadata_review": new_review,
        "report_group_key": group_key.hex(),
    }
    record_audit(
        action="update_report_metadata",
        target_kind="report",
        target_id=report_id,
        reviewer=reviewer,
        before=before,
        after=after,
        settings=active_settings,
    )
    return after


def update_opinion(
    opinion_id: int,
    *,
    direction: Any = _UNSET,
    statement_type: Any = _UNSET,
    review_state: Any = _UNSET,
    period_text: Any = _UNSET,
    period_definition: Any = _UNSET,
    outlook_text: Any = _UNSET,
    contract_key: Any = _UNSET,
    reviewer: str = "admin",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """修正一条观点的方向、陈述类型与复核状态。

    规则：

    * 方向只能取 ``bullish``／``bearish``／``range`` 或清空；
    * ``statement_type='none'`` 的观点不能有方向；
    * 无条件观点（``unconditional``）标记为 ``recognized`` 时必须同时有方向；
    * 只给方向、不给复核状态时，``unresolved`` 自动转为 ``recognized``。

    :param opinion_id: 观点 ID。
    :param direction: 方向。
    :param statement_type: 陈述类型。
    :param review_state: 复核状态。
    :param period_text: 期限原文。
    :param period_definition: 期限口径。
    :param outlook_text: 观点原文。
    :param contract_key: 合约，空串表示品种级。
    :param reviewer: 操作人。
    :param settings: 运行配置。
    :return: 修正后的观点摘要。
    :raises ArticleNotFoundError: 观点不存在。
    :raises AdminConflictError: 改动后与同报告另一条观点的业务键重复。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            connection.start_transaction()
            cursor.execute(
                """
                SELECT id, report_id, product_id, contract_key, period_key,
                       period_text, period_definition, direction, source,
                       statement_type, review_state, reason_code, outlook_text,
                       sort_day
                FROM opinions WHERE id = %s FOR UPDATE
                """,
                (opinion_id,),
            )
            current = cursor.fetchone()
            if current is None:
                raise ArticleNotFoundError(f"观点不存在：{opinion_id}")

            new_direction = current["direction"] if direction is _UNSET else direction
            if new_direction is not None:
                new_direction = _choice(new_direction, DIRECTIONS, field="方向")
            new_statement = (
                current["statement_type"]
                if statement_type is _UNSET
                else _choice(statement_type, STATEMENT_TYPES, field="陈述类型")
            )
            new_state = (
                current["review_state"]
                if review_state is _UNSET
                else _choice(review_state, REVIEW_STATES, field="复核状态")
            )
            new_period_text = (
                current["period_text"]
                if period_text is _UNSET
                else _text_or_none(period_text, limit=MAX_PERIOD_TEXT, field="期限原文")
            )
            new_definition = (
                current["period_definition"]
                if period_definition is _UNSET
                else _text_or_none(
                    period_definition, limit=MAX_PERIOD_DEFINITION, field="期限口径"
                )
            )
            new_outlook = (
                current["outlook_text"]
                if outlook_text is _UNSET
                else _text_or_none(outlook_text, limit=MAX_OUTLOOK_TEXT, field="观点原文")
            )
            new_contract = (
                current["contract_key"]
                if contract_key is _UNSET
                else (_text_or_none(contract_key, limit=MAX_CONTRACT, field="合约") or "").upper()
            )

            if new_statement == "none" and new_direction is not None:
                raise AdminValidationError("陈述类型为 none 的观点不能设置方向")
            if new_statement == "unconditional" and new_state == "recognized" and new_direction is None:
                raise AdminValidationError(
                    "无条件观点标记为 recognized 时必须给出方向"
                )
            if direction is not _UNSET and review_state is _UNSET and new_direction is not None:
                if new_state == "unresolved":
                    new_state = "recognized"

            before = _row(current)
            cursor.execute(
                """
                UPDATE opinions
                SET direction = %s, statement_type = %s, review_state = %s,
                    period_text = %s, period_definition = %s, outlook_text = %s,
                    contract_key = %s
                WHERE id = %s
                """,
                (
                    new_direction,
                    new_statement,
                    new_state,
                    new_period_text,
                    new_definition,
                    new_outlook,
                    new_contract,
                    opinion_id,
                ),
            )
            connection.commit()
        except Exception as error:
            connection.rollback()
            if getattr(error, "errno", None) == 1062:
                raise AdminConflictError(
                    "同一报告下已存在相同品种、合约与周期的观点"
                ) from error
            raise
        finally:
            cursor.close()

    after = {
        "opinion_id": opinion_id,
        "report_id": int(current["report_id"]),
        "product_id": current["product_id"],
        "contract_key": new_contract,
        "period_key": current["period_key"],
        "direction": new_direction,
        "statement_type": new_statement,
        "review_state": new_state,
        "period_text": new_period_text,
        "period_definition": new_definition,
        "outlook_text": new_outlook,
    }
    record_audit(
        action="update_opinion",
        target_kind="opinion",
        target_id=opinion_id,
        reviewer=reviewer,
        before=before,
        after=after,
        settings=active_settings,
    )
    return after


def delete_opinion(
    opinion_id: int, *, reviewer: str = "admin", settings: Settings | None = None
) -> dict[str, Any]:
    """删除一条误抽观点，证据随外键级联删除。

    :param opinion_id: 观点 ID。
    :param reviewer: 操作人。
    :param settings: 运行配置。
    :return: 被删除观点的快照。
    :raises ArticleNotFoundError: 观点不存在。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            connection.start_transaction()
            cursor.execute(
                """
                SELECT id, report_id, product_id, contract_key, period_key,
                       period_text, direction, statement_type, review_state,
                       outlook_text, sort_day
                FROM opinions WHERE id = %s FOR UPDATE
                """,
                (opinion_id,),
            )
            current = cursor.fetchone()
            if current is None:
                raise ArticleNotFoundError(f"观点不存在：{opinion_id}")
            cursor.execute("DELETE FROM opinions WHERE id = %s", (opinion_id,))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()

    snapshot = _row(current)
    record_audit(
        action="delete_opinion",
        target_kind="opinion",
        target_id=opinion_id,
        reviewer=reviewer,
        before=snapshot,
        after=None,
        settings=active_settings,
    )
    return snapshot


# --------------------------------------------------------------------------- #
# 证据与完整源文件
# --------------------------------------------------------------------------- #


def _source_limit(settings: Settings) -> int:
    """返回管理端下载源文件的大小上限。

    :param settings: 运行配置。
    :return: 字节数，取查询上限与上传上限中的较大者。
    """
    return max(settings.api_max_source_bytes, settings.admin.max_upload_bytes)


def _read_source_row(
    cursor: Any, *, content_hash: str, settings: Settings
) -> dict[str, Any]:
    """按指纹读取完整源文件字节，先校验大小再取 BLOB。

    :param cursor: 字典游标。
    :param content_hash: 64 位十六进制指纹。
    :param settings: 运行配置。
    :return: ``{"content", "byte_size"}``。
    :raises QueryLimitError: 超过下载上限。
    :raises ArticleNotFoundError: 原文版本不可读。
    """
    limit = _source_limit(settings)
    cursor.execute(
        """
        SELECT byte_size, file_format FROM raw_contents
        WHERE content_hash = UNHEX(%s)
        """,
        (content_hash,),
    )
    row = cursor.fetchone()
    if row is None:
        raise ArticleNotFoundError("证据原文不可读取")
    if int(row["byte_size"]) > limit:
        raise QueryLimitError("源文件超过下载大小上限", code="source_too_large")
    cursor.execute(
        """
        SELECT content FROM raw_contents
        WHERE content_hash = UNHEX(%s) AND OCTET_LENGTH(content) <= %s
        """,
        (content_hash, limit),
    )
    blob = cursor.fetchone()
    if blob is None:
        raise ArticleNotFoundError("证据原文不可读取")
    return {"content": bytes(blob["content"]), "byte_size": int(row["byte_size"])}


def _file_payload(
    *,
    content: bytes,
    file_format: str,
    relative_path: str,
    content_hash: str,
    byte_size: int,
    current_hash: str | None,
    settings: Settings,
) -> dict[str, Any]:
    """组装完整源文件的响应数据。

    :param content: 文件字节。
    :param file_format: 识别格式。
    :param relative_path: 规范相对路径。
    :param content_hash: 该版本指纹。
    :param byte_size: 字节数。
    :param current_hash: 文章当前版本指纹，``None`` 表示不适用。
    :param settings: 运行配置。
    :return: 供路由层写响应头与响应体的字典。
    """
    filename = PurePosixPath(relative_path).name or f"source.{file_format}"
    return {
        "content": content,
        "byte_size": byte_size,
        "format": file_format,
        "media_type": MEDIA_TYPES.get(file_format, "application/octet-stream"),
        "filename": filename,
        "relative_path": relative_path,
        "content_hash": content_hash,
        "current_hash": current_hash,
        "is_current_version": current_hash is None or current_hash == content_hash,
        "size_limit": _source_limit(settings),
    }


def get_article(
    article_id: int, *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """读取一篇原文的元数据（不含正文），供查看器判断格式与版本。

    :param article_id: 文章 ID。
    :param settings: 运行配置。
    :return: 文章摘要；不存在时为 ``None``。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT a.id AS article_id, a.relative_path, a.collected_on,
                       a.institution_hint, a.collect_code, a.collect_part,
                       a.declared_extension, a.extension_mismatch,
                       LOWER(HEX(a.content_hash)) AS content_hash,
                       c.file_format, c.byte_size, c.format_issue,
                       (SELECT COUNT(*) FROM reports r WHERE r.raw_article_id = a.id)
                           AS report_count,
                       (SELECT MAX(r.id) FROM reports r WHERE r.raw_article_id = a.id)
                           AS report_id
                FROM raw_articles AS a
                JOIN raw_contents AS c ON c.content_hash = a.content_hash
                WHERE a.id = %s
                """,
                (article_id,),
            )
            row = cursor.fetchone()
        finally:
            cursor.close()
    if row is None:
        return None
    detail = _row(row)
    detail["filename"] = PurePosixPath(str(detail["relative_path"])).name
    return detail


def delete_article(
    article_id: int, *, reviewer: str = "admin", settings: Settings | None = None
) -> dict[str, Any]:
    """删除一篇未被引用的原文及其版本记录。

    上传错了文件时用它清理。为保护证据链，只要还有报告或证据引用这篇文章（含历史
    版本）就拒绝删除并返回 409。``raw_contents`` 不删：内容可能被其它路径共享。

    :param article_id: 文章 ID。
    :param reviewer: 操作人。
    :param settings: 运行配置。
    :return: 被删除文章的摘要。
    :raises ArticleNotFoundError: 文章不存在。
    :raises AdminConflictError: 仍被报告或证据引用。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            connection.start_transaction()
            cursor.execute(
                """
                SELECT a.id, a.relative_path, LOWER(HEX(a.content_hash)) AS content_hash,
                       c.file_format, c.byte_size
                FROM raw_articles AS a
                JOIN raw_contents AS c ON c.content_hash = a.content_hash
                WHERE a.id = %s FOR UPDATE
                """,
                (article_id,),
            )
            current = cursor.fetchone()
            if current is None:
                raise ArticleNotFoundError(f"文章不存在：{article_id}")
            cursor.execute(
                "SELECT COUNT(*) AS total FROM reports WHERE raw_article_id = %s",
                (article_id,),
            )
            reports = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                "SELECT COUNT(*) AS total FROM opinion_evidence WHERE raw_article_id = %s",
                (article_id,),
            )
            evidence = int((cursor.fetchone() or {}).get("total") or 0)
            if reports or evidence:
                raise AdminConflictError(
                    f"该原文仍被 {reports} 份报告、{evidence} 条证据引用，不能删除"
                )
            cursor.execute(
                "DELETE FROM raw_article_versions WHERE article_id = %s", (article_id,)
            )
            cursor.execute("DELETE FROM raw_articles WHERE id = %s", (article_id,))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()

    snapshot = _row(current)
    record_audit(
        action="delete_article",
        target_kind="article",
        target_id=article_id,
        reviewer=reviewer,
        before=snapshot,
        after=None,
        settings=active_settings,
    )
    return snapshot


def get_evidence_detail(
    evidence_id: int, *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """读取一条证据的上下文，供清洗时对照完整源文件。

    :param evidence_id: 证据 ID。
    :param settings: 运行配置。
    :return: 含证据、观点、报告与同源文件其他证据的字典；不存在时为 ``None``。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT e.id AS evidence_id, e.opinion_id, e.kind, e.rule_id, e.grade,
                       e.quote, e.block_id, e.raw_article_id,
                       LOWER(HEX(e.content_hash)) AS content_hash, e.location,
                       e.attachment_chain, e.contract,
                       a.relative_path, a.collected_on, a.institution_hint,
                       LOWER(HEX(a.content_hash)) AS current_hash,
                       c.file_format, c.byte_size, c.format_issue,
                       o.report_id, o.product_id, o.period_key, o.direction,
                       o.statement_type, o.review_state, o.period_text,
                       r.institution, r.title, r.published_on
                FROM opinion_evidence AS e
                JOIN raw_articles AS a ON a.id = e.raw_article_id
                JOIN raw_contents AS c ON c.content_hash = e.content_hash
                JOIN opinions AS o ON o.id = e.opinion_id
                JOIN reports AS r ON r.id = o.report_id
                WHERE e.id = %s
                """,
                (evidence_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute(
                """
                SELECT e.id AS evidence_id, e.opinion_id, e.kind, e.quote,
                       LOWER(HEX(e.content_hash)) AS content_hash,
                       (e.content_hash = a.content_hash) AS is_current_version
                FROM opinion_evidence AS e
                JOIN raw_articles AS a ON a.id = e.raw_article_id
                WHERE e.raw_article_id = %s
                ORDER BY e.id
                """,
                (int(row["raw_article_id"]),),
            )
            siblings = [_row(item) for item in cursor.fetchall()]
        finally:
            cursor.close()
    detail = _row(row)
    detail["is_current_version"] = (
        detail["content_hash"] == detail["current_hash"]
    )
    detail["filename"] = PurePosixPath(str(detail["relative_path"])).name
    detail["sibling_evidence"] = siblings
    detail["sibling_count"] = len(siblings)
    detail["size_limit"] = _source_limit(active_settings)
    return detail


def resolve_evidence_file(
    evidence_id: int, *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """按证据取回**完整源文件**字节。

    与公开接口 ``/evidence/{id}/source`` 不同：HTML 证据也返回整篇原文，而不是
    只返回保存的摘录。

    :param evidence_id: 证据 ID。
    :param settings: 运行配置。
    :return: 见 :func:`_file_payload`；证据不存在时为 ``None``。
    :raises QueryLimitError: 文件超过下载上限。
    :raises ArticleNotFoundError: 原文版本不可读。
    """
    active_settings = settings or get_settings()
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT LOWER(HEX(e.content_hash)) AS content_hash,
                       a.relative_path, LOWER(HEX(a.content_hash)) AS current_hash,
                       c.file_format, c.byte_size
                FROM opinion_evidence AS e
                JOIN raw_articles AS a ON a.id = e.raw_article_id
                JOIN raw_contents AS c ON c.content_hash = e.content_hash
                WHERE e.id = %s
                """,
                (evidence_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            source = _read_source_row(
                cursor, content_hash=row["content_hash"], settings=active_settings
            )
        finally:
            cursor.close()
    return _file_payload(
        content=source["content"],
        file_format=row["file_format"],
        relative_path=str(row["relative_path"]),
        content_hash=row["content_hash"],
        byte_size=source["byte_size"],
        current_hash=row["current_hash"],
        settings=active_settings,
    )


def resolve_article_file(
    article_id: int,
    *,
    content_hash: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """按文章 ID 取回完整源文件，可指定历史版本指纹。

    :param article_id: 文章 ID。
    :param content_hash: 64 位十六进制指纹，``None`` 表示当前版本。
    :param settings: 运行配置。
    :return: 见 :func:`_file_payload`；文章不存在时为 ``None``。
    :raises QueryLimitError: 文件超过下载上限。
    :raises ArticleNotFoundError: 原文版本不可读或指纹非法。
    """
    active_settings = settings or get_settings()
    if content_hash is not None:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", content_hash):
            raise AdminValidationError("指纹必须是 64 位十六进制")
    with open_connection(active_settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            if content_hash is None:
                cursor.execute(
                    """
                    SELECT LOWER(HEX(a.content_hash)) AS content_hash,
                           a.relative_path, LOWER(HEX(a.content_hash)) AS current_hash,
                           c.file_format, c.byte_size
                    FROM raw_articles AS a
                    JOIN raw_contents AS c ON c.content_hash = a.content_hash
                    WHERE a.id = %s
                    """,
                    (article_id,),
                )
            else:
                cursor.execute(
                    """
                    SELECT LOWER(HEX(v.content_hash)) AS content_hash,
                           a.relative_path, LOWER(HEX(a.content_hash)) AS current_hash,
                           c.file_format, c.byte_size
                    FROM raw_articles AS a
                    JOIN raw_article_versions AS v ON v.article_id = a.id
                    JOIN raw_contents AS c ON c.content_hash = v.content_hash
                    WHERE a.id = %s AND v.content_hash = UNHEX(%s)
                    """,
                    (article_id, content_hash),
                )
            row = cursor.fetchone()
            if row is None:
                return None
            source = _read_source_row(
                cursor, content_hash=row["content_hash"], settings=active_settings
            )
        finally:
            cursor.close()
    return _file_payload(
        content=source["content"],
        file_format=row["file_format"],
        relative_path=str(row["relative_path"]),
        content_hash=row["content_hash"],
        byte_size=source["byte_size"],
        current_hash=row["current_hash"],
        settings=active_settings,
    )


def options(*, settings: Settings | None = None) -> dict[str, Any]:
    """返回管理页面需要的中文枚举选项。

    :param settings: 运行配置，用于回显上传大小上限。
    :return: 枚举、队列与上传限制说明。
    """
    active_settings = settings or get_settings()
    return {
        "directions": [
            {"value": "bullish", "label": "看多"},
            {"value": "bearish", "label": "看空"},
            {"value": "range", "label": "震荡"},
        ],
        "statement_types": [
            {"value": "unconditional", "label": "无条件"},
            {"value": "conditional", "label": "条件"},
            {"value": "scenario", "label": "情景"},
            {"value": "none", "label": "无明确观点"},
        ],
        "review_states": [
            {"value": "recognized", "label": "已识别"},
            {"value": "unresolved", "label": "未解决"},
            {"value": "review", "label": "待复核"},
        ],
        "date_sources": [
            {"value": "publication", "label": "正文发布时间"},
            {"value": "title", "label": "标题日期"},
            {"value": "directory", "label": "采集目录"},
            {"value": "manual", "label": "人工确认"},
        ],
        "queue_kinds": [
            {"value": "report_metadata", "label": "报告元数据待确认"},
            {"value": "opinion_review", "label": "观点待复核"},
            {"value": "article_format", "label": "原文格式异常"},
            {"value": "failed_attempts", "label": "解析失败"},
            {"value": "stale_evidence", "label": "证据来自旧版本"},
        ],
        "formats": list(SUPPORTED_FORMATS),
        "upload_suffixes": list(UPLOAD_SUFFIXES),
        "max_upload_bytes": active_settings.admin.max_upload_bytes,
        "max_files_per_request": active_settings.admin.max_files_per_request,
    }
