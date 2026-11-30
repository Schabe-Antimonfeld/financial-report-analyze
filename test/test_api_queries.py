"""查询层单元测试：游标、筛选条件与日度聚合口径。"""

from __future__ import annotations

import datetime
import unittest
from unittest.mock import patch

from backend.api_queries import (
    FACET_CONTRACT_LIMIT,
    OpinionFilters,
    UNKNOWN_SORT_DAY,
    aggregate_trends,
    build_opinion_where,
    decode_cursor,
    encode_cursor,
    get_evidence_document,
    get_evidence_source,
    get_query_facets,
    get_trend_points,
)
from backend.config import Settings
from backend.errors import CursorError, QueryLimitError

DAY = datetime.date(2024, 3, 1)


def make_row(
    *,
    group: str = "g1",
    institution: str = "宝城期货",
    direction: str | None = "bullish",
    contract_key: str = "",
    definition: str | None = "<=1w",
    statement: str = "unconditional",
    source: str = "rule",
    day: datetime.date = DAY,
    article_id: int = 1,
) -> dict[str, object]:
    """构造一条聚合输入行。"""
    return {
        "report_group_key": group.encode("utf-8").ljust(32, b"\x00"),
        "raw_article_id": article_id,
        "institution": institution,
        "published_on": day,
        "direction": direction,
        "contract_key": contract_key,
        "period_definition": definition,
        "statement_type": statement,
        "source": source,
        "review_state": "recognized",
        "id": article_id,
    }


class CursorTest(unittest.TestCase):
    """游标编解码与筛选绑定。"""

    def test_roundtrip(self) -> None:
        """编码后能还原日期与 ID。"""
        filters = OpinionFilters(product_id="cu")
        token = encode_cursor(DAY, 501, filters)
        self.assertEqual(decode_cursor(token, filters), (DAY, 501))

    def test_filter_change_is_rejected(self) -> None:
        """筛选变化后旧游标不能继续使用。"""
        token = encode_cursor(DAY, 501, OpinionFilters(product_id="cu"))
        with self.assertRaises(CursorError):
            decode_cursor(token, OpinionFilters(product_id="al"))

    def test_broken_token_is_rejected(self) -> None:
        """非法 base64 与缺字段都报游标错误。"""
        with self.assertRaises(CursorError):
            decode_cursor("not-base64!!", OpinionFilters())
        with self.assertRaises(CursorError):
            decode_cursor("eyJkIjoiMjAyNC0wMy0wMSJ9", OpinionFilters())

    def test_unknown_day_cursor(self) -> None:
        """未知发布日期用内部最早日期作游标值。"""
        filters = OpinionFilters()
        token = encode_cursor(UNKNOWN_SORT_DAY, 9, filters)
        self.assertEqual(decode_cursor(token, filters), (UNKNOWN_SORT_DAY, 9))


class WhereBuilderTest(unittest.TestCase):
    """参数化筛选条件。"""

    def test_date_range_excludes_unknown_day_once(self) -> None:
        """显式日期筛选排除内部占位日期，且只加一次条件。"""
        conditions, parameters = build_opinion_where(
            OpinionFilters(from_date=DAY, to_date=DAY)
        )
        self.assertEqual(conditions.count("o.sort_day <> %s"), 1)
        self.assertEqual(parameters.count(UNKNOWN_SORT_DAY), 1)
        self.assertEqual(conditions.count("o.sort_day >= %s"), 1)
        self.assertEqual(conditions.count("o.sort_day <= %s"), 1)

    def test_declared_filters_are_parameterized(self) -> None:
        """合约统一大写，机构模糊匹配，期限 unspecified 走 IS NULL。"""
        conditions, parameters = build_opinion_where(
            OpinionFilters(
                institution="宝城",
                contract="cu2404",
                product_id="cu",
                period_key="short_term",
                period_definition="unspecified",
                direction="bullish",
                source="rule",
                review_state="recognized",
            )
        )
        self.assertIn("o.contract_key = %s", conditions)
        self.assertIn("cu2404".upper(), parameters)
        self.assertIn("r.institution LIKE %s", conditions)
        self.assertIn("%宝城%", parameters)
        self.assertIn("o.period_definition IS NULL", conditions)
        self.assertIn("o.review_state = %s", conditions)

    def test_cursor_adds_keyset_condition(self) -> None:
        """游标使用 ``(sort_day, id)`` 键集条件。"""
        conditions, parameters = build_opinion_where(
            OpinionFilters(), (DAY, 501)
        )
        self.assertIn("(o.sort_day < %s OR (o.sort_day = %s AND o.id < %s))", conditions)
        self.assertEqual(parameters[-3:], [DAY, DAY, 501])


class AggregateTrendsTest(unittest.TestCase):
    """日度分布口径。"""

    def test_one_vote_per_institution_per_day(self) -> None:
        """两个机构一天一多一空，各计一票，比例为各半。"""
        rows = [
            make_row(group="g1", institution="宝城期货", direction="bullish"),
            make_row(group="g2", institution="大越期货", direction="bearish"),
        ]
        points = aggregate_trends(rows)
        self.assertEqual(len(points), 1)
        point = points[0]
        self.assertEqual(point["date"], "2024-03-01")
        self.assertEqual((point["bullish_count"], point["bearish_count"]), (1, 1))
        self.assertEqual(point["institution_count"], 2)
        self.assertEqual(point["report_count"], 2)
        self.assertEqual(point["ratios"], {"bullish": 0.5, "bearish": 0.5, "range": 0.0})

    def test_same_institution_conflict_counts_as_mixed(self) -> None:
        """同机构同口径方向冲突只计一票分歧，不进方向分母。"""
        rows = [
            make_row(group="g1", direction="bullish"),
            make_row(group="g2", direction="bearish"),
        ]
        point = aggregate_trends(rows)[0]
        self.assertEqual(point["mixed_count"], 1)
        self.assertEqual(
            point["bullish_count"] + point["bearish_count"] + point["range_count"], 0
        )
        self.assertEqual(point["ratios"], {"bullish": None, "bearish": None, "range": None})
        self.assertEqual(point["institution_count"], 1)
        self.assertEqual(point["report_count"], 2)

    def test_conditional_direction_is_coverage_only(self) -> None:
        """条件观点即使有方向也不进入多空分母。"""
        point = aggregate_trends(
            [make_row(direction="bullish", statement="conditional")]
        )[0]
        self.assertEqual(point["bullish_count"], 0)
        self.assertEqual(point["conditional_count"], 1)
        self.assertEqual(
            point["ratios"], {"bullish": None, "bearish": None, "range": None}
        )

    def test_single_report_conflict_counts_as_mixed(self) -> None:
        """同一报告内两个合约方向相反时计机构分歧，不算未明确。"""
        rows = [
            make_row(group="g1", contract_key="CU2404", direction="bullish"),
            make_row(group="g1", contract_key="CU2405", direction="bearish"),
        ]
        point = aggregate_trends(rows)[0]
        self.assertEqual(point["mixed_count"], 1)
        self.assertEqual(point["unresolved_count"], 0)
        self.assertEqual(point["bullish_count"], 0)
        self.assertEqual(point["bearish_count"], 0)
        self.assertEqual(point["report_count"], 1)
        self.assertEqual(
            point["ratios"], {"bullish": None, "bearish": None, "range": None}
        )

    def test_unconditional_direction_still_votes(self) -> None:
        """同机构一条条件、一条无条件时，无条件那条正常计票。"""
        rows = [
            make_row(group="g1", direction="bullish", statement="conditional"),
            make_row(group="g2", direction="bullish", statement="unconditional"),
        ]
        point = aggregate_trends(rows)[0]
        self.assertEqual(point["bullish_count"], 1)
        self.assertEqual(point["conditional_count"], 1)
        self.assertEqual(point["ratios"]["bullish"], 1.0)

    def test_product_level_view_wins_over_contracts(self) -> None:
        """同时有品种级判断时优先采用，不因合约方向不同计分歧。"""
        rows = [
            make_row(group="g1", contract_key="", direction="bullish"),
            make_row(group="g1", contract_key="CU2404", direction="bearish"),
        ]
        point = aggregate_trends(rows)[0]
        self.assertEqual(point["bullish_count"], 1)
        self.assertEqual(point["mixed_count"], 0)
        self.assertEqual(point["report_count"], 1)

    def test_duplicate_report_group_counts_once(self) -> None:
        """同一报告组的多条合约观点只算一份报告、一票。"""
        rows = [
            make_row(group="g1", contract_key="CU2404", direction="bullish"),
            make_row(group="g1", contract_key="CU2405", direction="bullish"),
        ]
        point = aggregate_trends(rows)[0]
        self.assertEqual(point["report_count"], 1)
        self.assertEqual(point["bullish_count"], 1)

    def test_conditional_and_unresolved_are_coverage_only(self) -> None:
        """条件观点与未明确只计覆盖，不进入多空震荡分母。"""
        rows = [
            make_row(group="g1", direction=None, statement="conditional"),
            make_row(group="g2", direction=None, statement="none"),
        ]
        point = aggregate_trends(rows)[0]
        self.assertEqual(point["conditional_count"], 1)
        self.assertEqual(point["unresolved_count"], 1)
        self.assertEqual(point["ratios"]["bullish"], None)
        self.assertEqual(point["institution_count"], 1)

    def test_period_definitions_are_separate_series(self) -> None:
        """同名周期不同定义拆成不同系列。"""
        rows = [
            make_row(group="g1", definition="<=1w"),
            make_row(group="g2", definition="2w-1mo"),
        ]
        points = aggregate_trends(rows)
        self.assertEqual(
            {point["period_definition"] for point in points}, {"<=1w", "2w-1mo"}
        )
        self.assertTrue(all(point["bullish_count"] == 1 for point in points))

    def test_null_definition_is_kept(self) -> None:
        """没有期限定义的观点单独成系列。"""
        point = aggregate_trends([make_row(definition=None)])[0]
        self.assertIsNone(point["period_definition"])
        self.assertEqual(point["date"], "2024-03-01")

    def test_empty_input_returns_no_points(self) -> None:
        """没有数据时不构造假 0% 点。"""
        self.assertEqual(aggregate_trends([]), [])


class EvidenceDocumentTest(unittest.TestCase):
    """完整原文文件：与摘录接口的区别、大小上限、编码探测。"""

    def row(self, **overrides):
        row = {
            "content_hash": "a" * 64,
            "file_format": "html",
            "byte_size": 10,
            "relative_path": "data1/20240301/a.html",
        }
        row.update(overrides)
        return row

    def test_html_returns_whole_file_with_encoding(self):
        """HTML 返回整篇字节并探测编码，而不是只给摘录。"""
        content = '<html><head><meta charset="gbk"></head><body>中文正文</body></html>'.encode("gbk")
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.side_effect = [self.row(byte_size=len(content)), {"content": content}]
            document = get_evidence_document(1, settings=Settings(api_max_source_bytes=1024))
        self.assertEqual(document["content"], content)
        self.assertEqual(document["media_type"], "text/html")
        # 解析器把 gbk 归一到 gb18030，两者都能正确解码
        self.assertTrue(str(document["encoding"]).startswith("gb"))
        self.assertEqual(document["relative_path"], "data1/20240301/a.html")
        self.assertEqual(document["byte_size"], len(content))

    def test_pdf_has_no_encoding(self):
        """PDF 不做编码探测，直接给字节与媒体类型。"""
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.side_effect = [self.row(file_format="pdf", byte_size=4), {"content": b"%PDF"}]
            document = get_evidence_document(1, settings=Settings())
        self.assertEqual((document["content"], document["media_type"]), (b"%PDF", "application/pdf"))
        self.assertIsNone(document["encoding"])

    def test_size_limit_is_checked_before_reading_blob(self):
        """超过上限只查一次，不会把 BLOB 读进内存。"""
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.return_value = self.row(byte_size=100)
            with self.assertRaises(QueryLimitError) as raised:
                get_evidence_document(1, settings=Settings(api_max_source_bytes=10))
        self.assertEqual(raised.exception.code, "source_too_large")
        self.assertEqual(cursor.execute.call_count, 1)

    def test_missing_evidence_returns_none(self):
        """证据不存在返回 None，由路由转 404。"""
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.return_value = None
            self.assertIsNone(get_evidence_document(1, settings=Settings()))

    def test_unsupported_format_returns_none(self):
        """格式不在白名单时按不存在处理。"""
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.return_value = self.row(file_format="docx")
            self.assertIsNone(get_evidence_document(1, settings=Settings()))


class QueryFacetsTest(unittest.TestCase):
    """筛选面板取值：词表 + 库里实际分布。"""

    def test_products_periods_contracts(self):
        """品种来自词表，周期按条数排序，词表外周期与合约来自库。"""
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchall.side_effect = [
                [
                    {"period_key": "short_term", "c": 5},
                    {"period_key": "intraday", "c": 2},
                    {"period_key": "custom", "c": 1},
                ],
                [
                    {"contract_key": "CU2404", "product_id": "cu", "c": 3},
                    {"contract_key": "RB2405", "product_id": "rb", "c": 1},
                ],
            ]
            facets = get_query_facets(settings=Settings())

        self.assertTrue(facets["products"])
        first = facets["products"][0]
        self.assertEqual(set(first), {"value", "label", "hint", "code"})
        self.assertIn({"value": "cu", "label": "铜", "hint": "SHFE", "code": "CU"}, facets["products"])

        values = [item["value"] for item in facets["periods"]]
        self.assertEqual(values[0], "short_term")
        self.assertEqual(values.count("unspecified"), 1)
        self.assertIn("custom", values)
        unspecified = next(item for item in facets["periods"] if item["value"] == "unspecified")
        self.assertEqual(unspecified["label"], "未指定")

        self.assertEqual(
            [(item["value"], item["product_id"]) for item in facets["contracts"]],
            [("CU2404", "cu"), ("RB2405", "rb")],
        )
        self.assertIn("3 条", facets["contracts"][0]["hint"])

    def test_limit_is_applied_to_contracts(self):
        """合约查询带上数量上限，避免下拉框过大。"""
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchall.side_effect = [[], []]
            get_query_facets(settings=Settings())
        executed = [
            call.args[1]
            for call in cursor.execute.call_args_list
            if len(call.args) > 1 and call.args[1]
        ]
        self.assertEqual(executed[-1], (FACET_CONTRACT_LIMIT,))


class QueryLimitTest(unittest.TestCase):
    def test_trend_rejects_wide_date_range_before_opening_connection(self):
        with patch("backend.api_queries.open_connection") as connect:
            with self.assertRaises(QueryLimitError) as raised:
                get_trend_points(
                    product_id="cu", period_key="short_term", from_date=DAY,
                    to_date=DAY + datetime.timedelta(days=7), settings=Settings(api_max_trend_days=7),
                )
            connect.assert_not_called()
        self.assertEqual(raised.exception.code, "trend_range_too_large")

    def test_trend_limits_sql_rows_and_rejects_partial_results(self):
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchall.return_value = [make_row(), make_row()]
            with self.assertRaises(QueryLimitError) as raised:
                get_trend_points(
                    product_id="cu", period_key="short_term", from_date=DAY,
                    to_date=DAY, settings=Settings(api_max_trend_rows=1),
                )
        self.assertEqual(raised.exception.code, "trend_rows_exceeded")
        self.assertIn("LIMIT %s", cursor.execute.call_args.args[0])
        self.assertEqual(cursor.execute.call_args.args[1][-1], 2)

    def test_html_excerpt_queries_metadata_only(self):
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.return_value = {
                "content_hash": "a" * 64, "quote": "Excerpt", "location": '{"heading_path":["Heading"]}',
                "file_format": "html", "byte_size": 500,
            }
            source = get_evidence_source(1, settings=Settings(api_max_source_bytes=100))
        self.assertEqual((source["quote"], source["heading_path"]), ("Excerpt", ["Heading"]))
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertNotIn("c.content,", cursor.execute.call_args.args[0])

    def test_pdf_checks_size_before_requesting_bytes(self):
        row = {
            "content_hash": "a" * 64, "quote": "Excerpt", "location": None,
            "file_format": "pdf", "byte_size": 4,
        }
        with patch("backend.api_queries.open_connection") as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value
            cursor.fetchone.return_value = row
            with self.assertRaises(QueryLimitError) as raised:
                get_evidence_source(1, settings=Settings(api_max_source_bytes=3))
            self.assertEqual(raised.exception.code, "source_too_large")
            self.assertEqual(cursor.execute.call_count, 1)
            cursor.fetchone.side_effect = [row, {"content": b"%PDF"}]
            source = get_evidence_source(1, settings=Settings(api_max_source_bytes=4))
        self.assertEqual((source["content"], source["media_type"]), (b"%PDF", "application/pdf"))
        self.assertEqual(cursor.execute.call_args.args[1], (row["content_hash"], 4))


if __name__ == "__main__":
    unittest.main()
