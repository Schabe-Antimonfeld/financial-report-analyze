"""编排层单元测试：附件路径、输入指纹、报告汇总与兜底合并。"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from argparse import Namespace
from unittest import mock

from backend import cli, pipeline
from backend.config import Settings
from backend.errors import AttachmentPathError
from backend.models import (
    AnalysisResult,
    AttachmentRef,
    Block,
    Evidence,
    ExtractionResult,
    FallbackResult,
    RawArticle,
    RuleResult,
    SaveResult,
    ScopeResult,
)


def make_part(
    role: str,
    relative_path: str,
    article_id: int | None,
    content_hash: str | None,
) -> dict[str, object]:
    """构造一个输入版本字典。"""
    return {
        "role": role,
        "relative_path": relative_path,
        "article_id": article_id,
        "content_hash": content_hash,
    }


def make_block(
    block_id: str,
    text: str,
    *,
    order: int = 1,
    article_id: int = 1,
    kind: str = "paragraph",
) -> Block:
    """构造测试用文本块。"""
    return Block(
        block_id=block_id,
        order=order,
        raw_article_id=article_id,
        content_hash="a" * 64,
        kind=kind,
        text=text,
        location={"format": "html", "element_index": order},
    )


class AttachmentPathTest(unittest.TestCase):
    """附件引用解析。"""

    def test_relative_attachment_is_normalized(self) -> None:
        """查询串、片段和编码都应去掉，只留规范路径。"""
        self.assertEqual(
            pipeline.attachment_path(
                "data1/20240301/页.html", "./铜月报.PDF?download=1#page=2"
            ),
            "data1/20240301/铜月报.PDF",
        )

    def test_percent_encoded_name_is_decoded(self) -> None:
        """中文名经过 URL 编码后应还原。"""
        self.assertEqual(
            pipeline.attachment_path("data1/20240301/页.html", "%E9%93%9C.pdf"),
            "data1/20240301/铜.pdf",
        )

    def test_remote_and_absolute_are_rejected(self) -> None:
        """远端地址、绝对路径与反斜杠都要报对应错误码。"""
        cases = {
            "attachment_remote": "https://example.com/a.pdf",
            "attachment_empty": "?download=1",
            "attachment_invalid_path": "/etc/passwd",
        }
        for code, href in cases.items():
            with self.subTest(href=href):
                with self.assertRaises(AttachmentPathError) as context:
                    pipeline.attachment_path("data1/20240301/页.html", href)
                self.assertEqual(context.exception.code, code)

    def test_escaping_data_root_is_rejected(self) -> None:
        """爬出资料根的路径必须拒绝。"""
        with self.assertRaises(AttachmentPathError) as context:
            pipeline.attachment_path("data1/20240301/页.html", "../../../secret.pdf")
        self.assertEqual(context.exception.code, "attachment_outside_data")

    def test_inner_relative_attachment_stays(self) -> None:
        """资料根内部向上跳一级仍然合法。"""
        self.assertEqual(
            pipeline.attachment_path("data1/20240301/页.html", "../铜月报.PDF"),
            "data1/铜月报.PDF",
        )


class CollectReportTest(unittest.TestCase):
    """主文与附件汇总。"""

    def setUp(self) -> None:
        """准备配置与替身文章。"""
        self.settings = Settings(
            max_attachment_depth=1,
            max_attachments=2,
        )
        self.article = RawArticle(
            article_id=1,
            relative_path="data1/20240301/页.html",
            content_hash="1" * 64,
            format="html",
            content=b"<html></html>",
        )
        self.attachment = RawArticle(
            article_id=2,
            relative_path="data1/20240301/铜月报.PDF",
            content_hash="2" * 64,
            format="pdf",
            content=b"%PDF-1.7",
        )

    def test_attachment_blocks_and_chain_are_collected(self) -> None:
        """附件块应带引用链登记，缺失附件记问题码。"""
        main_result = ExtractionResult(
            blocks=[make_block("b-0001", "正文")],
            attachment_refs=[
                AttachmentRef(
                    href="./铜月报.PDF",
                    label="下载",
                    location={"format": "html", "element_index": 1},
                ),
                AttachmentRef(href="./缺失.PDF", label="缺失"),
                AttachmentRef(href="https://example.com/x.pdf", label="远端"),
            ],
        )
        attachment_result = ExtractionResult(
            blocks=[
                make_block(
                    "b-0001", "附件正文", article_id=2, kind="paragraph"
                )
            ]
        )

        def fake_extract(article: RawArticle) -> ExtractionResult:
            """按文章 ID 返回预置解析结果。"""
            if article.article_id == 1:
                return main_result
            return attachment_result

        def fake_find(relative_path: str, **_: object) -> int | None:
            """只认识铜月报这一个附件。"""
            return 2 if relative_path.endswith("铜月报.PDF") else None

        def fake_load(article_id: int, **_: object) -> RawArticle:
            """读取预置附件。"""
            return self.attachment

        with (
            mock.patch.object(pipeline, "extract_blocks", fake_extract),
            mock.patch.object(pipeline, "find_article_id", fake_find),
            mock.patch.object(pipeline, "load_article", fake_load),
        ):
            sources = pipeline.collect_report(self.article, self.settings)

        self.assertEqual(len(sources.blocks), 2)
        self.assertEqual([block.order for block in sources.blocks], [1, 2])
        self.assertNotEqual(
            sources.blocks[0].block_id, sources.blocks[1].block_id
        )
        self.assertEqual(sources.blocks[0].block_id, "b-0001")
        self.assertEqual(sources.blocks[1].block_id, "a2-b-0001")
        roles = [part.role for part in sources.parts]
        self.assertEqual(roles.count("main"), 1)
        self.assertEqual(roles.count("attachment"), 2)
        codes = {issue.code for issue in sources.issues}
        self.assertIn("attachment_missing", codes)
        self.assertIn("attachment_remote", codes)
        chain = sources.chains[(2, "2" * 64)]
        self.assertEqual(chain[0]["raw_article_id"], 1)
        self.assertEqual(chain[0]["location"], {"format": "html", "element_index": 1})

    def test_depth_limit_blocks_recursion(self) -> None:
        """超过深度上限时不再解析下一层附件。"""
        main_result = ExtractionResult(
            blocks=[make_block("b-0001", "正文")],
            attachment_refs=[AttachmentRef(href="./铜月报.PDF", label="下载")],
        )
        attachment_result = ExtractionResult(
            blocks=[make_block("b-0001", "附件", article_id=2)],
            attachment_refs=[AttachmentRef(href="./更深.PDF", label="更深")],
        )

        def fake_extract(article: RawArticle) -> ExtractionResult:
            """按文章 ID 返回预置解析结果。"""
            if article.article_id == 1:
                return main_result
            return attachment_result

        with (
            mock.patch.object(pipeline, "extract_blocks", fake_extract),
            mock.patch.object(
                pipeline, "find_article_id", lambda path, **_: 2
            ),
            mock.patch.object(
                pipeline, "load_article", lambda article_id, **_: self.attachment
            ),
        ):
            sources = pipeline.collect_report(self.article, self.settings)

        codes = [issue.code for issue in sources.issues]
        self.assertEqual(codes.count("attachment_depth_exceeded"), 1)


class InputHashTest(unittest.TestCase):
    """输入指纹稳定性。"""

    def test_hash_ignores_part_order(self) -> None:
        """附件顺序不同但内容一致时指纹相同。"""
        first = [
            make_part("main", "a.html", 1, "1" * 64),
            make_part("attachment", "b.pdf", 2, "2" * 64),
        ]
        second = list(reversed(first))
        first[0]["format"] = "html"
        from backend.analysis_store import compute_input_hash

        self.assertEqual(compute_input_hash(first), compute_input_hash(second))

    def test_missing_attachment_changes_hash(self) -> None:
        """附件缺失时 ``content_hash`` 为 null，指纹与已入库时不同。"""
        from backend.analysis_store import compute_input_hash

        present = [
            make_part("main", "a.html", 1, "1" * 64),
            make_part("attachment", "b.pdf", 2, "2" * 64),
        ]
        missing = [
            present[0],
            make_part("attachment", "b.pdf", None, None),
        ]
        self.assertNotEqual(
            compute_input_hash(present), compute_input_hash(missing)
        )


class MergeFallbackTest(unittest.TestCase):
    """兜底状态合并。"""

    def make_scope(self) -> ScopeResult:
        """构造一个规则弃权范围。"""
        return ScopeResult(
            scope_id="cu||short_term",
            product_id="cu",
            contract=None,
            period_key="short_term",
            direction=None,
            statement_type="none",
            review_state="unresolved",
            reason_code="no_explicit_view",
            target_reliable=True,
        )

    def test_inferred_sets_llm_source_and_evidence(self) -> None:
        """有方向时来源改为 llm 并保留模型引文。"""
        scope = self.make_scope()
        evidence = Evidence(
            kind="llm_quote",
            quote="库存下降",
            block_id="b-0001",
            raw_article_id=1,
            content_hash="1" * 64,
        )
        pipeline._merge_fallback(
            scope,
            FallbackResult(
                scope_id=scope.scope_id,
                status="inferred",
                direction="bullish",
                inference_reason="库存下降",
                resolved_evidence=[evidence],
            ),
        )
        self.assertEqual(scope.direction, "bullish")
        self.assertEqual(scope.source, "llm")
        self.assertEqual(scope.review_state, "recognized")
        self.assertEqual(scope.evidence, [evidence])
        self.assertIsNone(scope.reason_code)

    def test_abstained_keeps_unresolved(self) -> None:
        """弃权时保持未明确并记录原因。"""
        scope = self.make_scope()
        pipeline._merge_fallback(
            scope,
            FallbackResult(scope_id=scope.scope_id, status="abstained"),
        )
        self.assertIsNone(scope.direction)
        self.assertEqual(scope.review_state, "unresolved")
        self.assertEqual(scope.reason_code, "model_abstained")

    def test_error_keeps_reason_code(self) -> None:
        """失败时保留具体错误码，便于重试判断。"""
        scope = self.make_scope()
        pipeline._merge_fallback(
            scope,
            FallbackResult(
                scope_id=scope.scope_id,
                status="error",
                error_code="timeout",
                retryable=True,
            ),
        )
        self.assertEqual(scope.reason_code, "model_error:timeout")
        self.assertIsNone(scope.direction)


class HtmlBatchFilterTest(unittest.TestCase):
    def test_batch_skips_known_shells_and_continues_to_readable_reports(self):
        login = "".join(f"<p>{label}</p>" for label in pipeline.HTML_LOGIN_SHELL)
        bodies = {
            1: "<nav>导航</nav>",
            2: "<p>web</p>",
            3: "<p>Uh oh! 您访问的页面不存在！。<br>请点击按钮返回首页！</p>",
            4: login,
            5: login + '<h1>铜日报</h1><p>预计铜价上涨。</p><a href="https://example.com/a.pdf">附件</a>',
        }
        articles = {
            index: RawArticle(index, f"data/{index}.html", "a" * 64, "html",
                              f"<html><body><article>{body}</article></body></html>".encode())
            for index, body in bodies.items()
        }
        with (
            mock.patch.object(pipeline, "load_article", side_effect=lambda article_id, **_: articles[article_id]),
            mock.patch.object(pipeline, "begin_attempt", return_value=1) as begin,
            mock.patch.object(pipeline, "save_opinions", return_value=SaveResult(status="saved")) as save,
            mock.patch.object(pipeline, "_run_fallback") as fallback,
        ):
            reports = pipeline.analyze_articles(articles, settings=Settings(), workers=2, progress=False)
        self.assertEqual([(item["status"], item["error_code"]) for item in reports], [
            ("skipped", "body_missing"), ("skipped", "html_error_page"),
            ("skipped", "html_error_page"), ("skipped", "html_login_page"), ("saved", None),
        ])
        self.assertTrue(all(item["attempt_id"] is None and item["model_calls"] == 0 for item in reports[:4]))
        begin.assert_called_once()
        fallback.assert_not_called()
        self.assertEqual(save.call_args.args[0].article_id, 5)

    def test_empty_html_with_readable_local_attachment_is_analyzed(self):
        main = RawArticle(1, "data/report.html", "a" * 64, "html", b"<html></html>")
        attachment = RawArticle(2, "data/attachment.pdf", "b" * 64, "pdf", b"%PDF-1.7")
        results = [
            ExtractionResult(
                issues=[pipeline.Issue("body_missing", None, "No readable report body")],
                attachment_refs=[AttachmentRef("attachment.pdf", {})],
            ),
            ExtractionResult(blocks=[make_block("b", "预计铜价上涨。", article_id=2)]),
        ]
        with (
            mock.patch.object(pipeline, "load_article", side_effect=[main, attachment]),
            mock.patch.object(pipeline, "find_article_id", return_value=2),
            mock.patch.object(pipeline, "extract_blocks", side_effect=results),
        ):
            result = pipeline.analyze_article(1, dry_run=True, settings=Settings())
        self.assertIsNone(result.save_result)
        self.assertEqual([(scope.product_id, scope.direction) for scope in result.scopes], [("cu", "bullish")])

    def test_cli_single_skip_exits_successfully(self):
        result = AnalysisResult(article_id=1, save_result=SaveResult(status="skipped", error_code="body_missing"))
        with mock.patch.object(cli, "analyze_article", return_value=result), contextlib.redirect_stdout(io.StringIO()):
            status = cli._analyze_one(1, Namespace(dry_run=False, output=None), Settings())
        self.assertEqual(status, 0)


class ReportFallbackTest(unittest.TestCase):
    def setUp(self):
        self.block = make_block("forecast", "铜价可能重心上移，铝价维持震荡。")
        article = RawArticle(
            article_id=1, relative_path="data1/report.html", content_hash="a" * 64,
            format="html", content=b"<html></html>",
        )
        for name, value in {
            "load_article": article,
            "extract_blocks": ExtractionResult(blocks=[self.block]),
            "begin_attempt": 1,
            "find_cached_model_attempt": None,
            "record_model_attempt": None,
            "save_opinions": SaveResult(status="saved", attempt_id=1),
        }.items():
            patch = mock.patch.object(pipeline, name, return_value=value)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def response(self, prompt, *, copper_quote="铜价可能重心上移"):
        payload = json.loads(prompt.splitlines()[-1])
        if payload["scope_id"] != pipeline.REPORT_SCOPE:
            return json.dumps({
                "scope_id": payload["scope_id"], "direction": "bearish",
                "evidence": [{"block_id": "f-001", "quote": copper_quote}],
                "inference_reason": "Scoped result",
            })
        return json.dumps({
            "scope_id": payload["scope_id"],
            "opinions": [
                {"product_id": product, "contract": None, "period_key": "unspecified",
                 "direction": direction, "inference_reason": "Report result",
                 "evidence": [{"block_id": "f-001", "quote": quote}]}
                for product, direction, quote in [
                    ("cu", "bullish", copper_quote), ("al", "range", "铝价维持震荡"),
                ]
            ],
        })

    def analyze(self, scopes, completion, *, dry_run=False):
        with mock.patch.object(pipeline, "extract_opinions", return_value=RuleResult(scopes=scopes)):
            return pipeline.analyze_article(
                1, settings=Settings(), completion=completion, dry_run=dry_run,
            )

    def test_zero_direction_plans_and_saves_report_opinions(self):
        completion = mock.Mock(side_effect=self.response)
        preview = self.analyze([], completion, dry_run=True)
        self.assertEqual([task.scope_id for task in preview.fallback_tasks], [pipeline.REPORT_SCOPE])
        completion.assert_not_called()
        self.save_opinions.assert_not_called()
        result = self.analyze([], completion)
        completion.assert_called_once()
        self.assertEqual(
            [(scope.product_id, scope.direction, scope.source) for scope in result.scopes],
            [("cu", "bullish", "llm"), ("al", "range", "llm")],
        )
        self.assertEqual(result.scopes[0].evidence[0].block_id, "forecast")
        cached = self.record_model_attempt.call_args.kwargs["validated_result"]
        self.find_cached_model_attempt.return_value = {"validated_result": cached}
        replay = self.analyze([], completion)
        completion.assert_called_once()
        self.assertEqual(replay.scopes, result.scopes)

    def test_report_task_preserves_existing_scoped_result(self):
        scoped = ScopeResult(
            "cu||unspecified", "cu", None, "unspecified", target_reliable=True,
            reason_code="no_explicit_view", fallback_blocks=[self.block],
        )
        completion = mock.Mock(side_effect=self.response)
        result = self.analyze([scoped], completion)
        self.assertEqual(completion.call_count, 2)
        self.assertEqual([(scope.product_id, scope.direction) for scope in result.scopes],
                         [("cu", "bearish"), ("al", "range")])

    def test_rule_direction_skips_report_task_but_keeps_scoped_task(self):
        rule = ScopeResult("al||unspecified", "al", None, "unspecified", direction="range")
        scoped = ScopeResult(
            "cu||unspecified", "cu", None, "unspecified", target_reliable=True,
            reason_code="no_explicit_view", fallback_blocks=[self.block],
        )
        completion = mock.Mock(side_effect=self.response)
        result = self.analyze([rule, scoped], completion)
        completion.assert_called_once()
        self.assertEqual([task.scope_id for task in result.fallback_tasks], [scoped.scope_id])

    def test_report_rejects_unverifiable_quotes(self):
        result = self.analyze([], lambda prompt: self.response(prompt, copper_quote="绝对上涨"))
        self.assertEqual([scope.product_id for scope in result.scopes], ["al"])
        attempt = self.record_model_attempt.call_args.kwargs
        self.assertEqual(attempt["status"], "inferred")
        self.assertEqual(
            [item["product_id"] for item in attempt["validated_result"]["opinions"]], ["al"],
        )


class FallbackRetryTest(unittest.TestCase):
    """模型响应超限时重试一次。"""

    def test_response_too_large_is_retried_once(self):
        """第一次超限、第二次成功时采用第二次结果。"""
        block = make_block("b-0001", "铜库存下降。")
        scope = ScopeResult(
            "cu||short_term", "cu", None, "short_term",
            statement_type="none", review_state="unresolved",
            reason_code="no_explicit_view", target_reliable=True,
            fallback_blocks=[block],
        )
        rule_result = RuleResult(scopes=[scope])
        task = pipeline.plan_fallback(rule_result)[0]
        failure = FallbackResult(
            scope_id=scope.scope_id,
            status="invalid",
            error_code="response_too_large",
            retryable=True,
        )
        success = FallbackResult(
            scope_id=scope.scope_id,
            status="inferred",
            direction="bullish",
        )
        stats: dict[str, object] = {}
        with (
            mock.patch.object(
                pipeline, "find_cached_model_attempt", return_value=None
            ),
            mock.patch.object(
                pipeline, "infer_direction", side_effect=[failure, success]
            ) as infer,
        ):
            pipeline._run_fallback(
                AnalysisResult(article_id=1),
                rule_result,
                [task],
                Settings(),
                stats,
            )
        self.assertEqual(infer.call_count, 2)
        self.assertEqual(stats["model_calls"], 2)
        self.assertEqual(rule_result.scopes[0].direction, "bullish")


class ProgressTest(unittest.TestCase):
    """批量分析的进度条。"""

    def test_progress_is_written_to_stderr(self):
        """进度写入标准错误，不占用标准输出的 JSON。"""
        summaries = {
            1: {"article_id": 1, "status": "saved"},
            2: {"article_id": 2, "status": "failed"},
        }

        def fake_analyze(article_id: int, **_: object) -> dict[str, object]:
            """按文章 ID 返回预置汇总。"""
            return summaries[article_id]

        with (
            mock.patch.object(pipeline, "_analyze_one", side_effect=fake_analyze),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            result = pipeline.analyze_articles(
                [1, 2], settings=Settings(), workers=1, progress=True
            )
        text = stderr.getvalue()
        self.assertEqual([item["article_id"] for item in result], [1, 2])
        self.assertIn("2/2", text)
        self.assertIn("100.0%", text)
        self.assertIn("failed=1", text)
        self.assertTrue(text.endswith("\n"))


if __name__ == "__main__":
    unittest.main()
