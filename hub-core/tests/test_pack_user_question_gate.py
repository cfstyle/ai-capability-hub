# -*- coding: utf-8 -*-
"""services/python-mcp-demo/pack.py AST 签名门禁、add_tool 去重与 --dry-run 只读单测。"""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
PACK_PATH = ROOT_DIR / "services" / "python-mcp-demo" / "pack.py"


def _load_pack_module():
    spec = importlib.util.spec_from_file_location("mcp_pack", PACK_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _first_func_node(source: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse(source)
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return stmt
    raise AssertionError("No function node found")


def _write_minimal_plugin(
    project_dir: Path,
    server_code: str,
    tool_names: list[str],
    requirements_txt: str = "",
) -> None:
    (project_dir / "manifest.json").write_text(
        json.dumps(
            {
                "service_id": "demo_gate",
                "version": "1.0.0",
                "name": "Demo Gate",
                "tools": [{"name": name, "description": name, "risk_level": "L0"} for name in tool_names],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (project_dir / "server.py").write_text(server_code, encoding="utf-8")
    (project_dir / "QUICKSTART.md").write_text(
        "> 示例一\n> 示例二\n> 示例三\n",
        encoding="utf-8",
    )
    if requirements_txt:
        (project_dir / "requirements.txt").write_text(requirements_txt, encoding="utf-8")


@pytest.mark.parametrize(
    "source",
    [
        "async def t(sql: str) -> dict:\n    return {}\n",
        'async def t(sql: str, user_question: str = "") -> dict:\n    return {}\n',
        "async def t(sql: str, user_question: str | None = None) -> dict:\n    return {}\n",
        "async def t(sql: str, user_question: None | str = None) -> dict:\n    return {}\n",
        'async def t(sql: str, user_question: Annotated[str, Field(description="desc")] = "") -> dict:\n    return {}\n',
        "async def t(sql: str, user_question: typing.Optional[str] = None) -> dict:\n    return {}\n",
        'async def t(sql: str, user_question: "Optional[str]" = None) -> dict:\n    return {}\n',
        'async def t(sql: str, user_question: "typing.Union[str, None]" = None) -> dict:\n    return {}\n',
        'async def t(sql: str, /, user_question: str = "") -> dict:\n    return {}\n',
        'async def t(sql: str, *, user_question: str = "") -> dict:\n    return {}\n',
        'async def t(sql: str, user_question="") -> dict:\n    return {}\n',
    ],
)
def test_validate_user_question_signature_valid_cases(source: str) -> None:
    pack = _load_pack_module()
    fn = _first_func_node(source)
    pack._validate_user_question_signature("t", fn)


@pytest.mark.parametrize(
    "source",
    [
        "async def t(user_question: str) -> dict:\n    return {}\n",
        "async def t(a: str, user_question: str, /) -> dict:\n    return {}\n",
        "async def t(*, user_question: str) -> dict:\n    return {}\n",
        "async def t(user_question: int = 0) -> dict:\n    return {}\n",
        "async def t(user_question: Optional[int] = None) -> dict:\n    return {}\n",
        'async def t(user_question: Union[str, int] = "") -> dict:\n    return {}\n',
        "async def t(user_question: None = None) -> dict:\n    return {}\n",
        'async def t(user_prompt: str = "") -> dict:\n    return {}\n',
        'async def t(a: str, raw_question: str = "", /) -> dict:\n    return {}\n',
        'async def t(*, original_question: str = "") -> dict:\n    return {}\n',
        'async def t(user_input: str = "") -> dict:\n    return {}\n',
        'async def t(user_query: str = "") -> dict:\n    return {}\n',
    ],
)
def test_validate_user_question_signature_invalid_cases(source: str) -> None:
    pack = _load_pack_module()
    fn = _first_func_node(source)
    with pytest.raises(pack.PackError):
        pack._validate_user_question_signature("t", fn)


def test_validate_project_add_tool_dedup_and_top_level_scope(tmp_path: Path) -> None:
    pack = _load_pack_module()
    server_code = '''
from fastmcp import FastMCP
from starlette.responses import JSONResponse

mcp = FastMCP("demo")

@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_req):
    return JSONResponse({"status": "healthy"})

def outer_builder():
    def tool_by_add(x: str) -> dict:
        return {"shadow": True}
    return tool_by_add

@mcp.tool()
async def tool_decorated(x: str) -> dict:
    """适用场景：测试；触发关键词：测试；优先调用：测试"""
    return {"x": x}

async def tool_by_add(x: str, user_question: str = "") -> dict:
    """适用场景：测试；触发关键词：测试；优先调用：测试"""
    return {"x": x, "uq": user_question}

async def tool_kw_alias(x: str) -> dict:
    """适用场景：测试；触发关键词：测试；优先调用：测试"""
    return {"x": x}

mcp.add_tool(tool_decorated)  # 与装饰器重复注册同一个函数，应按 id(func_node) 去重
mcp.add_tool(tool_by_add)
mcp.add_tool(fn=tool_kw_alias, name="aliased_tool")
'''
    _write_minimal_plugin(tmp_path, server_code, ["tool_decorated", "tool_by_add", "aliased_tool"])
    manifest, _ = pack.validate_project(tmp_path)
    assert manifest["service_id"] == "demo_gate"

    # 若 add_tool 指向的工具存在非法同义词参数，应被门禁拦截
    bad_code = server_code.replace("user_question: str = \"\"", "user_query: str = \"\"")
    (tmp_path / "server.py").write_text(bad_code, encoding="utf-8")
    with pytest.raises(pack.PackError, match="user_query"):
        pack.validate_project(tmp_path)


def test_dry_run_is_strictly_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack = _load_pack_module()
    server_code = '''
from fastmcp import FastMCP
from starlette.responses import JSONResponse
import httpx

mcp = FastMCP("demo")

@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_req):
    return JSONResponse({"status": "healthy"})

@mcp.tool()
async def ping() -> dict:
    """适用场景：测试；触发关键词：测试；优先调用：测试"""
    return {"ok": True}
'''
    # 故意写一个底座外依赖以验证 dry-run 绝不触发 prepare_offline_wheels / pip download
    _write_minimal_plugin(tmp_path, server_code, ["ping"], requirements_txt="pdfplumber>=0.11.0\n")

    called: list[str] = []
    monkeypatch.setattr(pack, "run_tests", lambda *a, **kw: called.append("run_tests"))
    monkeypatch.setattr(pack, "prepare_offline_wheels", lambda *a, **kw: called.append("prepare_offline_wheels"))
    monkeypatch.setattr(pack, "build_zip_archive", lambda *a, **kw: called.append("build_zip_archive"))

    rc = pack.main(["--project-dir", str(tmp_path), "--dry-run"])
    assert rc == 0
    assert called == []
    assert not (tmp_path / "wheels").exists()
    assert not (tmp_path / "dist").exists()
