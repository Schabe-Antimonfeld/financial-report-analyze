"""资料目录管理：让 ``data/`` 成为管理端可增删改的动态数据源。

原来的设计把 ``data/`` 当成只读的初始语料：导入到 MySQL 之后，后续增删都只改库里
的副本。实际使用中语料每天都会变，本模块补上文件层的能力：

* **扫描对账**：把磁盘文件与库内原文按相对路径对齐，区分「待导入 / 内容已变 /
  已同步 / 库内残留」，页面据此决定要补什么、清什么。
* **导入/更新**：按路径把磁盘文件登记进库（复用 ``backend.repository.ingest_file``，
  同一路径再次导入就是新版本）。
* **删除**：同时删除磁盘文件与库内副本；被报告或证据引用的原文拒绝删除，避免
  证据链断掉。
* **写入**：管理端上传的文件可以真正落到 ``data/`` 下，成为下一次扫描的一部分。

所有路径都经过 ``admin_store.normalize_relative_path`` 校验，并再次确认落在
``data_root`` 之内，防止 ``..`` 或绝对路径写到目录外。
"""
from __future__ import annotations

import datetime
import hashlib
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from backend import admin_store
from backend.config import Settings, get_settings, repository_root
from backend.db import open_connection
from backend.errors import AdminConflictError, AdminValidationError, ArticleNotFoundError
from backend.repository import find_article_id, ingest_file

LOGGER = logging.getLogger(__name__)

SUFFIXES: tuple[str, ...] = (".pdf", ".html", ".htm", ".png")
DISK_STATUSES: tuple[str, ...] = ("synced", "missing", "changed", "db_only")
STATUS_LABELS: dict[str, str] = {
    "synced": "已同步",
    "missing": "待导入",
    "changed": "内容已变",
    "db_only": "库内残留",
}
MAX_BATCH = 200


def dataset_root(settings: Settings | None = None) -> Path:
    """返回资料根目录的绝对路径。

    相对路径按仓库根目录解析（与命令行一致），不依赖服务进程的当前目录。

    :param settings: 运行配置。
    :return: 规范化后的绝对路径。
    """
    active = settings or get_settings()
    root = Path(active.data_root)
    if not root.is_absolute():
        root = repository_root() / root
    return root.resolve()


def _resolve(root: Path, relative_path: str) -> Path:
    """把相对路径解析成根目录内的绝对路径。

    :param root: 资料根目录。
    :param relative_path: 调用方提交的相对路径。
    :return: 绝对路径。
    :raises AdminValidationError: 路径非法或越界。
    """
    normalized = admin_store.normalize_relative_path(relative_path)
    target = (root / normalized).resolve()
    if target != root and not target.is_relative_to(root):
        raise AdminValidationError("路径越界，拒绝访问资料目录之外的文件")
    return target


def _iso(timestamp: float) -> str:
    """把文件修改时间转成本地时间字符串。

    :param timestamp: ``os.stat().st_mtime``。
    :return: ``YYYY-MM-DD HH:MM:SS``。
    """
    return datetime.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def _disk_index(root: Path) -> dict[str, dict[str, Any]]:
    """遍历资料目录，收集支持的文件。

    用 ``os.scandir`` 逐层遍历：``Path.rglob`` 在 Windows 上对九千多个文件要慢
    一个数量级，而扫描是页面每次加载都要做的事。

    :param root: 资料根目录。
    :return: 相对路径到 ``{byte_size, modified_at, suffix}`` 的映射。
    """
    index: dict[str, dict[str, Any]] = {}
    if not root.is_dir():
        return index
    stack: list[Path] = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        suffix = os.path.splitext(entry.name)[1].lower()
                        if suffix not in SUFFIXES:
                            continue
                        stat = entry.stat()
                    except OSError:  # pragma: no cover - 遍历期间被删除
                        continue
                    relative = Path(entry.path).relative_to(root).as_posix()
                    index[relative] = {
                        "byte_size": stat.st_size,
                        "modified_at": _iso(stat.st_mtime),
                        "suffix": suffix.lstrip("."),
                    }
        except OSError:  # pragma: no cover - 目录不可读
            continue
    return index


def _db_index(settings: Settings) -> dict[str, dict[str, Any]]:
    """读取库内原文索引。

    :param settings: 运行配置。
    :return: 相对路径到 ``{article_id, content_hash, byte_size, file_format}`` 的映射。
    """
    with open_connection(settings, autocommit=True) as connection:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT a.id AS article_id, a.relative_path,
                       LOWER(HEX(a.content_hash)) AS content_hash,
                       c.byte_size, c.file_format, c.format_issue,
                       (SELECT COUNT(*) FROM reports r WHERE r.raw_article_id = a.id)
                           AS report_count
                FROM raw_articles AS a
                JOIN raw_contents AS c ON c.content_hash = a.content_hash
                """
            )
            rows = cursor.fetchall()
        finally:
            cursor.close()
    return {str(row["relative_path"]): row for row in rows}


def merge_entries(
    disk: dict[str, dict[str, Any]], db: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """把磁盘与库内索引合并成对账列表。

    判定规则：只在磁盘为 ``missing``（待导入），只在库为 ``db_only``（库内残留），
    两边都有但字节数不同为 ``changed``，其余为 ``synced``。字节数相同但内容被替换
    的情况由「导入/更新」触发的真实指纹校验兜底（``store_source`` 会返回 skipped
    或 updated）。

    :param disk: :func:`_disk_index` 的结果。
    :param db: :func:`_db_index` 的结果。
    :return: 对账行列表，按相对路径排序。
    """
    entries: list[dict[str, Any]] = []
    for relative in sorted(set(disk) | set(db)):
        disk_row = disk.get(relative)
        db_row = db.get(relative)
        if db_row is None:
            status = "missing"
        elif disk_row is None:
            status = "db_only"
        elif int(db_row["byte_size"]) != int(disk_row["byte_size"]):
            status = "changed"
        else:
            status = "synced"
        file_format = (
            db_row["file_format"]
            if db_row is not None
            else (disk_row or {}).get("suffix", "")
        )
        entries.append(
            {
                "relative_path": relative,
                "status": status,
                "status_label": STATUS_LABELS[status],
                "file_format": file_format,
                "byte_size": (disk_row or db_row or {}).get("byte_size"),
                "disk_size": (disk_row or {}).get("byte_size"),
                "db_size": int(db_row["byte_size"]) if db_row is not None else None,
                "modified_at": (disk_row or {}).get("modified_at"),
                "article_id": db_row["article_id"] if db_row is not None else None,
                "content_hash": db_row["content_hash"] if db_row is not None else None,
                "format_issue": db_row["format_issue"] if db_row is not None else None,
                "report_count": int(db_row["report_count"]) if db_row is not None else 0,
                "on_disk": disk_row is not None,
                "in_db": db_row is not None,
            }
        )
    return entries


def scan(
    *,
    query: str | None = None,
    file_format: str | None = None,
    status: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """对账扫描并分页返回。

    :param query: 相对路径关键字。
    :param file_format: 限定格式（pdf/html/png）。
    :param status: 限定状态，取值见 :data:`DISK_STATUSES`。
    :param page: 页码，从 1 开始。
    :param page_size: 每页条数。
    :param settings: 运行配置。
    :return: 含根目录、计数、分页数据的字典。
    :raises AdminValidationError: 状态或格式非法、分页参数非法。
    """
    active = settings or get_settings()
    current, size = admin_store._page_bounds(page, page_size, active)
    if status is not None and status not in DISK_STATUSES:
        raise AdminValidationError(
            f"未知状态 {status}，可选：{'、'.join(DISK_STATUSES)}", code="unknown_status"
        )
    if file_format is not None and file_format not in admin_store.SUPPORTED_FORMATS:
        raise AdminValidationError("格式只能是 pdf、html、png", code="unknown_format")

    root = dataset_root(active)
    entries = merge_entries(_disk_index(root), _db_index(active))

    counts = {name: 0 for name in DISK_STATUSES}
    formats: dict[str, int] = {}
    disk_total = 0
    for entry in entries:
        counts[entry["status"]] += 1
        if entry["on_disk"]:
            disk_total += 1
            formats[entry["file_format"]] = formats.get(entry["file_format"], 0) + 1

    filtered = entries
    if query:
        needle = str(query).strip().lower()
        if needle:
            filtered = [row for row in filtered if needle in row["relative_path"].lower()]
    if file_format:
        filtered = [row for row in filtered if row["file_format"] == file_format]
    if status:
        filtered = [row for row in filtered if row["status"] == status]

    total = len(filtered)
    start = (current - 1) * size
    items = filtered[start : start + size]
    return {
        "root": str(root),
        "root_exists": root.is_dir(),
        "counts": counts,
        "disk_total": disk_total,
        "disk_bytes": sum(
            int(entry["disk_size"] or 0) for entry in entries if entry["on_disk"]
        ),
        "formats": formats,
        "items": items,
        "total": total,
        "page": current,
        "page_size": size,
        "pages": (total + size - 1) // size if total else 0,
        "status_labels": STATUS_LABELS,
    }


def _paths_for_status(
    status: str, *, limit: int, settings: Settings
) -> tuple[list[str], int]:
    """按状态取一批待处理路径。

    :param status: ``missing`` 或 ``changed``。
    :param limit: 本批最多几条。
    :param settings: 运行配置。
    :return: ``(路径列表, 剩余条数)``。
    """
    root = dataset_root(settings)
    entries = merge_entries(_disk_index(root), _db_index(settings))
    selected = [row["relative_path"] for row in entries if row["status"] == status]
    return selected[:limit], max(0, len(selected) - limit)


def import_paths(
    relative_paths: list[str],
    *,
    dry_run: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """把磁盘文件登记进库。

    :param relative_paths: 相对路径列表，最多 :data:`MAX_BATCH` 条。
    :param dry_run: 只做校验与状态判断，不写库。
    :param settings: 运行配置。
    :return: ``{"items": [...], "imported": n, "skipped": n, "failed": n}``。
    :raises AdminValidationError: 路径数量超限。
    """
    active = settings or get_settings()
    if len(relative_paths) > MAX_BATCH:
        raise AdminValidationError(f"一次最多处理 {MAX_BATCH} 个文件")
    root = dataset_root(active)
    items: list[dict[str, Any]] = []
    for relative in relative_paths:
        try:
            target = _resolve(root, relative)
        except AdminValidationError as error:
            items.append(
                {
                    "relative_path": relative,
                    "status": "failed",
                    "error_code": error.code,
                    "detail": error.message,
                }
            )
            continue
        if not target.is_file():
            items.append(
                {
                    "relative_path": relative,
                    "status": "failed",
                    "error_code": "file_missing",
                    "detail": "磁盘上找不到该文件",
                }
            )
            continue
        if dry_run:
            items.append(
                {
                    "relative_path": relative,
                    "status": "would_import",
                    "byte_size": target.stat().st_size,
                }
            )
            continue
        try:
            result = ingest_file(target, data_root=root, settings=active)
        except Exception as error:  # noqa: BLE001 - 单篇失败继续下一篇
            LOGGER.warning("资料目录导入失败：%s", relative, exc_info=error)
            items.append(
                {
                    "relative_path": relative,
                    "status": "failed",
                    "error_code": getattr(error, "code", "ingest_failed"),
                    "detail": "入库失败，请查看服务日志",
                }
            )
            continue
        items.append(
            {
                "relative_path": relative,
                "status": result.status,
                "article_id": result.article_id,
                "content_hash": result.content_hash,
                "format": result.format,
                "byte_size": target.stat().st_size,
            }
        )

    imported = sum(
        1 for item in items if item["status"] in {"inserted", "updated", "would_import"}
    )
    skipped = sum(1 for item in items if item["status"] == "skipped")
    failed = sum(1 for item in items if item["status"] == "failed")
    return {
        "items": items,
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "count": len(items),
    }


def import_by_status(
    status: str, *, limit: int = MAX_BATCH, settings: Settings | None = None
) -> dict[str, Any]:
    """按对账状态批量导入一批文件。

    :param status: ``missing``（待导入）或 ``changed``（内容已变）。
    :param limit: 本批最多处理几个。
    :param settings: 运行配置。
    :return: 同 :func:`import_paths`，另附 ``remaining`` 表示还剩多少。
    :raises AdminValidationError: 状态非法。
    """
    active = settings or get_settings()
    if status not in {"missing", "changed"}:
        raise AdminValidationError("只能按 missing 或 changed 批量导入")
    batch = max(1, min(limit, MAX_BATCH))
    paths, remaining = _paths_for_status(status, limit=batch, settings=active)
    result = import_paths(paths, settings=active)
    result["remaining"] = remaining
    result["status_filter"] = status
    return result


def _prune_empty_dirs(path: Path, root: Path) -> None:
    """删除文件后清理空目录，保留资料根目录下的第一层（如 data1、uploads）。

    :param path: 刚删除文件的绝对路径。
    :param root: 资料根目录。
    """
    directory = path.parent
    while directory != root and directory.parent != root and directory.is_relative_to(root):
        try:
            next(directory.iterdir())
            return
        except StopIteration:
            try:
                directory.rmdir()
            except OSError:
                return
            directory = directory.parent
        except OSError:
            return


def purge_orphan_contents(*, settings: Settings | None = None) -> int:
    """清理没有任何原文、版本、报告或证据引用的 ``raw_contents``。

    :param settings: 运行配置。
    :return: 删除的内容行数。
    """
    active = settings or get_settings()
    with open_connection(active) as connection:
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                DELETE c FROM raw_contents c
                 WHERE NOT EXISTS (SELECT 1 FROM raw_articles a WHERE a.content_hash = c.content_hash)
                   AND NOT EXISTS (SELECT 1 FROM raw_article_versions v WHERE v.content_hash = c.content_hash)
                   AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.content_hash = c.content_hash)
                   AND NOT EXISTS (SELECT 1 FROM opinion_evidence e WHERE e.content_hash = c.content_hash)
                """
            )
            removed = int(cursor.rowcount or 0)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
    return removed


def delete_entries(
    relative_paths: list[str],
    *,
    delete_db: bool = True,
    delete_file: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """删除资料目录中的文件，可选同时删除库内副本。

    被报告或证据引用的原文**拒绝删除**（返回 ``referenced``），并保留磁盘文件，
    避免证据指向的原文被删掉。库内副本删除走 :func:`admin_store.delete_article`。

    :param relative_paths: 相对路径列表。
    :param delete_db: 是否删除库内副本。
    :param delete_file: 是否删除磁盘文件。
    :param settings: 运行配置。
    :return: ``{"items": [...], "deleted": n, "failed": n}``。
    :raises AdminValidationError: 路径数量超限或两个开关都关闭。
    """
    active = settings or get_settings()
    if len(relative_paths) > MAX_BATCH:
        raise AdminValidationError(f"一次最多处理 {MAX_BATCH} 个文件")
    if not delete_db and not delete_file:
        raise AdminValidationError("至少要选择删除磁盘文件或库内副本")
    root = dataset_root(active)
    items: list[dict[str, Any]] = []
    for relative in relative_paths:
        item: dict[str, Any] = {"relative_path": relative}
        try:
            target = _resolve(root, relative)
            normalized = target.relative_to(root).as_posix()
        except (AdminValidationError, ValueError) as error:
            item.update(
                {
                    "status": "failed",
                    "error_code": getattr(error, "code", "invalid_path"),
                    "detail": getattr(error, "message", "路径非法"),
                }
            )
            items.append(item)
            continue

        article_id = find_article_id(normalized, settings=active)
        if delete_db and article_id is not None:
            try:
                admin_store.delete_article(article_id, settings=active)
            except AdminConflictError as error:
                item.update(
                    {
                        "status": "referenced",
                        "error_code": error.code,
                        "detail": error.message,
                        "article_id": article_id,
                    }
                )
                items.append(item)
                continue
            except ArticleNotFoundError:
                article_id = None

        if delete_file:
            if target.is_file():
                try:
                    target.unlink()
                    _prune_empty_dirs(target, root)
                    item["file_deleted"] = True
                except OSError as error:
                    LOGGER.warning("删除文件失败：%s", relative, exc_info=error)
                    item.update(
                        {
                            "status": "failed",
                            "error_code": "file_delete_failed",
                            "detail": "磁盘文件删除失败",
                        }
                    )
                    items.append(item)
                    continue
            else:
                item["file_deleted"] = False

        item.update(
            {
                "status": "deleted",
                "article_id": article_id,
                "db_deleted": bool(delete_db and article_id is not None),
            }
        )
        items.append(item)

    deleted = sum(1 for item in items if item["status"] == "deleted")
    referenced = sum(1 for item in items if item["status"] == "referenced")
    failed = sum(1 for item in items if item["status"] == "failed")
    if deleted and delete_db:
        purge_orphan_contents(settings=active)
    return {
        "items": items,
        "deleted": deleted,
        "referenced": referenced,
        "failed": failed,
        "count": len(items),
    }


def write_file(
    relative_path: str, content: bytes, *, settings: Settings | None = None
) -> dict[str, Any]:
    """把字节写入资料目录（原子替换）。

    先写同目录临时文件再 ``os.replace``，避免写到一半被扫描或解析到。

    :param relative_path: 目标相对路径。
    :param content: 文件字节。
    :param settings: 运行配置。
    :return: ``{"relative_path", "byte_size", "absolute"}``。
    :raises AdminValidationError: 路径非法。
    """
    active = settings or get_settings()
    root = dataset_root(active)
    target = _resolve(root, relative_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = None
    try:
        handle = tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".upload-", suffix=".tmp", delete=False
        )
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(handle.name, target)
    except OSError as error:
        if handle is not None:
            handle.close()
            try:
                os.unlink(handle.name)
            except OSError:
                pass
        raise AdminValidationError(f"写入资料目录失败：{error}", code="write_failed") from error
    return {
        "relative_path": target.relative_to(root).as_posix(),
        "byte_size": len(content),
        "absolute": str(target),
        "content_hash": hashlib.sha256(content).hexdigest(),
    }


def remove_file(relative_path: str, *, settings: Settings | None = None) -> bool:
    """删除资料目录中的单个文件（上传回滚用）。

    :param relative_path: 相对路径。
    :param settings: 运行配置。
    :return: 确实删除了文件时为 ``True``。
    """
    try:
        target = _resolve(dataset_root(settings), relative_path)
    except AdminValidationError:
        return False
    try:
        if target.is_file():
            target.unlink()
            _prune_empty_dirs(target, dataset_root(settings))
            return True
    except OSError:  # pragma: no cover - 删除失败不影响主流程
        LOGGER.warning("回滚写入的文件失败：%s", relative_path, exc_info=True)
    return False


def read_disk_file(
    relative_path: str, *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """读取磁盘上的原文，供「待导入」文件预览。

    :param relative_path: 相对路径。
    :param settings: 运行配置。
    :return: ``{"content", "filename", "byte_size", "format", "modified_at"}``；
        文件不存在时为 ``None``。
    :raises AdminValidationError: 路径非法。
    """
    active = settings or get_settings()
    root = dataset_root(active)
    target = _resolve(root, relative_path)
    if not target.is_file():
        return None
    content = target.read_bytes()
    suffix = target.suffix.lower().lstrip(".")
    return {
        "content": content,
        "filename": target.name,
        "relative_path": target.relative_to(root).as_posix(),
        "byte_size": len(content),
        "format": "html" if suffix == "htm" else suffix,
        "media_type": admin_store.MEDIA_TYPES.get(
            "html" if suffix == "htm" else suffix, "application/octet-stream"
        ),
        "modified_at": _iso(target.stat().st_mtime),
        "content_hash": hashlib.sha256(content).hexdigest(),
    }
