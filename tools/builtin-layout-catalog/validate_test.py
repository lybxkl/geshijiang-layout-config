"""内置版式目录、配置包摘要和命令行行为的回归测试。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import validate


ROOT = Path(__file__).resolve().parent
VALIDATOR = ROOT / "validate.py"


def digest(config) -> str:
    return hashlib.sha256(validate.canonical_json(config).encode("utf-8")).hexdigest()


def make_scope() -> dict:
    return {
        "school_name": "示例大学",
        "college_name": "示例学院",
        "major_name": "示例专业",
        "publication_name": "",
        "degree_level": "master",
        "year_from": 2026,
        "year_to": 2026,
        "use_stage": "thesis_final",
        "locale": "zh-CN",
    }


def make_verification() -> dict:
    return {
        "official_source_confirmed": True,
        "strict_config_validated": True,
        "real_paper_trial": True,
        "content_protection_checked": True,
        "wps_visual_accepted": True,
        "evidence_url": "https://example.edu/format-requirements",
        "verified_at": "2026-11-30T08:00:00Z",
        "note": None,
    }


def make_config() -> dict:
    return {"content": {"font": {"ascii": "宋体", "size": 12}}, "enabled": True}


def make_item(kind: str = "school", category: str = "general", item_id: str = "demo-school") -> dict:
    config = make_config()
    return {
        "id": item_id,
        "kind": kind,
        "category": category,
        "title": "示例版式",
        "summary": "用于契约测试的示例条目。",
        "doc_type": "thesis" if kind == "school" else "journal",
        "profile_id": "thesis.default" if kind == "school" else "journal.default",
        "scope": make_scope(),
        "tags": ["论文", "格式"],
        "config_path": f"layouts/{item_id}.json",
        "config_sha256": digest(config),
        "sort_order": 10,
        "verification": make_verification(),
    }


def make_catalog(*items) -> dict:
    return {
        "schema_version": 1,
        "generated_at": "2026-11-30T08:00:00Z",
        "items": list(items),
    }


def make_package(item=None, config=None) -> dict:
    item = item or make_item()
    config = make_config() if config is None else config
    return {
        "schema_version": 1,
        "item_id": item["id"],
        "doc_type": item["doc_type"],
        "profile_id": item["profile_id"],
        "config_sha256": digest(config),
        "config": config,
    }


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_cli(*arguments, cwd=None) -> subprocess.CompletedProcess:
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(VALIDATOR), *map(str, arguments)],
        cwd=str(cwd) if cwd is not None else None,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class CatalogContractTests(unittest.TestCase):
    def assert_valid_item(self, item) -> None:
        self.assertEqual([], validate.validate_catalog(make_catalog(item)))

    def assert_invalid_item(self, item, message: str) -> None:
        errors = validate.validate_catalog(make_catalog(item))
        self.assertTrue(any(message in error for error in errors), errors)

    def test_empty_catalog_and_checked_in_catalog_are_valid(self):
        self.assertEqual([], validate.validate_catalog(make_catalog()))
        self.assertEqual([], validate.validate_catalog(validate.read_json(ROOT / "catalog.json")))

    def test_catalog_rejects_future_generated_at(self):
        catalog = make_catalog()
        catalog["generated_at"] = "2999-11-30T08:00:00Z"
        self.assertTrue(any("晚于当前时间" in error for error in validate.validate_catalog(catalog)))

    def test_schema_declares_both_contracts_and_closed_categories(self):
        schema = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
        self.assertEqual("https://json-schema.org/draft/2020-12/schema", schema["$schema"])
        self.assertEqual(["#/$defs/catalog", "#/$defs/package"], [entry["$ref"] for entry in schema["oneOf"]])
        item_schema = schema["$defs"]["item"]
        self.assertEqual(set(validate.ITEM_FIELDS), set(item_schema["required"]))
        school_rule, journal_rule = item_schema["allOf"]
        self.assertEqual(set(validate.SCHOOL_CATEGORIES), set(school_rule["then"]["properties"]["category"]["enum"]))
        self.assertEqual(set(validate.JOURNAL_CATEGORIES), set(journal_rule["then"]["properties"]["category"]["enum"]))
        config_path_pattern = schema["$defs"]["configPath"]["pattern"]
        config_path_control_pattern = schema["$defs"]["configPath"]["not"]["pattern"]
        for config_path in ("layouts/demo.json", "layouts/schools/2026/demo.json", "layouts/a..b.json"):
            with self.subTest(valid_schema_path=config_path):
                self.assertIsNotNone(re.search(config_path_pattern, config_path))
                self.assertIsNone(re.search(config_path_control_pattern, config_path))
        for config_path in ("layouts/./demo.json", "layouts/school/../demo.json", "layouts//demo.json", "layouts/a\\b.json", "layouts/a\u0080b.json"):
            with self.subTest(invalid_schema_path=config_path):
                self.assertTrue(
                    re.search(config_path_pattern, config_path) is None
                    or re.search(config_path_control_pattern, config_path) is not None
                )
        for field in ("title", "summary", "profile_id"):
            self.assertEqual("\\S", item_schema["properties"][field]["pattern"])
        self.assertEqual("\\S", item_schema["properties"]["tags"]["items"]["pattern"])

    def test_every_allowed_school_and_journal_category_is_valid(self):
        for category in sorted(validate.SCHOOL_CATEGORIES):
            with self.subTest(kind="school", category=category):
                self.assert_valid_item(make_item("school", category))
        for category in sorted(validate.JOURNAL_CATEGORIES):
            with self.subTest(kind="journal", category=category):
                item = make_item("journal", category, "demo-journal")
                item["scope"]["school_name"] = ""
                item["scope"]["publication_name"] = "示例期刊"
                self.assert_valid_item(item)

    def test_each_verification_flag_is_required_and_must_be_boolean(self):
        for field in validate.VERIFICATION_FLAGS:
            with self.subTest(field=field, case="缺失"):
                item = make_item()
                del item["verification"][field]
                self.assert_invalid_item(item, f"verification.{field} 为必填字段")
            with self.subTest(field=field, case="未完成"):
                item = make_item()
                item["verification"][field] = False
                self.assert_valid_item(item)
            for value in (1, "true", None):
                with self.subTest(field=field, value=value):
                    item = make_item()
                    item["verification"][field] = value
                    self.assert_invalid_item(item, f"verification.{field} 必须为布尔值")

    def test_category_must_match_kind(self):
        for kind, category in (
            ("school", "natural_science"),
            ("school", "engineering"),
            ("journal", "general"),
            ("journal", "stem"),
            ("school", "unknown"),
            ("other", "general"),
            (["school"], "general"),
        ):
            with self.subTest(kind=kind, category=category):
                self.assert_invalid_item(make_item(kind, category), "kind" if not isinstance(kind, str) or kind == "other" else "category")

    def test_config_path_rejects_traversal_absolute_backslash_and_url(self):
        invalid_paths = (
            "../layouts/demo.json",
            "layouts/../demo.json",
            "layouts/school/../../demo.json",
            "/layouts/demo.json",
            "C:/layouts/demo.json",
            "layouts\\demo.json",
            "https://example.edu/demo.json",
            "layouts/https://example.edu/demo.json",
            "layouts/demo.txt",
            "layouts//demo.json",
            "layouts/demo.json/..",
            "layouts/./demo.json",
            "layouts/school/../demo.json",
            "layouts/a\nb.json",
            "layouts/a\u0080b.json",
        )
        for config_path in invalid_paths:
            with self.subTest(config_path=config_path):
                item = make_item()
                item["config_path"] = config_path
                self.assert_invalid_item(item, "config_path")
        item = make_item()
        item["config_path"] = "layouts/schools/2026/demo.json"
        self.assert_valid_item(item)
        item = make_item()
        item["config_path"] = "layouts/a..b.json"
        self.assert_valid_item(item)
        item = make_item()
        item["config_path"] = "layouts/" + "学" * 287 + ".json"
        self.assert_valid_item(item)
        item = make_item()
        item["config_path"] = "layouts/" + "学" * 288 + ".json"
        self.assert_invalid_item(item, "config_path")

    def test_identifier_and_catalog_digest_format_are_strict(self):
        for item_id in ("Demo-School", "demo_school", "demo school", "", "-demo-school"):
            with self.subTest(item_id=item_id):
                self.assert_invalid_item(make_item(item_id=item_id), "id")
        for value in ("A" * 64, "a" * 63, "g" * 64, "a" * 65):
            with self.subTest(config_sha256=value):
                item = make_item()
                item["config_sha256"] = value
                self.assert_invalid_item(item, "config_sha256")

    def test_scope_evidence_time_and_nullable_note_are_checked(self):
        for field in validate.SCOPE_FIELDS:
            with self.subTest(missing_scope_field=field):
                item = make_item()
                del item["scope"][field]
                self.assert_invalid_item(item, f"scope.{field} 为必填字段")
        for field in ("year_from", "year_to"):
            with self.subTest(non_integer_year=field):
                item = make_item()
                item["scope"][field] = True
                self.assert_invalid_item(item, f"scope.{field} 必须是整数")
        for evidence_url in ("http://example.edu/rules", "https://", "https://example.edu/a b", "https://user@example.edu/rules"):
            with self.subTest(evidence_url=evidence_url):
                item = make_item()
                item["verification"]["evidence_url"] = evidence_url
                self.assert_invalid_item(item, "evidence_url")
        for timestamp in ("2026-11-30", "2026-11-30T08:00:00", "2026-02-30T08:00:00Z"):
            with self.subTest(timestamp=timestamp):
                item = make_item()
                item["verification"]["verified_at"] = timestamp
                self.assert_invalid_item(item, "verified_at")
        item = make_item()
        item["verification"]["note"] = "已完成核验"
        self.assert_valid_item(item)

    def test_catalog_rejects_duplicate_ids_and_invalid_item_semantics(self):
        duplicate = make_catalog(make_item(), make_item())
        self.assertTrue(any("id 重复" in error for error in validate.validate_catalog(duplicate)))
        for field in ("sort_order", "verification"):
            with self.subTest(missing_field=field):
                item = make_item()
                del item[field]
                self.assert_invalid_item(item, f"{field} 为必填字段")
        with self.subTest(missing_field="verification.note"):
            item = make_item()
            del item["verification"]["note"]
            self.assert_invalid_item(item, "verification.note 为必填字段")
        for field, value, message in (
            ("title", " ", "title"),
            ("summary", "", "summary"),
            ("doc_type", "journal", "doc_type"),
            ("profile_id", "", "profile_id"),
            ("sort_order", -1, "sort_order"),
            ("tags", ["论文", " 论文 "], "重复"),
        ):
            with self.subTest(field=field, value=value):
                item = make_item()
                item[field] = value
                self.assert_invalid_item(item, message)
        item = make_item()
        item["scope"]["school_name"] = ""
        self.assert_invalid_item(item, "school_name")
        item = make_item()
        item["scope"]["year_from"] = 2027
        self.assert_invalid_item(item, "适用年份")


class PackageContractTests(unittest.TestCase):
    def test_package_uses_sorted_compact_unicode_json_digest(self):
        config = {"字体": "宋体", "content": {"size": 12, "enabled": True}}
        item = make_item()
        item["config_sha256"] = digest(config)
        package = make_package(item, config)
        self.assertEqual(
            "03f97a6fb4efb7ae708e103603ad8ff81d0c052694d0ecb91088d20d11bf7c76",
            package["config_sha256"],
        )
        self.assertEqual(digest(config), package["config_sha256"])
        self.assertEqual([], validate.validate_package(package, item))

    def test_package_preserves_number_literals_and_go_string_escaping(self):
        content = '{"schema_version":1,"item_id":"demo-school","doc_type":"thesis","profile_id":"thesis.default","config_sha256":"' + "0" * 64 + '","config":{"z":1e2,"a":"<中文>\\u2028","n":-0,"arr":[true,null,1.0]}}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.json"
            path.write_text(content, encoding="utf-8")
            package = validate.read_json(path, preserve_numbers=True)
        canonical = validate.canonical_json(package["config"])
        self.assertEqual('{"a":"<中文>\\u2028","arr":[true,null,1.0],"n":-0,"z":1e2}', canonical)
        package["config_sha256"] = validate.compute_config_sha256(package["config"])
        self.assertEqual([], validate.validate_package(package, make_item() | {"config_sha256": package["config_sha256"]}))

    def test_package_combines_utf16_surrogate_pairs_like_go(self):
        content = '{"config":{"emoji":"\\ud83d\\ude00","😀":1,"\\ud83d\\ude00":2}}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.json"
            path.write_text(content, encoding="utf-8")
            with self.assertRaises(validate.ContractError):
                validate.read_json(path, preserve_numbers=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "emoji.json"
            path.write_text('{"emoji":"\\ud83d\\ude00"}', encoding="utf-8")
            value = validate.read_json(path, preserve_numbers=True)
        self.assertEqual('{"emoji":"😀"}', validate.canonical_json(value))

    def test_package_rejects_duplicate_config_fields_and_empty_config(self):
        package = make_package(config={})
        self.assertTrue(any("不能是空对象" in error for error in validate.validate_package(package)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.json"
            path.write_text('{"config":{"enabled":true,"enabled":false}}', encoding="utf-8")
            with self.assertRaises(validate.ContractError):
                validate.read_json(path, preserve_numbers=True)

    def test_read_json_rejects_utf8_bom(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            path.write_bytes(b"\xef\xbb\xbf{}")
            with self.assertRaises(validate.ContractError):
                validate.read_json(path)

    def test_package_rejects_wrong_digest_and_changed_config(self):
        package = make_package()
        package["config_sha256"] = "0" * 64
        self.assertTrue(any("摘要不一致" in error for error in validate.validate_package(package)))
        package = make_package()
        package["config"]["enabled"] = False
        self.assertTrue(any("摘要不一致" in error for error in validate.validate_package(package)))

    def test_package_identity_must_match_catalog_item(self):
        item = make_item()
        for field, value in (
            ("item_id", "another-item"),
            ("doc_type", "journal"),
            ("profile_id", "journal.default"),
            ("config_sha256", digest({"changed": True})),
        ):
            with self.subTest(field=field):
                package = make_package(item)
                package[field] = value
                if field == "config_sha256":
                    package["config"] = {"changed": True}
                errors = validate.validate_package(package, item)
                self.assertTrue(any("身份" in error or "不一致" in error for error in errors), errors)

    def test_package_requires_object_config_and_version_one(self):
        package = make_package()
        package["config"] = []
        self.assertTrue(any("config 必须是对象" in error for error in validate.validate_package(package)))
        for version in (True, 1.0, 2):
            with self.subTest(version=version):
                package = make_package()
                package["schema_version"] = version
                self.assertTrue(any("schema_version" in error for error in validate.validate_package(package)))


class JsonAndCommandLineTests(unittest.TestCase):
    def test_duplicate_fields_and_non_finite_numbers_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            for content in ('{"items": [], "items": []}', '{"value": NaN}', '{"value": Infinity}'):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(validate.ContractError):
                        validate.read_json(path)

    def test_default_command_validates_checked_in_catalog(self):
        catalog = validate.read_json(ROOT / "catalog.json")
        with tempfile.TemporaryDirectory() as directory:
            result = run_cli(cwd=directory)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("目录校验通过", result.stdout)
        self.assertIn(f"共 {len(catalog['items'])} 个条目", result.stdout)

    def test_package_command_checks_digest_and_optional_catalog_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = make_item()
            package_path = root / "package.json"
            catalog_path = root / "catalog.json"
            write_json(package_path, make_package(item))
            result = run_cli("--package", package_path)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("配置包校验通过", result.stdout)

            write_json(catalog_path, make_catalog(item))
            result = run_cli("--package", package_path, "--catalog", catalog_path)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("身份一致", result.stdout)

            package = make_package(item)
            package["profile_id"] = "journal.default"
            write_json(package_path, package)
            result = run_cli("--package", package_path, "--catalog", catalog_path)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("profile_id", result.stderr)
            self.assertIn("不一致", result.stderr)

    def test_invalid_input_prints_readable_error_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            path.write_text('{"schema_version": 1,', encoding="utf-8")
            result = run_cli("--catalog", path)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("目录校验失败", result.stderr)
        self.assertIn("不是合法 JSON", result.stderr)

    def test_missing_file_exits_nonzero_without_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            result = run_cli("--catalog", Path(directory) / "missing.json")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("无法读取", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class RepositoryContractTests(unittest.TestCase):
    def make_repo(self, root: Path, *items) -> None:
        catalog_path = root / "tools/builtin-layout-catalog/catalog.json"
        catalog_path.parent.mkdir(parents=True)
        write_json(catalog_path, make_catalog(*items))
        for item in items:
            package_path = root / item["config_path"]
            package_path.parent.mkdir(parents=True, exist_ok=True)
            write_json(package_path, make_package(item))

    def test_repo_accepts_contract_files_and_referenced_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = make_item()
            self.make_repo(root, item)
            self.assertEqual([], validate.validate_repo(root))

    def test_repo_rejects_unexpected_files_and_unreferenced_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_repo(root)
            (root / "unexpected.txt").write_text("x", encoding="utf-8")
            package_path = root / "layouts/orphan.json"
            package_path.parent.mkdir(parents=True)
            write_json(package_path, make_package())
            errors = validate.validate_repo(root)
            self.assertTrue(any("白名单外文件" in error for error in errors), errors)
            self.assertTrue(any("未被目录引用" in error for error in errors), errors)

    def test_repo_rejects_missing_or_mismatched_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = make_item()
            self.make_repo(root, item)
            package_path = root / item["config_path"]
            package_path.unlink()
            self.assertTrue(any("无法读取" in error for error in validate.validate_repo(root)))
            package = make_package(item)
            package["config_sha256"] = "0" * 64
            write_json(package_path, package)
            self.assertTrue(any("不一致" in error for error in validate.validate_repo(root)))

    def test_repo_rejects_gitee_remote(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_repo(root)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(
                ["git", "remote", "add", "origin", "https://gitee.com/Ljolan/geshijiang-layout-config.git"],
                cwd=root,
                check=True,
            )
            self.assertTrue(any("禁止配置 Gitee 远端" in error for error in validate.validate_repo(root)))


if __name__ == "__main__":
    unittest.main()
