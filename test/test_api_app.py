"""FastAPI 应用装配测试（不启动服务、不连数据库）。"""

from __future__ import annotations

import asyncio
import json
import unittest
from threading import Event
from unittest.mock import patch

from backend.api import create_app
from backend.config import Settings
from backend.errors import DatabaseUnavailableError, QueryLimitError


class AppRouteTest(unittest.TestCase):
    """路由与错误处理是否装配。"""

    def test_required_routes_exist(self) -> None:
        """交付接口、筛选面板与完整原文接口都应注册。"""
        app = create_app(Settings())
        paths = app.openapi()["paths"]
        for expected in (
            "/health",
            "/meta/facets",
            "/opinions",
            "/opinions/{opinion_id}",
            "/opinion-trends",
            "/evidence/{evidence_id}/source",
            "/evidence/{evidence_id}/document",
        ):
            with self.subTest(path=expected):
                self.assertIn(expected, paths)

    def test_openapi_schema_is_built(self) -> None:
        """OpenAPI 能生成，保证 /docs 可用。"""
        app = create_app(Settings())
        schema = app.openapi()
        self.assertEqual(schema["info"]["title"], "期货研报观点")
        self.assertIn("/opinions", schema["paths"])


class AppSecurityTest(unittest.IsolatedAsyncioTestCase):
    async def request(self, app, path, *, token=None, query=b""):
        headers = [] if token is None else [(b"authorization", b"Bearer " + token)]
        scope = {
            "type": "http", "method": "GET", "path": path, "query_string": query,
            "headers": headers, "scheme": "http", "http_version": "1.1",
        }
        messages = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)
        return messages[0]["status"], dict(messages[0]["headers"]), json.loads(messages[1]["body"])

    async def request_raw(self, app, path, *, token=None, query=b""):
        """返回原始字节，用于文件类响应（JSON 解析会失败）。"""
        headers = [] if token is None else [(b"authorization", b"Bearer " + token)]
        scope = {
            "type": "http", "method": "GET", "path": path, "query_string": query,
            "headers": headers, "scheme": "http", "http_version": "1.1",
        }
        messages = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)
        body = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        return messages[0]["status"], dict(messages[0]["headers"]), body

    async def test_query_routes_require_token(self):
        app = create_app(Settings(api_token="test-token"))
        paths = (
            "/health",
            "/meta/facets",
            "/opinions",
            "/opinions/1",
            "/opinion-trends",
            "/evidence/1/source",
            "/evidence/1/document",
        )
        with patch("backend.api.list_opinions", return_value={"items": []}) as query:
            for path in paths:
                with self.subTest(path=path):
                    status, headers, _ = await self.request(app, path)
                    self.assertEqual(status, 401)
                    self.assertEqual(headers[b"www-authenticate"], b"Bearer")
            status, _, _ = await self.request(app, "/opinions", token=b"wrong-token")
            self.assertEqual(status, 401)
            query.assert_not_called()
            status, _, body = await self.request(app, "/opinions", token=b"test-token")
            self.assertEqual((status, body), (200, {"items": []}))

    async def test_missing_configuration_and_database_errors(self):
        status, _, body = await self.request(create_app(Settings()), "/opinions")
        self.assertEqual((status, body["error"]), (503, "api_auth_unconfigured"))
        app = create_app(Settings(api_token="test-token"))
        with patch("backend.api.list_opinions", side_effect=DatabaseUnavailableError("internal details")):
            status, _, body = await self.request(app, "/opinions", token=b"test-token")
        self.assertEqual((status, body["error"]), (503, "database_unavailable"))
        self.assertNotIn("internal details", body["detail"])

    async def test_evidence_document_returns_whole_file(self):
        """完整原文接口：整篇字节、按真实编码声明 charset、带来源头。"""
        app = create_app(Settings(api_token="test-token"))
        document = {
            "format": "html",
            "content": "<html>整篇原文</html>".encode("gbk"),
            "media_type": "text/html",
            "encoding": "gbk",
            "relative_path": "data1/20240301/宝城期货_210703.html",
            "byte_size": 21,
        }
        with patch("backend.api.get_evidence_document", return_value=document):
            status, headers, body = await self.request_raw(
                app, "/evidence/9/document", token=b"test-token"
            )
        self.assertEqual(status, 200)
        self.assertEqual(body, document["content"])
        self.assertIn("text/html", headers[b"content-type"].decode())
        self.assertIn("charset=gbk", headers[b"content-type"].decode())
        self.assertEqual(headers[b"x-evidence-bytes"], b"21")
        self.assertIn(b"data1/20240301", headers[b"x-evidence-path"])
        self.assertIn(b"sandbox", headers[b"content-security-policy"])
        self.assertTrue(headers[b"content-disposition"].startswith(b"inline;"))

    async def test_evidence_document_errors(self):
        """证据不存在 404，超过大小上限 413。"""
        app = create_app(Settings(api_token="test-token"))
        with patch("backend.api.get_evidence_document", return_value=None):
            status, _, _ = await self.request_raw(
                app, "/evidence/404/document", token=b"test-token"
            )
        self.assertEqual(status, 404)

        error = QueryLimitError("太大", code="source_too_large")
        with patch("backend.api.get_evidence_document", side_effect=error):
            status, _, _ = await self.request_raw(
                app, "/evidence/9/document", token=b"test-token"
            )
        self.assertEqual(status, 413)

    async def test_meta_facets_returns_dropdown_values(self):
        """筛选面板返回品种、周期、合约三组取值。"""
        app = create_app(Settings(api_token="test-token"))
        facets = {
            "products": [{"value": "cu", "label": "铜", "hint": "SHFE", "code": "CU"}],
            "periods": [{"value": "short_term", "label": "短期", "hint": "<=1w · 5 条"}],
            "contracts": [{"value": "CU2404", "label": "CU2404", "hint": "3 条", "product_id": "cu"}],
        }
        with patch("backend.api.get_query_facets", return_value=facets) as facets_call:
            status, _, body = await self.request(
                app, "/meta/facets", token=b"test-token"
            )
        self.assertEqual((status, body), (200, facets))
        facets_call.assert_called_once()

    async def test_query_limits_return_documented_status_codes(self):
        app = create_app(Settings(api_token="test-token", api_max_trend_days=1))
        query = b"product_id=cu&period_key=intraday&from_date=2024-03-01&to_date=2024-03-02"
        status, _, body = await self.request(app, "/opinion-trends", token=b"test-token", query=query)
        self.assertEqual((status, body["error"]), (422, "trend_range_too_large"))

        error = QueryLimitError("Evidence exceeds the configured size limit", code="source_too_large")
        with patch("backend.api.get_evidence_source", side_effect=error):
            status, _, body = await self.request(app, "/evidence/1/source", token=b"test-token")
        self.assertEqual((status, body["error"]), (413, "source_too_large"))

    async def test_concurrency_limit_releases_slot_after_query(self):
        app = create_app(Settings(api_token="test-token", api_max_concurrent=1))
        entered, release = Event(), Event()

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Test timed out waiting to release the query")
            return {"items": []}

        with patch("backend.api.list_opinions", side_effect=blocked):
            first = asyncio.create_task(self.request(app, "/opinions", token=b"test-token"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                status, headers, body = await self.request(app, "/opinions", token=b"test-token")
                self.assertEqual((status, body["error"]), (429, "query_busy"))
                self.assertEqual(headers[b"retry-after"], b"1")
            finally:
                release.set()
                self.assertEqual((await first)[0], 200)
            self.assertEqual((await self.request(app, "/opinions", token=b"test-token"))[0], 200)


if __name__ == "__main__":
    unittest.main()
