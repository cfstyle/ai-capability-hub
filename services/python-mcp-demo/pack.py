#!/usr/bin/env python3
"""AI Capability Hub 标准 MCP 插件打包器（零外部依赖，仅使用 Python 3 标准库）。

依次执行：
1. 契约与规范静态自检（manifest.json、server.py AST、QUICKSTART.md、.env 排除检查）
2. 自动化单元测试（pytest -v tests/，无 pytest 时回退 unittest）
3. 底座依赖差集计算与离线 wheels/ 自动下载及去重
4. 洁净打包输出 dist/<service_id>-v<version>.zip
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple, Union
from zipfile import ZIP_DEFLATED, ZipFile

SERVICE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,62}$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]*$")
_REQ_NAME_SPLIT_RE = re.compile(r"[\s\[<>=!~@;]")
_PEP503_RE = re.compile(r"[-_.]+")

# 与 services/runner/requirements.txt 保持同步（小写且 _ 转为 -）
RUNNER_BASE_PACKAGES: frozenset[str] = frozenset({
    "fastmcp",
    "mcp",
    "fastapi",
    "starlette",
    "uvicorn",
    "sse-starlette",
    "httpx",
    "requests",
    "aiohttp",
    "aiofiles",
    "pydantic",
    "pydantic-settings",
    "pyyaml",
    "python-dotenv",
    "xmltodict",
    "simplejson",
    "beautifulsoup4",
    "sqlalchemy",
    "pymysql",
    "aiomysql",
    "asyncpg",
    "psycopg2-binary",
    "redis",
    "sqlparse",
    "boto3",
    "openpyxl",
    "xlsxwriter",
    "python-docx",
    "xlrd",
    "xlwt",
    "reportlab",
    "tenacity",
    "cachetools",
    "cryptography",
    "pyjwt",
    "python-jose",
    "rich",
})

# 常见 import 顶层模块名 -> PyPI 包名映射（统一小写、_ 转 -）
IMPORT_TO_PACKAGE: Dict[str, str] = {
    "yaml": "pyyaml",
    "dotenv": "python-dotenv",
    "bs4": "beautifulsoup4",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "jwt": "pyjwt",
    "jose": "python-jose",
    "psycopg2": "psycopg2-binary",
    "pil": "pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "dateutil": "python-dateutil",
    "crypto": "pycryptodome",
    "fitz": "pymupdf",
    "mysqldb": "mysqlclient",
    "opensearchpy": "opensearch-py",
    "ruamel": "ruamel-yaml",
    "git": "gitpython",
}

REQUIRED_DOCSTRING_ELEMENTS = ("适用场景", "触发关键词", "优先调用")
_FORBIDDEN_USER_QUESTION_SYNONYMS: frozenset[str] = frozenset({
    "user_prompt",
    "raw_question",
    "original_question",
    "user_input",
    "user_query",
})
EXCLUDED_DIRS = {
    "__pycache__",
    ".git",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "node_modules",
}
EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".log", ".pid")
EXCLUDED_FILES = {".ds_store", "thumbs.db"}


class PackError(Exception):
    """打包自检或构建失败异常。"""


def normalize_package_name(name: str) -> str:
    """按 PEP 503 规范化包名（小写并将 -, _, . 统一为 -）。"""
    return _PEP503_RE.sub("-", name.strip()).lower()


def extract_package_name(spec: str) -> str:
    """从单条 requirement 声明提取规范化包名。"""
    line = spec.strip()
    if not line or line.startswith("#"):
        return ""
    if " #" in line:
        line = line.split(" #", 1)[0].strip()
    if not line or line.startswith("-"):
        return ""
    line = line.split(";", 1)[0].strip()
    if not line:
        return ""
    pkg = _REQ_NAME_SPLIT_RE.split(line, maxsplit=1)[0].strip()
    return normalize_package_name(pkg) if pkg else ""


def parse_requirements_file(req_path: Path) -> List[Tuple[str, str]]:
    """解析 requirements.txt，返回 [(原始声明行, 规范化包名), ...]。"""
    if not req_path.is_file():
        return []
    items: List[Tuple[str, str]] = []
    for raw in req_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        pkg = extract_package_name(line)
        if pkg:
            items.append((line, pkg))
    return items


def _is_env_secret_file(filename: str) -> bool:
    low = filename.lower()
    return (low == ".env" or low.startswith(".env.")) and low != ".env.example"


def _decorator_attr_name(dec: ast.expr) -> Tuple[Optional[str], Optional[ast.Call]]:
    if isinstance(dec, ast.Call):
        func = dec.func
        if isinstance(func, ast.Attribute):
            return func.attr, dec
        if isinstance(func, ast.Name):
            return func.id, dec
        return None, dec
    if isinstance(dec, ast.Attribute):
        return dec.attr, None
    if isinstance(dec, ast.Name):
        return dec.id, None
    return None, None


def _extract_route_path(call_node: Optional[ast.Call]) -> Optional[str]:
    if call_node is None:
        return None
    if call_node.args and isinstance(call_node.args[0], ast.Constant) and isinstance(call_node.args[0].value, str):
        return call_node.args[0].value
    for kw in call_node.keywords:
        if kw.arg == "path" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
    return None


def _extract_tool_name_override(call_node: Optional[ast.Call]) -> Optional[str]:
    if call_node is None:
        return None
    for kw in call_node.keywords:
        if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value.strip()
    return None


def _extract_add_tool_target(call_node: ast.Call) -> Optional[str]:
    target_expr: Optional[ast.expr] = None
    if call_node.args:
        target_expr = call_node.args[0]
    else:
        for kw in call_node.keywords:
            if kw.arg in {"fn", "func"}:
                target_expr = kw.value
                break
    if isinstance(target_expr, ast.Name):
        return target_expr.id
    return None


def _unwrap_typing_base(expr: ast.expr) -> Optional[str]:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        if expr.value.id in {"typing", "typing_extensions"}:
            return expr.attr
    return None


def _extract_annotation_type_set(annotation: ast.expr) -> Optional[Set[str]]:
    if isinstance(annotation, ast.Constant):
        if isinstance(annotation.value, str):
            try:
                parsed = ast.parse(annotation.value, mode="eval").body
            except SyntaxError:
                return None
            return _extract_annotation_type_set(parsed)
        if annotation.value is None:
            return {"None"}
        return None

    if isinstance(annotation, ast.Name):
        return {annotation.id}

    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        left = _extract_annotation_type_set(annotation.left)
        right = _extract_annotation_type_set(annotation.right)
        if left is None or right is None:
            return None
        return left | right

    if isinstance(annotation, ast.Subscript):
        base = _unwrap_typing_base(annotation.value)
        if base == "Annotated":
            inner = (
                annotation.slice.elts[0]
                if isinstance(annotation.slice, ast.Tuple) and annotation.slice.elts
                else annotation.slice
            )
            return _extract_annotation_type_set(inner)
        if base == "Optional":
            inner_set = _extract_annotation_type_set(annotation.slice)
            if inner_set is None:
                return None
            return inner_set | {"None"}
        if base == "Union":
            elts = list(annotation.slice.elts) if isinstance(annotation.slice, ast.Tuple) else [annotation.slice]
            if not elts:
                return None
            merged: Set[str] = set()
            for elt in elts:
                sub = _extract_annotation_type_set(elt)
                if sub is None:
                    return None
                merged |= sub
            return merged
        return None

    return None


def _validate_user_question_annotation(tool_name: str, annotation: Optional[ast.expr]) -> None:
    if annotation is None:
        return
    type_set = _extract_annotation_type_set(annotation)
    if type_set not in ({"str"}, {"str", "None"}):
        raise PackError(
            f"工具 '{tool_name}' 的 'user_question' 类型注解不合法，必须为 str 或 str | None / Optional[str]"
        )


def _validate_user_question_signature(
    tool_name: str,
    func_node: Union[ast.FunctionDef, ast.AsyncFunctionDef],
) -> None:
    """校验工具函数签名中的 user_question 与禁用同义词规范。"""
    args_node = func_node.args
    all_pos = list(args_node.posonlyargs) + list(args_node.args)
    all_named = all_pos + list(args_node.kwonlyargs)

    for arg in all_named:
        if arg.arg in _FORBIDDEN_USER_QUESTION_SYNONYMS:
            raise PackError(
                f"工具 '{tool_name}' 禁止使用非标原话参数名 '{arg.arg}'；"
                "普通工具无需声明原话参数，确需消费原话请统一使用 'user_question: str = \"\"'"
            )

    num_no_default = len(all_pos) - len(args_node.defaults)
    for idx, arg in enumerate(all_pos):
        if arg.arg == "user_question":
            if idx < num_no_default:
                raise PackError(
                    f"工具 '{tool_name}' 声明了 'user_question' 但未设置默认值，"
                    "必须带默认值（例如 user_question: str = \"\" 或 user_question: str | None = None）"
                )
            _validate_user_question_annotation(tool_name, arg.annotation)

    for kw_arg, kw_def in zip(args_node.kwonlyargs, args_node.kw_defaults):
        if kw_arg.arg == "user_question":
            if kw_def is None:
                raise PackError(
                    f"工具 '{tool_name}' 声明了 'user_question' 但未设置默认值，"
                    "必须带默认值（例如 user_question: str = \"\" 或 user_question: str | None = None）"
                )
            _validate_user_question_annotation(tool_name, kw_arg.annotation)


def _collect_local_modules(project_dir: Path) -> Set[str]:
    local_mods: Set[str] = set()
    for item in project_dir.iterdir():
        if item.name in EXCLUDED_DIRS or item.name.startswith("."):
            continue
        if item.is_file() and item.suffix == ".py" and item.stem != "pack":
            local_mods.add(item.stem)
        elif item.is_dir() and any(item.glob("*.py")):
            local_mods.add(item.name)
    return local_mods


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _catches_import_error(handlers: List[ast.ExceptHandler]) -> bool:
    for h in handlers:
        if h.type is None:
            return True
        if isinstance(h.type, ast.Name) and h.type.id in {"ImportError", "ModuleNotFoundError", "Exception"}:
            return True
        if isinstance(h.type, ast.Tuple):
            for elt in h.type.elts:
                if isinstance(elt, ast.Name) and elt.id in {"ImportError", "ModuleNotFoundError"}:
                    return True
    return False


def _collect_top_level_imports(statements: Iterable[ast.stmt], found: Set[str]) -> None:
    """收集 server.py 顶层及非可选分支中的三方 import 顶层模块名。"""
    for stmt in statements:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name:
                    found.add(alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level == 0 and stmt.module and stmt.module != "__future__":
                found.add(stmt.module.split(".")[0])
        elif isinstance(stmt, ast.If):
            if _is_type_checking_guard(stmt.test):
                continue
            _collect_top_level_imports(stmt.body, found)
            _collect_top_level_imports(stmt.orelse, found)
        elif isinstance(stmt, ast.Try):
            if not _catches_import_error(stmt.handlers):
                _collect_top_level_imports(stmt.body, found)
            _collect_top_level_imports(stmt.orelse, found)
            _collect_top_level_imports(stmt.finalbody, found)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            _collect_top_level_imports(stmt.body, found)


def validate_project(project_dir: Path) -> Tuple[dict, List[Tuple[str, str]]]:
    """执行第 1 步：契约与规范静态自检。返回 (manifest, parsed_requirements)。"""
    print("[1/4] 执行契约与规范静态自检...")

    # 1.1 校验 manifest.json
    manifest_path = project_dir / "manifest.json"
    if not manifest_path.is_file():
        raise PackError("缺少必须的契约文件: manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise PackError(f"manifest.json JSON 解析失败: {exc}") from exc
    if not isinstance(manifest, dict):
        raise PackError("manifest.json 根节点必须为 JSON 对象")

    service_id = manifest.get("service_id")
    if not isinstance(service_id, str) or not SERVICE_ID_RE.fullmatch(service_id.strip()):
        raise PackError(
            f"manifest.json 的 service_id '{service_id}' 不合规，必须符合 ^[a-z][a-z0-9_-]{{1,62}}$"
        )
    service_id = service_id.strip()
    manifest["service_id"] = service_id

    version = manifest.get("version")
    if not isinstance(version, str) or not version.strip() or not VERSION_RE.fullmatch(version.strip()) or ".." in version:
        raise PackError(f"manifest.json 的 version '{version}' 必须为非空合法版本号")
    version = version.strip()
    manifest["version"] = version

    manifest_tools = manifest.get("tools")
    if not isinstance(manifest_tools, list):
        raise PackError("manifest.json 的 tools 字段必须为数组")
    manifest_tool_names: List[str] = []
    for idx, item in enumerate(manifest_tools):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise PackError(f"manifest.json tools[{idx}] 缺少有效的 name 字段")
        manifest_tool_names.append(item["name"].strip())

    # 1.2 AST 解析 server.py
    server_path = project_dir / "server.py"
    if not server_path.is_file():
        raise PackError("缺少核心入口文件: server.py")
    try:
        server_source = server_path.read_text(encoding="utf-8")
        compile(server_source, "server.py", "exec")
        tree = ast.parse(server_source, filename="server.py")
    except (SyntaxError, UnicodeError) as exc:
        raise PackError(f"server.py 编译/语法检查失败: {exc}") from exc

    func_map: Dict[str, Union[ast.FunctionDef, ast.AsyncFunctionDef]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_map[stmt.name] = stmt

    has_healthz = False
    code_tool_names: List[str] = []
    seen_tool_node_ids: Set[int] = set()
    add_tool_calls: List[ast.Call] = []

    def _register_code_tool(tool_name: str, fn_node: Union[ast.FunctionDef, ast.AsyncFunctionDef]) -> None:
        node_id = id(fn_node)
        if node_id in seen_tool_node_ids:
            return
        seen_tool_node_ids.add(node_id)
        code_tool_names.append(tool_name)
        doc = ast.get_docstring(fn_node) or ""
        missing_elements = [el for el in REQUIRED_DOCSTRING_ELEMENTS if el not in doc]
        if missing_elements:
            raise PackError(
                f"工具 '{tool_name}' 的 docstring 缺少路由三要素: {', '.join(missing_elements)}"
            )
        _validate_user_question_signature(tool_name, fn_node)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                attr_name, call_node = _decorator_attr_name(dec)
                if attr_name in {"custom_route", "route", "get"} and _extract_route_path(call_node) == "/healthz":
                    has_healthz = True
                if attr_name == "tool":
                    tool_name = _extract_tool_name_override(call_node) or node.name
                    _register_code_tool(tool_name, node)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_tool":
            add_tool_calls.append(node)

    for call_node in add_tool_calls:
        fn_name = _extract_add_tool_target(call_node)
        if fn_name and fn_name in func_map:
            fn_node = func_map[fn_name]
            tool_name = _extract_tool_name_override(call_node) or fn_node.name
            _register_code_tool(tool_name, fn_node)

    if not has_healthz:
        raise PackError("server.py 缺少 /healthz 健康检查端点（例如 @mcp.custom_route('/healthz', methods=['GET'])）")

    if len(code_tool_names) != len(set(code_tool_names)):
        raise PackError(f"server.py 存在重复定义的 @mcp.tool(): {code_tool_names}")
    if len(manifest_tool_names) != len(set(manifest_tool_names)):
        raise PackError(f"manifest.json 的 tools 存在重复工具名: {manifest_tool_names}")

    code_set = set(code_tool_names)
    manifest_set = set(manifest_tool_names)
    if code_set != manifest_set:
        missing_in_manifest = sorted(code_set - manifest_set)
        missing_in_code = sorted(manifest_set - code_set)
        details: List[str] = []
        if missing_in_manifest:
            details.append(f"server.py 已定义但 manifest.json 未声明: {missing_in_manifest}")
        if missing_in_code:
            details.append(f"manifest.json 已声明但 server.py 未实现: {missing_in_code}")
        raise PackError("server.py @mcp.tool() 与 manifest.json tools[].name 不一致: " + "; ".join(details))

    # 1.3 校验 QUICKSTART.md
    quickstart_path = project_dir / "QUICKSTART.md"
    if not quickstart_path.is_file():
        raise PackError("缺少 QUICKSTART.md（面向业务员工的快速上手教程）")
    example_lines = [
        line.lstrip()[2:].strip()
        for line in quickstart_path.read_text(encoding="utf-8").splitlines()
        if line.lstrip().startswith("> ") and line.lstrip()[2:].strip()
    ]
    if len(example_lines) < 3:
        raise PackError(f"QUICKSTART.md 至少需要包含 3 条以 '> ' 开头的示例问法（当前仅检测到 {len(example_lines)} 条）")

    # 1.4 检查并提示强制排除 .env
    env_files = [
        p.name for p in sorted(project_dir.iterdir())
        if p.is_file() and _is_env_secret_file(p.name)
    ]
    if env_files:
        print(f"  [安全提醒] 检测到本地密钥文件 {env_files}，打包时将强制排除，严禁打入 ZIP。")

    # 1.5 解析 requirements.txt 并校验 server.py 顶层三方 import
    parsed_reqs = parse_requirements_file(project_dir / "requirements.txt")
    req_pkg_names = {pkg for _, pkg in parsed_reqs}

    stdlib_names = set(getattr(sys, "stdlib_module_names", frozenset()))
    local_modules = _collect_local_modules(project_dir)
    imported_top_modules: Set[str] = set()
    _collect_top_level_imports(tree.body, imported_top_modules)

    undeclared_imports: List[str] = []
    for mod in sorted(imported_top_modules):
        if mod in stdlib_names or mod in local_modules:
            continue
        norm_mod = normalize_package_name(mod)
        mapped_pkg = IMPORT_TO_PACKAGE.get(mod.lower(), norm_mod)
        if (
            mapped_pkg not in RUNNER_BASE_PACKAGES
            and norm_mod not in RUNNER_BASE_PACKAGES
            and mapped_pkg not in req_pkg_names
            and norm_mod not in req_pkg_names
        ):
            undeclared_imports.append(f"{mod} (建议写入 requirements.txt: {mapped_pkg})")

    if undeclared_imports:
        raise PackError(
            "检测到 server.py 引入了不在底座白名单且未写入 requirements.txt 的三方库: "
            + ", ".join(undeclared_imports)
        )

    print(
        f"  静态自检通过: service_id={service_id}, version={version}, "
        f"tools={len(code_tool_names)}, quickstart示例={len(example_lines)}条"
    )
    return manifest, parsed_reqs


def run_tests(project_dir: Path, skip_tests: bool) -> None:
    """执行第 2 步：自动运行单元测试。"""
    if skip_tests:
        print("[2/4] 已指定 --skip-tests，跳过单元测试。")
        return

    tests_dir = project_dir / "tests"
    if not tests_dir.is_dir():
        print("[2/4] 未检测到 tests/ 目录，跳过单元测试。")
        return

    print("[2/4] 执行单元测试...")
    if importlib.util.find_spec("pytest") is not None:
        cmd = [sys.executable, "-m", "pytest", "-v", "tests/"]
    elif shutil.which("pytest"):
        cmd = ["pytest", "-v", "tests/"]
    else:
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]

    res = subprocess.run(cmd, cwd=str(project_dir))
    if res.returncode != 0:
        raise PackError(f"单元测试未通过（退出码 {res.returncode}），已终止打包。")
    print("  单元测试全部通过。")


def prepare_offline_wheels(
    project_dir: Path,
    parsed_reqs: List[Tuple[str, str]],
    index_url: Optional[str],
    no_wheels: bool,
) -> List[str]:
    """执行第 3 步：计算底座依赖差集并自动下载/清洗离线 wheels/。"""
    extra_reqs = [raw for raw, pkg in parsed_reqs if pkg not in RUNNER_BASE_PACKAGES]
    wheels_dir = project_dir / "wheels"

    if not extra_reqs:
        print("[3/4] 所有依赖均已包含在 mcp-runner 底座中，无需额外下载 wheels。")
        return []

    print(f"[3/4] 检测到 {len(extra_reqs)} 个底座外额外依赖: {', '.join(extra_reqs)}")
    if no_wheels:
        print("  已指定 --no-wheels，跳过联网下载，将使用本地已有 wheels/。")
    else:
        wheels_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--only-binary=:all:",
            "--python-version",
            "3.11",
            "--platform",
            "manylinux2014_x86_64",
            "--platform",
            "any",
            "-d",
            str(wheels_dir),
        ]
        if index_url:
            cmd.extend(["-i", index_url])
        cmd.extend(extra_reqs)
        print(f"  执行离线包下载: {' '.join(cmd)}")
        res = subprocess.run(cmd, cwd=str(project_dir))
        if res.returncode != 0:
            raise PackError(
                "pip download 下载离线依赖失败；内网环境可使用 --index-url 指定私有 PyPI 源，"
                "或预先备好 wheels/ 后使用 --no-wheels。"
            )

    if not wheels_dir.is_dir():
        return []

    removed: List[str] = []
    kept: List[str] = []
    for whl in sorted(wheels_dir.glob("*.whl")):
        dist_name = normalize_package_name(whl.name.split("-", 1)[0])
        if dist_name in RUNNER_BASE_PACKAGES:
            whl.unlink()
            removed.append(whl.name)
        else:
            kept.append(whl.name)

    if removed:
        print(f"  已自动剔除底座已包含的重复传递 wheel ({len(removed)} 个): {', '.join(removed)}")
    if kept:
        print(f"  随包保留离线 wheel ({len(kept)} 个): {', '.join(kept)}")
    return kept


def _is_included_file(rel_path: Path) -> bool:
    if len(rel_path.parts) == 1 and rel_path.name == "pack.py":
        return False
    for part in rel_path.parts:
        low = part.lower()
        if low in EXCLUDED_DIRS:
            return False
        if low in EXCLUDED_FILES or low.endswith(EXCLUDED_SUFFIXES):
            return False
        if _is_env_secret_file(part):
            return False
    return True


def build_zip_archive(project_dir: Path, service_id: str, version: str, bundled_wheels: List[str]) -> Path:
    """执行第 4 步：洁净打包为单层 <service_id>/ 结构的标准 ZIP。"""
    print("[4/4] 生成标准发布压缩包...")
    dist_dir = project_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    output_zip = dist_dir / f"{service_id}-v{version}.zip"

    file_count = 0
    with tempfile.NamedTemporaryFile(dir=dist_dir, suffix=".zip.tmp", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        with ZipFile(tmp_path, "w", ZIP_DEFLATED) as zf:
            for path in sorted(project_dir.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                rel = path.relative_to(project_dir)
                if not _is_included_file(rel):
                    continue
                if not path.resolve().is_relative_to(project_dir.resolve()):
                    raise PackError(f"检测到越界文件路径: {rel}")
                arcname = (Path(service_id) / rel).as_posix()
                zf.write(path, arcname=arcname)
                file_count += 1
        tmp_path.replace(output_zip)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    size_bytes = output_zip.stat().st_size
    size_human = f"{size_bytes / 1024:.1f} KB" if size_bytes < 1024 * 1024 else f"{size_bytes / (1024 * 1024):.2f} MB"
    wheels_desc = ", ".join(bundled_wheels) if bundled_wheels else "无（全部复用底座依赖）"
    print(f"打包完成: {output_zip}")
    print(f"  - 包含文件数: {file_count}")
    print(f"  - 内置额外 .whl: {wheels_desc}")
    print(f"  - 压缩包体积: {size_human} ({size_bytes} bytes)")
    return output_zip


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AI Capability Hub 标准 MCP 插件打包器")
    parser.add_argument(
        "--project-dir",
        default=str(Path(__file__).resolve().parent),
        help="待检查/打包的插件目录路径（默认：pack.py 所在目录）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅执行契约与 AST 静态自检，严格跳过单元测试、离线依赖下载与 ZIP 打包",
    )
    parser.add_argument("--skip-tests", action="store_true", help="跳过自动化单元测试")
    parser.add_argument("--index-url", default=None, help="指定 pip download 使用的内网 PyPI 源地址")
    parser.add_argument("--no-wheels", action="store_true", help="跳过联网下载，仅复用本地已有 wheels/")
    args = parser.parse_args(argv)

    project_dir = Path(args.project_dir).resolve()
    try:
        if not project_dir.is_dir():
            raise PackError(f"指定的项目目录不存在: {project_dir}")
        manifest, parsed_reqs = validate_project(project_dir)
        if args.dry_run:
            print("[DRY-RUN] 静态自检通过，已跳过单测、离线依赖下载与 ZIP 打包。")
            return 0
        run_tests(project_dir, skip_tests=args.skip_tests)
        bundled_wheels = prepare_offline_wheels(
            project_dir,
            parsed_reqs,
            index_url=args.index_url,
            no_wheels=args.no_wheels,
        )
        build_zip_archive(project_dir, manifest["service_id"], manifest["version"], bundled_wheels)
        return 0
    except PackError as exc:
        print(f"[PACK FAILED] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
