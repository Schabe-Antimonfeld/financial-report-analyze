"""管理端接口与页面。

页面由 FastAPI 自带静态文件提供（``/admin``），不需要 Node 或打包步骤：
``python -m backend.cli api`` 启动后直接访问即可。接口分四组：

* **登录**：``POST /admin/session`` 用 ``admin.token`` 换一个 HttpOnly 会话 Cookie，
  之后所有管理请求只带 Cookie；令牌比较等时、登录失败按地址限流。
* **录入**：``POST /admin/articles`` 上传原文并登记版本，``POST
  /admin/articles/{id}/analyze`` 触发解析入库。
* **清洗**：``/admin/queue/{kind}`` 列待处理记录，``PATCH /admin/reports/{id}``、
  ``PATCH /admin/opinions/{id}`` 等提交修正，每次改动写审计。
* **证据回查**：``GET /admin/evidence/{id}/file`` 返回**完整源文件**（含 HTML
  整篇原文），支持浏览器内预览与下载原始文件。

管理端与只读查询端使用不同令牌：``api.token`` 只能查观点，``admin.token`` 才能
改数据。两者都不写进前端源码。
"""
from __future__ import annotations

import datetime
import logging
import re
import time
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from backend import admin_dataset, admin_store
from backend.admin_sessions import AdminSessionStore, LoginLimiter, constant_time_equals
from backend.config import Settings, get_settings
from backend.errors import AdminValidationError, QueryLimitError

LOGGER = logging.getLogger(__name__)

ADMIN_COOKIE = "reports_admin_session"
STATIC_DIR = Path(__file__).resolve().parent / "static" / "admin"

PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; object-src 'self' blob:; frame-src 'self' blob:; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}

_STATIC_TYPES = {
    "admin.css": "text/css; charset=utf-8",
    "admin.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}

DirectionName = Literal["bullish", "bearish", "range"]
StatementName = Literal["unconditional", "conditional", "scenario", "none"]
ReviewStateName = Literal["recognized", "unresolved", "review"]
DateSourceName = Literal["publication", "title", "directory", "manual"]
FileMode = Literal["inline", "download"]


class LoginPayload(BaseModel):
    """登录请求体。"""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=512)


class ReportPatch(BaseModel):
    """报告元数据修正请求。只提交需要改的字段；显式 null 表示清空。"""

    model_config = ConfigDict(extra="forbid")

    institution: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=2000)
    published_on: datetime.date | None = None
    date_source: DateSourceName | None = None
    metadata_review: bool | None = None


class OpinionPatch(BaseModel):
    """观点修正请求。只提交需要改的字段；显式 null 表示清空。"""

    model_config = ConfigDict(extra="forbid")

    direction: DirectionName | None = None
    statement_type: StatementName | None = None
    review_state: ReviewStateName | None = None
    period_text: str | None = Field(default=None, max_length=128)
    period_definition: str | None = Field(default=None, max_length=128)
    outlook_text: str | None = Field(default=None, max_length=5000)
    contract_key: str | None = Field(default=None, max_length=24)


class DatasetImportRequest(BaseModel):
    """资料目录批量导入请求。

    ``paths`` 与 ``status`` 二选一：给定路径就是「导入选中」，给状态就是「同步
    待导入/已变更」。
    """

    model_config = ConfigDict(extra="forbid")

    paths: list[str] | None = Field(default=None, max_length=admin_dataset.MAX_BATCH)
    status: Literal["missing", "changed"] | None = None
    dry_run: bool = False
    limit: int = Field(default=admin_dataset.MAX_BATCH, ge=1, le=admin_dataset.MAX_BATCH)


class DatasetDeleteRequest(BaseModel):
    """资料目录删除请求。"""

    model_config = ConfigDict(extra="forbid")

    paths: list[str] = Field(min_length=1, max_length=admin_dataset.MAX_BATCH)
    delete_db: bool = True
    delete_file: bool = True


def _is_https(request: Request) -> bool:
    """判断请求是否走 HTTPS，用于决定 Cookie 是否加 ``Secure``。

    :param request: 当前请求。
    :return: 协议为 https 时为 ``True``。
    """
    return request.url.scheme == "https"


def _client_key(request: Request) -> str:
    """取登录限流用的客户端标识。

    :param request: 当前请求。
    :return: 客户端地址，取不到时为 ``unknown``。
    """
    client = request.client
    return client.host if client is not None else "unknown"


def _content_disposition(filename: str, *, inline: bool) -> str:
    """生成兼容中文文件名的 ``Content-Disposition``。

    同时给出 ASCII 兜底名与 RFC 5987 的 ``filename*``，避免浏览器把中文名压成
    下划线。

    :param filename: 原始文件名。
    :param inline: 浏览器内预览时为 ``True``。
    :return: 响应头值。
    """
    fallback = re.sub(r"[^0-9A-Za-z._-]", "_", filename) or "source"
    disposition = "inline" if inline else "attachment"
    return (
        f'{disposition}; filename="{fallback}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )


def _file_headers(payload: dict[str, Any], *, inline: bool) -> dict[str, str]:
    """生成完整源文件响应的安全头。

    :param payload: ``admin_store`` 返回的文件数据。
    :param inline: 浏览器内预览时为 ``True``。
    :return: 响应头字典。
    """
    return {
        "Content-Disposition": _content_disposition(str(payload["filename"]), inline=inline),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Length": str(len(payload["content"])),
        "ETag": f'"{payload["content_hash"]}"',
    }


def _file_response(
    payload: dict[str, Any],
    *,
    mode: str = "inline",
    render: bool = False,
) -> Response:
    """把完整源文件包装成响应。

    PDF／PNG 按真实媒体类型内联，交给浏览器自带阅读器。HTML 默认按
    ``text/plain`` 输出，避免把第三方原文当本站页面执行；``render=1`` 时改用
    ``text/html`` 并加 ``Content-Security-Policy: sandbox``（禁止脚本、表单与
    外链），用于在页面内定位证据所在段落。下载模式一律 ``attachment``。

    :param payload: ``resolve_evidence_file``／``resolve_article_file`` 的结果。
    :param mode: ``inline`` 或 ``download``。
    :param render: HTML 是否渲染显示。
    :return: 文件响应。
    """
    inline = mode != "download"
    file_format = payload["format"]
    headers = _file_headers(payload, inline=inline)
    if file_format == "html":
        if inline and render:
            media_type = "text/html; charset=utf-8"
            headers["Content-Security-Policy"] = (
                "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
            )
        elif inline:
            media_type = "text/plain; charset=utf-8"
        else:
            media_type = "text/html; charset=utf-8"
    else:
        media_type = str(payload["media_type"])
    return Response(content=payload["content"], media_type=media_type, headers=headers)


def _analysis_summary(result: Any) -> dict[str, Any]:
    """把一次分析压缩成管理页可读的摘要。

    :param result: ``backend.pipeline.AnalysisResult``。
    :return: 含格式、范围、问题与保存状态的字典。
    """
    from backend.pipeline import preview_scope

    metadata = result.metadata
    save = result.save_result
    scopes = []
    for scope in result.scopes:
        item = preview_scope(scope)
        item.update(
            {
                "product_id": scope.product_id,
                "contract": scope.contract,
                "period_key": scope.period_key,
                "evidence_count": len(scope.evidence),
            }
        )
        scopes.append(item)
    return {
        "article_id": result.article_id,
        "format": result.input_parts[0].format if result.input_parts else None,
        "input_hash": result.input_hash,
        "attempt_id": result.attempt_id,
        "metadata": metadata.to_dict() if metadata else None,
        "scope_count": len(result.scopes),
        "scopes": scopes,
        "issues": [issue.to_dict() for issue in result.issues],
        "stats": result.stats,
        "save_result": (
            {
                "status": save.status,
                "report_id": save.report_id,
                "opinion_count": save.opinion_count,
                "error_code": save.error_code,
            }
            if save is not None
            else None
        ),
    }


def _static_response(name: str) -> Response:
    """返回管理页的静态资源。

    :param name: 固定白名单内的文件名。
    :return: 文件响应。
    :raises HTTPException: 文件名不在白名单内或文件缺失。
    """
    media_type = _STATIC_TYPES.get(name)
    if media_type is None:
        raise HTTPException(status_code=404, detail={"error": "not_found", "detail": "资源不存在"})
    path = (STATIC_DIR / name).resolve()
    if not path.is_file() or not path.is_relative_to(STATIC_DIR.resolve()):
        raise HTTPException(status_code=404, detail={"error": "not_found", "detail": "资源不存在"})
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


def create_admin_router(settings: Settings | None = None) -> APIRouter:
    """创建管理端路由。

    :param settings: 运行配置，测试时可注入。
    :return: 挂在 ``/admin`` 前缀下的路由。
    """
    active_settings = settings or get_settings()
    token = active_settings.admin.token
    sessions = AdminSessionStore(ttl_seconds=active_settings.admin.session_hours * 3600)
    limiter = LoginLimiter()
    analysis_slots = BoundedSemaphore(1)
    router = APIRouter(prefix="/admin", tags=["admin"])

    async def require_admin(request: Request) -> str:
        """校验管理员身份，返回操作人标识。

        :param request: 当前请求。
        :return: 固定返回 ``admin``。
        :raises HTTPException: 未配置令牌、缺少凭据或凭据无效。
        """
        if not token:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "admin_auth_unconfigured",
                    "detail": "管理端尚未配置 admin.token",
                },
            )
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            provided = header[7:].strip()
            if constant_time_equals(provided, token):
                return "admin"
        if sessions.get(request.cookies.get(ADMIN_COOKIE)) is not None:
            return "admin"
        raise HTTPException(
            status_code=401,
            detail={"error": "admin_unauthorized", "detail": "请先用管理令牌登录"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @router.get("", include_in_schema=False)
    @router.get("/", include_in_schema=False)
    def admin_page() -> Response:
        """返回管理页面。"""
        index = STATIC_DIR / "index.html"
        if not index.is_file():
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'><h1>管理页面缺失</h1>"
                "<p>未找到 backend/static/admin/index.html。</p>",
                status_code=500,
                headers=PAGE_HEADERS,
            )
        return FileResponse(
            index,
            media_type="text/html; charset=utf-8",
            headers=PAGE_HEADERS,
        )

    @router.get("/static/{name}", include_in_schema=False)
    def admin_static(name: str) -> Response:
        """返回样式、脚本与图标。"""
        return _static_response(name)

    @router.post("/session")
    def login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
        """用管理令牌换会话 Cookie。"""
        if not token:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "admin_auth_unconfigured",
                    "detail": "管理端尚未配置 admin.token",
                },
            )
        client = _client_key(request)
        if not limiter.allow(client):
            raise HTTPException(
                status_code=429,
                detail={"error": "login_throttled", "detail": "登录失败次数过多，请稍后再试"},
                headers={"Retry-After": "60"},
            )
        if not constant_time_equals(payload.token, token):
            limiter.record_failure(client)
            LOGGER.warning("管理端登录失败：client=%s", client)
            raise HTTPException(
                status_code=401,
                detail={"error": "admin_unauthorized", "detail": "管理令牌不正确"},
            )
        limiter.reset(client)
        info = sessions.issue()
        max_age = active_settings.admin.session_hours * 3600
        response.set_cookie(
            ADMIN_COOKIE,
            info.token,
            max_age=max_age,
            httponly=True,
            samesite="strict",
            secure=_is_https(request),
            path="/admin",
        )
        LOGGER.info("管理端登录成功：client=%s", client)
        return {"authenticated": True, "reviewer": "admin", "expires_in": max_age}

    @router.get("/session")
    def session_state(request: Request) -> dict[str, Any]:
        """查询当前会话状态，供页面决定是否显示登录框。"""
        if not token:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "admin_auth_unconfigured",
                    "detail": "管理端尚未配置 admin.token",
                },
            )
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer ") and constant_time_equals(
            header[7:].strip(), token
        ):
            return {"authenticated": True, "reviewer": "admin", "expires_in": None}
        info = sessions.get(request.cookies.get(ADMIN_COOKIE))
        if info is None:
            raise HTTPException(
                status_code=401,
                detail={"error": "admin_unauthorized", "detail": "尚未登录"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        return {
            "authenticated": True,
            "reviewer": "admin",
            "expires_in": info.remaining_seconds(_now()),
        }

    @router.delete("/session")
    def logout(request: Request, response: Response) -> dict[str, Any]:
        """注销当前会话。"""
        sessions.revoke(request.cookies.get(ADMIN_COOKIE))
        response.delete_cookie(ADMIN_COOKIE, path="/admin")
        return {"authenticated": False}

    @router.get("/options")
    def get_options(_admin: str = Depends(require_admin)) -> dict[str, Any]:
        """返回页面使用的枚举与上限。"""
        return admin_store.options(settings=active_settings)

    @router.get("/overview")
    def get_overview(_admin: str = Depends(require_admin)) -> dict[str, Any]:
        """返回概览计数与各队列待处理量。"""
        return admin_store.summary(settings=active_settings)

    @router.get("/queue/{kind}")
    def get_queue(
        kind: str,
        page: Annotated[int | None, Query(ge=1)] = None,
        page_size: Annotated[int | None, Query(ge=1)] = None,
        _admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """分页取一类待清洗记录。"""
        return admin_store.list_review_queue(
            kind, page=page, page_size=page_size, settings=active_settings
        )

    @router.get("/articles")
    def get_articles(
        query: Annotated[str | None, Query(max_length=200)] = None,
        file_format: Annotated[str | None, Query(max_length=16)] = None,
        issue_only: bool = False,
        page: Annotated[int | None, Query(ge=1)] = None,
        page_size: Annotated[int | None, Query(ge=1)] = None,
        _admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """分页列原文，用于核对完整源文件与重新解析。"""
        return admin_store.list_articles(
            query=query,
            file_format=file_format,
            issue_only=issue_only,
            page=page,
            page_size=page_size,
            settings=active_settings,
        )

    @router.post("/articles")
    async def upload_articles(
        files: Annotated[list[UploadFile], File(description="PDF／HTML／PNG 原文")],
        relative_path: Annotated[str | None, Form()] = None,
        institution: Annotated[str | None, Form()] = None,
        collected_on: Annotated[datetime.date | None, Form()] = None,
        write_to_disk: Annotated[bool, Form()] = False,
        admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """上传并登记原文。

        ``write_to_disk=true`` 时先把文件写进资料目录（``data_root``），再登记入库，
        这样新上传的原文也会出现在「资料目录」里，成为动态数据集的一部分。入库失败
        会回滚刚写入的文件。

        单个文件失败不影响同批其他文件；返回逐条结果，``status`` 为
        ``inserted``／``skipped``／``updated``／``failed``。
        """
        if not files:
            raise HTTPException(
                status_code=422,
                detail={"error": "no_file", "detail": "请选择要上传的文件"},
            )
        if len(files) > active_settings.admin.max_files_per_request:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "too_many_files",
                    "detail": f"一次最多上传 {active_settings.admin.max_files_per_request} 个文件",
                },
            )
        if relative_path and len(files) > 1:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "relative_path_conflict",
                    "detail": "指定相对路径时只能一次上传一个文件",
                },
            )

        items: list[dict[str, Any]] = []
        for upload in files:
            name = upload.filename or "upload"
            written_path: str | None = None

            async def rollback() -> None:
                if written_path is not None:
                    await run_in_threadpool(
                        admin_dataset.remove_file, written_path, settings=active_settings
                    )

            try:
                content = await _read_upload(upload, active_settings.admin.max_upload_bytes)
                target_path = relative_path
                if write_to_disk:
                    target_path = relative_path or admin_store.upload_relative_path(
                        filename=name, content=content, collected_on=collected_on
                    )
                    written = await run_in_threadpool(
                        admin_dataset.write_file,
                        target_path,
                        content,
                        settings=active_settings,
                    )
                    target_path = written["relative_path"]
                    written_path = target_path
                item = await run_in_threadpool(
                    admin_store.ingest_upload,
                    filename=name,
                    content=content,
                    relative_path=target_path,
                    institution=institution,
                    collected_on=collected_on,
                    settings=active_settings,
                )
                item["written_to_disk"] = written_path is not None
            except QueryLimitError as error:
                await rollback()
                items.append(
                    {
                        "filename": name,
                        "status": "failed",
                        "error_code": error.code,
                        "detail": "文件超过上传大小上限",
                    }
                )
            except AdminValidationError as error:
                await rollback()
                items.append(
                    {
                        "filename": name,
                        "status": "failed",
                        "error_code": error.code,
                        "detail": error.message,
                    }
                )
            except Exception as error:  # noqa: BLE001 - 单篇失败继续下一篇
                await rollback()
                LOGGER.warning("上传入库失败：%s", name, exc_info=error)
                items.append(
                    {
                        "filename": name,
                        "status": "failed",
                        "error_code": getattr(error, "code", "ingest_failed"),
                        "detail": "入库失败，请查看服务日志",
                    }
                )
            else:
                item["filename"] = name
                items.append(item)
            finally:
                await upload.close()

        admin_store.record_audit(
            action="upload_articles",
            target_kind="article",
            target_id=None,
            reviewer=admin,
            after=[
                {
                    "filename": item.get("filename"),
                    "status": item.get("status"),
                    "article_id": item.get("article_id"),
                }
                for item in items
            ],
            settings=active_settings,
        )
        inserted = sum(1 for item in items if item.get("status") in {"inserted", "updated"})
        return {
            "items": items,
            "count": len(items),
            "succeeded": inserted,
            "skipped": sum(1 for item in items if item.get("status") == "skipped"),
            "failed": sum(1 for item in items if item.get("status") == "failed"),
        }

    @router.post("/articles/{article_id}/analyze")
    async def analyze_article_endpoint(
        article_id: int,
        dry_run: bool = False,
        _admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """解析一篇文章；``dry_run=true`` 只预览不写库。"""
        from backend.pipeline import analyze_article

        if not analysis_slots.acquire(blocking=False):
            raise HTTPException(
                status_code=429,
                detail={"error": "analysis_busy", "detail": "已有解析任务在运行，请稍后重试"},
                headers={"Retry-After": "5"},
            )
        try:
            result = await run_in_threadpool(
                analyze_article, article_id, dry_run=dry_run, settings=active_settings
            )
        finally:
            analysis_slots.release()
        return _analysis_summary(result)

    @router.get("/articles/{article_id}")
    def get_article(article_id: int, _admin: str = Depends(require_admin)) -> dict[str, Any]:
        """取一篇原文的元数据（不含正文）。"""
        detail = admin_store.get_article(article_id, settings=active_settings)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "article_not_found", "detail": "原文不存在"},
            )
        return detail

    @router.delete("/articles/{article_id}")
    def remove_article(
        article_id: int, admin: str = Depends(require_admin)
    ) -> dict[str, Any]:
        """删除一篇未被报告或证据引用的原文（清理导入错误的文件）。"""
        return admin_store.delete_article(
            article_id, reviewer=admin, settings=active_settings
        )

    @router.get("/reports/{report_id}")
    def get_report(report_id: int, _admin: str = Depends(require_admin)) -> dict[str, Any]:
        """取报告详情、观点与证据。"""
        detail = admin_store.get_report_detail(report_id, settings=active_settings)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "report_not_found", "detail": "报告不存在"},
            )
        return detail

    @router.patch("/reports/{report_id}")
    def patch_report(
        report_id: int,
        payload: ReportPatch,
        admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """修正报告元数据并同步观点排序日。"""
        fields = payload.model_dump(exclude_unset=True)
        if not fields:
            raise AdminValidationError("没有需要修改的字段")
        return admin_store.update_report_metadata(
            report_id, **fields, reviewer=admin, settings=active_settings
        )

    @router.post("/reports/{report_id}/approve")
    def approve_report(
        report_id: int, admin: str = Depends(require_admin)
    ) -> dict[str, Any]:
        """把报告标记为元数据已复核。"""
        return admin_store.update_report_metadata(
            report_id,
            metadata_review=False,
            reviewer=admin,
            settings=active_settings,
        )

    @router.patch("/opinions/{opinion_id}")
    def patch_opinion(
        opinion_id: int,
        payload: OpinionPatch,
        admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """修正一条观点的方向、陈述类型与复核状态。"""
        fields = payload.model_dump(exclude_unset=True)
        if not fields:
            raise AdminValidationError("没有需要修改的字段")
        return admin_store.update_opinion(
            opinion_id, **fields, reviewer=admin, settings=active_settings
        )

    @router.delete("/opinions/{opinion_id}")
    def remove_opinion(
        opinion_id: int, admin: str = Depends(require_admin)
    ) -> dict[str, Any]:
        """删除一条误抽观点。"""
        return admin_store.delete_opinion(
            opinion_id, reviewer=admin, settings=active_settings
        )

    @router.get("/evidence/{evidence_id}")
    def get_evidence(evidence_id: int, _admin: str = Depends(require_admin)) -> dict[str, Any]:
        """取证据上下文，含完整源文件元信息。"""
        detail = admin_store.get_evidence_detail(evidence_id, settings=active_settings)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "evidence_not_found", "detail": "证据不存在"},
            )
        return detail

    @router.get("/evidence/{evidence_id}/file")
    def get_evidence_file(
        evidence_id: int,
        mode: FileMode = "inline",
        render: bool = False,
        _admin: str = Depends(require_admin),
    ) -> Response:
        """返回证据对应的**完整源文件**。"""
        payload = admin_store.resolve_evidence_file(
            evidence_id, settings=active_settings
        )
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "evidence_not_found", "detail": "证据不存在"},
            )
        return _file_response(payload, mode=mode, render=render)

    @router.get("/articles/{article_id}/file")
    def get_article_file(
        article_id: int,
        mode: FileMode = "inline",
        render: bool = False,
        content_hash: Annotated[str | None, Query(max_length=64)] = None,
        _admin: str = Depends(require_admin),
    ) -> Response:
        """返回某篇文章的完整源文件，可指定历史版本。"""
        payload = admin_store.resolve_article_file(
            article_id,
            content_hash=content_hash,
            settings=active_settings,
        )
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "article_not_found", "detail": "原文不存在"},
            )
        return _file_response(payload, mode=mode, render=render)

    @router.get("/audit")
    def get_audit(
        limit: Annotated[int | None, Query(ge=1, le=1000)] = None,
        _admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """列出最近的管理员改动。"""
        return admin_store.list_audit(limit=limit, settings=active_settings)

    @router.get("/dataset")
    def get_dataset(_admin: str = Depends(require_admin)) -> dict[str, Any]:
        """资料目录概览：根目录、对账计数与格式分布。"""
        data = admin_dataset.scan(page=1, page_size=1, settings=active_settings)
        data.pop("items", None)
        data["max_batch"] = admin_dataset.MAX_BATCH
        return data

    @router.get("/dataset/files")
    def list_dataset_files(
        query: Annotated[str | None, Query(max_length=200)] = None,
        file_format: Annotated[str | None, Query(max_length=16)] = None,
        status: Annotated[str | None, Query(max_length=16)] = None,
        page: Annotated[int | None, Query(ge=1)] = None,
        page_size: Annotated[int | None, Query(ge=1)] = None,
        _admin: str = Depends(require_admin),
    ) -> dict[str, Any]:
        """分页列出资料目录并标注与库内的对账状态。"""
        return admin_dataset.scan(
            query=query,
            file_format=file_format,
            status=status,
            page=page,
            page_size=page_size,
            settings=active_settings,
        )

    @router.post("/dataset/import")
    def import_dataset(
        payload: DatasetImportRequest, admin: str = Depends(require_admin)
    ) -> dict[str, Any]:
        """把磁盘文件导入库：按路径，或按「待导入／已变更」批量同步。"""
        if payload.paths:
            result = admin_dataset.import_paths(
                payload.paths, dry_run=payload.dry_run, settings=active_settings
            )
        elif payload.status is not None:
            if payload.dry_run:
                preview = admin_dataset.scan(
                    status=payload.status,
                    page_size=payload.limit,
                    settings=active_settings,
                )
                result = admin_dataset.import_paths(
                    [item["relative_path"] for item in preview["items"]],
                    dry_run=True,
                    settings=active_settings,
                )
                result["remaining"] = max(0, preview["total"] - len(preview["items"]))
            else:
                result = admin_dataset.import_by_status(
                    payload.status, limit=payload.limit, settings=active_settings
                )
        else:
            raise AdminValidationError("请提供 paths 或 status")
        if not payload.dry_run:
            admin_store.record_audit(
                action="dataset_import",
                target_kind="article",
                target_id=None,
                reviewer=admin,
                after={
                    "imported": result.get("imported"),
                    "skipped": result.get("skipped"),
                    "failed": result.get("failed"),
                    "status_filter": result.get("status_filter"),
                },
                settings=active_settings,
            )
        return result

    @router.post("/dataset/delete")
    def delete_dataset(
        payload: DatasetDeleteRequest, admin: str = Depends(require_admin)
    ) -> dict[str, Any]:
        """删除资料目录中的文件，可选同时删除库内副本。"""
        result = admin_dataset.delete_entries(
            payload.paths,
            delete_db=payload.delete_db,
            delete_file=payload.delete_file,
            settings=active_settings,
        )
        admin_store.record_audit(
            action="dataset_delete",
            target_kind="article",
            target_id=None,
            reviewer=admin,
            after={
                "deleted": result.get("deleted"),
                "referenced": result.get("referenced"),
                "failed": result.get("failed"),
                "delete_db": payload.delete_db,
                "delete_file": payload.delete_file,
            },
            settings=active_settings,
        )
        return result

    @router.get("/dataset/file")
    def get_dataset_file(
        path: Annotated[str, Query(min_length=1, max_length=400)],
        mode: FileMode = "inline",
        render: bool = False,
        _admin: str = Depends(require_admin),
    ) -> Response:
        """预览资料目录中尚未入库的文件。"""
        payload = admin_dataset.read_disk_file(path, settings=active_settings)
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "file_not_found", "detail": "磁盘上找不到该文件"},
            )
        return _file_response(payload, mode=mode, render=render)

    return router


async def _read_upload(upload: UploadFile, limit: int) -> bytes:
    """分块读取上传内容并在超限时立刻中止。

    :param upload: 上传文件。
    :param limit: 允许的最大字节数。
    :return: 文件字节。
    :raises QueryLimitError: 超过上限。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise QueryLimitError("上传文件超过大小上限", code="source_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def _now() -> float:
    """返回当前时间戳，便于测试替换。

    :return: Unix 时间戳。
    """
    return time.time()


def include_admin_routes(
    app: Any, settings: Settings | None = None
) -> None:
    """把管理端路由挂到应用上。

    :param app: FastAPI 应用。
    :param settings: 运行配置。
    """
    app.include_router(create_admin_router(settings))
