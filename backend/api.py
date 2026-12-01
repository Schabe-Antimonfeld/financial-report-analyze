"""FastAPI 查询服务。

四个只读接口对应实施手册第 5 步：观点列表、观点详情、日度趋势、证据原文。
管理端路由（``/admin``）单独装配，见 :mod:`backend.admin_api`：它用独立的
``admin.token`` 做登录鉴权，负责数据录入、清洗与完整源文件下载。

错误统一返回 ``{"error": 错误码, "detail": 说明}``，其中数据库不可用时为 503，
游标或日期区间非法为 422，资源不存在为 404。
"""
from __future__ import annotations

import datetime
import hmac
import logging
from collections.abc import AsyncIterator, Mapping
from threading import BoundedSemaphore
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend import __version__
from backend.admin_api import create_admin_router
from backend.api_queries import (
    OpinionFilters,
    count_reports,
    get_evidence_document,
    get_evidence_source,
    get_opinion,
    get_query_facets,
    get_trend_points,
    list_opinions,
)
from backend.config import Settings, get_settings
from backend.errors import (
    AdminConflictError,
    AdminValidationError,
    ArticleNotFoundError,
    BackendError,
    ConfigurationError,
    CursorError,
    DatabaseUnavailableError,
    QueryLimitError,
)

LOGGER = logging.getLogger(__name__)

DirectionName = Literal["bullish", "bearish", "range"]
SourceName = Literal["rule", "llm"]
ReviewStateName = Literal["recognized", "unresolved", "review"]


def _error_response(
    status_code: int, code: str, detail: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """构造统一错误响应。

    :param status_code: HTTP 状态码。
    :param code: 错误码。
    :param detail: 可读说明。
    :return: JSON 响应。
    """
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "detail": detail},
        headers=headers,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """创建 FastAPI 应用。

    :param settings: 运行配置，测试时可注入。
    :return: 已注册路由、跨域与异常处理的应用。
    """
    active_settings = settings or get_settings()
    token = active_settings.api_token.encode("utf-8")
    bearer = HTTPBearer(auto_error=False)
    slots = BoundedSemaphore(active_settings.api_max_concurrent)

    async def require_token(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> None:
        if not token:
            raise HTTPException(
                status_code=503,
                detail={"error": "api_auth_unconfigured", "detail": "查询服务尚未配置访问令牌"},
            )
        if credentials is None or not hmac.compare_digest(
            credentials.credentials.encode("utf-8"), token
        ):
            raise HTTPException(
                status_code=401,
                detail={"error": "unauthorized", "detail": "需要有效的访问令牌"},
                headers={"WWW-Authenticate": "Bearer"},
            )

    async def limit_queries() -> AsyncIterator[None]:
        if not slots.acquire(blocking=False):
            raise HTTPException(
                status_code=429,
                detail={"error": "query_busy", "detail": "查询繁忙，请稍后重试"},
                headers={"Retry-After": "1"},
            )
        try:
            yield
        finally:
            slots.release()

    queries = APIRouter(dependencies=[Depends(require_token), Depends(limit_queries)])
    app = FastAPI(
        title="期货研报观点",
        version=__version__,
        description="按日期、机构、品种、周期查询研报观点、证据与日度趋势。管理页面位于 /admin。",
    )
    if active_settings.api_cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(active_settings.api_cors_origins),
            allow_methods=["GET"],
            allow_headers=["*"],
        )

    @app.exception_handler(BackendError)
    def handle_backend_error(_request: object, error: BackendError) -> JSONResponse:
        """把后端异常映射为 HTTP 状态码。"""
        if isinstance(error, (DatabaseUnavailableError, ConfigurationError)):
            return _error_response(503, error.code, "查询服务暂不可用")
        if isinstance(error, CursorError):
            return _error_response(422, error.code, error.message)
        if isinstance(error, QueryLimitError):
            status_code = 413 if error.code == "source_too_large" else 422
            return _error_response(status_code, error.code, error.message)
        if isinstance(error, AdminValidationError):
            return _error_response(422, error.code, error.message)
        if isinstance(error, AdminConflictError):
            return _error_response(409, error.code, error.message)
        if isinstance(error, ArticleNotFoundError):
            return _error_response(404, error.code, error.message)
        LOGGER.error("接口处理失败：%s", error.message)
        return _error_response(500, error.code, "查询失败")

    @app.exception_handler(StarletteHTTPException)
    def handle_http_error(
        _request: object, error: StarletteHTTPException
    ) -> JSONResponse:
        """把显式抛出的 HTTP 异常也转成统一错误结构。"""
        detail = error.detail
        if isinstance(detail, dict):
            code = str(detail.get("error", "http_error"))
            message = str(detail.get("detail", error.detail))
        else:
            code = f"http_{error.status_code}"
            message = str(detail)
        return _error_response(error.status_code, code, message, error.headers)

    @app.exception_handler(RequestValidationError)
    def handle_validation_error(
        _request: object, error: RequestValidationError
    ) -> JSONResponse:
        """参数校验失败统一返回 422。"""
        problems = []
        for item in error.errors():
            location = ".".join(str(part) for part in item.get("loc", ()))
            problems.append(f"{location}: {item.get('msg', '参数非法')}")
        return _error_response(422, "validation_error", "；".join(problems))

    @queries.get("/health")
    def health() -> dict[str, object]:
        """返回服务与数据库可用状态。"""
        payload: dict[str, object] = {"status": "ok", "version": __version__}
        try:
            payload["reports"] = count_reports(settings=active_settings)
            payload["database"] = "ok"
        except BackendError as error:
            payload["database"] = "unavailable"
            payload["error"] = error.code
        return payload

    @queries.get("/meta/facets")
    def get_meta_facets_endpoint() -> dict[str, object]:
        """返回筛选面板下拉框需要的品种、周期与合约取值。

        品种来自解析器词表，周期来自规则层的期限口径并附带库里实际条数，
        合约没有词表，取库里实际出现过的。
        """
        return get_query_facets(settings=active_settings)

    @queries.get("/opinions")
    def list_opinions_endpoint(
        from_date: Annotated[datetime.date | None, Query()] = None,
        to_date: Annotated[datetime.date | None, Query()] = None,
        institution: Annotated[str | None, Query(max_length=128)] = None,
        product_id: Annotated[str | None, Query(max_length=64)] = None,
        contract: Annotated[str | None, Query(max_length=24)] = None,
        period_key: Annotated[str | None, Query(max_length=64)] = None,
        period_definition: Annotated[str | None, Query(max_length=128)] = None,
        direction: Annotated[DirectionName | None, Query()] = None,
        source: Annotated[SourceName | None, Query()] = None,
        review_state: Annotated[ReviewStateName | None, Query()] = None,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
        limit: Annotated[int | None, Query(ge=1)] = None,
    ) -> dict[str, object]:
        """查观点列表，按日期与 ID 倒序分页。"""
        if from_date and to_date and from_date > to_date:
            raise HTTPException(
                status_code=422,
                detail={"error": "date_range_invalid", "detail": "开始日期晚于结束日期"},
            )
        if limit is not None and limit > active_settings.api_max_page_size:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "limit_invalid",
                    "detail": f"limit 不能大于 {active_settings.api_max_page_size}",
                },
            )
        filters = OpinionFilters(
            from_date=from_date,
            to_date=to_date,
            institution=institution,
            product_id=product_id,
            contract=contract,
            period_key=period_key,
            period_definition=period_definition,
            direction=direction,
            source=source,
            review_state=review_state,
        )
        return list_opinions(
            filters,
            cursor=cursor,
            limit=limit,
            settings=active_settings,
        )

    @queries.get("/opinions/{opinion_id}")
    def get_opinion_endpoint(opinion_id: int) -> dict[str, object]:
        """查一条观点详情及其证据。"""
        detail = get_opinion(opinion_id, settings=active_settings)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "opinion_not_found", "detail": "观点不存在"},
            )
        return detail

    @queries.get("/opinion-trends")
    def get_trends_endpoint(
        product_id: Annotated[str, Query(min_length=1, max_length=64)],
        period_key: Annotated[str, Query(min_length=1, max_length=64)],
        from_date: Annotated[datetime.date, Query()],
        to_date: Annotated[datetime.date, Query()],
        contract: Annotated[str | None, Query(max_length=24)] = None,
        source: Annotated[SourceName, Query()] = "rule",
        period_definition: Annotated[str | None, Query(max_length=128)] = None,
    ) -> dict[str, object]:
        """查某品种、周期、来源的日度方向分布。"""
        if from_date > to_date:
            raise HTTPException(
                status_code=422,
                detail={"error": "date_range_invalid", "detail": "开始日期晚于结束日期"},
            )
        return get_trend_points(
            product_id=product_id,
            period_key=period_key,
            from_date=from_date,
            to_date=to_date,
            contract=contract,
            source=source,
            period_definition=period_definition,
            settings=active_settings,
        )

    @queries.get("/evidence/{evidence_id}/source")
    def get_evidence_source_endpoint(evidence_id: int) -> Response:
        """按证据返回原文：PDF、PNG 为文件字节，HTML 为文本摘录。"""
        source = get_evidence_source(evidence_id, settings=active_settings)
        if source is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "evidence_not_found", "detail": "证据不存在"},
            )
        if source["format"] == "html":
            return JSONResponse(
                content={
                    "format": "html",
                    "text": source["quote"],
                    "heading_path": source["heading_path"],
                }
            )
        suffix = "pdf" if source["format"] == "pdf" else "png"
        return Response(
            content=source["content"],
            media_type=source["media_type"],
            headers={
                "Content-Disposition": f'inline; filename="evidence-{evidence_id}.{suffix}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        """根路径跳到管理台，避免直接访问域名时看到 404。"""
        return RedirectResponse("/admin", status_code=307)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> RedirectResponse:
        """浏览器默认请求的站点图标，转到管理台自带图标。"""
        return RedirectResponse("/admin/static/favicon.svg", status_code=307)

    @queries.get("/evidence/{evidence_id}/document")
    def get_evidence_document_endpoint(evidence_id: int) -> Response:
        """返回证据对应的**完整原文文件**（PDF／PNG／HTML 均为原始字节）。

        与 ``/source`` 的区别：``/source`` 只回证据片段（HTML 为一句摘录），
        ``/document`` 回整个原始文件，用于前端「查看原文」。
        """
        document = get_evidence_document(evidence_id, settings=active_settings)
        if document is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "evidence_not_found", "detail": "证据不存在"},
            )
        media_type = document["media_type"]
        if document["encoding"]:
            # HTML 按文件自身编码声明，避免 GBK 页面显示成乱码
            media_type = f"{media_type}; charset={document['encoding']}"
        return Response(
            content=document["content"],
            media_type=media_type,
            headers={
                "Content-Disposition": (
                    f'inline; filename="evidence-{evidence_id}.{document["format"]}"'
                ),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                # 原文是爬取的不受信任内容：禁止脚本与表单，只渲染排版
                "Content-Security-Policy": "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'",
                # 带文件的真实路径与字节数，便于对照 data 目录
                "X-Evidence-Path": quote(str(document["relative_path"]), safe="/._-"),
                "X-Evidence-Bytes": str(document["byte_size"]),
            },
        )

    app.include_router(queries)
    app.include_router(create_admin_router(active_settings))
    return app


app = create_app()
