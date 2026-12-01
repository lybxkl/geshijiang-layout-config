#!/usr/bin/env python3
"""使用 Python 标准库校验内置版式目录与单个配置包。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


SCHEMA_VERSION = 1
SCHOOL_CATEGORIES = frozenset(
    ("general", "humanities", "stem", "medicine", "arts", "other")
)
JOURNAL_CATEGORIES = frozenset(
    ("humanities", "natural_science", "engineering", "medicine", "arts", "comprehensive", "other")
)
VERIFICATION_FLAGS = (
    "official_source_confirmed",
    "strict_config_validated",
    "real_paper_trial",
    "content_protection_checked",
    "wps_visual_accepted",
)
SCOPE_FIELDS = (
    "school_name",
    "college_name",
    "major_name",
    "publication_name",
    "degree_level",
    "year_from",
    "year_to",
    "use_stage",
    "locale",
)
ITEM_FIELDS = (
    "id",
    "kind",
    "category",
    "title",
    "summary",
    "doc_type",
    "profile_id",
    "scope",
    "tags",
    "config_path",
    "config_sha256",
    "sort_order",
    "verification",
)
PACKAGE_FIELDS = (
    "schema_version",
    "item_id",
    "doc_type",
    "profile_id",
    "config_sha256",
    "config",
)
DEFAULT_CATALOG = Path(__file__).resolve().with_name("catalog.json")
MAX_CATALOG_BYTES = 4 << 20
MAX_PACKAGE_BYTES = 1 << 20
IDENTIFIER_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
CONFIG_PATH_PATTERN = re.compile(r"layouts/(?:[^/\\]+/)*[^/\\]+\.json")
RFC3339_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T]"
    r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]+)?(?:[Z]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
HTTPS_PATTERN = re.compile(r"https://", re.IGNORECASE)
INVALID_ESCAPE_PATTERN = re.compile(r"%(?![0-9A-Fa-f]{2})")
REPO_CONTRACT_FILES = frozenset(
    {
        "tools/builtin-layout-catalog/catalog.json",
        "tools/builtin-layout-catalog/schema.json",
        "tools/builtin-layout-catalog/validate.py",
        "tools/builtin-layout-catalog/validate_test.py",
        ".github/workflows/validate.yml",
        ".gitignore",
    }
)


class ContractError(ValueError):
    """表示无法读取或解析待校验文件。"""


class CanonicalNumber:
    """保留 JSON 数字的原始字面量，供跨语言规范序列化使用。"""

    __slots__ = ("raw",)

    def __init__(self, raw: str):
        self.raw = raw


INTEGER_NUMBER_PATTERN = re.compile(r"-?(?:0|[1-9][0-9]*)\Z")


def _normalize_go_string(value: str) -> str:
    characters = []
    index = 0
    while index < len(value):
        codepoint = ord(value[index])
        if 0xD800 <= codepoint <= 0xDBFF and index + 1 < len(value):
            low = ord(value[index + 1])
            if 0xDC00 <= low <= 0xDFFF:
                characters.append(chr(0x10000 + ((codepoint - 0xD800) << 10) + low - 0xDC00))
                index += 2
                continue
        if 0xD800 <= codepoint <= 0xDFFF:
            characters.append("\ufffd")
        else:
            characters.append(value[index])
        index += 1
    return "".join(characters)


def _quote_canonical_string(value: str) -> str:
    escapes = {
        '"': '\\"',
        "\\": "\\\\",
        "\b": "\\b",
        "\f": "\\f",
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
    }
    parts = ['"']
    for character in _normalize_go_string(value):
        codepoint = ord(character)
        if character in escapes:
            parts.append(escapes[character])
        elif codepoint < 0x20 or codepoint in (0x2028, 0x2029):
            parts.append("\\u%04x" % codepoint)
        else:
            parts.append(character)
    parts.append('"')
    return "".join(parts)


def canonical_json(value) -> str:
    """生成与 Go encoding/json UseNumber、SetEscapeHTML(false) 一致的紧凑 JSON。"""
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, CanonicalNumber):
        return value.raw
    if isinstance(value, str):
        return _quote_canonical_string(value)
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON 对象键必须是字符串")
            key = _normalize_go_string(key)
            if key in normalized:
                raise ValueError(f"JSON 字段重复：{key}")
            normalized[key] = item
        return "{" + ",".join(
            _quote_canonical_string(key) + ":" + canonical_json(normalized[key])
            for key in sorted(normalized)
        ) + "}"
    raise TypeError(f"不支持规范序列化类型：{type(value).__name__}")


class ChineseArgumentParser(argparse.ArgumentParser):
    """让命令行帮助和常见参数错误使用中文。"""

    def format_usage(self):
        return super().format_usage().replace("usage:", "用法：", 1)

    def format_help(self):
        return super().format_help().replace("usage:", "用法：", 1).replace("options:", "选项：", 1)

    def error(self, message):
        translated = message.replace("argument ", "参数 ")
        translated = translated.replace("unrecognized arguments:", "无法识别的参数：")
        translated = translated.replace("expected one argument", "缺少参数值")
        self.print_usage(sys.stderr)
        self.exit(2, f"参数错误：{translated}\n")


def _object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        key = _normalize_go_string(key)
        if key in result:
            raise ValueError(f"JSON 字段重复：{key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"JSON 不允许非有限数值：{value}")


def _normalize_json_strings(value):
    if isinstance(value, str):
        return _normalize_go_string(value)
    if isinstance(value, list):
        return [_normalize_json_strings(item) for item in value]
    if isinstance(value, dict):
        return {_normalize_go_string(key): _normalize_json_strings(item) for key, item in value.items()}
    return value


def read_json(path: Path, preserve_numbers: bool = False, max_bytes: int | None = None):
    """读取严格 JSON，拒绝重复字段、非有限数值和非法编码。"""
    try:
        with path.open("rb") as stream:
            data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
    except OSError as exc:
        raise ContractError(f"无法读取 {path}：{exc.strerror or '文件读取失败'}。") from exc
    if max_bytes is not None and len(data) > max_bytes:
        raise ContractError(f"{path} 超过 {max_bytes} 字节上限。")
    try:
        text = data.decode("utf-8")
    except UnicodeError as exc:
        raise ContractError(f"{path} 不是有效的 UTF-8 文件。") from exc
    number_options = {}
    if preserve_numbers:
        number_options = {"parse_int": CanonicalNumber, "parse_float": CanonicalNumber}
    try:
        return _normalize_json_strings(json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_constant,
            **number_options,
        ))
    except json.JSONDecodeError as exc:
        raise ContractError(f"{path} 第 {exc.lineno} 行第 {exc.colno} 列不是合法 JSON。") from exc
    except RecursionError as exc:
        raise ContractError(f"{path}：JSON 嵌套过深。") from exc
    except ValueError as exc:
        raise ContractError(f"{path}：{exc}") from exc


def compute_config_sha256(config) -> str:
    """按目录契约规定的跨语言规范序列化计算配置摘要。"""
    encoded = canonical_json(config).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _integer_value(value):
    if type(value) is int:
        return value
    if isinstance(value, CanonicalNumber) and INTEGER_NUMBER_PATTERN.fullmatch(value.raw):
        try:
            return int(value.raw)
        except ValueError:
            return None
    return None


def _is_integer(value) -> bool:
    return _integer_value(value) is not None


def _has_control_character(value: str) -> bool:
    return any(ord(character) <= 0x1F or 0x7F <= ord(character) <= 0x9F for character in value)


def _check_fields(value, fields, path: str, errors: list[str]) -> None:
    allowed = set(fields)
    for field in fields:
        if field not in value:
            errors.append(f"{path}.{field} 为必填字段。")
    for field in value:
        if field not in allowed:
            errors.append(f"{path}.{field} 不是契约允许的字段。")


def _check_string(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append(f"{path} 必须是字符串。")


def _check_version(value, path: str, errors: list[str]) -> None:
    if not _is_integer(value) or _integer_value(value) != SCHEMA_VERSION:
        errors.append(f"{path} 必须为整数 {SCHEMA_VERSION}。")


def _check_identifier(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append(f"{path} 必须是字符串。")
    elif IDENTIFIER_PATTERN.fullmatch(value) is None:
        errors.append(f"{path} 只能包含小写字母、数字和短横线。")


def _check_sha256(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append(f"{path} 必须是字符串。")
    elif SHA256_PATTERN.fullmatch(value) is None:
        errors.append(f"{path} 必须是 64 位小写十六进制摘要。")


def _parse_rfc3339(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value[-1] == "Z" else value
    return datetime.fromisoformat(normalized)


def _check_rfc3339(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append(f"{path} 必须是 RFC3339 时间字符串。")
        return
    if RFC3339_PATTERN.fullmatch(value) is None:
        errors.append(f"{path} 必须是带时区的 RFC3339 时间。")
        return
    try:
        _parse_rfc3339(value)
    except ValueError:
        errors.append(f"{path} 不是有效的 RFC3339 日期时间。")


def _check_https_url(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append(f"{path} 必须是 HTTPS 网址。")
        return
    if len(value) > 2048 or HTTPS_PATTERN.match(value) is None or "\\" in value or any(
        character.isspace() or ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F for character in value
    ):
        errors.append(f"{path} 必须是合法的 HTTPS 网址。")
        return
    if INVALID_ESCAPE_PATTERN.search(value) is not None:
        errors.append(f"{path} 含有非法百分号转义。")
        return
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        errors.append(f"{path} 不是有效的 HTTPS 网址。")
        return
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        errors.append(f"{path} 必须是带主机名的 HTTPS 网址。")
    elif parsed.username is not None or parsed.password is not None:
        errors.append(f"{path} 禁止包含用户信息。")


def _check_config_path(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append(f"{path} 必须是字符串。")
        return
    if len(value) > 300:
        errors.append(f"{path} 不能超过 300 个字符。")
        return
    if not value.startswith("layouts/"):
        errors.append(f"{path} 必须是 layouts/ 下的相对路径。")
        return
    if "\\" in value:
        errors.append(f"{path} 禁止使用反斜杠。")
        return
    if "://" in value or any(character in value for character in ("%", "?", "#")):
        errors.append(f"{path} 禁止使用网址、百分号转义或片段标识。")
        return
    if any(segment in (".", "..") for segment in value.split("/")):
        errors.append(f"{path} 禁止包含 . 或 .. 路径段。")
        return
    if _has_control_character(value):
        errors.append(f"{path} 禁止包含控制字符。")
        return
    if CONFIG_PATH_PATTERN.fullmatch(value) is None:
        errors.append(f"{path} 必须是 layouts/ 下以 .json 结尾的相对路径。")


def _validate_scope(value, path: str, errors: list[str], kind: str | None = None) -> None:
    if not isinstance(value, dict):
        errors.append(f"{path} 必须是对象。")
        return
    _check_fields(value, SCOPE_FIELDS, path, errors)
    for field in SCOPE_FIELDS:
        if field not in value:
            continue
        if field in ("year_from", "year_to"):
            if not _is_integer(value[field]):
                errors.append(f"{path}.{field} 必须是整数。")
        else:
            _check_string(value[field], f"{path}.{field}", errors)
            if isinstance(value[field], str) and len(value[field]) > 120:
                errors.append(f"{path}.{field} 过长。")
    if kind == "school" and isinstance(value.get("school_name"), str) and not value["school_name"].strip():
        errors.append(f"{path}.school_name 不能为空。")
    if kind == "journal" and isinstance(value.get("publication_name"), str) and not value["publication_name"].strip():
        errors.append(f"{path}.publication_name 不能为空。")
    if _is_integer(value.get("year_from")) and _is_integer(value.get("year_to")):
        year_from = _integer_value(value["year_from"])
        year_to = _integer_value(value["year_to"])
        if year_from < 0 or year_to < 0 or year_from > year_to:
            errors.append(f"{path} 的适用年份不正确。")


def _validate_verification(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{path} 必须是对象。")
        return
    fields = VERIFICATION_FLAGS + ("evidence_url", "verified_at", "note")
    _check_fields(value, fields, path, errors)
    # 试行条目允许单项核验未完成（false），界面与应用按单项状态展示与标记。
    for field in VERIFICATION_FLAGS:
        if field in value and not isinstance(value[field], bool):
            errors.append(f"{path}.{field} 必须为布尔值。")
    if "evidence_url" in value:
        _check_https_url(value["evidence_url"], f"{path}.evidence_url", errors)
    if "verified_at" in value:
        _check_rfc3339(value["verified_at"], f"{path}.verified_at", errors)
    if "note" in value and value["note"] is not None and not isinstance(value["note"], str):
        errors.append(f"{path}.note 必须是字符串或 null。")
    elif isinstance(value.get("note"), str) and len(value["note"]) > 500:
        errors.append(f"{path}.note 过长。")


def _validate_item(value, path: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{path} 必须是对象。")
        return
    _check_fields(value, ITEM_FIELDS, path, errors)
    if "id" in value:
        _check_identifier(value["id"], f"{path}.id", errors)
    kind = value.get("kind")
    if "kind" in value:
        _check_string(kind, f"{path}.kind", errors)
        if kind == "school":
            allowed = SCHOOL_CATEGORIES
        elif kind == "journal":
            allowed = JOURNAL_CATEGORIES
        else:
            errors.append(f"{path}.kind 必须是 school 或 journal。")
            allowed = None
        if allowed is not None and "category" in value:
            if not isinstance(value["category"], str) or value["category"] not in allowed:
                errors.append(f"{path}.category 不符合 {kind} 允许的分类。")
    elif "category" in value:
        _check_string(value["category"], f"{path}.category", errors)
    for field in ("title", "summary", "doc_type", "profile_id"):
        if field in value:
            _check_string(value[field], f"{path}.{field}", errors)
    if isinstance(value.get("title"), str):
        if not value["title"].strip() or len(value["title"]) > 120:
            errors.append(f"{path}.title 不能为空且不能超过 120 个字符。")
    if isinstance(value.get("summary"), str):
        if not value["summary"].strip() or len(value["summary"]) > 500:
            errors.append(f"{path}.summary 不能为空且不能超过 500 个字符。")
    expected_doc_type = {"school": "thesis", "journal": "journal"}.get(kind) if isinstance(kind, str) else None
    if expected_doc_type is not None and value.get("doc_type") != expected_doc_type:
        errors.append(f"{path}.doc_type 必须为 {expected_doc_type}。")
    if isinstance(value.get("profile_id"), str) and (not value["profile_id"].strip() or len(value["profile_id"]) > 120):
        errors.append(f"{path}.profile_id 不能为空且不能超过 120 个字符。")
    if "scope" in value:
        _validate_scope(value["scope"], f"{path}.scope", errors, kind)
    if "tags" in value:
        if not isinstance(value["tags"], list):
            errors.append(f"{path}.tags 必须是数组。")
        else:
            if len(value["tags"]) > 8:
                errors.append(f"{path}.tags 最多包含 8 个标签。")
            seen_tags = set()
            for index, tag in enumerate(value["tags"]):
                _check_string(tag, f"{path}.tags[{index}]", errors)
                if not isinstance(tag, str):
                    continue
                normalized = tag.strip()
                if not normalized or len(normalized) > 24:
                    errors.append(f"{path}.tags[{index}] 不能为空且不能超过 24 个字符。")
                if normalized in seen_tags:
                    errors.append(f"{path}.tags[{index}] 重复。")
                seen_tags.add(normalized)
    if "config_path" in value:
        _check_config_path(value["config_path"], f"{path}.config_path", errors)
    if "config_sha256" in value:
        _check_sha256(value["config_sha256"], f"{path}.config_sha256", errors)
    if "sort_order" in value:
        if not _is_integer(value["sort_order"]):
            errors.append(f"{path}.sort_order 必须是整数。")
        elif _integer_value(value["sort_order"]) < 0:
            errors.append(f"{path}.sort_order 不能为负数。")
    if "verification" in value:
        _validate_verification(value["verification"], f"{path}.verification", errors)


def validate_catalog(catalog) -> list[str]:
    """返回目录的所有契约错误，空列表表示校验通过。"""
    errors: list[str] = []
    if not isinstance(catalog, dict):
        return ["目录顶层必须是对象。"]
    _check_fields(catalog, ("schema_version", "generated_at", "items"), "$", errors)
    if "schema_version" in catalog:
        _check_version(catalog["schema_version"], "$.schema_version", errors)
    if "generated_at" in catalog:
        _check_rfc3339(catalog["generated_at"], "$.generated_at", errors)
        if isinstance(catalog["generated_at"], str) and RFC3339_PATTERN.fullmatch(catalog["generated_at"]):
            try:
                generated_at = _parse_rfc3339(catalog["generated_at"])
            except ValueError:
                pass
            else:
                if generated_at > datetime.now(timezone.utc) + timedelta(minutes=5):
                    errors.append("$.generated_at 不能明显晚于当前时间。")
    if "items" in catalog:
        if not isinstance(catalog["items"], list):
            errors.append("$.items 必须是数组。")
        else:
            if len(catalog["items"]) > 500:
                errors.append("$.items 最多包含 500 个条目。")
            identifiers = set()
            for index, item in enumerate(catalog["items"]):
                _validate_item(item, f"$.items[{index}]", errors)
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    if item["id"] in identifiers:
                        errors.append(f"$.items[{index}].id 重复。")
                    identifiers.add(item["id"])
    return errors


def _validate_package_identity(package, item, errors: list[str]) -> None:
    if not isinstance(package, dict) or not isinstance(item, dict):
        return
    for package_field, item_field in (
        ("item_id", "id"),
        ("doc_type", "doc_type"),
        ("profile_id", "profile_id"),
        ("config_sha256", "config_sha256"),
    ):
        if package_field in package and item_field in item and package[package_field] != item[item_field]:
            errors.append(f"{package_field} 与目录条目的 {item_field} 不一致。")


def validate_package(package, item=None) -> list[str]:
    """校验配置包结构、规范序列化摘要，并可核对目录条目身份。"""
    errors: list[str] = []
    if not isinstance(package, dict):
        return ["配置包顶层必须是对象。"]
    _check_fields(package, PACKAGE_FIELDS, "$", errors)
    if "schema_version" in package:
        _check_version(package["schema_version"], "$.schema_version", errors)
    if "item_id" in package:
        _check_identifier(package["item_id"], "$.item_id", errors)
    for field in ("doc_type", "profile_id"):
        if field in package:
            _check_string(package[field], f"$.{field}", errors)
    digest_valid = True
    if "config_sha256" in package:
        _check_sha256(package["config_sha256"], "$.config_sha256", errors)
        digest_valid = isinstance(package["config_sha256"], str) and (
            SHA256_PATTERN.fullmatch(package["config_sha256"]) is not None
        )
    if "config" in package and not isinstance(package["config"], dict):
        errors.append("$.config 必须是对象。")
    elif isinstance(package.get("config"), dict) and not package["config"]:
        errors.append("$.config 不能是空对象。")
    elif "config" in package and digest_valid:
        try:
            actual = compute_config_sha256(package["config"])
        except (TypeError, ValueError, RecursionError):
            errors.append("$.config 无法按契约序列化。")
        else:
            if actual != package["config_sha256"]:
                errors.append("$.config_sha256 与 config 的规范序列化摘要不一致。")
    _validate_package_identity(package, item, errors)
    return errors


def _report_errors(label: str, path: Path, errors: list[str]) -> None:
    print(f"{label}校验失败：{path}", file=sys.stderr)
    for error in errors:
        print(f"- {error}", file=sys.stderr)


def _catalog_item(catalog, item_id):
    return [item for item in catalog.get("items", []) if isinstance(item, dict) and item.get("id") == item_id]


def validate_repo(repo: Path) -> list[str]:
    """校验发布仓库文件白名单、目录引用与配置包摘要。"""
    errors: list[str] = []
    repo = repo.resolve()
    catalog_path = repo / "tools/builtin-layout-catalog/catalog.json"
    try:
        catalog = read_json(catalog_path, max_bytes=MAX_CATALOG_BYTES)
    except ContractError as exc:
        return [str(exc)]
    errors.extend(validate_catalog(catalog))

    referenced: set[str] = set()
    for item in catalog.get("items", []):
        if not isinstance(item, dict) or not isinstance(item.get("config_path"), str):
            continue
        relative = item["config_path"]
        package_path = (repo / relative).resolve()
        try:
            package_path.relative_to(repo)
        except ValueError:
            errors.append(f"配置路径越出发布仓库：{relative}")
            continue
        referenced.add(relative)
        try:
            package = read_json(package_path, preserve_numbers=True, max_bytes=MAX_PACKAGE_BYTES)
        except ContractError as exc:
            errors.append(f"{relative}：{exc}")
            continue
        errors.extend(f"{relative}：{error}" for error in validate_package(package, item))

    for path in sorted(repo.rglob("*")):
        if ".git" in path.parts or not path.is_file():
            continue
        relative = path.relative_to(repo).as_posix()
        if path.is_symlink():
            errors.append(f"发布仓库禁止符号链接：{relative}")
            continue
        if relative in REPO_CONTRACT_FILES:
            continue
        if relative.startswith("layouts/") and relative.endswith(".json"):
            if relative not in referenced:
                errors.append(f"配置包未被目录引用：{relative}")
            continue
        errors.append(f"发布仓库包含白名单外文件：{relative}")

    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "remote", "-v"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is not None and result.returncode == 0:
        for line in result.stdout.splitlines():
            if "gitee.com" in line.lower():
                errors.append("发布仓库禁止配置 Gitee 远端；Gitee 同步由网页手动完成。")
                break
    return errors


def main(argv=None) -> int:
    parser = ChineseArgumentParser(
        description="校验内置版式远端目录或单个配置包。",
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出。")
    parser.add_argument("--package", type=Path, metavar="文件", help="校验单个配置包 JSON 文件。")
    parser.add_argument("--repo", type=Path, metavar="目录", help="校验发布仓库文件白名单、配置包与远端。")
    parser.add_argument(
        "--catalog",
        type=Path,
        metavar="文件",
        help="指定目录文件；默认校验脚本旁的 catalog.json，也可用于核对配置包身份。",
    )
    args = parser.parse_args(argv)

    if args.repo is not None:
        repo = args.repo.resolve()
        errors = validate_repo(repo)
        if errors:
            _report_errors("发布仓库", repo, errors)
            return 1
        print(f"发布仓库校验通过：{repo}")
        return 0

    if args.package is not None:
        package_path = args.package.resolve()
        try:
            package = read_json(package_path, preserve_numbers=True, max_bytes=MAX_PACKAGE_BYTES)
        except ContractError as exc:
            _report_errors("配置包", package_path, [str(exc)])
            return 1
        errors = validate_package(package)
        catalog_checked = False
        if args.catalog is not None:
            catalog_path = args.catalog.resolve()
            try:
                catalog = read_json(catalog_path, max_bytes=MAX_CATALOG_BYTES)
            except ContractError as exc:
                _report_errors("目录", catalog_path, [str(exc)])
                return 1
            catalog_errors = validate_catalog(catalog)
            if catalog_errors:
                _report_errors("目录", catalog_path, catalog_errors)
                return 1
            if isinstance(package, dict) and isinstance(package.get("item_id"), str):
                matches = _catalog_item(catalog, package["item_id"])
                if not matches:
                    errors.append(f"目录中不存在 item_id 为 {package['item_id']} 的条目。")
                elif len(matches) > 1:
                    errors.append(f"目录中 item_id 为 {package['item_id']} 的条目不唯一。")
                else:
                    _validate_package_identity(package, matches[0], errors)
                    catalog_checked = True
        if errors:
            _report_errors("配置包", package_path, errors)
            return 1
        identity_note = "，且与目录条目身份一致" if catalog_checked else ""
        print(f"配置包校验通过{identity_note}：{package_path}")
        return 0

    catalog_path = (args.catalog or DEFAULT_CATALOG).resolve()
    try:
        catalog = read_json(catalog_path, max_bytes=MAX_CATALOG_BYTES)
    except ContractError as exc:
        _report_errors("目录", catalog_path, [str(exc)])
        return 1
    errors = validate_catalog(catalog)
    if errors:
        _report_errors("目录", catalog_path, errors)
        return 1
    print(f"目录校验通过：{catalog_path}，共 {len(catalog['items'])} 个条目。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
