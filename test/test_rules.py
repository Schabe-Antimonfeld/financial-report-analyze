"""规则层单元测试。"""
from __future__ import annotations

import datetime
import unittest
from dataclasses import replace
from typing import Any

from backend.fallback import plan_fallback
from backend.institution_profiles import PROFILES, resolve_profile
from backend.models import Block, RawArticle, ReportMetadata
from backend.parsers.pdf import _join_lines
from backend.parsers.table import extract_strategy_table
from backend.rules import direction_matches, extract_metadata, extract_opinions


def _block(
    block_id: str,
    order: int,
    kind: str,
    text: str,
    *,
    heading_path: list[str] | None = None,
    table: dict[str, Any] | None = None,
) -> Block:
    """构造测试用块。

    :param block_id: 块 ID。
    :param order: 阅读顺序。
    :param kind: 块类型。
    :param text: 原文。
    :param heading_path: 标题路径。
    :param table: 表格信息。
    :return: 块对象。
    """
    return Block(
        block_id=block_id,
        order=order,
        raw_article_id=1,
        content_hash="a" * 64,
        kind=kind,
        text=text,
        heading_path=list(heading_path or []),
        location={"kind": kind, "page": 1},
        table=table,
    )


def _article(
    relative_path: str = "研报/铜早报.docx",
    collected_on: datetime.date | None = None,
    institution_hint: str | None = None,
) -> RawArticle:
    """构造测试用原文记录。

    :param relative_path: 相对路径。
    :param collected_on: 采集日期。
    :param institution_hint: 机构提示。
    :return: 原文记录。
    """
    return RawArticle(
        article_id=1,
        relative_path=relative_path,
        content_hash="a" * 64,
        format="docx",
        content=b"test",
        collected_on=collected_on,
        institution_hint=institution_hint,
    )


def _fallback_eligible(scope: Any) -> bool:
    """模拟 plan_fallback 的兜底过滤条件。

    :param scope: 范围结果。
    :return: 是否应交给模型兜底。
    """
    return (
        scope.direction is None
        and scope.target_reliable
        and scope.statement_type == "none"
        and scope.review_state == "unresolved"
        and bool(scope.fallback_blocks)
    )


class TestDirectionMatches(unittest.TestCase):
    """方向词表匹配测试。"""

    def test_prefers_longest_phrase(self) -> None:
        """同一位置命中多个词时保留最长词。"""
        self.assertEqual(
            direction_matches("震荡偏强"),
            [("震荡偏强", "bullish")],
        )

    def test_matches_contained_phrase(self) -> None:
        """长句中的方向词只返回实际命中的词。"""
        self.assertEqual(
            direction_matches("预计本周矿价维持震荡运行"),
            [("维持震荡", "range")],
        )


class TestExtractMetadata(unittest.TestCase):
    """报告元数据测试。"""

    def test_directory_fallback(self) -> None:
        """没有发布日时退回采集日期并标明目录来源。"""
        article = _article(
            relative_path="研报/铜早报.docx",
            collected_on=datetime.date(2024, 3, 5),
            institution_hint="宝城期货",
        )
        blocks = [
            _block("b-0001", 1, "heading", "铜早报"),
            _block("b-0002", 2, "metadata", "宝城期货"),
        ]
        metadata = extract_metadata(article, blocks)
        self.assertEqual(metadata.institution, "宝城期货")
        self.assertEqual(metadata.title, "铜早报")
        self.assertEqual(metadata.published_on, datetime.date(2024, 3, 5))
        self.assertEqual(metadata.date_source, "directory")
        self.assertEqual(metadata.field_sources["institution"], {"block_id": "b-0002"})
        self.assertEqual(metadata.field_sources["title"], {"block_id": "b-0001"})
        self.assertEqual(
            metadata.field_sources["published_on"],
            {"source": "directory"},
        )
        self.assertEqual(metadata.issues, [])

    def test_title_date_retains_title_source(self) -> None:
        """标题中的 ISO 日期作为发布日。"""
        article = _article(
            relative_path="研报/铜早报.docx",
            collected_on=datetime.date(2024, 3, 5),
        )
        blocks = [
            _block("b-0001", 1, "heading", "2024-03-01 铜早报"),
            _block("b-0002", 2, "metadata", "宝城期货"),
        ]
        metadata = extract_metadata(article, blocks)
        self.assertEqual(metadata.published_on, datetime.date(2024, 3, 1))
        self.assertEqual(metadata.date_source, "title")
        self.assertEqual(
            metadata.field_sources["published_on"],
            {"block_id": "b-0001"},
        )

    def test_chinese_date_in_metadata(self) -> None:
        """元数据块中的中文日期同样识别。"""
        article = _article(relative_path="研报/铜早报.docx")
        blocks = [
            _block("b-0001", 1, "heading", "铜早报"),
            _block("b-0002", 2, "metadata", "发布日期：2024年3月1日"),
        ]
        metadata = extract_metadata(article, blocks)
        self.assertEqual(metadata.published_on, datetime.date(2024, 3, 1))
        self.assertEqual(metadata.date_source, "publication")

    def test_institution_conflict_adds_issue(self) -> None:
        """两个不同机构表述才记录元数据复核问题。"""
        article = _article(relative_path="研报/铜早报.docx")
        blocks = [
            _block("b-0001", 1, "metadata", "宝城期货"),
            _block("b-0002", 2, "metadata", "大越期货"),
        ]
        metadata = extract_metadata(article, blocks)
        self.assertEqual(metadata.institution, "宝城期货")
        self.assertTrue(
            any(issue.code == "metadata_review" for issue in metadata.issues)
        )

    def test_explicit_publication_beats_title_and_attachment_dates(self) -> None:
        article = _article(collected_on=datetime.date(2024, 3, 1))
        blocks = [
            _block("heading", 1, "heading", "2024-02-29 铜日报"),
            _block("published", 2, "metadata", "发布时间：2024-02-29T18:00:00Z"),
            replace(_block("attachment", 0, "metadata", "发布日期：2024-01-01"), raw_article_id=2),
        ]
        metadata = extract_metadata(article, blocks)
        self.assertEqual(metadata.date_source, "publication")
        self.assertEqual(metadata.published_on, datetime.date(2024, 3, 1))
        self.assertEqual(metadata.field_sources["published_on"]["block_id"], "published")
        self.assertEqual([issue.code for issue in metadata.issues], ["metadata_review"])


class TestExtractOpinions(unittest.TestCase):
    """观点规则测试。"""

    def test_html_forecast_keeps_distinct_periods_and_rejects_volume_direction(self):
        block = _block(
            "b", 1, "paragraph",
            "原油：预计短期盘面在高位承压回落，中长期偏强运行。"
            "预计原油废钢日耗有继续走弱的可能。",
            heading_path=["原油"],
        )
        block = replace(block, location={"format": "html", "element_index": 1})
        scopes = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual({(s.product_id, s.period_key, s.direction) for s in scopes if s.direction},
                         {("sc", "short_term", "bearish"), ("sc", "long_term", "bullish")})
        self.assertTrue(all("日耗" not in e.quote for s in scopes for e in s.evidence))

    def test_html_core_view_keeps_direction_before_its_explanation(self):
        quote = "核心观点：震荡偏空 成材端需求持续未见好转"
        block = _block("b", 1, "paragraph", quote, heading_path=["【钢材】螺纹又见3500"])
        block = replace(block, location={"format": "html", "element_index": 1})
        [scope] = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual((scope.product_id, scope.direction, scope.evidence[0].quote),
                         ("rb", "bearish", quote))

    def test_html_outlook_quote_keeps_the_period_cue(self):
        quote = "短期来看，苹果期货区间震荡可能性较大"
        block = _block("b", 1, "paragraph", f"货源质量分化，{quote}。")
        block = replace(block, location={"format": "html", "element_index": 1})
        [scope] = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual((scope.product_id, scope.period_key, scope.direction, scope.evidence[0].quote),
                         ("ap", "short_term", "range", quote))

    def test_html_numeric_range_requires_a_price_forecast(self):
        for quote, expected in [
            ("预计锌价二季度运行区间20,500-22,000元/吨", "range"),
            ("预期沪锌短期将在20500至22000元/吨区间运行", "range"),
            ("预计锌库存运行区间20,500-22,000", None),
            ("预计现货锌价运行区间20,500-22,000元/吨", None),
            ("预计锌价运行区间22000-20000元/吨", None),
            ("建议锌期货在20500至22000元/吨区间操作", None),
        ]:
            with self.subTest(quote=quote):
                block = _block("b", 1, "paragraph", quote)
                block = replace(block, location={"format": "html", "element_index": 1})
                scopes = extract_opinions([block], ReportMetadata()).scopes
                self.assertEqual([s.direction for s in scopes if s.direction], [expected] if expected else [])
                if expected:
                    self.assertEqual(scopes[0].evidence[0].quote, quote)

    def test_html_section_outlook_preserves_compound_direction(self):
        quote = "花生：偏弱震荡为主"
        block = _block("b", 1, "paragraph", f"{quote}\n昨日花生期货小幅上涨。")
        block = replace(block, location={"format": "html", "element_index": 1})
        [scope] = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual((scope.product_id, scope.direction, scope.evidence[0].quote),
                         ("pk", "bearish", quote))

    def test_html_shared_forecast_keeps_both_explicit_products(self):
        quote = "展望后市，非农数据公布前预计金银将面临短期回调"
        block = _block("b", 1, "paragraph", f"昨日黄金和白银上涨。{quote}。")
        block = replace(block, location={"format": "html", "element_index": 1})
        scopes = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual({(s.product_id, s.period_key, s.direction) for s in scopes if s.direction},
                         {("au", "short_term", "bearish"), ("ag", "short_term", "bearish")})
        self.assertTrue(all(e.quote == quote for s in scopes for e in s.evidence if e.kind == "outlook"))

    def test_html_author_stance_uses_single_product_strategy_title(self):
        blocks = [_block("nav", 1, "paragraph", "风险提示"),
                  _block("title", 2, "paragraph", "每周策略——镍（3月25日）"),
                  _block("view", 3, "paragraph", "因此保持谨慎看空，建议逢高试空。")]
        blocks = [replace(block, location={"format": "html", "element_index": index})
                  for index, block in enumerate(blocks, 1)]
        [scope] = extract_opinions(blocks, ReportMetadata()).scopes
        self.assertEqual((scope.product_id, scope.direction, scope.evidence[0].quote),
                         ("ni", "bearish", "因此保持谨慎看空"))

    def test_html_price_alias_requires_the_matching_report_topic(self):
        quote = "宏观压力使油价短期面临一定回调压力"
        for header, expected in [("原油周报", ["bearish"]), ("棕榈油周报", [])]:
            with self.subTest(header=header):
                block = _block("b", 1, "paragraph", quote, heading_path=[header])
                block = replace(block, location={"format": "html", "element_index": 1})
                scopes = extract_opinions([block], ReportMetadata(title=header)).scopes
                self.assertEqual([s.direction for s in scopes if s.direction], expected)

    def test_html_forward_stance_takes_precedence_over_recap_title(self):
        quote = "后市宜保持震荡偏强思路"
        block = _block("b", 1, "paragraph", f"玉米：玉米小幅下跌 后市震荡对待\n粮价上涨。{quote}。")
        block = replace(block, location={"format": "html", "element_index": 1})
        [scope] = extract_opinions([block], ReportMetadata(title="玉米日评")).scopes
        self.assertEqual((scope.product_id, scope.direction, scope.evidence[0].quote),
                         ("c", "bullish", quote))

    def test_html_upside_and_downside_space_require_local_price_context(self):
        for quote, expected in [
            ("玻璃盘面跌破成本，下方仍有空间", ["bearish"]),
            ("昨日玻璃盘面偏弱，下方仍有空间", []),
            ("玻璃需求不足，下方仍有空间", []),
            ("玻璃现货价格回落，下方仍有空间", []),
        ]:
            with self.subTest(quote=quote):
                block = _block("b", 1, "paragraph", quote)
                block = replace(block, location={"format": "html", "element_index": 1})
                scopes = extract_opinions([block], ReportMetadata()).scopes
                self.assertEqual([s.direction for s in scopes if s.direction], expected)
                if expected:
                    self.assertEqual(scopes[0].evidence[0].quote, quote)

    def test_html_price_conclusion_carries_the_local_product_and_grounded_quote(self):
        for text, expected in [
            ("短期甲醇进口供应处于低位，价格预期震荡偏多", [("ma", "bullish")]),
            ("整体来看焦炭需求支撑依然不足，驱动期货偏弱运行，建议暂时观望",
             [("j", "bearish")]),
            ("昨日焦炭需求依然偏弱，驱动期货偏弱运行", []),
            ("焦炭和铁矿需求仍偏弱，驱动期货偏弱运行", []),
            ("短期甲醇供应处于低位，现货报价持平，价格预期震荡偏多", []),
        ]:
            with self.subTest(text=text):
                block = _block("b", 1, "paragraph", text)
                block = replace(block, location={"format": "html", "element_index": 1})
                scopes = extract_opinions([block], ReportMetadata()).scopes
                self.assertEqual([(s.product_id, s.direction) for s in scopes if s.direction], expected)
                for scope in scopes:
                    if scope.direction:
                        self.assertEqual(scope.evidence[0].quote, text)

    def test_price_forecast_outranks_session_recap(self):
        blocks = [
            _block("scope", 1, "paragraph", "期货研究报告|天然橡胶日报2024-03-14"),
            _block("past", 2, "paragraph", "周四胶价上涨。"),
            _block("outlook", 3, "paragraph", "胶价短线延续偏弱运行。"),
        ]
        [scope] = extract_opinions(blocks, ReportMetadata()).scopes
        self.assertEqual((scope.scope_id, scope.direction), ("ru||short_term", "bearish"))
        self.assertEqual(scope.evidence[0].block_id, "outlook")

    def test_labeled_contract_keeps_exact_prefix_and_source_quote(self):
        quote = "核心观点：CU2405谨慎偏多"
        [scope] = extract_opinions([_block("b", 1, "paragraph", quote)], ReportMetadata()).scopes
        self.assertEqual((scope.contract, scope.direction), ("CU2405", "bullish"))
        self.assertEqual(scope.evidence[0].quote, quote)

    def test_past_session_ends_when_the_report_returns_to_its_forecast(self):
        for prefix in ("", "核心观点："):
            with self.subTest(prefix=prefix):
                quote = prefix + "周一夜盘，玻璃弱势下跌，预计玻璃短期偏强。"
                scopes = extract_opinions([_block("b", 1, "paragraph", quote)], ReportMetadata()).scopes
                self.assertEqual([(s.direction, s.outlook_text) for s in scopes if s.direction],
                                 [("bullish", "预计玻璃短期偏强")])

    def test_multi_product_report_cannot_supply_an_implicit_target(self):
        blocks = [
            _block("title", 1, "paragraph", "期货研究报告|玻璃纯碱日报2024-03-14"),
            _block("outlook", 2, "paragraph", "预计短期维持宽幅区间运行。"),
        ]
        self.assertFalse(any(s.direction for s in extract_opinions(blocks, ReportMetadata()).scopes))

    def test_profiles_cover_the_observed_institutions_and_formats(self):
        self.assertEqual(len(PROFILES), 85)
        self.assertEqual(sum("html" in offers for offers in PROFILES.values()), 67)
        self.assertEqual(sum("pdf" in offers for offers in PROFILES.values()), 38)
        self.assertEqual(resolve_profile(None, "格林大华_214842", "pdf")[0], "格林大华")
        self.assertIsNone(resolve_profile("未收录机构", None, "html")[1])
        self.assertIsNone(resolve_profile("宝城期货股份有限公司", None, "html")[1])

    def test_scoped_institution_fields_keep_price_stances_and_skip_trade_actions(self):
        for issuer, fmt, blocks, expected in [
            ("格林大华期货", "pdf", [
                "焦炭：", "【操作建议】",
                "昨日夜盘焦炭到达支撑位2180，或迎来短期的横幅震荡走势，下方支撑转至2110。",
                "螺纹：", "【操作建议】", "震荡偏弱",
            ], {"j||short_term": "range", "rb||unspecified": "bearish"}),
            ("华融融达", "pdf", [
                "UR2405合约收于1996元/吨", "策略建议：", "震荡偏弱对待。关注下游供需。",
            ], {"ur||unspecified": "bearish"}),
            ("未收录机构", "html", [
                "铜：", "【主要观点】", "短期偏强", "【交易建议】", "逢低买入",
            ], {"cu||short_term": "bullish"}),
        ]:
            with self.subTest(issuer=issuer):
                sourced = [
                    replace(_block(str(index), index, "paragraph", quote),
                            location={"format": fmt, "page": 1, "element_index": index})
                    for index, quote in enumerate(blocks, 1)
                ]
                scopes = extract_opinions(sourced, ReportMetadata(institution=issuer)).scopes
                self.assertEqual({scope.scope_id: scope.direction for scope in scopes if scope.direction},
                                 expected)
                originals = {block.block_id: block.text for block in sourced}
                self.assertTrue(all(
                    e.quote in originals[e.block_id] for scope in scopes for e in scope.evidence
                ))

    def test_recap_stays_out_of_rules_and_fallback_until_new_outlook(self):
        text = [
            "【复盘】周度商品分析", "玉米：", "简评：本周玉米区间震荡为主。",
            "下周展望：预计棕榈油价格上涨。",
        ]
        blocks = [
            replace(_block(str(index), index, "paragraph", quote),
                    location={"format": "pdf", "page": 1})
            for index, quote in enumerate(text, 1)
        ]
        meta = ReportMetadata(institution="国金期货")
        self.assertEqual(extract_opinions(blocks[:3], meta).scopes, [])
        result = extract_opinions(blocks, meta)
        self.assertEqual({scope.scope_id: scope.direction for scope in result.scopes},
                         {"p||week:next": "bullish"})
        self.assertEqual(plan_fallback(result), [])

    def test_period_table_keeps_rows_with_look_up_and_uses_institution_alias(self):
        layout = [
            ("品种", (10, 10, 32, 20)),
            ("短期观点", (63, 10, 98, 20)),
            ("中期", (109, 10, 134, 20)),
            ("棕榈2405", (6, 42, 49, 52)),
            ("看涨", (70, 42, 89, 52)),
            ("看涨", (110, 42, 130, 52)),
        ]
        table = extract_strategy_table([
            {"text": quote, "bbox": box, "order": index}
            for index, (quote, box) in enumerate(layout)
        ])
        self.assertIsNotNone(table)
        blocks = [
            replace(_block(str(index), index, "table_cell", cell["text"], table=cell["table"]),
                    location={"format": "pdf", "page": 1, "bbox": cell["bbox"]})
            for index, cell in enumerate(table["cells"])
        ]
        result = extract_opinions(blocks, ReportMetadata(institution="宝城期货"))
        self.assertEqual({scope.scope_id: scope.direction for scope in result.scopes},
                         {"p|P2405|short_term": "bullish", "p|P2405|medium_term": "bullish"})

    def test_table_cells_build_three_period_scopes(self) -> None:
        """宝城铜 2404 的三个周期单元格各自成范围。"""
        blocks = [
            _block(
                "b-0001",
                1,
                "table_cell",
                "上涨",
                table={
                    "row_label": "铜",
                    "contract_text": "2404",
                    "headers": ["短期"],
                },
            ),
            _block(
                "b-0002",
                2,
                "table_cell",
                "震荡",
                table={
                    "row_label": "铜",
                    "contract_text": "2404",
                    "headers": ["中期"],
                },
            ),
            _block(
                "b-0003",
                3,
                "table_cell",
                "上涨",
                table={
                    "row_label": "铜",
                    "contract_text": "2404",
                    "headers": ["日内"],
                },
            ),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        self.assertEqual(
            set(scopes),
            {
                "cu|CU2404|short_term",
                "cu|CU2404|medium_term",
                "cu|CU2404|intraday",
            },
        )
        expected = {
            "cu|CU2404|short_term": ("bullish", "短期", "<=1w"),
            "cu|CU2404|medium_term": ("range", "中期", "2w-1mo"),
            "cu|CU2404|intraday": ("bullish", "日内", "当天"),
        }
        for scope_id, (direction, period_text, definition) in expected.items():
            scope = scopes[scope_id]
            self.assertEqual(scope.direction, direction)
            self.assertEqual(scope.contract, "CU2404")
            self.assertEqual(scope.period_text, period_text)
            self.assertEqual(scope.period_definition, definition)
            self.assertEqual(scope.statement_type, "unconditional")
            self.assertEqual(scope.review_state, "recognized")
            self.assertEqual(scope.source, "rule")
            self.assertTrue(scope.target_reliable)
            evidence = scope.evidence[0]
            self.assertEqual(evidence.kind, "outlook")
            self.assertEqual(evidence.rule_id, "table_direction")
            self.assertEqual(evidence.grade, "A")
            self.assertEqual(evidence.quote, scope.outlook_text)
            self.assertEqual(evidence.location["heading_path"], [])

    def test_paragraph_and_strategy(self) -> None:
        """大越铁矿石段落给出本周震荡并保留操作建议。"""
        text = "预计本周矿价维持震荡运行。I2405：890-915区间逢高抛空，止损925。"
        blocks = [
            _block("b-0001", 1, "paragraph", text, heading_path=["铁矿石"]),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        self.assertEqual(set(scopes), {"iron_ore||week:this"})
        scope = scopes["iron_ore||week:this"]
        self.assertEqual(scope.direction, "range")
        self.assertEqual(scope.statement_type, "unconditional")
        self.assertEqual(scope.review_state, "recognized")
        self.assertEqual(scope.source, "rule")
        self.assertEqual(scope.period_text, "本周")
        self.assertEqual(scope.period_definition, "本周")
        strategy = [item for item in scope.evidence if item.kind == "strategy"]
        self.assertEqual(len(strategy), 1)
        self.assertEqual(strategy[0].contract, "I2405")
        self.assertIn("逢高抛空", strategy[0].quote)

    def test_past_background_is_ignored(self) -> None:
        """昨日行情不作观点，只保留预计分句。"""
        blocks = [
            _block(
                "b-0001",
                1,
                "paragraph",
                "昨日铜价上涨，预计铜价下跌。",
                heading_path=["铜"],
            ),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        self.assertEqual(set(scopes), {"cu||unspecified"})
        scope = scopes["cu||unspecified"]
        self.assertEqual(scope.direction, "bearish")
        self.assertEqual(scope.outlook_text, "预计铜价下跌")
        self.assertFalse(any("昨日" in item.quote for item in scope.evidence))

    def test_opposite_conditional_branches_become_scenario(self) -> None:
        """两个相反条件分支只记录情景，不给出主方向。"""
        blocks = [
            _block(
                "b-0001",
                1,
                "paragraph",
                "若突破 70000，则看涨；若跌破 68000，则看跌。",
                heading_path=["铜"],
            ),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        scope = scopes["cu||unspecified"]
        self.assertIsNone(scope.direction)
        self.assertEqual(scope.statement_type, "scenario")
        self.assertEqual(scope.review_state, "unresolved")
        self.assertEqual(len(scope.conditions), 2)
        self.assertEqual(
            {item["direction"] for item in scope.conditions},
            {"bullish", "bearish"},
        )
        self.assertFalse(_fallback_eligible(scope))

    def test_otherwise_retains_scope_and_original_premise(self):
        text = "本周CU2404若不再回落且突破70,000，则看涨，否则看跌。"
        block = _block("condition", 1, "paragraph", text, heading_path=["铜"])
        [scope] = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual((scope.scope_id, scope.statement_type, scope.direction),
                         ("cu|CU2404|week:this", "scenario", None))
        self.assertEqual([(item["condition"], item["direction"]) for item in scope.conditions],
                         [("不再回落且突破70,000", "bullish"), ("否则", "bearish")])
        self.assertTrue(all(item.quote in text for item in scope.evidence))
        self.assertFalse(_fallback_eligible(scope))

    def test_fundamental_clause_only_supplies_a_reason(self):
        text = "预计铜价上涨，精铜库存将回落。"
        [scope] = extract_opinions(
            [_block("forecast", 1, "paragraph", text)], ReportMetadata()
        ).scopes
        self.assertEqual(scope.direction, "bullish")
        self.assertEqual([(item.kind, item.quote) for item in scope.evidence],
                         [("outlook", "预计铜价上涨"), ("reason", "精铜库存将回落")])

    def test_period_definitions_and_czce_contract_use_existing_scope_keys(self):
        blocks = [
            _block("period", 1, "paragraph", "中期为三周至两月。"),
            _block("forecast", 2, "paragraph", "预计中期TA405下跌。"),
        ]
        [scope] = extract_opinions(blocks, ReportMetadata()).scopes
        self.assertEqual((scope.scope_id, scope.period_definition, scope.direction),
                         ("ta|TA405|medium_term", "3w–2mo", "bearish"))

    def test_forecast_without_location_remains_under_review(self):
        block = replace(_block("forecast", 1, "paragraph", "预计铁矿石上涨。"), location={})
        [scope] = extract_opinions([block], ReportMetadata()).scopes
        self.assertEqual((scope.direction, scope.review_state, scope.reason_code),
                         (None, "review", "no_evidence"))
        self.assertFalse(_fallback_eligible(scope))

    def test_negated_view_is_never_inverted(self) -> None:
        """否定表述不反转方向，只记录复核原因。"""
        blocks = [
            _block("b-0001", 1, "paragraph", "不看涨", heading_path=["铜"]),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        scope = scopes["cu||unspecified"]
        self.assertIsNone(scope.direction)
        self.assertEqual(scope.review_state, "review")
        self.assertEqual(scope.reason_code, "negated_view")
        self.assertFalse(any(item.direction == "bearish" for item in result.scopes))

    def test_same_level_opposite_directions_conflict(self) -> None:
        """同等级相反方向标为复核冲突并保留双方证据。"""
        blocks = [
            _block("b-0001", 1, "paragraph", "铜价看涨。", heading_path=["铜"]),
            _block("b-0002", 2, "paragraph", "铜价看跌。", heading_path=["铜"]),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        scope = scopes["cu||unspecified"]
        self.assertIsNone(scope.direction)
        self.assertEqual(scope.review_state, "review")
        self.assertEqual(scope.reason_code, "direction_conflict")
        self.assertGreaterEqual(len(scope.evidence), 2)
        self.assertTrue(
            any(issue.code == "direction_conflict" for issue in result.issues)
        )

    def test_fundamental_background_keeps_evidence_without_a_model_task(self) -> None:
        text = "铜现货库存持续下降，现货成交改善。"
        blocks = [_block("b-0001", 1, "paragraph", text, heading_path=["铜"])]
        result = extract_opinions(blocks, ReportMetadata())
        scopes = {scope.scope_id: scope for scope in result.scopes}
        scope = scopes["cu||unspecified"]
        self.assertIsNone(scope.direction)
        self.assertIsNone(scope.source)
        self.assertEqual(scope.statement_type, "none")
        self.assertEqual(scope.review_state, "unresolved")
        self.assertEqual(scope.reason_code, "no_explicit_view")
        self.assertTrue(scope.target_reliable)
        self.assertEqual(scope.fallback_blocks, [])
        self.assertEqual(scope.evidence[0].quote, "铜现货库存持续下降")
        self.assertEqual(plan_fallback(result), [])

    def test_fallback_keeps_late_price_context_in_the_correct_scope(self):
        snippets = [
            "铜库存持续下降。",
            "铜库存持续下降。",
            "铜供应正在恢复。",
            "铜消费增长但需求仍不足。",
            "CU2405短期价格预计重心上移。",
            "短期铜价预计在两条均线间反复。",
        ]
        blocks = [_block(str(index), index, "paragraph", quote)
                  for index, quote in enumerate(snippets)]
        tasks = {task.scope_id: task for task in plan_fallback(
            extract_opinions(blocks, ReportMetadata())
        )}
        self.assertEqual(set(tasks), {"cu|CU2405|short_term", "cu||short_term"})
        self.assertEqual(tasks["cu|CU2405|short_term"].fragments[0].text, snippets[-2])
        self.assertEqual(tasks["cu||short_term"].fragments[0].text, snippets[-1])

    def test_fallback_does_not_send_labels_or_risk_and_prefers_later_outlook(self):
        snippets = [
            "图 1：铝库存情况",
            "铝产量增加。",
            "铝库存扩大。",
            "铝需求不足。",
            "铝供应恢复。",
            "铝产量增加。",
            "巴西食糖供应改善。",
            "预计铝价重心上移。",
            "风险提示：铝期货价格可能大幅下跌。",
            "昨日铝价回落。",
        ]
        blocks = [_block(str(index), index, "paragraph", quote, heading_path=["铝"])
                  for index, quote in enumerate(snippets)]
        [task] = plan_fallback(extract_opinions(blocks, ReportMetadata()))
        fragments = [fragment.text for fragment in task.fragments]
        self.assertIn("预计铝价重心上移。", fragments)
        self.assertEqual(len(fragments), 3)
        self.assertTrue(set(fragments) <= set(snippets[1:5]) | {"预计铝价重心上移。"})

    def test_fallback_accepts_an_implicit_price_subject_in_a_named_section(self):
        blocks = [
            _block("title", 1, "paragraph", "【棉花】"),
            _block("foreign", 2, "paragraph", "美国大豆产量预计继续增长。"),
            _block("market", 3, "paragraph", "预计价格中枢继续抬升。"),
        ]
        [task] = plan_fallback(extract_opinions(blocks, ReportMetadata()))
        self.assertEqual(task.scope_id, "cf||unspecified")
        self.assertEqual([fragment.text for fragment in task.fragments], [blocks[2].text])

    def test_support_does_not_include_the_other_clause_of_a_mixed_sentence(self):
        blocks = [
            _block("mixed", 1, "paragraph", "铝库存扩大，巴西食糖供应改善。"),
            _block("market", 2, "paragraph", "预计铝价重心上移。"),
        ]
        [task] = plan_fallback(extract_opinions(blocks, ReportMetadata()))
        self.assertEqual([fragment.text for fragment in task.fragments],
                         ["铝库存扩大", "预计铝价重心上移。"])

    def test_fallback_keeps_a_price_continuation_with_its_subject(self):
        quote = "原油：供应限制存续，价格保持高位震荡"
        result = extract_opinions([_block("view", 1, "paragraph", quote)], ReportMetadata())
        [task] = plan_fallback(result)
        self.assertEqual(task.scope_id, "sc||unspecified")
        self.assertEqual([fragment.text for fragment in task.fragments], [quote])

    def test_explicit_outlook_keeps_a_named_market_stance_after_background(self):
        cases = [
            ("【品种观点】海外政策或将调整棕榈油强势不改", "p"),
            ("【核心观点】需求变化仍需观察工业硅仍在筑底", "si"),
        ]
        for quote, product in cases:
            with self.subTest(quote=quote):
                result = extract_opinions([_block("view", 1, "paragraph", quote)], ReportMetadata())
                [task] = plan_fallback(result)
                self.assertEqual(task.product_id, product)
                self.assertEqual([fragment.text for fragment in task.fragments], [quote])

    def test_wrapped_view_uses_the_whole_sentence_and_original_coordinates(self):
        def line(index, left, top, right, quote):
            return replace(
                _block(str(index), index, "paragraph", quote),
                location={"format": "pdf", "page": 1, "bbox": [left, top, right, top + 12]},
            )

        lines = [
            line(1, 40, 100, 430, "预期：近期原料供应收紧、下游订单略有改善，预计本周纸浆价格维持震"),
            line(2, 40, 114, 155, "荡运行。"),
            line(3, 470, 113, 590, "原油走势偏空。"),
        ]
        blocks = _join_lines(lines)
        self.assertEqual(len(blocks), 2)
        scopes = {scope.scope_id: scope for scope in extract_opinions(blocks, ReportMetadata()).scopes}
        outlook = scopes["sp||week:this"]
        self.assertEqual(outlook.direction, "range")
        self.assertEqual(outlook.evidence[0].quote, "预计本周纸浆价格维持震荡运行")
        self.assertEqual(outlook.evidence[0].location["bbox"], [40, 100, 430, 126])

    def test_explicit_view_continuation_requires_an_unambiguous_subject(self):
        cases = [
            ("玻璃由于部分产线检修，区间震荡格局预计将持续。", "fg"),
            ("生猪本周出栏增加，价格中枢预计回落。", "lh"),
            ("玻璃与纯碱供应变化，价格中枢预计回落。", None),
            ("近期油脂涨势有所放缓，棕榈油相对抗跌，短期可能转为区间震荡。", None),
        ]
        for quote, product in cases:
            with self.subTest(quote=quote):
                result = extract_opinions([_block("view", 1, "paragraph", quote)], ReportMetadata())
                directions = {scope.product_id for scope in result.scopes if scope.direction}
                self.assertEqual(directions, {product} if product else set())

    def test_inline_product_heading_scopes_only_its_own_sections(self):
        blocks = [
            _block("metal", 1, "paragraph", "工业硅：下游采购仍以刚需为主。"),
            _block("metal-view", 2, "paragraph", "国内库存累积，预计短期偏弱。"),
            _block("industry", 3, "paragraph", "【能源】"),
            _block("oil-view", 4, "paragraph", "预计本周原油价格偏强。"),
            _block("unassigned", 5, "paragraph", "预计中期维持震荡。"),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        self.assertEqual(
            {scope.scope_id: scope.direction for scope in result.scopes if scope.direction},
            {"si||short_term": "bearish", "sc||week:this": "bullish"},
        )

    def test_scope_order_is_deterministic(self) -> None:
        """打乱输入块顺序后结果顺序与证据顺序不变。"""
        blocks = [
            _block(
                "b-0001",
                1,
                "table_cell",
                "上涨",
                table={
                    "row_label": "铜",
                    "contract_text": "2404",
                    "headers": ["短期"],
                },
            ),
            _block(
                "b-0002",
                2,
                "paragraph",
                "预计铜价上涨。",
                heading_path=["铜"],
            ),
            _block(
                "b-0003",
                3,
                "paragraph",
                "锌现货库存下降。",
                heading_path=["锌"],
            ),
        ]
        first = extract_opinions(blocks, ReportMetadata())
        second = extract_opinions(list(reversed(blocks)), ReportMetadata())
        self.assertEqual(
            [scope.scope_id for scope in first.scopes],
            [scope.scope_id for scope in second.scopes],
        )
        self.assertEqual(
            [[item.quote for item in scope.evidence] for scope in first.scopes],
            [[item.quote for item in scope.evidence] for scope in second.scopes],
        )
        self.assertEqual(first.scopes[-1].reason_code, "no_explicit_view")

    def test_explicit_directions_and_compound_phrases(self):
        cases = [
            ("白银：谨慎偏多", "ag||unspecified", "bullish"),
            ("玻璃短期维持震荡偏弱", "fg||short_term", "bearish"),
            ("纸浆区间偏强震荡", "sp||unspecified", "bullish"),
            ("豆油重点观点：震荡走弱", "y||unspecified", "bearish"),
            ("日内观点：白糖偏空", "sr||intraday", "bearish"),
            ("玉米价格预计窄幅波动", "c||unspecified", "range"),
            ("焦煤价格预计维持强势震荡", "jm||unspecified", "bullish"),
        ]
        for quote, scope_id, direction in cases:
            with self.subTest(quote=quote):
                [scope] = extract_opinions(
                    [_block("view", 1, "paragraph", quote)], ReportMetadata()
                ).scopes
                self.assertEqual((scope.scope_id, scope.direction), (scope_id, direction))
                self.assertEqual(scope.evidence[0].quote, quote)

    def test_condition_belongs_to_outlook_subject(self):
        cases = [
            ("工业硅日报（2024年3月21日）", "si"),
            ("某某期货棉花早报20240321", "cf"),
        ]
        for title, product_id in cases:
            with self.subTest(title=title):
                quote = "昨日主力报收5000元。若原油下跌，短期或震荡，谨防盘面反弹风险。"
                blocks = [
                    _block("title", 1, "paragraph", title),
                    _block("view", 2, "paragraph", quote),
                ]
                [scope] = extract_opinions(blocks, ReportMetadata()).scopes
                self.assertEqual(
                    (scope.scope_id, scope.direction, scope.statement_type),
                    (f"{product_id}||short_term", "range", "conditional"),
                )
                self.assertEqual(scope.conditions[0]["condition"], "原油下跌")
                self.assertEqual(scope.evidence[0].block_id, "view")
                self.assertIn(scope.evidence[0].quote, quote)

    def test_multi_product_title_leaves_missing_subject_for_review(self):
        blocks = [
            _block("title", 1, "paragraph", "铜铝日报（2024年3月21日）"),
            _block("view", 2, "paragraph", "若原油上涨，本周或震荡。"),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        self.assertFalse(any(scope.direction for scope in result.scopes))
        self.assertTrue(any(issue.code == "target_review" for issue in result.issues))

    def test_risks_and_closed_session_are_excluded_but_forecast_survives(self):
        blocks = [
            _block("risk", 1, "paragraph", "■ 风险提示"),
            _block("risk-item", 2, "paragraph", "原油价格大幅下跌，焦煤价格上涨。"),
            _block("view", 3, "paragraph", "后市展望："),
            _block("market", 4, "paragraph", "白糖盘中震荡上行，收报6200元，预计本周白糖偏弱。"),
        ]
        [scope] = extract_opinions(blocks, ReportMetadata()).scopes
        self.assertEqual((scope.scope_id, scope.direction), ("sr||week:this", "bearish"))
        self.assertEqual(scope.evidence[0].quote, "预计本周白糖偏弱")

    def test_product_level_strategy_is_preserved_without_creating_direction(self):
        blocks = [
            _block("title", 1, "paragraph", "焦炭日报"),
            _block("period", 2, "paragraph", "日内观点"),
            _block("label", 3, "paragraph", "【操作建议】"),
            _block("strategy", 4, "paragraph", "逢高做空，参考区间2200-2300。"),
        ]
        [scope] = extract_opinions(blocks, ReportMetadata()).scopes
        self.assertEqual(scope.scope_id, "j||unspecified")
        self.assertIsNone(scope.direction)
        self.assertEqual([(item.kind, item.quote) for item in scope.evidence],
                         [("strategy", "逢高做空，参考区间2200-2300")])

    def test_explicit_sections_keep_product_and_period_within_their_boundary(self):
        blocks = [
            _block("copper", 1, "paragraph", "【铜】"),
            _block("period", 2, "paragraph", "本周交易逻辑："),
            _block("copper-view", 3, "paragraph", "预计维持区间震荡。"),
            _block("risk", 4, "paragraph", "风险提示"),
            _block("risk-item", 5, "paragraph", "锌价可能回落。"),
            _block("aluminum", 6, "paragraph", "铝方面："),
            _block("aluminum-view", 7, "paragraph", "预计短期偏强。"),
            replace(_block("unassigned", 8, "paragraph", "预计短期走弱。"),
                    location={"page": 2}),
        ]
        result = extract_opinions(blocks, ReportMetadata())
        self.assertEqual(
            {scope.scope_id: scope.direction for scope in result.scopes},
            {"cu||week:this": "range", "al||short_term": "bullish"},
        )
        self.assertTrue(any(issue.code == "target_review" for issue in result.issues))

    def test_relative_view_keeps_the_subject_and_no_absolute_direction(self):
        blocks = [
            _block("title", 1, "paragraph", "燃料油数据日报"),
            _block("period", 2, "paragraph", "日内观点"),
            _block("relative", 3, "paragraph", "总体跟随原油走势。"),
        ]
        [scope] = extract_opinions(blocks, ReportMetadata()).scopes
        self.assertEqual((scope.scope_id, scope.direction, scope.reason_code),
                         ("fu||intraday", None, "relative_view"))
        self.assertEqual(scope.evidence[0].quote, "总体跟随原油走势")

    def test_section_does_not_promote_observations_or_explicit_trade_advice(self):
        blocks = [
            _block("section", 1, "paragraph", "【生猪】"),
            _block("recap", 2, "paragraph", "3月20日生猪价格整体下跌，随后小幅回落。"),
            _block("spot", 3, "paragraph", "本周产地现货价格继续小幅上涨。"),
            _block("view", 4, "paragraph", "预期：预计本周猪价震荡。"),
            _block("advice", 5, "paragraph", "LH2405合约建议日内偏空操作。"),
        ]
        scopes = {
            scope.scope_id: scope for scope in extract_opinions(blocks, ReportMetadata()).scopes
        }
        self.assertEqual(set(scopes), {"lh||week:this", "lh|LH2405|intraday"})
        self.assertEqual(scopes["lh||week:this"].direction, "range")
        advice = scopes["lh|LH2405|intraday"]
        self.assertIsNone(advice.direction)
        self.assertEqual(advice.evidence[0].kind, "strategy")

    def test_subject_context_does_not_leak_between_sources(self):
        blocks = [
            _block("main-title", 1, "paragraph", "铝日报"),
            replace(_block("attachment-view", 2, "paragraph", "预计价格下跌。"),
                    raw_article_id=2),
            replace(_block("attachment-title", 3, "paragraph", "锌日报"),
                    raw_article_id=3),
            replace(_block("zinc-view", 4, "paragraph", "预计价格上涨。"),
                    raw_article_id=3),
        ]
        result = extract_opinions(blocks, ReportMetadata(title="铝日报"))
        self.assertEqual(
            {scope.scope_id: scope.direction for scope in result.scopes},
            {"zn||unspecified": "bullish"},
        )
        self.assertTrue(any(issue.code == "target_review" for issue in result.issues))


class TestTableContractNormalization(unittest.TestCase):
    """品种列同时承载合约号时的规范化。"""

    def _scope_for(self, row_label: str, contract_text: str | None) -> Any:
        """执行一次单格规则并返回唯一范围。

        :param row_label: 表格行标签。
        :param contract_text: 表格记录的合约文本。
        :return: 范围结果。
        """
        block = _block(
            "b-0001",
            1,
            "table_cell",
            "上涨",
            table={
                "row": 2,
                "col": 2,
                "headers": ["走势", "短期"],
                "row_label": row_label,
                "contract_text": contract_text,
            },
        )
        result = extract_opinions([block], ReportMetadata())
        self.assertEqual(len(result.scopes), 1)
        return result.scopes[0]

    def test_row_label_with_digits(self) -> None:
        """「铜2404」应得到 ``cu|CU2404|short_term``。"""
        scope = self._scope_for("铜2404", None)
        self.assertEqual(scope.scope_id, "cu|CU2404|short_term")
        self.assertEqual(scope.direction, "bullish")

    def test_row_label_with_code_prefix(self) -> None:
        """「CU2404」按代码前缀识别品种与合约。"""
        scope = self._scope_for("CU2404", None)
        self.assertEqual(scope.scope_id, "cu|CU2404|short_term")
        self.assertEqual(scope.direction, "bullish")

    def test_separate_contract_text(self) -> None:
        """「铜」加独立合约列「2404」同样组合。"""
        scope = self._scope_for("铜", "2404")
        self.assertEqual(scope.scope_id, "cu|CU2404|short_term")

    def test_invalid_month_falls_back_to_product_level(self) -> None:
        """末两位不是 01～12 时不生成合约。"""
        scope = self._scope_for("铜", "9999")
        self.assertEqual(scope.scope_id, "cu||short_term")


class TestProductDisambiguation(unittest.TestCase):
    """品种别名歧义与新词表覆盖。"""

    def _scopes(self, text: str, heading: str) -> list[Any]:
        """跑一遍规则并返回范围列表。

        :param text: 正文。
        :param heading: 标题路径。
        :return: 范围列表。
        """
        blocks = [_block("b-0001", 1, "paragraph", text, heading_path=[heading])]
        return extract_opinions(blocks, ReportMetadata()).scopes

    def test_alumina_is_not_aluminum(self) -> None:
        """「氧化铝」应归到 ``ao``，不能误匹配成 ``al``。"""
        scopes = self._scopes("氧化铝方面，预计短期偏强。", "氧化铝")
        scope_ids = [scope.scope_id for scope in scopes]
        self.assertTrue(any(scope.startswith("ao|") for scope in scope_ids))
        self.assertFalse(any(scope.startswith("al|") for scope in scope_ids))

    def test_new_products_are_recognized(self) -> None:
        """甲醇、生猪、国际铜、低硫燃料油都能识别。"""
        cases = {
            "甲醇预计上涨，生猪维持震荡。": ("ma|", "lh|"),
            "国际铜预计上涨，低硫燃料油偏弱。": ("bc|", "lu|"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                scope_ids = [scope.scope_id for scope in self._scopes(text, "品种")]
                for prefix in expected:
                    self.assertTrue(any(item.startswith(prefix) for item in scope_ids))

    def test_longer_alias_wins(self) -> None:
        """「玉米淀粉」不被截成「玉米」。"""
        scope_ids = [scope.scope_id for scope in self._scopes("玉米淀粉预计上涨。", "品种")]
        self.assertTrue(any(item.startswith("cs|") for item in scope_ids))
        self.assertFalse(any(item.startswith("c|") for item in scope_ids))

    def test_limited_momentum_is_not_bullish(self) -> None:
        """「缺乏上涨动力」「上涨空间有限」不得记成看多。"""
        cases = [
            ("电解铝短线受消费压制缺乏上涨动力。", "铝"),
            ("铜价上涨动力不足。", "铜"),
            ("预计铜价上涨空间有限。", "铜"),
        ]
        for text, heading in cases:
            with self.subTest(text=text):
                scopes = self._scopes(text, heading)
                self.assertFalse(any(scope.direction == "bullish" for scope in scopes))
                self.assertTrue(
                    any(scope.reason_code == "negated_view" for scope in scopes)
                )


if __name__ == "__main__":
    unittest.main()
