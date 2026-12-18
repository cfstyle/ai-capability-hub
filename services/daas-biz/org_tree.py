# -*- coding: utf-8 -*-
"""db2admin.ss_dept 机构树内存缓存与 9 位机构子树展开模块。"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import weakref
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

logger = logging.getLogger("daas-biz.org_tree")

_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class OrgSubtreeResult:
    ok: bool
    codes: tuple[str, ...] = ()
    error_message: str = ""


def is_valid_org_or_work_code(value: str) -> bool:
    return bool(_CODE_RE.fullmatch((value or "").strip()))


class OrgTreeManager:
    """带 single-flight 并发锁、truncated 保护与冷启动 Fail-Closed 的机构树管理器。"""

    def __init__(self) -> None:
        self._loaded: bool = False
        self._expires_at: float = 0.0
        self._children_map: dict[str, list[str]] = {}
        self._known_nodes: set[str] = set()
        self._loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def clear_cache(self) -> None:
        self._loaded = False
        self._expires_at = 0.0
        self._children_map.clear()
        self._known_nodes.clear()
        self._loop_locks.clear()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._loop_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._loop_locks[loop] = lock
        return lock

    @staticmethod
    def _datasource() -> str:
        return os.getenv("DAAS_ORG_TREE_DATASOURCE", "daas").strip() or "daas"

    @staticmethod
    def _safe_sql_ident(name: str, fallback: str) -> str:
        clean = (name or "").strip()
        if not clean:
            return fallback
        if all(_IDENT_RE.fullmatch(part) for part in clean.split(".")):
            return clean
        return fallback

    async def _ensure_tree(
        self,
        *,
        table: str,
        id_col: str,
        parent_col: str,
        ttl_seconds: int,
        call_sp_manager: Callable[[str, str, int], Awaitable[dict[str, Any]]],
    ) -> str | None:
        now = time.monotonic()
        if self._loaded and now < self._expires_at:
            return None

        async with self._get_lock():
            now = time.monotonic()
            if self._loaded and now < self._expires_at:
                return None

            safe_table = self._safe_sql_ident(table, "db2admin.ss_dept")
            safe_id = self._safe_sql_ident(id_col, "id")
            safe_parent = self._safe_sql_ident(parent_col, "parent_id")
            sql = f"SELECT {safe_id}, {safe_parent} FROM {safe_table}"
            ds = self._datasource()

            try:
                res = await call_sp_manager(ds, sql, 10000)
            except Exception as exc:
                logger.warning("Failed to refresh org tree from %s (%s): %s", safe_table, ds, exc)
                return None if self._loaded else f"机构树同步失败（{exc}），请稍后重试"

            if not isinstance(res, dict) or res.get("ok") is False:
                err_msg = str((res or {}).get("message") or "机构树查询失败")
                logger.warning("Org tree query failed (%s): %s", ds, err_msg)
                return None if self._loaded else f"机构树服务暂不可用（{err_msg}），请稍后重试"

            if res.get("truncated") is True:
                logger.warning("Org tree query truncated (%s on %s); rejecting cache update", safe_table, ds)
                return None if self._loaded else "机构树拉取被截断，无法保障机构权限完整性，请联系管理员"

            rows = res.get("rows")
            if not isinstance(rows, list):
                logger.warning("Org tree query returned non-list rows")
                return None if self._loaded else "机构树返回格式异常，请稍后重试"

            children_map: dict[str, list[str]] = {}
            known_nodes: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                # 大小写不敏感查找 id_col / parent_col
                lowered = {str(k).strip().lower(): v for k, v in row.items()}
                raw_id = lowered.get(safe_id.lower())
                raw_pid = lowered.get(safe_parent.lower())
                node_id = str(raw_id).strip() if raw_id is not None else ""
                if not is_valid_org_or_work_code(node_id):
                    continue
                known_nodes.add(node_id)
                parent_id = str(raw_pid).strip() if raw_pid is not None else ""
                if parent_id and parent_id != node_id and is_valid_org_or_work_code(parent_id):
                    children_map.setdefault(parent_id, []).append(node_id)

            if not known_nodes:
                logger.warning("Org tree query returned 0 valid nodes (%s)", safe_table)
                return None if self._loaded else "机构树数据为空，请稍后重试"

            env_ttl = os.getenv("DAAS_ORG_TREE_TTL_SECONDS", "").strip()
            eff_ttl = ttl_seconds
            if env_ttl:
                try:
                    eff_ttl = max(30, int(env_ttl))
                except ValueError:
                    pass

            self._children_map = children_map
            self._known_nodes = known_nodes
            self._loaded = True
            self._expires_at = time.monotonic() + eff_ttl
            return None

    async def resolve_org_subtree(
        self,
        dept_code: str,
        *,
        table: str,
        id_col: str,
        parent_col: str,
        ttl_seconds: int,
        call_sp_manager: Callable[[str, str, int], Awaitable[dict[str, Any]]],
    ) -> OrgSubtreeResult:
        clean_dept = (dept_code or "").strip()
        if not is_valid_org_or_work_code(clean_dept):
            return OrgSubtreeResult(ok=False, error_message="当前用户缺少合法的 9 位机构码（dept_code），拒绝执行机构范围查询。")

        err = await self._ensure_tree(
            table=table,
            id_col=id_col,
            parent_col=parent_col,
            ttl_seconds=ttl_seconds,
            call_sp_manager=call_sp_manager,
        )
        if err:
            return OrgSubtreeResult(ok=False, error_message=err)

        # 广度优先展开子树，用 visited 防止 parent_id == id 或多跳成环
        visited: set[str] = {clean_dept}
        ordered: list[str] = [clean_dept]
        queue: list[str] = [clean_dept]
        while queue:
            cur = queue.pop(0)
            for child in self._children_map.get(cur, ()):
                if child not in visited:
                    visited.add(child)
                    ordered.append(child)
                    queue.append(child)
        return OrgSubtreeResult(ok=True, codes=tuple(ordered))
