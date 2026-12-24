# -*- coding: utf-8 -*-
"""daas-biz business_acl.json 校验、Diff、原子写入、备份与回滚存储模块。"""

from __future__ import annotations

import difflib
import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from biz_policy import _parse_acl_json

_BACKUP_DIR_NAME = ".backups"
_AUDIT_FILENAME = "acl_audit.jsonl"
_BACKUP_ID_RE = re.compile(r"^business_acl\.\d{8}_\d{6}_[a-f0-9]{6,8}\.json\.bak$")
_MAX_BACKUPS = 30
_SHANGHAI_TZ = timezone(timedelta(hours=8))
_WRITE_LOCK = threading.Lock()


def _backup_dir(acl_path: Path) -> Path:
    return acl_path.parent / _BACKUP_DIR_NAME


def _audit_path(acl_path: Path) -> Path:
    return _backup_dir(acl_path) / _AUDIT_FILENAME


def _make_backup_id() -> str:
    stamp = datetime.now(_SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
    suffix = secrets.token_hex(3)
    return f"business_acl.{stamp}_{suffix}.json.bak"


def _canonicalize_acl_dict(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("business_acl 必须为 JSON 对象")

    def _clean_str_list(raw: Any, field_name: str) -> list[str]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError(f"{field_name} 必须为数组")
        return [str(x).strip() for x in raw if str(x).strip()]

    schema_version = str(payload.get("schema_version") or "1.0.0").strip() or "1.0.0"

    scope_raw = payload.get("scope_rules")
    if not isinstance(scope_raw, dict):
        raise ValueError("缺少 scope_rules 配置节")
    bank_raw = scope_raw.get("bank") or {}
    org_raw = scope_raw.get("org") or {}
    self_raw = scope_raw.get("self") or {}
    if not all(isinstance(x, dict) for x in (bank_raw, org_raw, self_raw)):
        raise ValueError("scope_rules 各档位必须为 JSON 对象")

    bank_dict: dict[str, Any] = {
        "users": _clean_str_list(bank_raw.get("users"), "scope_rules.bank.users"),
        "dept_codes": _clean_str_list(bank_raw.get("dept_codes"), "scope_rules.bank.dept_codes"),
    }
    if "role_keywords" in bank_raw and bank_raw.get("role_keywords"):
        # 原样保留给 _parse_acl_json 触发安全红线报错
        bank_dict["role_keywords"] = bank_raw.get("role_keywords")

    org_dict: dict[str, Any] = {
        "users": _clean_str_list(org_raw.get("users"), "scope_rules.org.users"),
        "dept_codes": _clean_str_list(org_raw.get("dept_codes"), "scope_rules.org.dept_codes"),
        "role_keywords": _clean_str_list(org_raw.get("role_keywords"), "scope_rules.org.role_keywords"),
    }
    if org_raw.get("exclude_role_keywords") is not None:
        org_dict["exclude_role_keywords"] = _clean_str_list(
            org_raw.get("exclude_role_keywords"),
            "scope_rules.org.exclude_role_keywords",
        )

    self_dict: dict[str, Any] = {
        "users": _clean_str_list(self_raw.get("users"), "scope_rules.self.users"),
        "dept_codes": _clean_str_list(self_raw.get("dept_codes"), "scope_rules.self.dept_codes"),
        "role_keywords": _clean_str_list(self_raw.get("role_keywords"), "scope_rules.self.role_keywords"),
    }

    groups_raw = payload.get("table_groups")
    if groups_raw is None:
        groups_norm: dict[str, list[str]] = {}
    elif isinstance(groups_raw, dict):
        groups_norm = {}
        for gname, patterns in groups_raw.items():
            clean_g = str(gname).strip()
            if not clean_g or not isinstance(patterns, list):
                raise ValueError(f"table_groups[{gname!r}] 必须为非空键名及列表")
            groups_norm[clean_g] = [str(p).strip() for p in patterns if str(p).strip()]
    else:
        raise ValueError("table_groups 必须为 JSON 对象")

    grants_raw = payload.get("table_grants")
    if grants_raw is None:
        grants_norm: list[dict[str, Any]] = []
    elif isinstance(grants_raw, list):
        grants_norm = []
        for idx, item in enumerate(grants_raw):
            if not isinstance(item, dict):
                raise ValueError(f"table_grants[{idx}] 必须为 JSON 对象")
            entry: dict[str, Any] = {
                "groups": _clean_str_list(item.get("groups"), f"table_grants[{idx}].groups"),
            }
            tables = _clean_str_list(item.get("tables"), f"table_grants[{idx}].tables")
            if tables:
                entry["tables"] = tables
            entry["users"] = _clean_str_list(item.get("users"), f"table_grants[{idx}].users")
            entry["dept_codes"] = _clean_str_list(item.get("dept_codes"), f"table_grants[{idx}].dept_codes")
            entry["role_keywords"] = _clean_str_list(item.get("role_keywords"), f"table_grants[{idx}].role_keywords")
            raw_min_sec = item.get("min_seclevel", 0)
            try:
                entry["min_seclevel"] = int(raw_min_sec)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"table_grants[{idx}].min_seclevel 非法: {raw_min_sec!r}") from exc
            grants_norm.append(entry)
    else:
        raise ValueError("table_grants 必须为数组")

    allowed_ds = payload.get("allowed_datasources")
    if allowed_ds is None:
        ds_norm = ["daas"]
    else:
        ds_norm = _clean_str_list(allowed_ds, "allowed_datasources")

    pub_tables = _clean_str_list(payload.get("default_public_tables"), "default_public_tables")

    return {
        "schema_version": schema_version,
        "self_fallback_to_org_when_no_work_col": bool(payload.get("self_fallback_to_org_when_no_work_col", False)),
        "allowed_datasources": ds_norm,
        "scope_rules": {
            "bank": bank_dict,
            "org": org_dict,
            "self": self_dict,
        },
        "table_groups": groups_norm,
        "table_grants": grants_norm,
        "default_public_tables": pub_tables,
    }


def _compute_diff(old_text: str, new_text: str) -> tuple[list[str], dict[str, int], bool]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="current/business_acl.json",
            tofile="draft/business_acl.json",
            lineterm="",
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    has_changes = bool(diff_lines)
    return diff_lines, {"added": added, "removed": removed}, has_changes


def _read_current_text(acl_path: Path) -> str:
    if not acl_path.exists():
        return ""
    return acl_path.read_text(encoding="utf-8")


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".acl_tmp_",
            suffix=".json",
            delete=False,
        ) as fp:
            tmp_path = Path(fp.name)
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _write_backup_file(acl_path: Path, raw_text: str) -> str:
    bdir = _backup_dir(acl_path)
    bdir.mkdir(parents=True, exist_ok=True)
    backup_id = _make_backup_id()
    while (bdir / backup_id).exists():
        backup_id = _make_backup_id()
    _atomic_write_text(bdir / backup_id, raw_text)
    _prune_old_backups(bdir)
    return backup_id


def _prune_old_backups(bdir: Path) -> None:
    files = sorted(
        (p for p in bdir.iterdir() if p.is_file() and _BACKUP_ID_RE.fullmatch(p.name)),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    for stale in files[_MAX_BACKUPS:]:
        try:
            stale.unlink()
        except OSError:
            pass


def _append_audit_record(
    acl_path: Path,
    *,
    action: str,
    operator: str,
    comment: str,
    backup_id: str,
    source_backup_id: str | None,
    diff_summary: dict[str, int],
) -> None:
    apath = _audit_path(acl_path)
    apath.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds"),
        "action": action,
        "operator": str(operator or "admin").strip() or "admin",
        "comment": str(comment or "").strip(),
        "backup_id": backup_id,
        "source_backup_id": source_backup_id,
        "diff_summary": diff_summary,
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with apath.open("a", encoding="utf-8") as fp:
        fp.write(line)
        fp.flush()
        os.fsync(fp.fileno())


def _load_audit_index(acl_path: Path) -> dict[str, dict[str, Any]]:
    apath = _audit_path(acl_path)
    if not apath.exists():
        return {}
    index: dict[str, dict[str, Any]] = {}
    try:
        for line in apath.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("backup_id"), str):
                index[rec["backup_id"]] = rec
    except OSError:
        return {}
    return index


def validate_acl_payload(payload: Any, current_acl_path: Path) -> dict[str, Any]:
    """预校验 ACL 草稿并计算与当前磁盘文件的 Unified Diff，不触碰磁盘。"""
    try:
        normalized = _canonicalize_acl_dict(payload)
        canonical_text = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
        # 复用生产解析器做完整语义与安全红线校验
        _parse_acl_json(canonical_text, mtime_ns=0)
    except (ValueError, json.JSONDecodeError, TypeError) as exc:
        return {
            "valid": False,
            "error": str(exc),
            "has_changes": False,
            "diff_summary": {"added": 0, "removed": 0},
            "diff_lines": [],
            "normalized_acl": None,
        }

    old_text = _read_current_text(current_acl_path)
    diff_lines, diff_summary, has_changes = _compute_diff(old_text, canonical_text)
    return {
        "valid": True,
        "error": None,
        "has_changes": has_changes,
        "diff_summary": diff_summary,
        "diff_lines": diff_lines,
        "normalized_acl": normalized,
    }


def save_acl_payload(
    payload: Any,
    acl_path: Path,
    *,
    operator: str = "admin",
    comment: str = "",
) -> dict[str, Any]:
    """校验、自动备份旧文件、原子替换写入 business_acl.json 并追加审计记录。"""
    with _WRITE_LOCK:
        validation = validate_acl_payload(payload, acl_path)
        if not validation["valid"]:
            raise ValueError(validation["error"] or "business_acl 校验失败")

        normalized = validation["normalized_acl"]
        canonical_text = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
        old_text = _read_current_text(acl_path)
        backup_id = _write_backup_file(acl_path, old_text)

        _atomic_write_text(acl_path, canonical_text)
        _append_audit_record(
            acl_path,
            action="update",
            operator=operator,
            comment=comment,
            backup_id=backup_id,
            source_backup_id=None,
            diff_summary=validation["diff_summary"],
        )
        return {
            "ok": True,
            "backup_id": backup_id,
            "acl_mtime": acl_path.stat().st_mtime if acl_path.exists() else None,
            "diff_summary": validation["diff_summary"],
            "diff_lines": validation["diff_lines"],
            "business_acl": normalized,
        }


def list_acl_backups(acl_path: Path) -> list[dict[str, Any]]:
    """按时间倒序返回 business_acl.json 历史备份列表并附带审计信息。"""
    bdir = _backup_dir(acl_path)
    if not bdir.exists():
        return []
    audit_index = _load_audit_index(acl_path)
    items: list[tuple[int, str, dict[str, Any]]] = []
    for p in bdir.iterdir():
        if not p.is_file() or not _BACKUP_ID_RE.fullmatch(p.name):
            continue
        st = p.stat()
        rec = audit_index.get(p.name) or {}
        created_at = rec.get("timestamp") or datetime.fromtimestamp(st.st_mtime, _SHANGHAI_TZ).isoformat(
            timespec="seconds"
        )
        items.append(
            (
                st.st_mtime_ns,
                p.name,
                {
                    "backup_id": p.name,
                    "created_at": created_at,
                    "size_bytes": st.st_size,
                    "action": rec.get("action") or "update",
                    "operator": rec.get("operator") or "",
                    "comment": rec.get("comment") or "",
                    "diff_summary": rec.get("diff_summary"),
                },
            )
        )
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [entry for _, _, entry in items]


def rollback_acl_backup(
    backup_id: str,
    acl_path: Path,
    *,
    operator: str = "admin",
    comment: str = "",
) -> dict[str, Any]:
    """回滚至指定备份：先校验目标备份，再备份当前线上文件，最后原子替换。"""
    clean_id = str(backup_id or "").strip()
    if not _BACKUP_ID_RE.fullmatch(clean_id):
        raise ValueError("非法的 backup_id 格式")

    with _WRITE_LOCK:
        bdir = _backup_dir(acl_path).resolve()
        target_backup = (bdir / clean_id).resolve()
        if target_backup.parent != bdir:
            raise ValueError("非法的 backup_id 路径")
        if not target_backup.exists() or not target_backup.is_file():
            raise FileNotFoundError(f"备份 '{clean_id}' 不存在")

        backup_raw = target_backup.read_text(encoding="utf-8")
        # 回滚前再次通过生产解析器校验，确保备份本身合法
        _parse_acl_json(backup_raw, mtime_ns=0)
        normalized = _canonicalize_acl_dict(json.loads(backup_raw))
        canonical_text = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"

        old_text = _read_current_text(acl_path)
        diff_lines, diff_summary, _ = _compute_diff(old_text, canonical_text)
        pre_rollback_backup_id = _write_backup_file(acl_path, old_text)

        _atomic_write_text(acl_path, canonical_text)
        _append_audit_record(
            acl_path,
            action="rollback",
            operator=operator,
            comment=comment or f"回滚至 {clean_id}",
            backup_id=pre_rollback_backup_id,
            source_backup_id=clean_id,
            diff_summary=diff_summary,
        )
        return {
            "ok": True,
            "restored_backup_id": clean_id,
            "pre_rollback_backup_id": pre_rollback_backup_id,
            "acl_mtime": acl_path.stat().st_mtime if acl_path.exists() else None,
            "diff_summary": diff_summary,
            "diff_lines": diff_lines,
            "business_acl": normalized,
        }
