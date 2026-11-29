"""分析记录层测试：报告去重键、输入不完整与状态常量。"""

from __future__ import annotations

import datetime
import os
import unittest
from copy import deepcopy
from pathlib import Path

from backend import analysis_store
from backend.analysis_store import compute_input_hash, compute_report_group_key
from backend.api_queries import OpinionFilters, get_evidence_source, list_opinions
from backend.config import DatabaseSettings, Settings
from backend.models import AnalysisResult, InputPart
from backend.pipeline import analyze_article
from backend.repository import ingest_file
from test.test_store import article_db, db_connection


class ReportGroupKeyTest(unittest.TestCase):
    """报告去重键。"""

    def test_same_report_fields_produce_same_key(self) -> None:
        """机构、日期、标题一致时键稳定。"""
        first = compute_report_group_key(
            "宝城期货", datetime.date(2024, 3, 1), "有色早报", 101
        )
        second = compute_report_group_key(
            "宝城期货", datetime.date(2024, 3, 1), "有色早报", 999
        )
        self.assertEqual(first, second)
        self.assertEqual(len(first), 32)

    def test_institution_or_date_change_produces_new_key(self) -> None:
        """机构、日期或标题变化时视为不同报告。"""
        base = compute_report_group_key(
            "宝城期货", datetime.date(2024, 3, 1), "有色早报", 101
        )
        self.assertNotEqual(
            base,
            compute_report_group_key(
                "大越期货", datetime.date(2024, 3, 1), "有色早报", 101
            ),
        )
        self.assertNotEqual(
            base,
            compute_report_group_key(
                "宝城期货", datetime.date(2024, 3, 2), "有色早报", 101
            ),
        )

    def test_empty_fields_fall_back_to_article_id(self) -> None:
        """元数据全缺时按文章 ID 兜底。"""
        first = compute_report_group_key(None, None, None, 101)
        second = compute_report_group_key(None, None, None, 102)
        self.assertNotEqual(first, second)


class InputHashTest(unittest.TestCase):
    """输入指纹。"""

    def test_missing_attachment_is_part_of_hash(self) -> None:
        """缺失附件的空指纹参与计算，附件补入后结果应过期。"""
        present = compute_input_hash(
            [
                {
                    "role": "main",
                    "relative_path": "a.html",
                    "article_id": 1,
                    "content_hash": "1" * 64,
                },
                {
                    "role": "attachment",
                    "relative_path": "b.pdf",
                    "article_id": 2,
                    "content_hash": "2" * 64,
                },
            ]
        )
        missing = compute_input_hash(
            [
                {
                    "role": "main",
                    "relative_path": "a.html",
                    "article_id": 1,
                    "content_hash": "1" * 64,
                },
                {
                    "role": "attachment",
                    "relative_path": "b.pdf",
                    "article_id": None,
                    "content_hash": None,
                },
            ]
        )
        self.assertNotEqual(present, missing)
        self.assertEqual(len(present), 64)


class SaveWithoutMainTest(unittest.TestCase):
    """缺少主文版本时拒绝写入。"""

    def test_missing_main_part_returns_failed(self) -> None:
        """不进入事务即返回 failed，避免写半条报告。"""
        from backend.analysis_store import save_opinions

        result = AnalysisResult(
            article_id=101,
            input_hash="0" * 64,
            analyzer_version="test",
            input_parts=[
                InputPart(
                    role="attachment",
                    relative_path="a.pdf",
                    article_id=2,
                    content_hash="2" * 64,
                )
            ],
        )
        saved = save_opinions(result)
        self.assertEqual(saved.status, "failed")
        self.assertEqual(saved.error_code, "input_incomplete")


def test_pipeline_snapshot_is_atomic_and_replay_retains_evidence(tmp_path, article_db, monkeypatch):
    migration = Path(__file__).resolve().parents[1] / "backend" / "database" / "002_analysis.sql"
    with article_db.cursor() as cursor:
        for statement in migration.read_text(encoding="utf-8-sig").split(";"):
            if statement.strip().startswith("CREATE TABLE "):
                cursor.execute(statement)

    settings = Settings(database=DatabaseSettings(
        host="127.0.0.1",
        port=int(os.environ.get("TEST_DB_PORT", "3306")),
        name=article_db.database,
        user=os.environ["TEST_DB_USER"],
        password=os.environ.get("TEST_DB_PASSWORD", ""),
    ))
    path = tmp_path / "铜日报.html"
    path.write_text(
        '<html><body><article><h1>铜日报</h1><h2>铜</h2><p>预计短期铜价上涨。</p></article></body></html>',
        encoding="utf-8",
    )
    raw = ingest_file(path, data_root=tmp_path, settings=settings)
    preview = analyze_article(raw.article_id, dry_run=True, settings=settings)
    assert preview.attempt_id is None
    assert preview.stats["model_calls"] == 0
    assert list_opinions(OpinionFilters(), settings=settings)["items"] == []

    first = analyze_article(raw.article_id, settings=settings)
    assert first.save_result.status == "saved"
    assert first.stats["model_calls"] == 0

    def snapshot():
        with article_db.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.id, o.direction, e.id, r.committed_attempt_id
                FROM opinions AS o JOIN opinion_evidence AS e ON e.opinion_id = o.id
                JOIN reports AS r ON r.id = o.report_id ORDER BY e.id
                """
            )
            rows = cursor.fetchall()
        article_db.rollback()
        return rows

    before = snapshot()
    assert before
    assert any(get_evidence_source(row[2], settings=settings)["quote"] == "预计短期铜价上涨" for row in before)
    assert analysis_store.save_opinions(first, settings=settings) == first.save_result
    assert snapshot() == before

    second = deepcopy(first)
    second.attempt_id = analysis_store.begin_attempt(
        first.article_id, first.input_hash, first.analyzer_version, settings=settings
    )
    second.scopes[0].direction = "bearish"
    second.scopes[0].evidence[0].content_hash = "b" * 64
    invalid = analysis_store.save_opinions(second, settings=settings)
    assert (invalid.status, invalid.error_code) == ("failed", "invalid_analysis")
    assert snapshot() == before

    second.scopes[0].evidence[0].content_hash = raw.content_hash
    remove = analysis_store._delete_missing_opinions

    def fail_after_writes(*args):
        remove(*args)
        raise RuntimeError("Injected write failure")

    with monkeypatch.context() as change:
        change.setattr(analysis_store, "_delete_missing_opinions", fail_after_writes)
        assert analysis_store.save_opinions(second, settings=settings).status == "failed"
    assert snapshot() == before
    with article_db.cursor() as cursor:
        cursor.execute("SELECT status FROM analysis_attempts WHERE id = %s", (second.attempt_id,))
        assert cursor.fetchone() == ("failed",)
    article_db.rollback()

    path.write_bytes(b"<html><body><p>New version</p></body></html>")
    assert ingest_file(path, data_root=tmp_path, settings=settings).status == "updated"
    assert analysis_store.save_opinions(second, settings=settings).status == "stale"
    assert snapshot() == before


if __name__ == "__main__":
    unittest.main()
