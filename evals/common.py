# -*- coding: utf-8 -*-
"""独立评测框架公共模块：配置加载、只读安全白名单、Tool Schema 转换、ACH / NewAPI 客户端。"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

_EVALS_DIR = Path(__file__).resolve().parent
_DEFAULT_CONFIG_EXAMPLE = _EVALS_DIR / "config.example.json"
_OPENAI_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class EvalConfig:
    ach_base_url: str = "http://127.0.0.1:8080"
    ach_admin_key: str = ""
    ach_bearer_token: str = ""
    new_api_base_url: str = "http://127.0.0.1:3000/v1"
    new_api_api_key: str = ""
    http_timeout_seconds: float = 60.0
    max_tool_result_chars: int = 12000
    default_models: list[str] = field(default_factory=list)
    readonly_tool_allowlist: list[str] = field(default_factory=list)
    blocked_tool_keywords: list[str] = field(default_factory=list)


def load_eval_config(config_path: str | Path | None = None) -> EvalConfig:
    """加载评测配置：支持显式 --config、config.local.json、config.example.json 与环境变量覆盖。"""
    base_data: dict[str, Any] = {}
    if _DEFAULT_CONFIG_EXAMPLE.exists():
        base_data = json.loads(_DEFAULT_CONFIG_EXAMPLE.read_text(encoding="utf-8"))

    target_path: Path | None = None
    if config_path is not None:
        p = Path(config_path)
        if not p.exists():
            raise FileNotFoundError(f"配置文件不存在: {p}")
        target_path = p
    elif (_EVALS_DIR / "config.local.json").exists():
        target_path = _EVALS_DIR / "config.local.json"

    if target_path is not None:
        override = json.loads(target_path.read_text(encoding="utf-8"))
        if isinstance(override, dict):
            base_data.update(override)

    timeout_raw = os.getenv("EVAL_HTTP_TIMEOUT")
    try:
        timeout = float(timeout_raw) if timeout_raw else float(base_data.get("http_timeout_seconds", 60.0))
    except ValueError:
        timeout = 60.0

    return EvalConfig(
        ach_base_url=(os.getenv("ACH_BASE_URL") or str(base_data.get("ach_base_url") or "http://127.0.0.1:8080")).rstrip("/"),
        ach_admin_key=(os.getenv("ACH_ADMIN_KEY") or str(base_data.get("ach_admin_key") or "")).strip(),
        ach_bearer_token=(os.getenv("ACH_BEARER_TOKEN") or str(base_data.get("ach_bearer_token") or "")).strip(),
        new_api_base_url=(
            os.getenv("NEW_API_BASE_URL") or str(base_data.get("new_api_base_url") or "http://127.0.0.1:3000/v1")
        ).rstrip("/"),
        new_api_api_key=(os.getenv("NEW_API_API_KEY") or str(base_data.get("new_api_api_key") or "")).strip(),
        http_timeout_seconds=timeout,
        max_tool_result_chars=int(base_data.get("max_tool_result_chars") or 12000),
        default_models=[str(m).strip() for m in (base_data.get("default_models") or []) if str(m).strip()],
        readonly_tool_allowlist=[
            str(p).strip() for p in (base_data.get("readonly_tool_allowlist") or []) if str(p).strip()
        ],
        blocked_tool_keywords=[
            str(k).strip().lower() for k in (base_data.get("blocked_tool_keywords") or []) if str(k).strip()
        ],
    )


def normalize_tool_key(tool: dict[str, Any]) -> str:
    """将 ACH 工具记录规范化为 `service_id__tool_name`（匹配白名单与审计格式）。"""
    svc = str(tool.get("service_id") or "").strip()
    name = str(tool.get("name") or "").strip()
    if svc and name:
        return f"{svc}__{name}"
    tid = str(tool.get("id") or "").strip()
    return tid.replace(":", "__")


def is_tool_allowed_readonly(
    tool_identifier: str,
    allowlist: list[str],
    blocked_keywords: list[str],
) -> tuple[bool, str]:
    """Fail-Closed 只读白名单校验：必须命中 allowlist 且不包含 blocked_keywords。"""
    key = (tool_identifier or "").strip().replace(":", "__")
    if not key:
        return False, "Empty tool identifier"
    if not allowlist:
        return False, "Readonly allowlist is empty (Fail-Closed)"

    # 检查工具短名中的禁用写操作关键词（兼容 snake_case / kebab-case / camelCase 词边界，避免误伤如 rewrite 等只读词）
    short_name = key.split("__", 1)[1] if "__" in key else key
    normalized_short = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", short_name).lower()
    for kw in blocked_keywords:
        clean_kw = kw.strip().lower()
        if not clean_kw:
            continue
        if re.search(rf"(^|[_-]){re.escape(clean_kw)}([_-]|$)", normalized_short):
            return False, f"Blocked by keyword '{clean_kw}' in tool '{short_name}'"

    matched = any(fnmatch.fnmatch(key, pattern) for pattern in allowlist)
    if not matched:
        return False, f"Tool '{key}' not in readonly_tool_allowlist"
    return True, ""


def mcp_tools_to_openai_tools(
    tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """将 ACH 工具列表转为 OpenAI Function Calling tools schema，并返回 openai_name -> tool 元数据映射。"""
    openai_tools: list[dict[str, Any]] = []
    name_map: dict[str, dict[str, Any]] = {}
    used_names: set[str] = set()

    for tool in tools:
        canonical_key = normalize_tool_key(tool)
        raw_id = str(tool.get("id") or canonical_key).strip()
        short_name = str(tool.get("name") or canonical_key).strip()
        service_id = str(tool.get("service_id") or "").strip()

        sanitized = _OPENAI_NAME_RE.sub("_", canonical_key)
        if not sanitized:
            sanitized = "tool"
        if len(sanitized) > 64 or sanitized in used_names:
            digest = hashlib.sha1(canonical_key.encode("utf-8")).hexdigest()[:8]
            prefix = sanitized[:55]
            sanitized = f"{prefix}_{digest}"
        used_names.add(sanitized)

        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            params: dict[str, Any] = {"type": "object", "properties": {}}
        else:
            params = dict(schema)
            params.setdefault("type", "object")
            params.setdefault("properties", {})

        openai_tools.append(
            {
                "type": "function",
                "function": {
                    "name": sanitized,
                    "description": str(tool.get("description") or "").strip(),
                    "parameters": params,
                },
            }
        )
        name_map[sanitized] = {
            "tool_id": raw_id,
            "canonical_key": canonical_key,
            "service_id": service_id,
            "tool_name": short_name,
        }

    return openai_tools, name_map


class AchClient:
    """ACH REST API 轻量异步客户端（自动注入 eval-runner 来源标识）。"""

    def __init__(
        self,
        config: EvalConfig,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.config.ach_bearer_token:
            headers["Authorization"] = f"Bearer {self.config.ach_bearer_token}"
        elif self.config.ach_admin_key:
            headers["X-Admin-Key"] = self.config.ach_admin_key
        return headers

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.config.ach_base_url,
            timeout=self.config.http_timeout_seconds,
            trust_env=False,
            transport=self._transport,
        )

    async def list_tools(self, service_ids: list[str] | None = None) -> list[dict[str, Any]]:
        svc_filter = {s.strip() for s in (service_ids or []) if s.strip()}
        async with self._client() as client:
            resp = await client.get("/api/v1/tools", headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
        items = data if isinstance(data, list) else (data.get("items") or [])
        if svc_filter:
            items = [t for t in items if str(t.get("service_id") or "").strip() in svc_filter]
        return items

    async def test_tool(
        self,
        tool_id: str,
        arguments: dict[str, Any],
        simulate_emp_no: str,
        eval_meta: dict[str, Any],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "arguments": arguments,
            "caller_source": "eval-runner",
            "eval_meta": eval_meta,
        }
        emp = (simulate_emp_no or "").strip()
        if emp:
            payload["simulate_emp_no"] = emp
        async with self._client() as client:
            resp = await client.post(
                f"/api/v1/tools/{tool_id}/test",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    async def dry_run_daas_biz(
        self,
        simulate_emp_no: str,
        sql: str = "",
        datasource: str = "",
        schema: str = "",
        keyword: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"simulate_emp_no": simulate_emp_no}
        if sql:
            payload["sql"] = sql
        if datasource:
            payload["datasource"] = datasource
        if schema:
            payload["schema"] = schema
        if keyword:
            payload["keyword"] = keyword
        async with self._client() as client:
            resp = await client.post(
                "/api/v1/services/daas-biz/admin-ext/dry-run",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()


class NewApiChatClient:
    """行内 NewAPI（OpenAI 兼容 /chat/completions）轻量异步客户端。"""

    def __init__(
        self,
        config: EvalConfig,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = transport

    async def chat_completions(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.config.new_api_api_key:
            headers["Authorization"] = f"Bearer {self.config.new_api_api_key}"
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        async with httpx.AsyncClient(
            base_url=self.config.new_api_base_url,
            timeout=self.config.http_timeout_seconds,
            trust_env=False,
            transport=self._transport,
        ) as client:
            resp = await client.post("/chat/completions", headers=headers, json=body)
            resp.raise_for_status()
            return resp.json()
