"""管理端读写层的单元测试：路径归一、上传校验、修正规则与完整源文件。

全部用假连接与假 ``backend.store`` 模块，不需要 MySQL 与外部命令。
"""

from __future__ import annotations

import contextlib
import datetime
import unittest
from collections import deque
from dataclasses import dataclass
from unittest.mock import patch

from backend import admin_store
from backend.config import AdminSettings, Settings
from backend.errors import (
    AdminConflictError,
    AdminValidationError,
    QueryLimitError,
)

DAY = datetime.date(2024, 3, 1)
HASH = "a" * 64


class FakeCursor:
    """按顺序返回预置结果的游标，并记录执行过的 SQL。"""

    def __init__(self, rows=(), fail=None) -> None:
        self.rows = deque(rows)
        self.fail = fail
        self.executed: list[tuple[str, object]] = []
        self.lastrowid = 1
        self.closed = False

    def execute(self, sql: str, params=None) -> None:
        self.executed.append((sql, params))
        if self.fail is not None and self.fail[0] in sql:
            raise self.fail[1]

    def fetchone(self):
        return self.rows.popleft() if self.rows else None

    def fetchall(self):
        value = self.rows.popleft() if self.rows else []
        return value

    def close(self) -> None:
        self.closed = True


class FakeConnection:
    """支持显式事务的假连接。"""

    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self, *args, **kwargs):
        return self._cursor

    def start_transaction(self, **kwargs) -> None:
        return None

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


@dataclass
class FakeSourceFile:
    relative_path: str
    path_key: bytes
    content_hash: bytes
    content: bytes
    file_format: str
    format_issue: str | None
    declared_extension: str
    extension_mismatch: bool


class FakeStoreModule:
    """替身 ``backend.store``：只实现管理端用到的三个入口。"""

    SourceFile = FakeSourceFile

    def __init__(self, file_format: str = "pdf", issue: str | None = None) -> None:
        self.file_format = file_format
        self.issue = issue
        self.stored: list[FakeSourceFile] = []

    def detect_format(self, head: bytes):
        return self.file_format, self.issue

    def store_source(self, connection, source):
        self.stored.append(source)
        return 7, "inserted"


class StoreCase(unittest.TestCase):
    """提供假连接与假 store 的公共工具。"""

    def connection(self, rows=(), fail=None):
        cursor = FakeCursor(rows, fail)
        connection = FakeConnection(cursor)

        @contextlib.contextmanager
        def fake_open_connection(*args, **kwargs):
            yield connection

        return connection, cursor, fake_open_connection

    def patch_store(self, module: FakeStoreModule):
        return patch.object(admin_store, "_store_module", return_value=module)


class NormalizePathTest(unittest.TestCase):
    def test_accepts_relative_paths(self) -> None:
        """允许常见相对路径并统一分隔符。"""
        self.assertEqual(
            admin_store.normalize_relative_path("data1\\20240301\\宝城期货_210703.PDF"),
            "data1/20240301/宝城期货_210703.PDF",
        )
        self.assertEqual(
            admin_store.normalize_relative_path("./uploads//20240301/a.html"),
            "uploads/20240301/a.html",
        )

    def test_rejects_escapes_and_absolute_paths(self) -> None:
        """拒绝绝对路径、盘符、上跳与越权片段。"""
        for value in (
            "/etc/passwd.pdf",
            "//server/share/a.pdf",
            "C:/data/a.pdf",
            "../a.pdf",
            "a/../../b.pdf",
            "",
            "a /b.pdf",
            "a/b.pdf.",
            "con.pdf",
            "a/\x00b.pdf",
        ):
            with self.subTest(value=value):
                with self.assertRaises(AdminValidationError):
                    admin_store.normalize_relative_path(value)

    def test_normalises_dots_and_spaces(self) -> None:
        """多余的空格与当前目录片段被归一，而不是报错。"""
        self.assertEqual(
            admin_store.normalize_relative_path("  data/./20240301/a.pdf  "),
            "data/20240301/a.pdf",
        )

    def test_rejects_unsupported_suffix(self) -> None:
        """只接受 pdf/html/htm/png。"""
        with self.assertRaises(AdminValidationError):
            admin_store.normalize_relative_path("a.txt")
        with self.assertRaises(AdminValidationError):
            admin_store.normalize_relative_path("data/a")

    def test_fallback_suffix_is_appended(self) -> None:
        """路径没有扩展名时补上传文件名里的扩展名。"""
        self.assertEqual(
            admin_store.normalize_relative_path("data/a", fallback_suffix=".PDF"),
            "data/a.PDF",
        )


class UploadPathTest(unittest.TestCase):
    def test_unique_path_uses_date_and_hash(self) -> None:
        """未指定路径时按日期目录 + 内容指纹生成唯一路径。"""
        path = admin_store.upload_relative_path(
            filename="宝城期货 日报.PDF",
            content=b"%PDF-1.7",
            today=DAY,
        )
        self.assertTrue(path.startswith("uploads/20240301/"))
        self.assertTrue(path.endswith(".pdf"))
        self.assertIn("-", path)
        # 同内容重复上传生成同一路径，可直接命中 skipped
        self.assertEqual(
            path,
            admin_store.upload_relative_path(
                filename="宝城期货 日报.PDF", content=b"%PDF-1.7", today=DAY
            ),
        )

    def test_different_content_gets_different_path(self) -> None:
        """同名不同内容不会互相覆盖。"""
        first = admin_store.upload_relative_path(
            filename="a.pdf", content=b"%PDF-1.7", today=DAY
        )
        second = admin_store.upload_relative_path(
            filename="a.pdf", content=b"%PDF-1.8", today=DAY
        )
        self.assertNotEqual(first, second)

    def test_reserved_name_and_unsupported_suffix(self) -> None:
        """保留名加前缀，非法扩展名直接拒绝。"""
        path = admin_store.upload_relative_path(
            filename="CON.pdf", content=b"%PDF-1.7", today=DAY
        )
        self.assertTrue(path.split("/")[-1].startswith("file-CON"))
        with self.assertRaises(AdminValidationError):
            admin_store.upload_relative_path(filename="a.zip", content=b"x", today=DAY)


class SourceFromBytesTest(StoreCase):
    def test_hash_format_and_extension_mismatch(self) -> None:
        """指纹取自全文，格式来自首段，扩展名不符单独标记。"""
        module = FakeStoreModule(file_format="html")
        with self.patch_store(module):
            source = admin_store.source_from_bytes("uploads/a.pdf", b"<html></html>")
        self.assertEqual(source.file_format, "html")
        self.assertTrue(source.extension_mismatch)
        self.assertEqual(source.declared_extension, "pdf")
        self.assertEqual(len(source.content_hash), 32)
        self.assertEqual(source.path_key, __import__("hashlib").sha256(b"uploads/a.pdf").digest())

    def test_htm_normalises_to_html(self) -> None:
        """``.htm`` 与 ``.html`` 视为同一格式，不算不一致。"""
        module = FakeStoreModule(file_format="html")
        with self.patch_store(module):
            source = admin_store.source_from_bytes("a.htm", b"<html></html>")
        self.assertFalse(source.extension_mismatch)


class IngestUploadTest(StoreCase):
    def test_rejects_empty_and_too_large(self) -> None:
        """空文件与超限文件在写库前就拒绝。"""
        with self.assertRaises(AdminValidationError):
            admin_store.ingest_upload(filename="a.pdf", content=b"", settings=Settings())
        settings = Settings(admin=AdminSettings(max_upload_bytes=4))
        with self.assertRaises(QueryLimitError):
            admin_store.ingest_upload(filename="a.pdf", content=b"12345", settings=settings)

    def test_rejects_unrecognised_format(self) -> None:
        """无法识别格式时不入库，返回可读错误码。"""
        module = FakeStoreModule(file_format="unknown", issue="unknown_signature")
        with self.patch_store(module):
            with self.assertRaises(AdminValidationError) as raised:
                admin_store.ingest_upload(
                    filename="a.pdf", content=b"not a pdf", settings=Settings()
                )
        self.assertEqual(raised.exception.code, "unsupported_format")

    def test_stores_bytes_and_updates_hint(self) -> None:
        """入库返回文章 ID 与动作，并把机构与采集日期写回原文行。"""
        module = FakeStoreModule()
        connection, cursor, fake_open = self.connection()
        with self.patch_store(module), patch.object(
            admin_store, "open_connection", fake_open
        ):
            result = admin_store.ingest_upload(
                filename="宝城期货_210703.pdf",
                content=b"%PDF-1.7 body",
                institution="宝城期货",
                collected_on=DAY,
                settings=Settings(),
            )
        self.assertEqual((result["article_id"], result["status"]), (7, "inserted"))
        self.assertEqual(result["format"], "pdf")
        self.assertEqual(result["byte_size"], 13)
        self.assertEqual(len(module.stored), 1)
        self.assertTrue(any("UPDATE raw_articles" in sql for sql, _ in cursor.executed))
        self.assertTrue(connection.committed)

    def test_explicit_relative_path_is_used(self) -> None:
        """指定相对路径时按原路径登记，便于同名覆盖为新版本。"""
        module = FakeStoreModule()
        _, _, fake_open = self.connection()
        with self.patch_store(module), patch.object(
            admin_store, "open_connection", fake_open
        ):
            result = admin_store.ingest_upload(
                filename="ignored.pdf",
                content=b"%PDF-1.7",
                relative_path="data1/20240301/宝城期货_210703.pdf",
                settings=Settings(),
            )
        self.assertEqual(result["relative_path"], "data1/20240301/宝城期货_210703.pdf")


class PageBoundsTest(unittest.TestCase):
    def test_clamps_page_size(self) -> None:
        """页大小被限制在配置上限内，页码从 1 开始。"""
        settings = Settings(admin=AdminSettings(page_size=20, max_page_size=30))
        self.assertEqual(admin_store._page_bounds(None, None, settings), (1, 20))
        self.assertEqual(admin_store._page_bounds(3, 999, settings), (3, 30))
        with self.assertRaises(AdminValidationError):
            admin_store._page_bounds(0, 10, settings)


class QueueTest(StoreCase):
    def test_unknown_kind_is_rejected(self) -> None:
        """未知队列名返回 422 用的错误码。"""
        with self.assertRaises(AdminValidationError) as raised:
            admin_store.list_review_queue("nope", settings=Settings())
        self.assertEqual(raised.exception.code, "unknown_queue")

    def test_queue_paginates_with_limit_offset(self) -> None:
        """计数与明细两条 SQL，明细按页大小与偏移取数。"""
        rows = [{"total": 3}, [{"report_id": 1}]]
        connection, cursor, fake_open = self.connection(rows)
        with patch.object(admin_store, "open_connection", fake_open):
            data = admin_store.list_review_queue(
                "report_metadata", page=2, page_size=10, settings=Settings()
            )
        self.assertEqual((data["total"], data["page"], data["pages"]), (3, 2, 1))
        self.assertEqual(cursor.executed[1][1], (10, 10))
        self.assertEqual(cursor.executed[0][0].count("COUNT(*)"), 1)

    def test_summary_counts_every_queue(self) -> None:
        """概览一次返回总量与全部队列待处理数。"""
        rows = [{"articles": 10, "reports": 9, "opinions": 30, "evidence": 40}]
        rows += [{"total": index} for index in range(len(admin_store.QUEUE_KINDS))]
        _, cursor, fake_open = self.connection(rows)
        with patch.object(admin_store, "open_connection", fake_open):
            data = admin_store.summary(settings=Settings())
        self.assertEqual(data["totals"]["articles"], 10)
        self.assertEqual(set(data["queues"]), set(admin_store.QUEUE_KINDS))
        self.assertEqual(len(cursor.executed), 1 + len(admin_store.QUEUE_KINDS))


class UpdateReportMetadataTest(StoreCase):
    def current(self, *, published: datetime.date | None = DAY) -> dict:
        return {
            "id": 5,
            "raw_article_id": 11,
            "institution": "宝城期货",
            "title": "有色早报",
            "published_on": published,
            "date_source": "publication",
            "metadata_review": 1,
            "report_group_key": "b" * 64,
        }

    def test_published_on_change_moves_sort_day(self) -> None:
        """改发布日期时同一事务同步观点排序日，并写审计。"""
        connection, cursor, fake_open = self.connection([self.current()])
        with patch.object(admin_store, "open_connection", fake_open), patch.object(
            admin_store, "record_audit"
        ) as audit:
            result = admin_store.update_report_metadata(
                5, published_on=datetime.date(2024, 3, 2), metadata_review=False
            )
        self.assertEqual(result["published_on"], "2024-03-02")
        self.assertFalse(result["metadata_review"])
        statements = [sql for sql, _ in cursor.executed]
        self.assertTrue(any("UPDATE reports" in sql for sql in statements))
        self.assertTrue(any("UPDATE opinions SET sort_day" in sql for sql in statements))
        self.assertTrue(connection.committed)
        self.assertEqual(audit.call_args.kwargs["action"], "update_report_metadata")

    def test_date_source_without_date_is_rejected(self) -> None:
        """没有发布日期却声明来源时回滚并报错。"""
        connection, cursor, fake_open = self.connection([self.current()])
        with patch.object(admin_store, "open_connection", fake_open), patch.object(
            admin_store, "record_audit"
        ):
            with self.assertRaises(AdminValidationError):
                admin_store.update_report_metadata(
                    5, published_on=None, date_source="publication"
                )
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    def test_missing_report_returns_not_found(self) -> None:
        """报告不存在时抛 ArticleNotFoundError，页面返回 404。"""
        connection, _, fake_open = self.connection([None])
        with patch.object(admin_store, "open_connection", fake_open):
            with self.assertRaises(Exception) as raised:
                admin_store.update_report_metadata(404, title="x")
        self.assertEqual(raised.exception.code, "article_not_found")
        self.assertTrue(connection.rolled_back)


class UpdateOpinionTest(StoreCase):
    def current(self, **overrides) -> dict:
        row = {
            "id": 9,
            "report_id": 5,
            "product_id": "cu",
            "contract_key": "",
            "period_key": "short_term",
            "period_text": "短期",
            "period_definition": "<=1w",
            "direction": None,
            "source": "rule",
            "statement_type": "unconditional",
            "review_state": "unresolved",
            "reason_code": "no_explicit_view",
            "outlook_text": None,
            "sort_day": DAY,
        }
        row.update(overrides)
        return row

    def test_direction_auto_recognises(self) -> None:
        """只给方向时 unresolved 自动转为 recognized。"""
        connection, cursor, fake_open = self.connection([self.current()])
        with patch.object(admin_store, "open_connection", fake_open), patch.object(
            admin_store, "record_audit"
        ):
            result = admin_store.update_opinion(9, direction="bullish")
        self.assertEqual(result["direction"], "bullish")
        self.assertEqual(result["review_state"], "recognized")
        self.assertTrue(connection.committed)
        update_params = [
            params for sql, params in cursor.executed if "UPDATE opinions" in sql
        ][0]
        self.assertEqual(update_params[0], "bullish")

    def test_none_statement_cannot_have_direction(self) -> None:
        """无明确观点不能设置方向。"""
        connection, _, fake_open = self.connection([self.current(statement_type="none")])
        with patch.object(admin_store, "open_connection", fake_open):
            with self.assertRaises(AdminValidationError):
                admin_store.update_opinion(9, direction="bearish")
        self.assertTrue(connection.rolled_back)

    def test_unconditional_recognised_needs_direction(self) -> None:
        """无条件观点标记已识别时必须给出方向。"""
        connection, _, fake_open = self.connection([self.current()])
        with patch.object(admin_store, "open_connection", fake_open):
            with self.assertRaises(AdminValidationError):
                admin_store.update_opinion(9, review_state="recognized")
        self.assertTrue(connection.rolled_back)

    def test_duplicate_scope_becomes_conflict(self) -> None:
        """业务键冲突转成 409 用的错误码。"""

        class DuplicateKey(Exception):
            errno = 1062

        connection, _, fake_open = self.connection(
            [self.current(contract_key="CU2404")],
            fail=("UPDATE opinions", DuplicateKey()),
        )
        with patch.object(admin_store, "open_connection", fake_open):
            with self.assertRaises(AdminConflictError):
                admin_store.update_opinion(9, contract_key="CU2405")
        self.assertTrue(connection.rolled_back)

    def test_delete_returns_snapshot(self) -> None:
        """删除观点返回被删快照并写审计。"""
        connection, cursor, fake_open = self.connection([self.current(direction="range")])
        with patch.object(admin_store, "open_connection", fake_open), patch.object(
            admin_store, "record_audit"
        ) as audit:
            snapshot = admin_store.delete_opinion(9)
        self.assertEqual(snapshot["direction"], "range")
        self.assertTrue(any("DELETE FROM opinions" in sql for sql, _ in cursor.executed))
        self.assertEqual(audit.call_args.kwargs["action"], "delete_opinion")


class DeleteArticleTest(StoreCase):
    def article_row(self) -> dict:
        return {
            "id": 3,
            "relative_path": "uploads/20240301/a.pdf",
            "content_hash": HASH,
            "file_format": "pdf",
            "byte_size": 4,
        }

    def test_refuses_when_referenced(self) -> None:
        """仍被报告或证据引用时拒绝删除，返回 409 用的错误码。"""
        connection, _, fake_open = self.connection(
            [self.article_row(), {"total": 1}, {"total": 2}]
        )
        with patch.object(admin_store, "open_connection", fake_open), patch.object(
            admin_store, "record_audit"
        ):
            with self.assertRaises(AdminConflictError) as raised:
                admin_store.delete_article(3)
        self.assertIn("不能删除", raised.exception.message)
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    def test_deletes_versions_then_article(self) -> None:
        """未被引用时先删版本链再删原文，并写审计。"""
        connection, cursor, fake_open = self.connection(
            [self.article_row(), {"total": 0}, {"total": 0}]
        )
        with patch.object(admin_store, "open_connection", fake_open), patch.object(
            admin_store, "record_audit"
        ) as audit:
            snapshot = admin_store.delete_article(3)
        self.assertEqual(snapshot["relative_path"], "uploads/20240301/a.pdf")
        statements = [sql for sql, _ in cursor.executed]
        self.assertTrue(any("DELETE FROM raw_article_versions" in sql for sql in statements))
        self.assertTrue(any("DELETE FROM raw_articles" in sql for sql in statements))
        self.assertTrue(connection.committed)
        self.assertEqual(audit.call_args.kwargs["action"], "delete_article")

    def test_missing_article_returns_not_found(self) -> None:
        """文章不存在时抛 ArticleNotFoundError。"""
        connection, _, fake_open = self.connection([None])
        with patch.object(admin_store, "open_connection", fake_open):
            with self.assertRaises(Exception) as raised:
                admin_store.delete_article(404)
        self.assertEqual(raised.exception.code, "article_not_found")
        self.assertTrue(connection.rolled_back)


class EvidenceFileTest(StoreCase):
    def row(self, **overrides) -> dict:
        row = {
            "content_hash": HASH,
            "relative_path": "data1/20240301/宝城期货_210703.html",
            "current_hash": HASH,
            "file_format": "html",
            "byte_size": 18,
        }
        row.update(overrides)
        return row

    def test_html_returns_complete_file_not_excerpt(self) -> None:
        """HTML 证据也返回整篇原文，而不是摘录。"""
        full = b"<html><body>full text</body></html>"
        rows = [self.row(byte_size=len(full)), {"byte_size": len(full)}, {"content": full}]
        _, cursor, fake_open = self.connection(rows)
        with patch.object(admin_store, "open_connection", fake_open):
            payload = admin_store.resolve_evidence_file(9, settings=Settings())
        self.assertEqual(payload["content"], full)
        self.assertEqual(payload["format"], "html")
        self.assertEqual(payload["filename"], "宝城期货_210703.html")
        self.assertTrue(payload["is_current_version"])
        self.assertIn("c.content_hash", cursor.executed[0][0])
        # 先查大小，再按上限取字节，避免把超大 BLOB 读进内存
        self.assertEqual(len(cursor.executed), 3)

    def test_missing_evidence_returns_none(self) -> None:
        """证据不存在时返回 None，由路由转 404。"""
        _, _, fake_open = self.connection([None])
        with patch.object(admin_store, "open_connection", fake_open):
            self.assertIsNone(admin_store.resolve_evidence_file(404, settings=Settings()))

    def test_size_limit_is_enforced_before_reading_blob(self) -> None:
        """超过上限时只查一次，不读取正文。"""
        settings = Settings(
            api_max_source_bytes=4, admin=AdminSettings(max_upload_bytes=4)
        )
        rows = [self.row(byte_size=10), {"byte_size": 10}]
        _, cursor, fake_open = self.connection(rows)
        with patch.object(admin_store, "open_connection", fake_open):
            with self.assertRaises(QueryLimitError) as raised:
                admin_store.resolve_evidence_file(9, settings=settings)
        self.assertEqual(raised.exception.code, "source_too_large")
        self.assertEqual(len(cursor.executed), 2)

    def test_article_file_can_target_history_version(self) -> None:
        """指定指纹时返回历史版本，并标记不是当前版本。"""
        old = "c" * 64
        rows = [
            {"content_hash": old, "relative_path": "a.pdf", "current_hash": HASH,
             "file_format": "pdf", "byte_size": 4},
            {"byte_size": 4},
            {"content": b"%PDF"},
        ]
        _, cursor, fake_open = self.connection(rows)
        with patch.object(admin_store, "open_connection", fake_open):
            payload = admin_store.resolve_article_file(
                3, content_hash=old, settings=Settings()
            )
        self.assertFalse(payload["is_current_version"])
        self.assertEqual(payload["media_type"], "application/pdf")
        self.assertEqual(payload["content"], b"%PDF")
        self.assertIn("raw_article_versions", cursor.executed[0][0])

    def test_invalid_hash_is_rejected(self) -> None:
        """非 64 位十六进制直接拒绝，不查库。"""
        with self.assertRaises(AdminValidationError):
            admin_store.resolve_article_file(3, content_hash="xyz", settings=Settings())


class OptionsTest(unittest.TestCase):
    def test_options_carry_limits_and_labels(self) -> None:
        """页面需要的枚举与上限都在 options 里。"""
        data = admin_store.options(settings=Settings(admin=AdminSettings(max_upload_bytes=99)))
        self.assertEqual(data["max_upload_bytes"], 99)
        self.assertEqual(
            [item["value"] for item in data["queue_kinds"]], list(admin_store.QUEUE_KINDS)
        )
        self.assertIn({"value": "bullish", "label": "看多"}, data["directions"])
        self.assertIn(".pdf", data["upload_suffixes"])


if __name__ == "__main__":
    unittest.main()
