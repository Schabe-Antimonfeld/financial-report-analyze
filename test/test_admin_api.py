"""管理端接口装配测试：登录、鉴权、上传、修正与完整源文件下载。

与 ``test_api_app.py`` 一样直接调用 ASGI 应用，不启动服务、不连数据库。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import unittest
from unittest.mock import patch

from backend.admin_api import ADMIN_COOKIE
from backend.api import create_app
from backend.config import AdminSettings, Settings
from backend.errors import AdminValidationError, QueryLimitError
from backend.models import AnalysisResult, ReportMetadata

ADMIN_TOKEN = "admin-secret-token"
API_TOKEN = "readonly-token"


def admin_settings(**overrides) -> Settings:
    """构造带管理令牌的配置。"""
    values = {"token": ADMIN_TOKEN}
    values.update(overrides)
    return Settings(api_token=API_TOKEN, admin=AdminSettings(**values))


def multipart_body(files, fields=None):
    """组装 multipart/form-data 请求体。"""
    boundary = "----dsh-admin-test"
    chunks: list[bytes] = []
    for name, value in (fields or {}).items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    for name, filename, content in files:
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            + content
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class AsgiCase(unittest.IsolatedAsyncioTestCase):
    """直接驱动 ASGI 应用的小工具。"""

    async def request(
        self,
        app,
        path,
        *,
        method: str = "GET",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        query: bytes = b"",
    ):
        raw_headers = [
            (key.lower().encode("latin-1"), value.encode("latin-1"))
            for key, value in (headers or {}).items()
        ]
        if body:
            raw_headers.append((b"content-length", str(len(body)).encode()))
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query,
            "headers": raw_headers,
            "scheme": "http",
            "http_version": "1.1",
            "client": ("127.0.0.1", 12345),
        }
        messages: list[dict] = []
        delivered = False
        finished = asyncio.Event()

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body}
            # FileResponse 会并行监听断开事件；等响应体发完再断开，
            # 否则流式响应会被当成客户端提前关闭而丢掉正文。
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                finished.set()

        await app(scope, receive, send)
        status = messages[0]["status"]
        header_map: dict[str, str] = {}
        cookies: list[str] = []
        for key, value in messages[0]["headers"]:
            name, text = key.decode("latin-1"), value.decode("latin-1")
            header_map[name.lower()] = text
            if name.lower() == "set-cookie":
                cookies.append(text)
        payload = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        return status, header_map, cookies, payload

    @staticmethod
    def json_body(payload: bytes):
        return json.loads(payload.decode("utf-8"))

    @staticmethod
    def cookie_value(set_cookie: str) -> str:
        return set_cookie.split(";", 1)[0]


class AdminPageTest(AsgiCase):
    async def test_root_redirects_to_admin_and_favicon(self):
        """访问根路径跳到管理台，站点图标也指向管理台图标，避免 404。"""
        app = create_app(admin_settings())
        status, headers, _, _ = await self.request(app, "/")
        self.assertEqual(status, 307)
        self.assertEqual(headers["location"], "/admin")
        status, headers, _, _ = await self.request(app, "/favicon.ico")
        self.assertEqual(status, 307)
        self.assertEqual(headers["location"], "/admin/static/favicon.svg")

    async def test_page_and_assets_are_public_but_framed_out(self):
        """页面本身的正文不依赖登录，靠接口鉴权；页面禁止被第三方嵌套。"""
        app = create_app(admin_settings())
        status, headers, _, body = await self.request(app, "/admin")
        self.assertEqual(status, 200)
        self.assertIn("数据管理台", body.decode("utf-8"))
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        self.assertEqual(headers["cache-control"], "no-store")

    async def test_static_assets_are_whitelisted(self):
        """只允许白名单里的三个静态文件。"""
        app = create_app(admin_settings())
        status, headers, _, body = await self.request(app, "/admin/static/admin.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["content-type"])
        self.assertIn(b"admin", body)
        for name in ("../admin_api.py", "secret.txt", "index.html"):
            with self.subTest(name=name):
                status, _, _, _ = await self.request(app, f"/admin/static/{name}")
                self.assertEqual(status, 404)

    async def test_page_reports_missing_token(self):
        """未配置管理令牌时页面仍可打开，接口返回 503 由前端提示。"""
        app = create_app(Settings(api_token=API_TOKEN))
        status, _, _, _ = await self.request(app, "/admin")
        self.assertEqual(status, 200)


class AdminAuthTest(AsgiCase):
    async def test_unconfigured_admin_returns_503(self):
        """没有 admin.token 时管理接口一律 503。"""
        app = create_app(Settings(api_token=API_TOKEN))
        status, _, _, body = await self.request(app, "/admin/overview")
        self.assertEqual(status, 503)
        self.assertEqual(self.json_body(body)["error"], "admin_auth_unconfigured")

    async def test_admin_routes_require_admin_token(self):
        """缺令牌和错令牌都是 401；只读令牌不能进管理端。"""
        app = create_app(admin_settings())
        for headers in (
            None,
            {"authorization": "Bearer wrong"},
            {"authorization": f"Bearer {API_TOKEN}"},
        ):
            with self.subTest(headers=headers):
                status, response_headers, _, _ = await self.request(
                    app, "/admin/overview", headers=headers
                )
                self.assertEqual(status, 401)
                self.assertEqual(response_headers["www-authenticate"], "Bearer")

    async def test_bearer_admin_token_allows_access(self):
        """管理令牌可直接作为 Bearer 使用，方便脚本调用。"""
        app = create_app(admin_settings())
        with patch(
            "backend.admin_store.summary",
            return_value={"totals": {"articles": 1}, "queues": {}},
        ) as summary:
            status, _, _, body = await self.request(
                app, "/admin/overview", headers={"authorization": f"Bearer {ADMIN_TOKEN}"}
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["totals"]["articles"], 1)
        summary.assert_called_once()

    async def test_login_issues_httponly_cookie_and_logout_revokes(self):
        """登录换 Cookie，退出后同一 Cookie 失效。"""
        app = create_app(admin_settings())
        status, _, _, body = await self.request(
            app,
            "/admin/session",
            method="POST",
            body=json.dumps({"token": "bad"}).encode(),
            headers={"content-type": "application/json"},
        )
        self.assertEqual(status, 401)

        status, _, cookies, body = await self.request(
            app,
            "/admin/session",
            method="POST",
            body=json.dumps({"token": ADMIN_TOKEN}).encode(),
            headers={"content-type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(self.json_body(body)["authenticated"])
        cookie = self.cookie_value(cookies[0])
        self.assertTrue(cookie.startswith(ADMIN_COOKIE + "="))
        self.assertIn("HttpOnly", cookies[0])
        self.assertIn("Path=/admin", cookies[0])

        with patch(
            "backend.admin_store.summary",
            return_value={"totals": {}, "queues": {}},
        ):
            status, _, _, _ = await self.request(
                app, "/admin/overview", headers={"cookie": cookie}
            )
        self.assertEqual(status, 200)

        status, _, _, _ = await self.request(
            app, "/admin/session", method="DELETE", headers={"cookie": cookie}
        )
        self.assertEqual(status, 200)
        status, _, _, _ = await self.request(
            app, "/admin/overview", headers={"cookie": cookie}
        )
        self.assertEqual(status, 401)

    async def test_login_failures_are_throttled(self):
        """连续错误令牌触发 429，避免在线爆破。"""
        app = create_app(admin_settings())
        for _ in range(8):
            status, _, _, _ = await self.request(
                app,
                "/admin/session",
                method="POST",
                body=json.dumps({"token": "bad"}).encode(),
                headers={"content-type": "application/json"},
            )
            self.assertEqual(status, 401)
        status, _, _, body = await self.request(
            app,
            "/admin/session",
            method="POST",
            body=json.dumps({"token": "bad"}).encode(),
            headers={"content-type": "application/json"},
        )
        self.assertEqual(status, 429)
        self.assertEqual(self.json_body(body)["error"], "login_throttled")

    async def test_public_routes_still_need_readonly_token(self):
        """管理令牌不能代替只读查询令牌。"""
        app = create_app(admin_settings())
        status, _, _, _ = await self.request(
            app, "/opinions", headers={"authorization": f"Bearer {ADMIN_TOKEN}"}
        )
        self.assertEqual(status, 401)


class AdminUploadTest(AsgiCase):
    async def test_upload_returns_per_file_results(self):
        """上传逐条返回状态，单篇失败不影响其他文件。"""
        app = create_app(admin_settings())
        body, content_type = multipart_body(
            [
                ("files", "宝城期货_210703.pdf", b"%PDF-1.7"),
                ("files", "bad.txt", b"plain"),
            ],
            {"institution": "宝城期货", "collected_on": "2024-03-01"},
        )

        def ingest(**kwargs):
            if kwargs["filename"].endswith(".txt"):
                raise AdminValidationError("只接受 .pdf 结尾的文件")
            return {
                "article_id": 12,
                "status": "inserted",
                "relative_path": "uploads/20240301/宝城期货_210703-1234abcd.pdf",
                "content_hash": "c" * 64,
                "format": "pdf",
                "byte_size": 8,
            }

        with patch("backend.admin_store.ingest_upload", side_effect=ingest) as store, patch(
            "backend.admin_store.record_audit"
        ):
            status, _, _, payload = await self.request(
                app,
                "/admin/articles",
                method="POST",
                body=body,
                headers={
                    "authorization": f"Bearer {ADMIN_TOKEN}",
                    "content-type": content_type,
                },
            )
        self.assertEqual(status, 200)
        data = self.json_body(payload)
        self.assertEqual((data["count"], data["succeeded"], data["failed"]), (2, 1, 1))
        self.assertEqual(data["items"][0]["article_id"], 12)
        self.assertEqual(data["items"][1]["error_code"], "invalid_request")
        self.assertEqual(store.call_count, 2)
        self.assertEqual(store.call_args.kwargs["institution"], "宝城期货")

    async def test_upload_rejects_oversized_file(self):
        """超过上传上限的文件记为失败，并返回可读错误码。"""
        app = create_app(admin_settings(max_upload_bytes=4))
        body, content_type = multipart_body([("files", "a.pdf", b"%PDF-1.7")])
        with patch("backend.admin_store.ingest_upload") as store, patch(
            "backend.admin_store.record_audit"
        ):
            status, _, _, payload = await self.request(
                app,
                "/admin/articles",
                method="POST",
                body=body,
                headers={
                    "authorization": f"Bearer {ADMIN_TOKEN}",
                    "content-type": content_type,
                },
            )
        self.assertEqual(status, 200)
        data = self.json_body(payload)
        self.assertEqual(data["items"][0]["error_code"], "source_too_large")
        store.assert_not_called()

    async def test_upload_requires_admin(self):
        """未登录不能上传。"""
        app = create_app(admin_settings())
        body, content_type = multipart_body([("files", "a.pdf", b"%PDF")])
        status, _, _, _ = await self.request(
            app, "/admin/articles", method="POST", body=body, headers={"content-type": content_type}
        )
        self.assertEqual(status, 401)


class AdminCleanTest(AsgiCase):
    def setUp(self):
        self.app = create_app(admin_settings())
        self.auth = {"authorization": f"Bearer {ADMIN_TOKEN}"}

    async def test_unknown_queue_kind_is_422(self):
        """队列名非法返回 422，不触库。"""
        status, _, _, body = await self.request(
            self.app, "/admin/queue/nope", headers=self.auth
        )
        self.assertEqual(status, 422)
        self.assertEqual(self.json_body(body)["error"], "unknown_queue")

    async def test_queue_requires_positive_page(self):
        """页码校验交由 FastAPI 统一返回 422。"""
        status, _, _, body = await self.request(
            self.app, "/admin/queue/opinion_review", headers=self.auth, query=b"page=0"
        )
        self.assertEqual(status, 422)
        self.assertEqual(self.json_body(body)["error"], "validation_error")

    async def test_patch_report_passes_only_provided_fields(self):
        """PATCH 只提交出现的字段，空对象直接拒绝。"""
        status, _, _, body = await self.request(
            self.app,
            "/admin/reports/5",
            method="PATCH",
            body=b"{}",
            headers={**self.auth, "content-type": "application/json"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(self.json_body(body)["error"], "invalid_request")

        with patch(
            "backend.admin_store.update_report_metadata",
            return_value={"report_id": 5, "title": "新标题", "metadata_review": False},
        ) as update:
            status, _, _, body = await self.request(
                self.app,
                "/admin/reports/5",
                method="PATCH",
                body=json.dumps({"title": "新标题", "metadata_review": False}).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["title"], "新标题")
        self.assertEqual(
            update.call_args.kwargs,
            {"title": "新标题", "metadata_review": False, "reviewer": "admin", "settings": update.call_args.kwargs["settings"]},
        )

    async def test_patch_report_validates_date_format(self):
        """发布日期格式错误由参数校验拦截为 422。"""
        status, _, _, body = await self.request(
            self.app,
            "/admin/reports/5",
            method="PATCH",
            body=json.dumps({"published_on": "2024/03/01"}).encode(),
            headers={**self.auth, "content-type": "application/json"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(self.json_body(body)["error"], "validation_error")

    async def test_patch_opinion_and_delete(self):
        """观点修正与删除都走管理端接口。"""
        with patch(
            "backend.admin_store.update_opinion",
            return_value={"opinion_id": 9, "direction": "bullish", "review_state": "recognized"},
        ) as update, patch("backend.admin_store.record_audit"):
            status, _, _, body = await self.request(
                self.app,
                "/admin/opinions/9",
                method="PATCH",
                body=json.dumps({"direction": "bullish"}).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["direction"], "bullish")
        self.assertEqual(update.call_args.kwargs["direction"], "bullish")

        with patch("backend.admin_store.delete_opinion", return_value={"opinion_id": 9}) as delete:
            status, _, _, body = await self.request(
                self.app, "/admin/opinions/9", method="DELETE", headers=self.auth
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["opinion_id"], 9)
        delete.assert_called_once()

    async def test_opinion_conflict_is_409(self):
        """业务键冲突返回 409，便于页面提示换合约。"""
        from backend.errors import AdminConflictError

        with patch(
            "backend.admin_store.update_opinion",
            side_effect=AdminConflictError("重复"),
        ):
            status, _, _, body = await self.request(
                self.app,
                "/admin/opinions/9",
                method="PATCH",
                body=json.dumps({"contract_key": "CU2405"}).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 409)
        self.assertEqual(self.json_body(body)["error"], "conflict")

    async def test_analyze_returns_summary(self):
        """解析接口返回元数据、范围与保存状态。"""
        result = AnalysisResult(
            article_id=3,
            input_hash="d" * 64,
            metadata=ReportMetadata(institution="宝城期货", title="早报", published_on=datetime.date(2024, 3, 1)),
        )
        result.stats = {"block_count": 4}
        with patch("backend.pipeline.analyze_article", return_value=result):
            status, _, _, body = await self.request(
                self.app, "/admin/articles/3/analyze", method="POST", headers=self.auth
            )
        self.assertEqual(status, 200)
        data = self.json_body(body)
        self.assertEqual(data["article_id"], 3)
        self.assertEqual(data["metadata"]["institution"], "宝城期货")
        self.assertEqual(data["scope_count"], 0)
        self.assertIsNone(data["save_result"])


class AdminSourceFileTest(AsgiCase):
    def setUp(self):
        self.app = create_app(admin_settings())
        self.auth = {"authorization": f"Bearer {ADMIN_TOKEN}"}

    def payload(self, *, file_format="html", content=b"<html>full</html>"):
        return {
            "content": content,
            "byte_size": len(content),
            "format": file_format,
            "media_type": {"pdf": "application/pdf", "png": "image/png", "html": "text/html"}[file_format],
            "filename": "宝城期货_210703.html",
            "relative_path": "data1/20240301/宝城期货_210703.html",
            "content_hash": "a" * 64,
            "current_hash": "a" * 64,
            "is_current_version": True,
            "size_limit": 1024,
        }

    async def test_html_returns_whole_file_as_plain_text(self):
        """HTML 证据返回整篇原文，按纯文本输出并带中文文件名。"""
        with patch(
            "backend.admin_store.resolve_evidence_file",
            return_value=self.payload(),
        ):
            status, headers, _, body = await self.request(
                self.app, "/admin/evidence/9/file", headers=self.auth
            )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"<html>full</html>")
        self.assertIn("text/plain", headers["content-type"])
        self.assertTrue(headers["content-disposition"].startswith("inline;"))
        self.assertIn("filename*=UTF-8''", headers["content-disposition"])
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["cache-control"], "private, no-store")
        self.assertEqual(headers["etag"], '"' + "a" * 64 + '"')

    async def test_download_mode_uses_attachment(self):
        """下载模式返回 attachment，浏览器保存原始文件。"""
        with patch(
            "backend.admin_store.resolve_evidence_file",
            return_value=self.payload(file_format="pdf", content=b"%PDF-1.7"),
        ):
            status, headers, _, body = await self.request(
                self.app,
                "/admin/evidence/9/file",
                headers=self.auth,
                query=b"mode=download",
            )
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-disposition"].startswith("attachment;"))
        self.assertEqual(headers["content-type"], "application/pdf")
        self.assertEqual(body, b"%PDF-1.7")

    async def test_render_mode_is_sandboxed(self):
        """渲染 HTML 时加 sandbox，禁止脚本与外链。"""
        with patch(
            "backend.admin_store.resolve_evidence_file",
            return_value=self.payload(),
        ):
            status, headers, _, _ = await self.request(
                self.app, "/admin/evidence/9/file", headers=self.auth, query=b"render=true"
            )
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("sandbox", headers["content-security-policy"])
        self.assertIn("default-src 'none'", headers["content-security-policy"])

    async def test_missing_evidence_and_size_limit(self):
        """证据不存在 404；超过上限 413。"""
        with patch("backend.admin_store.resolve_evidence_file", return_value=None):
            status, _, _, body = await self.request(
                self.app, "/admin/evidence/404/file", headers=self.auth
            )
        self.assertEqual(status, 404)
        self.assertEqual(self.json_body(body)["error"], "evidence_not_found")

        error = QueryLimitError("太大", code="source_too_large")
        with patch("backend.admin_store.resolve_evidence_file", side_effect=error):
            status, _, _, body = await self.request(
                self.app, "/admin/evidence/9/file", headers=self.auth
            )
        self.assertEqual(status, 413)
        self.assertEqual(self.json_body(body)["error"], "source_too_large")

    async def test_article_file_passes_history_hash(self):
        """文章文件接口可以把历史版本指纹透传给读写层。"""
        with patch(
            "backend.admin_store.resolve_article_file",
            return_value=self.payload(file_format="png", content=b"\x89PNG"),
        ) as resolve:
            status, headers, _, _ = await self.request(
                self.app,
                "/admin/articles/3/file",
                headers=self.auth,
                query=b"content_hash=" + b"b" * 64,
            )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/png")
        self.assertEqual(resolve.call_args.kwargs["content_hash"], "b" * 64)

    async def test_delete_unreferenced_article(self):
        """未被引用的原文可以删除；被引用时返回 409。"""
        from backend.errors import AdminConflictError

        with patch(
            "backend.admin_store.delete_article",
            return_value={"article_id": 3, "relative_path": "a.pdf"},
        ) as delete:
            status, _, _, body = await self.request(
                self.app, "/admin/articles/3", method="DELETE", headers=self.auth
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["article_id"], 3)
        delete.assert_called_once()

        with patch(
            "backend.admin_store.delete_article",
            side_effect=AdminConflictError("仍被引用"),
        ):
            status, _, _, body = await self.request(
                self.app, "/admin/articles/3", method="DELETE", headers=self.auth
            )
        self.assertEqual(status, 409)
        self.assertEqual(self.json_body(body)["error"], "conflict")

    async def test_evidence_detail_and_article_metadata(self):
        """证据上下文与原文元数据都供页面展示。"""
        with patch(
            "backend.admin_store.get_evidence_detail",
            return_value={"evidence_id": 9, "quote": "看多", "filename": "a.pdf"},
        ):
            status, _, _, body = await self.request(
                self.app, "/admin/evidence/9", headers=self.auth
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["quote"], "看多")

        with patch(
            "backend.admin_store.get_article",
            return_value={"article_id": 3, "filename": "a.pdf", "file_format": "pdf"},
        ):
            status, _, _, body = await self.request(
                self.app, "/admin/articles/3", headers=self.auth
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["file_format"], "pdf")


class AdminAuditTest(AsgiCase):
    async def test_audit_reports_missing_table(self):
        """审计表未建时页面拿到提示而不是 500。"""
        app = create_app(admin_settings())
        with patch(
            "backend.admin_store.list_audit",
            return_value={"items": [], "table_ready": False},
        ):
            status, _, _, body = await self.request(
                app, "/admin/audit", headers={"authorization": f"Bearer {ADMIN_TOKEN}"}
            )
        self.assertEqual(status, 200)
        self.assertFalse(self.json_body(body)["table_ready"])


class AdminDatasetApiTest(AsgiCase):
    def setUp(self):
        self.app = create_app(admin_settings())
        self.auth = {"authorization": f"Bearer {ADMIN_TOKEN}"}

    async def test_dataset_routes_require_admin(self):
        """资料目录接口也要管理令牌。"""
        for path in ("/admin/dataset", "/admin/dataset/files", "/admin/dataset/file?path=a.pdf"):
            with self.subTest(path=path):
                status, _, _, _ = await self.request(self.app, path.split("?")[0])
                self.assertEqual(status, 401)

    async def test_dataset_summary_and_files(self):
        """概览返回计数，列表透传筛选参数。"""
        summary = {
            "root": "/data",
            "root_exists": True,
            "counts": {"synced": 1, "missing": 2, "changed": 0, "db_only": 0},
            "disk_total": 3,
        }
        with patch("backend.admin_dataset.scan", return_value=dict(summary)) as scan:
            status, _, _, body = await self.request(
                self.app, "/admin/dataset", headers=self.auth
            )
        self.assertEqual(status, 200)
        data = self.json_body(body)
        self.assertEqual(data["counts"]["missing"], 2)
        self.assertEqual(data["max_batch"], 200)
        scan.assert_called_once()

        page = dict(summary, items=[], total=0, page=2, page_size=10, pages=0)
        with patch("backend.admin_dataset.scan", return_value=page) as scan:
            status, _, _, _ = await self.request(
                self.app,
                "/admin/dataset/files",
                headers=self.auth,
                query=b"query=20240301&file_format=pdf&status=missing&page=2&page_size=10",
            )
        self.assertEqual(status, 200)
        kwargs = scan.call_args.kwargs
        self.assertEqual(
            (kwargs["query"], kwargs["file_format"], kwargs["status"], kwargs["page"]),
            ("20240301", "pdf", "missing", 2),
        )

    async def test_dataset_import_by_paths_and_status(self):
        """按路径或按状态导入，空请求返回 422。"""
        status, _, _, body = await self.request(
            self.app,
            "/admin/dataset/import",
            method="POST",
            body=b"{}",
            headers={**self.auth, "content-type": "application/json"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(self.json_body(body)["error"], "invalid_request")

        with patch(
            "backend.admin_dataset.import_paths",
            return_value={"items": [], "imported": 2, "skipped": 0, "failed": 0},
        ) as import_paths, patch("backend.admin_store.record_audit"):
            status, _, _, body = await self.request(
                self.app,
                "/admin/dataset/import",
                method="POST",
                body=json.dumps({"paths": ["data1/a.pdf", "data1/b.pdf"]}).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["imported"], 2)
        self.assertEqual(import_paths.call_args.args[0], ["data1/a.pdf", "data1/b.pdf"])

        with patch(
            "backend.admin_dataset.import_by_status",
            return_value={"items": [], "imported": 5, "remaining": 10},
        ) as by_status, patch("backend.admin_store.record_audit"):
            status, _, _, body = await self.request(
                self.app,
                "/admin/dataset/import",
                method="POST",
                body=json.dumps({"status": "missing", "limit": 200}).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["remaining"], 10)
        self.assertEqual(by_status.call_args.args[0], "missing")

    async def test_dataset_import_dry_run_by_status(self):
        """按状态预览时走 scan + 预览导入，不写库。"""
        preview = {
            "root": "/data",
            "root_exists": True,
            "counts": {"synced": 0, "missing": 2, "changed": 0, "db_only": 0},
            "disk_total": 2,
            "items": [{"relative_path": "a.pdf"}, {"relative_path": "b.pdf"}],
            "total": 5,
            "page": 1,
            "page_size": 200,
            "pages": 1,
        }
        with patch("backend.admin_dataset.scan", return_value=dict(preview)), patch(
            "backend.admin_dataset.import_paths",
            return_value={"items": [], "imported": 2},
        ) as import_paths:
            status, _, _, body = await self.request(
                self.app,
                "/admin/dataset/import",
                method="POST",
                body=json.dumps({"status": "missing", "dry_run": True}).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["remaining"], 3)
        self.assertTrue(import_paths.call_args.kwargs["dry_run"])

    async def test_dataset_delete(self):
        """删除接口透传两个开关。"""
        with patch(
            "backend.admin_dataset.delete_entries",
            return_value={"items": [], "deleted": 1, "referenced": 0, "failed": 0},
        ) as delete, patch("backend.admin_store.record_audit"):
            status, _, _, body = await self.request(
                self.app,
                "/admin/dataset/delete",
                method="POST",
                body=json.dumps(
                    {"paths": ["data1/a.pdf"], "delete_db": False, "delete_file": True}
                ).encode(),
                headers={**self.auth, "content-type": "application/json"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["deleted"], 1)
        self.assertFalse(delete.call_args.kwargs["delete_db"])
        self.assertTrue(delete.call_args.kwargs["delete_file"])

    async def test_dataset_file_preview(self):
        """磁盘文件预览：HTML 按纯文本返回，不存在 404。"""
        payload = {
            "content": b"<html>disk</html>",
            "filename": "a.html",
            "relative_path": "data1/a.html",
            "byte_size": 17,
            "format": "html",
            "media_type": "text/html",
            "content_hash": "a" * 64,
            "modified_at": "2024-03-01 10:00:00",
        }
        with patch("backend.admin_dataset.read_disk_file", return_value=payload):
            status, headers, _, body = await self.request(
                self.app,
                "/admin/dataset/file",
                headers=self.auth,
                query=b"path=data1/a.html",
            )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"<html>disk</html>")
        self.assertIn("text/plain", headers["content-type"])

        with patch("backend.admin_dataset.read_disk_file", return_value=None):
            status, _, _, body = await self.request(
                self.app,
                "/admin/dataset/file",
                headers=self.auth,
                query=b"path=data1/missing.pdf",
            )
        self.assertEqual(status, 404)

    async def test_upload_can_write_to_dataset(self):
        """上传勾选写盘时先落盘再入库，入库失败回滚文件。"""
        body, content_type = multipart_body(
            [("files", "new.html", b"<html>new</html>")],
            {"write_to_disk": "true"},
        )
        written = {"relative_path": "uploads/20240301/new-abc.html", "byte_size": 15}
        ingest = {
            "article_id": 42,
            "status": "inserted",
            "relative_path": written["relative_path"],
            "content_hash": "b" * 64,
            "format": "html",
            "byte_size": 15,
        }
        with patch("backend.admin_dataset.write_file", return_value=written) as write, patch(
            "backend.admin_store.ingest_upload", return_value=dict(ingest)
        ) as store, patch("backend.admin_store.record_audit"):
            status, _, _, payload = await self.request(
                self.app,
                "/admin/articles",
                method="POST",
                body=body,
                headers={**self.auth, "content-type": content_type},
            )
        self.assertEqual(status, 200)
        self.assertTrue(self.json_body(payload)["items"][0]["written_to_disk"])
        self.assertTrue(str(write.call_args.args[0]).startswith("uploads/"))
        self.assertEqual(store.call_args.kwargs["relative_path"], written["relative_path"])

        with patch("backend.admin_dataset.write_file", return_value=written), patch(
            "backend.admin_store.ingest_upload",
            side_effect=AdminValidationError("入库失败"),
        ), patch("backend.admin_dataset.remove_file") as remove, patch(
            "backend.admin_store.record_audit"
        ):
            status, _, _, payload = await self.request(
                self.app,
                "/admin/articles",
                method="POST",
                body=body,
                headers={**self.auth, "content-type": content_type},
            )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(payload)["failed"], 1)
        remove.assert_called_once()


if __name__ == "__main__":
    unittest.main()
