"""资料目录管理测试：对账、导入、删除与写盘（不连数据库、不碰真实 data 目录）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend import admin_dataset
from backend.config import AdminSettings, Settings
from backend.errors import AdminConflictError, AdminValidationError


class DatasetCase(unittest.TestCase):
    """每个用例一个临时资料目录。"""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.settings = Settings(
            data_root=self.root, admin=AdminSettings(max_upload_bytes=1024 * 1024)
        )

    def write(self, relative: str, content: bytes = b"%PDF-1.7 demo") -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path


class MergeEntriesTest(unittest.TestCase):
    def test_statuses(self) -> None:
        """四种状态：待导入、库内残留、内容已变、已同步。"""
        disk = {
            "a.pdf": {"byte_size": 10, "modified_at": "2024-03-01 10:00:00"},
            "b.pdf": {"byte_size": 99, "modified_at": "2024-03-01 10:00:00"},
            "c.pdf": {"byte_size": 20, "modified_at": "2024-03-01 10:00:00"},
        }
        db = {
            "b.pdf": {"article_id": 2, "content_hash": "b" * 64, "byte_size": 10,
                       "file_format": "pdf", "format_issue": None, "report_count": 0},
            "c.pdf": {"article_id": 3, "content_hash": "c" * 64, "byte_size": 20,
                       "file_format": "pdf", "format_issue": None, "report_count": 1},
            "d.pdf": {"article_id": 4, "content_hash": "d" * 64, "byte_size": 5,
                       "file_format": "pdf", "format_issue": None, "report_count": 0},
        }
        entries = {row["relative_path"]: row for row in admin_dataset.merge_entries(disk, db)}
        self.assertEqual(entries["a.pdf"]["status"], "missing")
        self.assertEqual(entries["b.pdf"]["status"], "changed")
        self.assertEqual(entries["c.pdf"]["status"], "synced")
        self.assertEqual(entries["d.pdf"]["status"], "db_only")
        self.assertEqual(entries["c.pdf"]["article_id"], 3)
        self.assertTrue(entries["c.pdf"]["on_disk"] and entries["c.pdf"]["in_db"])

    def test_sorted_and_labelled(self) -> None:
        """结果按路径排序，并带中文状态标签。"""
        entries = admin_dataset.merge_entries(
            {"z.pdf": {"byte_size": 1, "modified_at": ""}}, {}
        )
        self.assertEqual(entries[0]["relative_path"], "z.pdf")
        self.assertEqual(entries[0]["status_label"], "待导入")


class PathSafetyTest(DatasetCase):
    def test_resolve_rejects_traversal(self) -> None:
        """越过资料根目录的路径被拒绝。"""
        for value in ("../x.pdf", "/etc/passwd.pdf", "C:/x.pdf", "a/../../b.pdf"):
            with self.subTest(value=value):
                with self.assertRaises(AdminValidationError):
                    admin_dataset._resolve(self.root, value)

    def test_resolve_accepts_nested_file(self) -> None:
        """正常嵌套路径解析到根目录内。"""
        target = admin_dataset._resolve(self.root, "data1/20240301/a.pdf")
        self.assertTrue(str(target).startswith(str(self.root)))


class ScanTest(DatasetCase):
    def test_all_missing_without_db(self) -> None:
        """库里没有记录时，磁盘文件全部为待导入。"""
        self.write("data1/20240301/a.pdf")
        self.write("data1/20240301/b.html", b"<html></html>")
        (self.root / "notes.txt").write_text("ignored", encoding="utf-8")
        with patch.object(admin_dataset, "_db_index", return_value={}):
            data = admin_dataset.scan(settings=self.settings)
        self.assertEqual(data["disk_total"], 2)
        self.assertEqual(data["counts"]["missing"], 2)
        self.assertEqual(data["counts"]["synced"], 0)
        self.assertEqual(data["total"], 2)

    def test_filters_and_pagination(self) -> None:
        """按状态、格式过滤并分页。"""
        for index in range(3):
            self.write(f"data1/20240301/a{index}.pdf")
        with patch.object(admin_dataset, "_db_index", return_value={}):
            data = admin_dataset.scan(
                status="missing", file_format="pdf", page=2, page_size=2,
                settings=self.settings,
            )
        self.assertEqual((data["total"], data["page"], data["pages"]), (3, 2, 2))
        self.assertEqual(len(data["items"]), 1)

    def test_unknown_status_and_format_are_rejected(self) -> None:
        """非法状态或格式返回 422 用的错误码。"""
        with self.assertRaises(AdminValidationError):
            admin_dataset.scan(status="nope", settings=self.settings)
        with self.assertRaises(AdminValidationError):
            admin_dataset.scan(file_format="txt", settings=self.settings)

    def test_missing_root_is_reported(self) -> None:
        """目录不存在时返回空统计而不是报错。"""
        settings = Settings(data_root=self.root / "missing", admin=AdminSettings())
        with patch.object(admin_dataset, "_db_index", return_value={}):
            data = admin_dataset.scan(settings=settings)
        self.assertFalse(data["root_exists"])
        self.assertEqual(data["disk_total"], 0)


class ImportTest(DatasetCase):
    def test_dry_run_does_not_write(self) -> None:
        """预览只返回 would_import。"""
        self.write("data1/a.pdf")
        result = admin_dataset.import_paths(
            ["data1/a.pdf"], dry_run=True, settings=self.settings
        )
        self.assertEqual(result["items"][0]["status"], "would_import")
        self.assertEqual(result["imported"], 1)

    def test_traversal_and_missing_file_are_per_item_errors(self) -> None:
        """越界路径与磁盘缺失各自返回错误码，不影响其他项。"""
        self.write("data1/a.pdf")
        result = admin_dataset.import_paths(
            ["../outside.pdf", "data1/none.pdf", "data1/a.pdf"],
            dry_run=True,
            settings=self.settings,
        )
        statuses = [item["status"] for item in result["items"]]
        self.assertEqual(statuses, ["failed", "failed", "would_import"])
        codes = [item["error_code"] for item in result["items"][:2]]
        self.assertEqual(codes, ["invalid_request", "file_missing"])

    def test_import_calls_repository_ingest(self) -> None:
        """真实导入走 repository.ingest_file，并回填文章 ID。"""
        self.write("data1/a.pdf")
        fake = SimpleNamespace(
            status="inserted", article_id=12, content_hash="a" * 64, format="pdf"
        )
        with patch.object(admin_dataset, "ingest_file", return_value=fake) as ingest:
            result = admin_dataset.import_paths(["data1/a.pdf"], settings=self.settings)
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["items"][0]["article_id"], 12)
        self.assertEqual(ingest.call_args.args[0].name, "a.pdf")

    def test_batch_limit(self) -> None:
        """单次超过上限直接拒绝。"""
        with self.assertRaises(AdminValidationError):
            admin_dataset.import_paths(
                [f"a{index}.pdf" for index in range(admin_dataset.MAX_BATCH + 1)],
                settings=self.settings,
            )


class DeleteTest(DatasetCase):
    def test_deletes_file_and_prunes_empty_dirs(self) -> None:
        """删文件后清理空目录，库内记录一并删除。"""
        self.write("data1/20240301/a.pdf")
        with patch.object(admin_dataset, "find_article_id", return_value=5), patch(
            "backend.admin_store.delete_article"
        ) as delete_article, patch.object(
            admin_dataset, "purge_orphan_contents"
        ) as purge:
            result = admin_dataset.delete_entries(["data1/20240301/a.pdf"], settings=self.settings)
        self.assertEqual(result["deleted"], 1)
        self.assertFalse((self.root / "data1/20240301/a.pdf").exists())
        self.assertFalse((self.root / "data1/20240301").exists())
        self.assertTrue((self.root / "data1").exists())
        delete_article.assert_called_once()
        purge.assert_called_once()

    def test_referenced_article_is_skipped_and_file_kept(self) -> None:
        """被报告引用的原文拒绝删除，磁盘文件保留。"""
        self.write("data1/a.pdf")
        with patch.object(admin_dataset, "find_article_id", return_value=5), patch(
            "backend.admin_store.delete_article", side_effect=AdminConflictError("被引用")
        ):
            result = admin_dataset.delete_entries(["data1/a.pdf"], settings=self.settings)
        self.assertEqual(result["referenced"], 1)
        self.assertTrue((self.root / "data1/a.pdf").exists())

    def test_file_only_delete_keeps_db(self) -> None:
        """只删磁盘时不动库内记录。"""
        self.write("data1/a.pdf")
        with patch.object(admin_dataset, "find_article_id", return_value=5), patch(
            "backend.admin_store.delete_article"
        ) as delete_article:
            result = admin_dataset.delete_entries(
                ["data1/a.pdf"], delete_db=False, settings=self.settings
            )
        self.assertEqual(result["deleted"], 1)
        delete_article.assert_not_called()

    def test_requires_one_target(self) -> None:
        """两个开关都关掉直接拒绝。"""
        with self.assertRaises(AdminValidationError):
            admin_dataset.delete_entries(
                ["data1/a.pdf"], delete_db=False, delete_file=False, settings=self.settings
            )


class WriteFileTest(DatasetCase):
    def test_writes_nested_file_atomically(self) -> None:
        """自动建目录并写入，返回指纹与相对路径。"""
        info = admin_dataset.write_file(
            "uploads/20240301/a.html", b"<html>hi</html>", settings=self.settings
        )
        self.assertEqual(info["relative_path"], "uploads/20240301/a.html")
        self.assertEqual(
            (self.root / "uploads/20240301/a.html").read_bytes(), b"<html>hi</html>"
        )
        self.assertEqual(len(info["content_hash"]), 64)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_overwrites_existing_file(self) -> None:
        """同名写入是替换，不产生副本。"""
        self.write("a.pdf", b"old")
        admin_dataset.write_file("a.pdf", b"new", settings=self.settings)
        self.assertEqual((self.root / "a.pdf").read_bytes(), b"new")

    def test_rejects_traversal(self) -> None:
        """越界路径拒绝写入。"""
        with self.assertRaises(AdminValidationError):
            admin_dataset.write_file("../evil.pdf", b"x", settings=self.settings)

    def test_remove_file(self) -> None:
        """回滚删除文件并清理空目录（保留第一层目录）。"""
        self.write("uploads/20240301/a.pdf")
        self.assertTrue(admin_dataset.remove_file("uploads/20240301/a.pdf", settings=self.settings))
        self.assertFalse(admin_dataset.remove_file("uploads/20240301/a.pdf", settings=self.settings))
        self.assertFalse((self.root / "uploads/20240301").exists())
        self.assertTrue((self.root / "uploads").exists())


class ReadDiskFileTest(DatasetCase):
    def test_reads_content_and_format(self) -> None:
        """返回字节、格式与指纹，供预览与下载。"""
        payload = admin_dataset.read_disk_file("data1/a.pdf", settings=self.settings)
        self.assertIsNone(payload)
        self.write("data1/a.pdf", b"%PDF-1.7 x")
        payload = admin_dataset.read_disk_file("data1/a.pdf", settings=self.settings)
        self.assertEqual(payload["format"], "pdf")
        self.assertEqual(payload["content"], b"%PDF-1.7 x")
        self.assertEqual(len(payload["content_hash"]), 64)

    def test_htm_maps_to_html(self) -> None:
        """``.htm`` 预览按 HTML 处理。"""
        self.write("data1/a.htm", b"<html></html>")
        payload = admin_dataset.read_disk_file("data1/a.htm", settings=self.settings)
        self.assertEqual(payload["format"], "html")
        self.assertEqual(payload["media_type"], "text/html")


if __name__ == "__main__":
    unittest.main()
