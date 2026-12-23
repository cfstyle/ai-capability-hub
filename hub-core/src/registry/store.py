"""Registry 存储层

使用 SQLite 持久化服务和工具注册信息。
基于 Python 内置 sqlite3，并通过 asyncio.to_thread 提供异步调用接口。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.governance.crypto import decrypt_secret_value, encrypt_secret_value, mask_secret_value

SHANGHAI_TZ = timezone(timedelta(hours=8))


def _shanghai_now_iso() -> str:
    return datetime.now(SHANGHAI_TZ).isoformat()
from src.registry.models import (
    AdminGrantItem,
    CredentialFieldType,
    CredentialFieldSchema,
    EnvFieldSchema,
    ServiceEnvConfigResponse,
    ServiceEnvItemView,
    ServiceEnvUpdateRequest,
    InvocationLogItem,
    InvocationTraceItem,
    PermissionRequest,
    PermissionRequestCreate,
    PermissionRequestReview,
    PermissionRequestStatus,
    PortalCapabilityCard,
    PortalCapabilityDetail,
    PortalOverview,
    PortalToolItem,
    PortalTrendItem,
    RegisteredService,
    RegisteredTool,
    ServiceCredentialSchema,
    ServiceRegistration,
    ServiceStatus,
    ToolRiskLevel,
    UserGrant,
    UserMcpDetail,
    UserPermissionsOverview,
    UserServiceBinding,
    UserServiceBindingCreate,
    UserServiceBindingUpdate,
    UserServicePermissionsGroup,
    UserToolPermissionItem,
)

logger = logging.getLogger(__name__)

_RISK_ORDER: Dict[str, int] = {
    ToolRiskLevel.L0.value: 0,
    ToolRiskLevel.L1.value: 1,
    ToolRiskLevel.L2.value: 2,
    ToolRiskLevel.L3.value: 3,
}


def _read_quickstart_markdown(service_id: str) -> str:
    """读取内置服务或已发布插件目录下的 QUICKSTART.md（不存在或非法路径返回空字符串）"""
    if not service_id or "/" in service_id or "\\" in service_id or ".." in service_id:
        return ""
    env_dir = os.getenv("SERVICES_DIR")
    if env_dir:
        services_dir = Path(env_dir)
    else:
        app_services = Path("/app/services")
        if app_services.exists():
            services_dir = app_services
        else:
            services_dir = Path(__file__).resolve().parent.parent.parent.parent / "services"
    target = services_dir / service_id / "QUICKSTART.md"
    try:
        if target.is_symlink() or not target.is_file():
            return ""
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _highest_risk_level(risk_levels: List[str]) -> ToolRiskLevel:
    """计算服务下所有工具的最高风险等级（无工具时默认 L0）"""
    highest = ToolRiskLevel.L0
    highest_rank = 0
    for rl in risk_levels:
        rank = _RISK_ORDER.get(str(rl), 0)
        if rank > highest_rank:
            highest_rank = rank
            highest = ToolRiskLevel(str(rl))
    return highest


def _compute_access_and_effective_status(
    risk_level: ToolRiskLevel,
    user_id: Optional[str],
    user_enabled: bool,
    has_active_grant: bool,
    latest_request_status: Optional[str],
) -> Tuple[str, bool]:
    """
    统一单一真值状态计算：
    - L0 服务对所有登录员工动态判定为 auto_granted；
    - > L0 服务按授权记录与审批单判定为 granted / pending / rejected / unapplied；
    - effective_enabled = (access_status in {'auto_granted', 'granted'}) and user_enabled
    """
    if risk_level == ToolRiskLevel.L0:
        access_status = "auto_granted"
    elif not user_id or user_id.lower() == "guest":
        access_status = "unapplied"
    elif has_active_grant:
        access_status = "granted"
    elif latest_request_status == PermissionRequestStatus.PENDING.value:
        access_status = "pending"
    elif latest_request_status == PermissionRequestStatus.REJECTED.value:
        access_status = "rejected"
    else:
        access_status = "unapplied"

    effective_enabled = (access_status in {"auto_granted", "granted"}) and bool(user_enabled)
    return access_status, effective_enabled


def _compute_ungranted_tools_info(
    service_id: str,
    service_tools: List[Tuple[str, str, str]],
    granted_tool_ids: Set[str],
    pending_tool_ids: Set[str],
    user_id: Optional[str],
) -> Tuple[List[str], List[str], int, bool]:
    """计算服务下当前用户尚未获批且不在待审中的非 L0 工具及 has_new_tools 标志。
    service_tools 元素为 (tool_id, tool_name, risk_level)。
    """
    is_guest = not user_id or user_id.lower() == "guest"
    has_approved = False
    ungranted_tools: List[str] = []
    ungranted_tool_ids: List[str] = []

    for tid, tname, risk_level in service_tools:
        ns_name = f"{service_id}__{tname}"
        is_l0 = str(risk_level or "L0").upper() == "L0"
        is_granted = (not is_guest) and (tid in granted_tool_ids or ns_name in granted_tool_ids)
        is_pending = (not is_guest) and (tid in pending_tool_ids or ns_name in pending_tool_ids)

        if is_l0 or is_granted:
            if not is_guest:
                has_approved = True
            continue
        if not is_pending:
            ungranted_tools.append(tname)
            ungranted_tool_ids.append(tid)

    ungranted_count = len(ungranted_tool_ids)
    has_new_tools = bool(has_approved and ungranted_count > 0)
    return ungranted_tools, ungranted_tool_ids, ungranted_count, has_new_tools


def _load_user_access_context(
    cur: sqlite3.Cursor,
    user_id: Optional[str],
) -> Tuple[Set[str], Set[str], Dict[str, str]]:
    """一次性加载用户的个人开关关闭集、已授权服务集及最新申请状态映射"""
    if not user_id or user_id.lower() == "guest":
        return set(), set(), {}

    cur.execute(
        "SELECT service_id FROM user_enabled_services WHERE user_id = ? AND enabled = 0",
        (user_id,),
    )
    disabled_service_ids = {r["service_id"] for r in cur.fetchall()}

    cur.execute(
        """
        SELECT DISTINCT t.service_id
        FROM user_grants g
        JOIN tools t ON (g.tool_id = t.id OR g.tool_id = (t.service_id || '__' || t.name))
        WHERE g.user_id = ? AND g.status = 'active'
        """,
        (user_id,),
    )
    granted_service_ids = {r["service_id"] for r in cur.fetchall()}

    cur.execute(
        """
        SELECT service_id, status
        FROM permission_requests
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (user_id,),
    )
    latest_request_status: Dict[str, str] = {}
    for row in cur.fetchall():
        sid = row["service_id"]
        if sid not in latest_request_status:
            latest_request_status[sid] = row["status"]

    return disabled_service_ids, granted_service_ids, latest_request_status


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> datetime:
    raw = (s or "").strip()
    if not raw:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00") if raw.endswith("Z") else raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_utc_z_iso(val: Any) -> str:
    if not val:
        return ""
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = str(val).strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00") if raw.endswith("Z") else raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def _normalize_timestamp_str(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00") if s.endswith("Z") else s)
    except ValueError:
        return s
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt.utcoffset() == timedelta(0):
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.isoformat()


def _row_to_service(r: sqlite3.Row) -> RegisteredService:
    """将 SQLite 数据行映射为 RegisteredService 模型"""
    keys = set(r.keys())
    examples = []
    if "usage_examples" in keys and r["usage_examples"]:
        try:
            parsed = json.loads(r["usage_examples"])
            if isinstance(parsed, list):
                examples = [str(x) for x in parsed]
        except Exception:
            examples = []

    return RegisteredService(
        id=r["id"],
        name=r["name"],
        description=r["description"] or "",
        endpoint_url=r["endpoint_url"],
        version=r["version"] if "version" in keys and r["version"] else "0.0.0",
        owner=r["owner"] or "",
        status=ServiceStatus(r["status"]),
        category=r["category"] if "category" in keys and r["category"] else "通用",
        auth_mode=r["auth_mode"] if "auth_mode" in keys and r["auth_mode"] else "platform_sso",
        auth_label=r["auth_label"] if "auth_label" in keys and r["auth_label"] else "Hub 统一认证",
        auth_guide=r["auth_guide"]
        if "auth_guide" in keys and r["auth_guide"]
        else "调用具体业务能力时，由 Capability Hub 统一进行身份校验与权限换发",
        auth_entry_url=r["auth_entry_url"] if "auth_entry_url" in keys and r["auth_entry_url"] else "",
        usage_examples=examples,
        credential_schema=(
            ServiceCredentialSchema(**json.loads(r["credential_schema"]))
            if ("credential_schema" in keys and r["credential_schema"])
            else None
        ),
        trusted_credential_recipient=bool(r["trusted_credential_recipient"]) if "trusted_credential_recipient" in keys else False,
        trusted_credential_version=r["trusted_credential_version"] if "trusted_credential_version" in keys else None,
        trusted_credential_endpoint_url=r["trusted_credential_endpoint_url"] if "trusted_credential_endpoint_url" in keys else None,
        trusted_confirmed_by=r["trusted_confirmed_by"] if "trusted_confirmed_by" in keys else None,
        trusted_confirmed_at=(
            _parse_iso(r["trusted_confirmed_at"])
            if ("trusted_confirmed_at" in keys and r["trusted_confirmed_at"])
            else None
        ),
        downstream_status=(
            r["downstream_status"]
            if ("downstream_status" in keys and r["downstream_status"])
            else "available"
        ),
        downstream_error=r["downstream_error"] if "downstream_error" in keys else None,
        admin_extension=r["admin_extension"] if "admin_extension" in keys else None,
        runtime_mode=(r["runtime_mode"] or "remote") if "runtime_mode" in keys else "remote",
        env_schema=json.loads(r["env_schema"] or "[]") if "env_schema" in keys else [],
        env_config_version=(r["env_config_version"] or 0) if "env_config_version" in keys else 0,
        applied_env_config_version=(r["applied_env_config_version"] or 0) if "applied_env_config_version" in keys else 0,
        created_at=_parse_iso(r["created_at"]),
        updated_at=_parse_iso(r["updated_at"]),
    )


def _row_to_permission_request(
    r: sqlite3.Row,
    tool_map: Optional[Dict[str, str]] = None,
    service_name: str = "",
) -> PermissionRequest:
    keys = set(r.keys())
    tool_ids_raw = r["tool_ids"] or "[]"
    try:
        tool_ids = json.loads(tool_ids_raw) if isinstance(tool_ids_raw, str) else list(tool_ids_raw)
    except Exception:
        tool_ids = []

    tool_names = [tool_map.get(tid, tid) for tid in tool_ids] if tool_map else []
    has_cred = bool(r["has_credential_binding"]) if "has_credential_binding" in keys else False
    cred_summary = None
    if "credential_summary" in keys and r["credential_summary"]:
        try:
            cred_summary = json.loads(r["credential_summary"])
        except Exception:
            cred_summary = None

    return PermissionRequest(
        id=r["id"],
        user_id=r["user_id"],
        user_name=r["user_name"] or "",
        service_id=r["service_id"],
        service_name=service_name or r["service_id"],
        tool_ids=tool_ids,
        tool_names=tool_names,
        reason=r["reason"] or "",
        has_credential_binding=has_cred,
        credential_summary=cred_summary,
        status=PermissionRequestStatus(r["status"]),
        created_at=_parse_iso(r["created_at"]),
        reviewed_by=r["reviewed_by"],
        reviewed_at=_parse_iso(r["reviewed_at"]) if r["reviewed_at"] else None,
        comment=r["comment"],
    )


class RegistryStore:
    """服务与工具注册表存储层"""

    def __init__(self, db_path: str = "data/hub.db") -> None:
        self.db_path = db_path
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        path = Path(self.db_path)
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    async def init_db(self) -> None:
        """初始化 SQLite 数据库与表结构，平滑增量迁移字段 (ADR-009)"""
        def _init_sync():
            with self._get_connection() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS services (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        description TEXT DEFAULT '',
                        endpoint_url TEXT NOT NULL,
                        version TEXT DEFAULT '0.0.0',
                        owner TEXT DEFAULT '',
                        status TEXT DEFAULT 'active',
                        category TEXT DEFAULT '通用',
                        auth_mode TEXT DEFAULT 'platform_sso',
                        auth_label TEXT DEFAULT 'Hub 统一认证',
                        auth_guide TEXT DEFAULT '调用具体业务能力时，由 Capability Hub 统一进行身份校验与权限换发',
                        auth_entry_url TEXT DEFAULT '',
                        usage_examples TEXT DEFAULT '[]',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                """)
                # 动态探测现有 services 表列（处理已有旧数据库升级场景，零破坏原有数据）
                cur = conn.cursor()
                cur.execute("PRAGMA table_info(services);")
                columns = {col["name"] for col in cur.fetchall()}
                column_defs = [
                    ("category", "TEXT DEFAULT '通用'"),
                    ("auth_mode", "TEXT DEFAULT 'platform_sso'"),
                    ("auth_label", "TEXT DEFAULT 'Hub 统一认证'"),
                    ("auth_guide", "TEXT DEFAULT '调用具体业务能力时，由 Capability Hub 统一进行身份校验与权限换发'"),
                    ("auth_entry_url", "TEXT DEFAULT ''"),
                    ("usage_examples", "TEXT DEFAULT '[]'"),
                    ("credential_schema", "TEXT DEFAULT NULL"),
                    ("trusted_credential_recipient", "INTEGER DEFAULT 0"),
                    ("trusted_credential_version", "TEXT DEFAULT NULL"),
                    ("trusted_credential_endpoint_url", "TEXT DEFAULT NULL"),
                    ("trusted_confirmed_by", "TEXT DEFAULT NULL"),
                    ("trusted_confirmed_at", "TEXT DEFAULT NULL"),
                    ("downstream_status", "TEXT DEFAULT 'available'"),
                    ("downstream_error", "TEXT DEFAULT NULL"),
                    ("runtime_mode", "TEXT DEFAULT 'remote'"),
                    ("env_schema", "TEXT DEFAULT '[]'"),
                    ("env_config_version", "INTEGER DEFAULT 0"),
                    ("applied_env_config_version", "INTEGER DEFAULT 0"),
                    ("admin_extension", "TEXT DEFAULT NULL"),
                ]
                for col_name, col_def in column_defs:
                    if col_name not in columns:
                        conn.execute(f"ALTER TABLE services ADD COLUMN {col_name} {col_def};")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS service_env_configs (
                        service_id TEXT NOT NULL,
                        env_key TEXT NOT NULL,
                        value_plain TEXT DEFAULT '',
                        value_encrypted TEXT DEFAULT '',
                        is_secret INTEGER DEFAULT 0,
                        updated_by TEXT DEFAULT 'admin',
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (service_id, env_key),
                        FOREIGN KEY (service_id) REFERENCES services(id) ON DELETE CASCADE
                    );
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS tools (
                        id TEXT PRIMARY KEY,
                        service_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        description TEXT DEFAULT '',
                        input_schema TEXT DEFAULT '{}',
                        risk_level TEXT DEFAULT 'L0',
                        requires_confirmation INTEGER DEFAULT 0,
                        requires_credentials INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (service_id) REFERENCES services(id) ON DELETE CASCADE,
                        UNIQUE(service_id, name)
                    );
                """)
                cur.execute("PRAGMA table_info(tools);")
                tool_cols = {col["name"] for col in cur.fetchall()}
                if "requires_credentials" not in tool_cols:
                    conn.execute("ALTER TABLE tools ADD COLUMN requires_credentials INTEGER DEFAULT 0;")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS invocation_logs (
                        id TEXT PRIMARY KEY,
                        timestamp TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        client_id TEXT NOT NULL,
                        service_id TEXT NOT NULL,
                        tool_name TEXT NOT NULL,
                        params_summary TEXT NOT NULL,
                        result_status TEXT NOT NULL,
                        duration_ms REAL NOT NULL,
                        client_ip TEXT DEFAULT '',
                        trace_id TEXT DEFAULT '',
                        response_summary TEXT DEFAULT '',
                        user_question TEXT DEFAULT '',
                        risk_level TEXT DEFAULT '',
                        response_bytes INTEGER DEFAULT 0
                    );
                """)
                cur.execute("PRAGMA table_info(invocation_logs);")
                log_cols = {col["name"] for col in cur.fetchall()}
                if "client_ip" not in log_cols:
                    conn.execute("ALTER TABLE invocation_logs ADD COLUMN client_ip TEXT DEFAULT '';")
                if "response_summary" not in log_cols:
                    conn.execute("ALTER TABLE invocation_logs ADD COLUMN response_summary TEXT DEFAULT '';")
                if "user_question" not in log_cols:
                    conn.execute("ALTER TABLE invocation_logs ADD COLUMN user_question TEXT DEFAULT '';")
                if "risk_level" not in log_cols:
                    conn.execute("ALTER TABLE invocation_logs ADD COLUMN risk_level TEXT DEFAULT '';")
                if "response_bytes" not in log_cols:
                    conn.execute("ALTER TABLE invocation_logs ADD COLUMN response_bytes INTEGER DEFAULT 0;")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_timestamp ON invocation_logs(timestamp);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_service ON invocation_logs(service_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_service_tool_ts ON invocation_logs(service_id, tool_name, timestamp);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_user_ts ON invocation_logs(user_id, timestamp DESC);")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_grants (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        tool_id TEXT NOT NULL,
                        granted_by TEXT DEFAULT 'admin',
                        granted_at TEXT NOT NULL,
                        status TEXT DEFAULT 'active',
                        reason TEXT DEFAULT '',
                        UNIQUE(user_id, tool_id)
                    );
                """)
                cur.execute("PRAGMA table_info(user_grants);")
                grant_cols = {col["name"] for col in cur.fetchall()}
                if "reason" not in grant_cols:
                    conn.execute("ALTER TABLE user_grants ADD COLUMN reason TEXT DEFAULT '';")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_user_grants_user ON user_grants(user_id);")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS permission_requests (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        user_name TEXT DEFAULT '',
                        service_id TEXT NOT NULL,
                        tool_ids TEXT NOT NULL,
                        reason TEXT DEFAULT '',
                        has_credential_binding INTEGER DEFAULT 0,
                        credential_summary TEXT DEFAULT '{}',
                        status TEXT DEFAULT 'pending',
                        created_at TEXT NOT NULL,
                        reviewed_by TEXT DEFAULT NULL,
                        reviewed_at TEXT DEFAULT NULL,
                        comment TEXT DEFAULT NULL
                    );
                """)
                cur.execute("PRAGMA table_info(permission_requests);")
                pr_cols = {col["name"] for col in cur.fetchall()}
                for pr_c, pr_def in [("has_credential_binding", "INTEGER DEFAULT 0"), ("credential_summary", "TEXT DEFAULT '{}'")]:
                    if pr_c not in pr_cols:
                        conn.execute(f"ALTER TABLE permission_requests ADD COLUMN {pr_c} {pr_def};")

                conn.execute("CREATE INDEX IF NOT EXISTS idx_perm_req_user ON permission_requests(user_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_perm_req_status ON permission_requests(status);")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_service_bindings (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        service_id TEXT NOT NULL,
                        encrypted_credentials TEXT NOT NULL,
                        credential_summary TEXT NOT NULL,
                        credential_version INTEGER NOT NULL DEFAULT 1,
                        status TEXT NOT NULL DEFAULT 'active',
                        validation_status TEXT NOT NULL DEFAULT 'saved',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(user_id, service_id)
                    );
                """)
                cur.execute("PRAGMA table_info(user_service_bindings);")
                usb_cols = {col["name"] for col in cur.fetchall()}
                if "validation_status" not in usb_cols:
                    conn.execute("ALTER TABLE user_service_bindings ADD COLUMN validation_status TEXT NOT NULL DEFAULT 'saved';")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_usb_user_svc ON user_service_bindings(user_id, service_id);")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_revocations (
                        emp_no TEXT PRIMARY KEY,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        revoked_before INTEGER NOT NULL DEFAULT 0,
                        reason TEXT DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_enabled_services (
                        user_id TEXT NOT NULL,
                        service_id TEXT NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (user_id, service_id)
                    );
                """)
                conn.commit()

        await asyncio.to_thread(_init_sync)
        logger.info("Registry DB initialized at %s", self.db_path)

    async def register_service(
        self, registration: ServiceRegistration
    ) -> RegisteredService:
        """注册或更新服务信息（凭据接收方默认不受信任，版本或目标地址变更后自动失效需重新确认）"""
        now = _utc_now_iso()
        usage_ex_json = json.dumps(registration.usage_examples or [], ensure_ascii=False)
        cred_schema_json = (
            json.dumps(registration.credential_schema.model_dump(), ensure_ascii=False)
            if registration.credential_schema
            else None
        )
        new_version = (registration.version or "1.0.0").strip() or "1.0.0"
        env_schema_json = json.dumps(
            [field.model_dump(mode="json") for field in registration.env_schema], ensure_ascii=False
        )

        def _sync_op() -> RegisteredService:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT * FROM services WHERE id = ?",
                    (registration.service_id,),
                )
                row = cur.fetchone()
                if row:
                    if row["runtime_mode"] == "managed_process" and registration.runtime_mode == "remote":
                        raise ValueError("托管服务须通过插件发布维护")
                    # 仅当此前已确认可信且版本与目标地址均未变化时保留可信状态；任一变更立即失效
                    was_trusted = bool(row["trusted_credential_recipient"])
                    same_binding = (
                        was_trusted
                        and row["trusted_credential_version"] == new_version
                        and row["trusted_credential_endpoint_url"] == registration.endpoint_url
                    )
                    if same_binding:
                        trusted_val = 1
                        trusted_ver = row["trusted_credential_version"]
                        trusted_url = row["trusted_credential_endpoint_url"]
                        confirmed_by = row["trusted_confirmed_by"]
                        confirmed_at = row["trusted_confirmed_at"]
                    else:
                        trusted_val = 0
                        trusted_ver = None
                        trusted_url = None
                        confirmed_by = None
                        confirmed_at = None

                    cur.execute("""
                        UPDATE services 
                        SET name = ?, description = ?, endpoint_url = ?, version = ?, owner = ?, 
                            category = ?, auth_mode = ?, auth_label = ?, auth_guide = ?, auth_entry_url = ?, usage_examples = ?,
                            credential_schema = ?, trusted_credential_recipient = ?,
                            trusted_credential_version = ?, trusted_credential_endpoint_url = ?,
                            trusted_confirmed_by = ?, trusted_confirmed_at = ?,
                            runtime_mode = ?, env_schema = ?,
                            admin_extension = ?,
                            env_config_version = env_config_version + ?, updated_at = ?
                        WHERE id = ?
                    """, (
                        registration.name,
                        registration.description,
                        registration.endpoint_url,
                        new_version,
                        registration.owner,
                        registration.category,
                        registration.auth_mode,
                        registration.auth_label,
                        registration.auth_guide,
                        registration.auth_entry_url,
                        usage_ex_json,
                        cred_schema_json,
                        trusted_val,
                        trusted_ver,
                        trusted_url,
                        confirmed_by,
                        confirmed_at,
                        registration.runtime_mode,
                        env_schema_json,
                        registration.admin_extension,
                        int(json.loads(row["env_schema"] or "[]") != json.loads(env_schema_json)),
                        now,
                        registration.service_id,
                    ))
                else:
                    created_at = now
                    status = ServiceStatus.ACTIVE.value
                    # 新增服务默认不受信任，必须由管理员独立确认
                    cur.execute("""
                        INSERT INTO services (id, name, description, endpoint_url, version, owner, status, category, auth_mode, auth_label, auth_guide, auth_entry_url, usage_examples, credential_schema, trusted_credential_recipient, trusted_credential_version, trusted_credential_endpoint_url, trusted_confirmed_by, trusted_confirmed_at, downstream_status, downstream_error, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, NULL, 'available', NULL, ?, ?)
                    """, (
                        registration.service_id,
                        registration.name,
                        registration.description,
                        registration.endpoint_url,
                        new_version,
                        registration.owner,
                        status,
                        registration.category,
                        registration.auth_mode,
                        registration.auth_label,
                        registration.auth_guide,
                        registration.auth_entry_url,
                        usage_ex_json,
                        cred_schema_json,
                        created_at,
                        now,
                    ))
                    cur.execute(
                        "UPDATE services SET runtime_mode = ?, env_schema = ?, env_config_version = ?, admin_extension = ? WHERE id = ?",
                        (registration.runtime_mode, env_schema_json, 0, registration.admin_extension, registration.service_id),
                    )
                if registration.runtime_mode == "managed_process":
                    for field in registration.env_schema:
                        if not field.secret:
                            continue
                        stored = conn.execute(
                            "SELECT value_plain FROM service_env_configs WHERE service_id = ? AND env_key = ? AND is_secret = 0",
                            (registration.service_id, field.key),
                        ).fetchone()
                        if stored is not None:
                            conn.execute(
                                """UPDATE service_env_configs SET value_plain = '', value_encrypted = ?, is_secret = 1
                                   WHERE service_id = ? AND env_key = ?""",
                                (encrypt_secret_value(stored["value_plain"]), registration.service_id, field.key),
                            )
                conn.commit()

                cur.execute("SELECT * FROM services WHERE id = ?", (registration.service_id,))
                return _row_to_service(cur.fetchone())

        return await asyncio.to_thread(_sync_op)

    @staticmethod
    def _read_env_rows(conn: sqlite3.Connection, service_id: str) -> Dict[str, sqlite3.Row]:
        return {
            row["env_key"]: row for row in conn.execute(
                "SELECT * FROM service_env_configs WHERE service_id = ?", (service_id,)
            )
        }

    @staticmethod
    def _managed_env_service(conn: sqlite3.Connection, service_id: str) -> RegisteredService:
        row = conn.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
        if row is None:
            raise KeyError(service_id)
        service = _row_to_service(row)
        if service.runtime_mode != "managed_process":
            raise ValueError("远程服务的环境变量由其部署方维护")
        return service

    async def get_service_env_config(self, service_id: str) -> ServiceEnvConfigResponse:
        def _sync_op():
            with self._get_connection() as conn:
                conn.execute("BEGIN")
                service = self._managed_env_service(conn, service_id)
                rows = self._read_env_rows(conn, service_id)
                items = []
                for field in service.env_schema:
                    row = rows.get(field.key)
                    secret = field.secret or bool(row and row["is_secret"])
                    items.append(ServiceEnvItemView(
                        key=field.key, is_secret=secret, has_value=row is not None,
                        value=row["value_plain"] if row is not None and not secret else None,
                        masked_value=mask_secret_value(row["value_encrypted"] or row["value_plain"]) if secret and row else None,
                        updated_by=row["updated_by"] if row else None,
                        updated_at=_parse_iso(row["updated_at"]) if row else None,
                    ))
                return ServiceEnvConfigResponse(
                    service_id=service.id, runtime_mode=service.runtime_mode, env_schema=service.env_schema,
                    env_config_version=service.env_config_version,
                    applied_env_config_version=service.applied_env_config_version,
                    needs_restart=service.needs_restart, items=items,
                )
        return await asyncio.to_thread(_sync_op)

    async def save_service_env_config(
        self, service_id: str, update: ServiceEnvUpdateRequest, updated_by: str
    ) -> ServiceEnvConfigResponse:
        def _sync_op():
            with self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                service = self._managed_env_service(conn, service_id)
                fields = {field.key: field for field in service.env_schema}
                keys = [item.key for item in update.items] + update.delete_keys
                if len(keys) != len(set(keys)) or not set(keys) <= fields.keys():
                    raise ValueError("环境变量更新包含未知、重复或相互冲突的字段")
                old_rows = self._read_env_rows(conn, service_id)
                changed = False
                now = _utc_now_iso()
                for item in update.items:
                    field = fields[item.key]
                    plain = field.validate_value(item.value.get_secret_value())
                    existing = old_rows.get(item.key)
                    secret = field.secret or bool(existing and existing["is_secret"])
                    if existing is not None:
                        old_plain = (
                            decrypt_secret_value(existing["value_encrypted"])
                            if existing["is_secret"] else existing["value_plain"]
                        )
                        if old_plain == plain and bool(existing["is_secret"]) == secret:
                            continue
                    conn.execute(
                        """INSERT INTO service_env_configs
                           (service_id, env_key, value_plain, value_encrypted, is_secret, updated_by, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(service_id, env_key) DO UPDATE SET value_plain = excluded.value_plain,
                               value_encrypted = excluded.value_encrypted, is_secret = excluded.is_secret,
                               updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                        (service_id, item.key, "" if secret else plain,
                         encrypt_secret_value(plain) if secret else "", int(secret), updated_by, now),
                    )
                    changed = True
                for key in update.delete_keys:
                    changed |= bool(conn.execute(
                        "DELETE FROM service_env_configs WHERE service_id = ? AND env_key = ?", (service_id, key)
                    ).rowcount)
                if changed:
                    conn.execute(
                        "UPDATE services SET env_config_version = env_config_version + 1, updated_at = ? WHERE id = ?",
                        (now, service_id),
                    )

        await asyncio.to_thread(_sync_op)
        return await self.get_service_env_config(service_id)

    async def get_service_runtime_env(self, service_id: str) -> Tuple[int, Dict[str, str], bool]:
        def _sync_op():
            with self._get_connection() as conn:
                conn.execute("BEGIN")
                service = self._managed_env_service(conn, service_id)
                rows = self._read_env_rows(conn, service_id)
                values = {}
                contains_secrets = False
                for field in service.env_schema:
                    row = rows.get(field.key)
                    if row is not None and row["is_secret"]:
                        values[field.key] = field.validate_value(decrypt_secret_value(row["value_encrypted"]))
                        contains_secrets = True
                    elif row is not None:
                        values[field.key] = field.validate_value(row["value_plain"])
                        contains_secrets |= field.secret
                    elif field.default:
                        values[field.key] = field.default
                    elif field.required:
                        raise ValueError(f"{field.key} 尚未配置")
                return service.env_config_version, values, contains_secrets
        return await asyncio.to_thread(_sync_op)

    async def record_managed_restart(self, service_id: str, endpoint: str, applied_version: int) -> RegisteredService:
        def _sync_op():
            with self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                service = self._managed_env_service(conn, service_id)
                if service.endpoint_url != endpoint:
                    conn.execute(
                        """UPDATE services SET trusted_credential_recipient = 0, trusted_credential_version = NULL,
                           trusted_credential_endpoint_url = NULL, trusted_confirmed_by = NULL,
                           trusted_confirmed_at = NULL WHERE id = ?""", (service_id,)
                    )
                conn.execute(
                    """UPDATE services SET endpoint_url = ?, applied_env_config_version = ?, status = 'active',
                       downstream_status = 'available', downstream_error = NULL, updated_at = ? WHERE id = ?""",
                    (endpoint, applied_version, _utc_now_iso(), service_id),
                )
                row = conn.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
                return _row_to_service(row)
        return await asyncio.to_thread(_sync_op)

    async def adopt_legacy_managed_service(self, service_id: str, env_schema: List[EnvFieldSchema]) -> None:
        def _sync_op():
            with self._get_connection() as conn:
                conn.execute(
                    "UPDATE services SET runtime_mode = 'managed_process', env_schema = ? WHERE id = ? AND runtime_mode = 'remote'",
                    (json.dumps([field.model_dump(mode="json") for field in env_schema]), service_id),
                )
        await asyncio.to_thread(_sync_op)

    async def confirm_credential_trust(
        self, service_id: str, trusted: bool, confirmed_by: str = "admin"
    ) -> Optional[RegisteredService]:
        """管理员独立确认/撤销服务的个人凭据接收方信任状态，并绑定当前插件版本与目标地址"""
        now = _utc_now_iso()

        def _sync_op() -> Optional[RegisteredService]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM services WHERE id = ?", (service_id,))
                row = cur.fetchone()
                if not row:
                    return None
                if trusted:
                    cur.execute("""
                        UPDATE services
                        SET trusted_credential_recipient = 1,
                            trusted_credential_version = ?,
                            trusted_credential_endpoint_url = ?,
                            trusted_confirmed_by = ?,
                            trusted_confirmed_at = ?,
                            updated_at = ?
                        WHERE id = ?
                    """, (row["version"], row["endpoint_url"], confirmed_by, now, now, service_id))
                else:
                    cur.execute("""
                        UPDATE services
                        SET trusted_credential_recipient = 0,
                            trusted_credential_version = NULL,
                            trusted_credential_endpoint_url = NULL,
                            trusted_confirmed_by = NULL,
                            trusted_confirmed_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                    """, (now, service_id))
                conn.commit()
                cur.execute("SELECT * FROM services WHERE id = ?", (service_id,))
                return _row_to_service(cur.fetchone())

        return await asyncio.to_thread(_sync_op)

    async def update_downstream_status(
        self, service_id: str, downstream_status: str, downstream_error: Optional[str] = None
    ) -> None:
        """更新下游服务可达状态（available / unavailable）"""
        now = _utc_now_iso()

        def _sync_op() -> None:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    UPDATE services
                    SET downstream_status = ?, downstream_error = ?, updated_at = ?
                    WHERE id = ?
                """, (downstream_status, downstream_error, now, service_id))
                conn.commit()

        await asyncio.to_thread(_sync_op)

    async def get_service(self, service_id: str) -> Optional[RegisteredService]:
        """按 service_id 查询服务详情"""
        def _sync_op() -> Optional[RegisteredService]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM services WHERE id = ?", (service_id,))
                row = cur.fetchone()
                if not row:
                    return None
                return _row_to_service(row)

        return await asyncio.to_thread(_sync_op)

    async def list_services(
        self, status: Optional[ServiceStatus] = None
    ) -> List[RegisteredService]:
        """列出已注册的服务，可按状态筛选"""
        def _sync_op() -> List[RegisteredService]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                if status:
                    cur.execute("SELECT * FROM services WHERE status = ? ORDER BY created_at DESC", (status.value,))
                else:
                    cur.execute("SELECT * FROM services ORDER BY created_at DESC")
                rows = cur.fetchall()
                return [_row_to_service(r) for r in rows]

        return await asyncio.to_thread(_sync_op)

    async def update_service_status(
        self, service_id: str, status: ServiceStatus
    ) -> Optional[RegisteredService]:
        """更新服务状态（如 active, inactive, degraded）"""
        now = _utc_now_iso()

        def _sync_op() -> Optional[RegisteredService]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE services SET status = ?, updated_at = ? WHERE id = ?",
                    (status.value, now, service_id),
                )
                conn.commit()
                if cur.rowcount == 0:
                    return None
            return True

        res = await asyncio.to_thread(_sync_op)
        if not res:
            return None
        return await self.get_service(service_id)

    async def save_tools(
        self,
        service_id: str,
        tools: List[RegisteredTool],
        preserve_policies: bool = True,
    ) -> None:
        """安全提交服务的工具快照（单事务原子切换，保留已有策略）"""
        now = _utc_now_iso()

        def _sync_op():
            with self._get_connection() as conn:
                cur = conn.cursor()
                # 1. 查询当前已有的旧工具列表，建立快照映射
                cur.execute("SELECT * FROM tools WHERE service_id = ?", (service_id,))
                old_rows = cur.fetchall()
                old_tools_map = {r["name"]: r for r in old_rows}

                # 2. 准备新工具快照（比对新旧快照，保留管理员已设定的风险级别与确认策略）
                prepared_tools = []
                for t in tools:
                    tool_id = t.id or f"{service_id}__{t.name}"
                    created_at = t.created_at.isoformat() if t.created_at else now
                    schema_json = json.dumps(t.input_schema or {})

                    final_risk = t.risk_level.value if isinstance(t.risk_level, ToolRiskLevel) else t.risk_level
                    final_req_confirm = 1 if t.requires_confirmation else 0
                    explicit_creds = getattr(t, "requires_credentials_explicit", None)
                    final_req_creds = (
                        1
                        if (explicit_creds if explicit_creds is not None else getattr(t, "requires_credentials", False))
                        else 0
                    )

                    if preserve_policies and t.name in old_tools_map:
                        old_r = old_tools_map[t.name]
                        # 核心防退化保护：保留管理员此前调整过的人工策略、凭据声明（若未显式覆盖）与创建时间
                        final_risk = old_r["risk_level"]
                        final_req_confirm = old_r["requires_confirmation"]
                        created_at = old_r["created_at"]
                        if explicit_creds is None and "requires_credentials" in old_r.keys():
                            final_req_creds = old_r["requires_credentials"]

                    prepared_tools.append((
                        tool_id,
                        service_id,
                        t.name,
                        t.description or "",
                        schema_json,
                        final_risk,
                        final_req_confirm,
                        final_req_creds,
                        created_at,
                    ))

                # 3. 单事务原子替换
                cur.execute("DELETE FROM tools WHERE service_id = ?", (service_id,))
                cur.executemany("""
                    INSERT INTO tools (id, service_id, name, description, input_schema, risk_level, requires_confirmation, requires_credentials, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, prepared_tools)
                conn.commit()

        await asyncio.to_thread(_sync_op)

    async def list_tools(
        self, service_id: Optional[str] = None
    ) -> List[RegisteredTool]:
        """查询已注册工具，可按 service_id 筛选"""
        def _sync_op() -> List[RegisteredTool]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                if service_id:
                    cur.execute("SELECT * FROM tools WHERE service_id = ? ORDER BY name ASC", (service_id,))
                else:
                    cur.execute("SELECT * FROM tools ORDER BY service_id ASC, name ASC")
                rows = cur.fetchall()
                results = []
                for r in rows:
                    schema = {}
                    try:
                        schema = json.loads(r["input_schema"])
                    except Exception:
                        pass
                    results.append(
                        RegisteredTool(
                            id=r["id"],
                            service_id=r["service_id"],
                            name=r["name"],
                            description=r["description"],
                            input_schema=schema,
                            risk_level=ToolRiskLevel(r["risk_level"]),
                            requires_confirmation=bool(r["requires_confirmation"]),
                            requires_credentials=bool(r["requires_credentials"]) if "requires_credentials" in r.keys() else False,
                            created_at=_parse_iso(r["created_at"]),
                        )
                    )
                return results

        return await asyncio.to_thread(_sync_op)

    async def get_tool_by_namespace_name(
        self, namespace_name: str
    ) -> Optional[RegisteredTool]:
        """按命名空间名称查找工具 ({service_id}__{tool_name} 或 {service_id}_{tool_name} 或 id)"""
        def _sync_op() -> Optional[RegisteredTool]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                # 1. 直接按 id 匹配
                cur.execute("SELECT * FROM tools WHERE id = ?", (namespace_name,))
                r = cur.fetchone()
                if not r:
                    # 2. 直接按 name 匹配
                    cur.execute("SELECT * FROM tools WHERE name = ?", (namespace_name,))
                    r = cur.fetchone()
                if not r and "__" in namespace_name:
                    sid, tname = namespace_name.split("__", 1)
                    cur.execute("SELECT * FROM tools WHERE service_id = ? AND name = ?", (sid, tname))
                    r = cur.fetchone()
                if not r and "_" in namespace_name:
                    sid, tname = namespace_name.split("_", 1)
                    cur.execute("SELECT * FROM tools WHERE service_id = ? AND name = ?", (sid, tname))
                    r = cur.fetchone()
                if not r:
                    return None
                schema = {}
                try:
                    schema = json.loads(r["input_schema"])
                except Exception:
                    pass
                return RegisteredTool(
                    id=r["id"],
                    service_id=r["service_id"],
                    name=r["name"],
                    description=r["description"],
                    input_schema=schema,
                    risk_level=ToolRiskLevel(r["risk_level"]),
                    requires_confirmation=bool(r["requires_confirmation"]),
                    requires_credentials=bool(r["requires_credentials"]) if "requires_credentials" in r.keys() else False,
                    created_at=_parse_iso(r["created_at"]),
                )

        return await asyncio.to_thread(_sync_op)

    async def update_service_metadata(
        self,
        service_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        owner: Optional[str] = None,
        category: Optional[str] = None,
        auth_mode: Optional[str] = None,
        auth_label: Optional[str] = None,
        auth_guide: Optional[str] = None,
        auth_entry_url: Optional[str] = None,
        usage_examples: Optional[List[str]] = None,
    ) -> Optional[RegisteredService]:
        """更新服务名称、描述、负责人元数据及公开门户展示字段"""
        now = _utc_now_iso()

        def _sync_op() -> bool:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM services WHERE id = ?", (service_id,))
                row = cur.fetchone()
                if not row:
                    return False
                keys = set(row.keys())
                new_name = name if name is not None else row["name"]
                new_desc = description if description is not None else row["description"]
                new_owner = owner if owner is not None else row["owner"]
                new_category = category if category is not None else (row["category"] if "category" in keys else "通用")
                new_auth_mode = auth_mode if auth_mode is not None else (row["auth_mode"] if "auth_mode" in keys else "platform_sso")
                new_auth_label = auth_label if auth_label is not None else (row["auth_label"] if "auth_label" in keys else "Hub 统一认证")
                new_auth_guide = auth_guide if auth_guide is not None else (row["auth_guide"] if "auth_guide" in keys else "调用具体业务能力时，由 Capability Hub 统一进行身份校验与权限换发")
                new_auth_entry_url = auth_entry_url if auth_entry_url is not None else (row["auth_entry_url"] if "auth_entry_url" in keys else "")
                new_usage_examples = json.dumps(usage_examples, ensure_ascii=False) if usage_examples is not None else (row["usage_examples"] if "usage_examples" in keys else "[]")

                cur.execute(
                    """
                    UPDATE services 
                    SET name = ?, description = ?, owner = ?, category = ?, auth_mode = ?, 
                        auth_label = ?, auth_guide = ?, auth_entry_url = ?, usage_examples = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_name,
                        new_desc,
                        new_owner,
                        new_category,
                        new_auth_mode,
                        new_auth_label,
                        new_auth_guide,
                        new_auth_entry_url,
                        new_usage_examples,
                        now,
                        service_id,
                    ),
                )
                conn.commit()
                return True

        found = await asyncio.to_thread(_sync_op)
        if not found:
            return None
        return await self.get_service(service_id)

    async def sync_service_manifest_defaults(
        self,
        service_id: str,
        credential_schema: Optional[ServiceCredentialSchema] = None,
        manifest_tools: Optional[List[Dict[str, Any]]] = None,
        manifest_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        """启动时基于 manifest.json 平滑补全凭据声明与工具策略，严禁覆盖管理员确认的信任状态"""
        now = _utc_now_iso()
        cred_json = (
            json.dumps(credential_schema.model_dump(), ensure_ascii=False)
            if credential_schema
            else None
        )

        def _sync_op() -> None:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM services WHERE id = ?", (service_id,))
                svc_row = cur.fetchone()
                if not svc_row:
                    return

                # 1. 仅当 DB 中 credential_schema 为空时平滑补全，绝不修改 trusted_* 列
                if cred_json and not svc_row["credential_schema"]:
                    placeholder_name = f"{service_id.upper()} MCP Server"
                    placeholder_desc = f"Auto-configured upstream service {service_id}"
                    new_name = (
                        str(manifest_meta.get("name"))
                        if (manifest_meta and manifest_meta.get("name") and svc_row["name"] == placeholder_name)
                        else svc_row["name"]
                    )
                    new_desc = (
                        str(manifest_meta.get("description"))
                        if (
                            manifest_meta
                            and manifest_meta.get("description")
                            and svc_row["description"] == placeholder_desc
                        )
                        else svc_row["description"]
                    )
                    new_ver = (
                        str(manifest_meta.get("version"))
                        if (manifest_meta and manifest_meta.get("version") and (svc_row["version"] in ("0.0.0", "1.0.0", "")))
                        else svc_row["version"]
                    )
                    cur.execute(
                        """
                        UPDATE services
                        SET name = ?, description = ?, version = ?, credential_schema = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_name, new_desc, new_ver, cred_json, now, service_id),
                    )

                # 2. 同步工具风险分级与个人凭据声明
                if manifest_tools:
                    cur.execute(
                        "SELECT id, name, risk_level, requires_confirmation, requires_credentials FROM tools WHERE service_id = ?",
                        (service_id,),
                    )
                    existing_tools = cur.fetchall()
                    manifest_map: Dict[str, Dict[str, Any]] = {}
                    for mt in manifest_tools:
                        if isinstance(mt, dict) and mt.get("name"):
                            raw_n = str(mt["name"]).strip()
                            manifest_map[raw_n] = mt
                            if raw_n.startswith(f"{service_id}__"):
                                manifest_map[raw_n[len(service_id) + 2 :]] = mt

                    if not existing_tools:
                        seed_rows = []
                        for mt in manifest_tools:
                            if not isinstance(mt, dict) or not mt.get("name"):
                                continue
                            t_name = str(mt["name"]).strip()
                            risk_raw = str(mt.get("risk_level") or "L0")
                            risk_val = risk_raw if risk_raw in ("L0", "L1", "L2", "L3") else "L0"
                            req_confirm = 1 if (mt.get("requires_confirmation") or risk_val in ("L2", "L3")) else 0
                            req_creds = 1 if mt.get("requires_credentials") else 0
                            tool_id = f"{service_id}__{t_name}"
                            seed_rows.append((
                                tool_id,
                                service_id,
                                t_name,
                                str(mt.get("description") or ""),
                                "{}",
                                risk_val,
                                req_confirm,
                                req_creds,
                                now,
                            ))
                        if seed_rows:
                            cur.executemany(
                                """
                                INSERT INTO tools (id, service_id, name, description, input_schema, risk_level, requires_confirmation, requires_credentials, created_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                seed_rows,
                            )
                    else:
                        for er in existing_tools:
                            candidates = [er["name"], f"{service_id}__{er['name']}"]
                            if er["name"].startswith(f"{service_id}__"):
                                candidates.append(er["name"][len(service_id) + 2 :])
                            mt = next((manifest_map[c] for c in candidates if c in manifest_map), None)
                            if not mt:
                                continue
                            new_risk = er["risk_level"]
                            new_confirm = er["requires_confirmation"]
                            new_creds = er["requires_credentials"]
                            changed = False

                            m_risk = str(mt.get("risk_level") or "")
                            if m_risk in ("L1", "L2", "L3") and er["risk_level"] == "L0":
                                new_risk = m_risk
                                if m_risk in ("L2", "L3") or mt.get("requires_confirmation"):
                                    new_confirm = 1
                                changed = True
                            if mt.get("requires_credentials") and not er["requires_credentials"]:
                                new_creds = 1
                                changed = True

                            if changed:
                                cur.execute(
                                    """
                                    UPDATE tools
                                    SET risk_level = ?, requires_confirmation = ?, requires_credentials = ?
                                    WHERE id = ?
                                    """,
                                    (new_risk, new_confirm, new_creds, er["id"]),
                                )

                conn.commit()

        await asyncio.to_thread(_sync_op)

    async def update_tool_policy(
        self,
        tool_id: str,
        risk_level: ToolRiskLevel,
        requires_confirmation: bool,
    ) -> Optional[RegisteredTool]:
        """更新工具风险等级与人工确认策略"""
        def _sync_op() -> Optional[str]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT id FROM tools WHERE id = ?", (tool_id,))
                row = cur.fetchone()
                if not row and "__" in tool_id:
                    s_id, t_name = tool_id.split("__", 1)
                    cur.execute("SELECT id FROM tools WHERE service_id = ? AND name = ?", (s_id, t_name))
                    row = cur.fetchone()
                if not row:
                    cur.execute("SELECT id FROM tools WHERE name = ?", (tool_id,))
                    row = cur.fetchone()
                if not row:
                    return None
                actual_id = row["id"]
                val = risk_level.value if isinstance(risk_level, ToolRiskLevel) else risk_level
                cur.execute(
                    "UPDATE tools SET risk_level = ?, requires_confirmation = ? WHERE id = ?",
                    (val, 1 if requires_confirmation else 0, actual_id),
                )
                conn.commit()
                return actual_id

        actual_id = await asyncio.to_thread(_sync_op)
        if not actual_id:
            return None
        tools = await self.list_tools()
        for t in tools:
            if t.id == actual_id:
                return t
        return None

    async def save_invocation_log(self, entry: Dict[str, Any]) -> None:
        """保存工具调用审计日志"""
        log_id = entry.get("id") or str(uuid.uuid4())
        ts = entry.get("timestamp") or _shanghai_now_iso()
        params_str = json.dumps(entry.get("params_summary") or {}, ensure_ascii=False)
        user_question = str(entry.get("user_question") or "").strip()[:1000]
        raw_risk_level = entry.get("risk_level")
        risk_level = str(getattr(raw_risk_level, "value", raw_risk_level) or "").strip().upper()
        try:
            response_bytes = max(0, int(entry.get("response_bytes") or 0))
        except (TypeError, ValueError):
            response_bytes = 0

        def _sync_op():
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO invocation_logs (
                        id, timestamp, user_id, client_id, service_id, tool_name,
                        params_summary, result_status, duration_ms, client_ip,
                        trace_id, response_summary, user_question, risk_level, response_bytes
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    log_id,
                    ts,
                    entry.get("user_id", "default-agent"),
                    entry.get("client_id", "mcp-client"),
                    entry.get("service_id", "hub"),
                    entry.get("tool_name", "unknown"),
                    params_str,
                    entry.get("result_status", "unknown"),
                    float(entry.get("duration_ms", 0.0)),
                    entry.get("client_ip", "") or "",
                    entry.get("trace_id", "") or "",
                    str(entry.get("response_summary", "") or ""),
                    user_question,
                    risk_level,
                    response_bytes,
                ))
                conn.commit()

        await asyncio.to_thread(_sync_op)

    async def list_invocation_logs(
        self,
        service_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
        question_keyword: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[InvocationLogItem], int]:
        """分页与条件查询工具调用审计日志"""
        def _sync_op() -> Tuple[List[InvocationLogItem], int]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                where_clauses = []
                params: List[Any] = []
                if service_id:
                    where_clauses.append("service_id = ?")
                    params.append(service_id)
                if tool_name:
                    where_clauses.append("tool_name LIKE ?")
                    params.append(f"%{tool_name}%")
                if status:
                    if status in ("failed", "non_success"):
                        where_clauses.append("result_status != ?")
                        params.append("success")
                    else:
                        where_clauses.append("result_status = ?")
                        params.append(status)
                if user_id:
                    uid_list = [u.strip() for u in str(user_id).split(",") if u.strip()]
                    if len(uid_list) == 1:
                        where_clauses.append("user_id = ?")
                        params.append(uid_list[0])
                    elif len(uid_list) > 1:
                        placeholders = ",".join(["?"] * len(uid_list))
                        where_clauses.append(f"user_id IN ({placeholders})")
                        params.extend(uid_list)
                if question_keyword:
                    where_clauses.append("user_question LIKE ?")
                    params.append(f"%{question_keyword}%")

                where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

                cur.execute(f"SELECT COUNT(*) as cnt FROM invocation_logs{where_sql}", tuple(params))
                total_cnt = cur.fetchone()["cnt"]

                query_sql = f"SELECT * FROM invocation_logs{where_sql} ORDER BY timestamp DESC LIMIT ? OFFSET ?"
                cur.execute(query_sql, tuple(params + [limit, offset]))
                rows = cur.fetchall()

                items = []
                for r in rows:
                    params_summary = {}
                    try:
                        params_summary = json.loads(r["params_summary"])
                    except Exception:
                        pass
                    r_keys = set(r.keys())
                    items.append(
                        InvocationLogItem(
                            id=r["id"],
                            timestamp=_normalize_timestamp_str(r["timestamp"]),
                            user_id=r["user_id"],
                            client_id=r["client_id"],
                            service_id=r["service_id"],
                            tool_name=r["tool_name"],
                            params_summary=params_summary,
                            user_question=(r["user_question"] or "") if "user_question" in r_keys else "",
                            response_summary=(r["response_summary"] or "") if "response_summary" in r_keys else "",
                            result_status=r["result_status"],
                            duration_ms=r["duration_ms"],
                            client_ip=(r["client_ip"] or "") if "client_ip" in r_keys else "",
                            trace_id=r["trace_id"] or "",
                            risk_level=(r["risk_level"] or "") if "risk_level" in r_keys else "",
                            response_bytes=int(r["response_bytes"] or 0) if "response_bytes" in r_keys else 0,
                        )
                    )
                return items, total_cnt

        return await asyncio.to_thread(_sync_op)

    async def list_invocation_traces(
        self,
        service_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
        question_keyword: Optional[str] = None,
        gap_seconds: int = 600,
        limit: int = 20,
        offset: int = 0,
        max_scan: int = 5000,
    ) -> Tuple[List[InvocationTraceItem], int, bool]:
        """按 (user_id, normalized_user_question) 与时间间隔归并多步调用 Trace，支持 Trace 级过滤与分页"""

        def _parse_dt(ts_str: str) -> datetime:
            raw = (ts_str or "").strip()
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(raw)
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=SHANGHAI_TZ)
            except Exception:
                return datetime(1970, 1, 1, tzinfo=timezone.utc)

        def _sync_op() -> Tuple[List[InvocationTraceItem], int, bool]:
            safe_gap = max(1, int(gap_seconds))
            safe_limit = max(1, int(limit))
            safe_offset = max(0, int(offset))
            safe_scan = max(1, int(max_scan))

            with self._get_connection() as conn:
                cur = conn.cursor()
                # 1. SQL 粗筛：仅筛选整条 Trace 共享维度（绝不提前按 status/service_id/tool_name 切碎步骤）
                where_clauses: List[str] = []
                params: List[Any] = []
                if user_id:
                    uid_list = [u.strip() for u in str(user_id).split(",") if u.strip()]
                    if len(uid_list) == 1:
                        where_clauses.append("user_id = ?")
                        params.append(uid_list[0])
                    elif len(uid_list) > 1:
                        placeholders = ",".join(["?"] * len(uid_list))
                        where_clauses.append(f"user_id IN ({placeholders})")
                        params.extend(uid_list)
                if question_keyword:
                    where_clauses.append("user_question LIKE ?")
                    params.append(f"%{question_keyword}%")

                where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
                query_sql = (
                    f"SELECT * FROM invocation_logs{where_sql} "
                    "ORDER BY timestamp DESC, id DESC LIMIT ?"
                )
                cur.execute(query_sql, tuple(params + [safe_scan + 1]))
                raw_rows = cur.fetchall()

            scan_truncated = len(raw_rows) > safe_scan
            if scan_truncated:
                raw_rows = raw_rows[:safe_scan]

            parsed_entries: List[Tuple[datetime, InvocationLogItem]] = []
            for r in raw_rows:
                params_summary: Dict[str, Any] = {}
                try:
                    params_summary = json.loads(r["params_summary"])
                except Exception:
                    pass
                r_keys = set(r.keys())
                norm_ts = _normalize_timestamp_str(r["timestamp"])
                item = InvocationLogItem(
                    id=r["id"],
                    timestamp=norm_ts,
                    user_id=r["user_id"],
                    client_id=r["client_id"],
                    service_id=r["service_id"],
                    tool_name=r["tool_name"],
                    params_summary=params_summary,
                    user_question=(r["user_question"] or "") if "user_question" in r_keys else "",
                    response_summary=(r["response_summary"] or "") if "response_summary" in r_keys else "",
                    result_status=r["result_status"],
                    duration_ms=r["duration_ms"],
                    client_ip=(r["client_ip"] or "") if "client_ip" in r_keys else "",
                    trace_id=r["trace_id"] or "",
                    risk_level=(r["risk_level"] or "") if "risk_level" in r_keys else "",
                    response_bytes=int(r["response_bytes"] or 0) if "response_bytes" in r_keys else 0,
                )
                parsed_entries.append((_parse_dt(norm_ts), item))

            # 2. 按时间正序归并
            parsed_entries.sort(key=lambda pair: (pair[0], pair[1].id))
            # groups: list of [last_dt, trace_key, list[InvocationLogItem]]
            groups: List[List[Any]] = []
            active_by_key: Dict[Tuple[str, str], List[Any]] = {}

            for curr_dt, item in parsed_entries:
                norm_q = " ".join((item.user_question or "").split())
                if norm_q:
                    g_key = (item.user_id, norm_q)
                    existing = active_by_key.get(g_key)
                    if existing is not None and (curr_dt - existing[0]).total_seconds() <= safe_gap:
                        existing[0] = curr_dt
                        existing[2].append(item)
                    else:
                        new_group = [curr_dt, f"tr_{item.id}", [item]]
                        groups.append(new_group)
                        active_by_key[g_key] = new_group
                else:
                    # 无原始提问严禁合并
                    groups.append([curr_dt, f"single_{item.id}", [item]])

            # 3. 构造 InvocationTraceItem 并执行 Trace 级精准过滤
            tool_kw = tool_name.strip().lower() if tool_name and tool_name.strip() else None
            svc_filter = service_id.strip() if service_id and service_id.strip() else None
            status_filter = status.strip() if status and status.strip() else None

            matched: List[Tuple[datetime, str, InvocationTraceItem]] = []
            for last_dt, trace_key, steps in groups:
                first_step = steps[0]
                last_step = steps[-1]
                failed_count = sum(1 for s in steps if s.result_status != "success")
                if failed_count == 0:
                    overall_status: str = "success"
                elif last_step.result_status == "success":
                    overall_status = "recovered"
                else:
                    overall_status = "failed"

                services_dedup: List[str] = []
                for s in steps:
                    if s.service_id not in services_dedup:
                        services_dedup.append(s.service_id)

                if svc_filter and svc_filter not in services_dedup:
                    continue
                if tool_kw and not any(tool_kw in (s.tool_name or "").lower() for s in steps):
                    continue
                if status_filter:
                    if status_filter in ("failed", "non_success"):
                        if failed_count == 0:
                            continue
                    elif status_filter == "success":
                        if overall_status != "success":
                            continue
                    elif status_filter == "recovered":
                        if overall_status != "recovered":
                            continue
                    else:
                        if not any(s.result_status == status_filter for s in steps):
                            continue

                trace_item = InvocationTraceItem(
                    trace_key=trace_key,
                    user_id=first_step.user_id,
                    client_id=first_step.client_id,
                    client_ip=first_step.client_ip or last_step.client_ip,
                    user_question=first_step.user_question,
                    started_at=first_step.timestamp,
                    ended_at=last_step.timestamp,
                    step_count=len(steps),
                    failed_count=failed_count,
                    total_duration_ms=round(sum(float(s.duration_ms or 0.0) for s in steps), 2),
                    services=services_dedup,
                    overall_status=overall_status,  # type: ignore[arg-type]
                    steps=steps,
                )
                matched.append((last_dt, last_step.id, trace_item))

            # 4. 按 ended_at 倒序（同时间戳按末步 id 倒序）分页返回
            matched.sort(key=lambda t: (t[0], t[1]), reverse=True)
            total_traces = len(matched)
            page_items = [t[2] for t in matched[safe_offset : safe_offset + safe_limit]]
            return page_items, total_traces, scan_truncated

        return await asyncio.to_thread(_sync_op)

    async def get_usage_stats(self, days: int = 30) -> Dict[str, Any]:
        """聚合统计各服务与工具近 N 天（days=0 表示全量）的调用次数、失败次数、成功率与平均耗时"""
        def _sync_op() -> Dict[str, Any]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                where_sql = ""
                params: List[Any] = []
                if days > 0:
                    cutoff_iso = (datetime.now(SHANGHAI_TZ) - timedelta(days=days)).isoformat()
                    where_sql = " WHERE timestamp >= ?"
                    params.append(cutoff_iso)

                cur.execute(
                    f"""
                    SELECT
                        service_id,
                        COUNT(*) AS total_calls,
                        SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END) AS success_calls,
                        SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END) AS failed_calls,
                        AVG(duration_ms) AS avg_latency_ms,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs{where_sql}
                    GROUP BY service_id
                    """,
                    tuple(params),
                )
                by_service: Dict[str, Dict[str, Any]] = {}
                for row in cur.fetchall():
                    total = int(row["total_calls"] or 0)
                    success = int(row["success_calls"] or 0)
                    failed = int(row["failed_calls"] or 0)
                    by_service[row["service_id"]] = {
                        "total_calls": total,
                        "success_calls": success,
                        "failed_calls": failed,
                        "success_rate": round(success / total * 100, 1) if total > 0 else 0.0,
                        "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 1),
                        "last_called_at": row["last_called_at"],
                    }

                cur.execute(
                    f"""
                    SELECT
                        service_id,
                        tool_name,
                        COUNT(*) AS total_calls,
                        SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END) AS success_calls,
                        SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END) AS failed_calls,
                        AVG(duration_ms) AS avg_latency_ms,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs{where_sql}
                    GROUP BY service_id, tool_name
                    """,
                    tuple(params),
                )
                by_tool: Dict[str, Dict[str, Any]] = {}
                for row in cur.fetchall():
                    total = int(row["total_calls"] or 0)
                    success = int(row["success_calls"] or 0)
                    failed = int(row["failed_calls"] or 0)
                    key = f"{row['service_id']}:{row['tool_name']}"
                    by_tool[key] = {
                        "total_calls": total,
                        "success_calls": success,
                        "failed_calls": failed,
                        "success_rate": round(success / total * 100, 1) if total > 0 else 0.0,
                        "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 1),
                        "last_called_at": row["last_called_at"],
                    }

                return {
                    "days": days,
                    "by_service": by_service,
                    "by_tool": by_tool,
                }

        return await asyncio.to_thread(_sync_op)

    async def get_analytics(
        self,
        range_key: str = "7d",
        limit: int = 20,
    ) -> Dict[str, Any]:
        """按北京时间聚合 MCP 工具全景看板数据（range: today / 7d / 30d）"""
        range_days_map = {"today": 1, "7d": 7, "30d": 30}
        days_count = range_days_map.get(range_key)
        if days_count is None:
            raise ValueError(f"Unsupported range: {range_key}")
        safe_limit = max(1, min(200, int(limit)))

        def _sync_op() -> Dict[str, Any]:
            now_shanghai = datetime.now(SHANGHAI_TZ)
            start_dt = (now_shanghai - timedelta(days=days_count - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            end_dt = now_shanghai
            start_sql = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_sql = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            date_list = [
                (start_dt + timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(days_count)
            ]
            where_sql = "datetime(timestamp, '+8 hours') >= ? AND datetime(timestamp, '+8 hours') <= ?"
            base_params: Tuple[Any, ...] = (start_sql, end_sql)
            rejected_expr = (
                "(LOWER(result_status) LIKE 'rejected%' OR LOWER(result_status) IN ('denied', 'unauthorized'))"
            )

            with self._get_connection() as conn:
                cur = conn.cursor()

                # 构建工具当前风险等级兜底映射（用于历史未记录 risk_level 快照的日志）
                cur.execute("SELECT id, service_id, name, risk_level FROM tools")
                tool_risk_map: Dict[Tuple[str, str], str] = {}
                for tr in cur.fetchall():
                    rl = str(tr["risk_level"] or "").strip().upper()
                    sid = tr["service_id"]
                    ns_name = f"{sid}__{tr['name']}" if tr["name"] else ""
                    for key_name in (tr["id"], tr["name"], ns_name):
                        if key_name:
                            tool_risk_map[(sid, key_name)] = rl

                # 1. 全局汇总
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COALESCE(SUM(CASE WHEN {rejected_expr} THEN 1 ELSE 0 END), 0) AS rejected_calls,
                        COUNT(DISTINCT user_id) AS active_users,
                        COUNT(DISTINCT (service_id || ':' || tool_name)) AS active_tools,
                        AVG(duration_ms) AS avg_latency_ms
                    FROM invocation_logs
                    WHERE {where_sql}
                    """,
                    base_params,
                )
                s_row = cur.fetchone()
                total_calls = int(s_row["total_calls"] or 0)
                success_calls = int(s_row["success_calls"] or 0)
                failed_calls = int(s_row["failed_calls"] or 0)
                rejected_calls = int(s_row["rejected_calls"] or 0)
                summary = {
                    "total_calls": total_calls,
                    "success_calls": success_calls,
                    "failed_calls": failed_calls,
                    "rejected_calls": rejected_calls,
                    "active_users": int(s_row["active_users"] or 0),
                    "active_tools": int(s_row["active_tools"] or 0),
                    "success_rate": round(success_calls / total_calls * 100, 1) if total_calls > 0 else 0.0,
                    "avg_latency_ms": round(float(s_row["avg_latency_ms"] or 0.0), 1),
                }

                # 2. 按北京时间日趋势补齐连续日期
                cur.execute(
                    f"""
                    SELECT
                        substr(datetime(timestamp, '+8 hours'), 1, 10) AS log_day,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COALESCE(SUM(CASE WHEN {rejected_expr} THEN 1 ELSE 0 END), 0) AS rejected_calls
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY log_day
                    """,
                    base_params,
                )
                trend_map = {
                    r["log_day"]: (
                        int(r["total_calls"] or 0),
                        int(r["success_calls"] or 0),
                        int(r["failed_calls"] or 0),
                        int(r["rejected_calls"] or 0),
                    )
                    for r in cur.fetchall()
                }
                daily_trend = []
                for d in date_list:
                    tot, succ, fail, rej = trend_map.get(d, (0, 0, 0, 0))
                    daily_trend.append({
                        "date": d,
                        "total_calls": tot,
                        "success_calls": succ,
                        "failed_calls": fail,
                        "rejected_calls": rej,
                    })

                # 3. Top 工具排行 + 每个工具 Top 5 调用人
                cur.execute(
                    f"""
                    SELECT
                        service_id,
                        tool_name,
                        COALESCE(MAX(NULLIF(UPPER(risk_level), '')), '') AS risk_level,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COUNT(DISTINCT user_id) AS unique_users,
                        AVG(duration_ms) AS avg_latency_ms,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY service_id, tool_name
                    ORDER BY total_calls DESC, service_id ASC, tool_name ASC
                    LIMIT ?
                    """,
                    base_params + (safe_limit,),
                )
                tool_rows = cur.fetchall()
                top_users_by_tool: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
                if tool_rows:
                    pair_clauses = " OR ".join(["(service_id = ? AND tool_name = ?)"] * len(tool_rows))
                    pair_params: List[Any] = list(base_params)
                    for tr in tool_rows:
                        pair_params.extend([tr["service_id"], tr["tool_name"]])
                    cur.execute(
                        f"""
                        SELECT
                            service_id,
                            tool_name,
                            user_id,
                            COUNT(*) AS calls
                        FROM invocation_logs
                        WHERE {where_sql} AND ({pair_clauses})
                        GROUP BY service_id, tool_name, user_id
                        ORDER BY service_id ASC, tool_name ASC, calls DESC, user_id ASC
                        """,
                        tuple(pair_params),
                    )
                    for ur in cur.fetchall():
                        key = (ur["service_id"], ur["tool_name"])
                        bucket = top_users_by_tool.setdefault(key, [])
                        if len(bucket) < 5:
                            bucket.append({"user_id": ur["user_id"], "calls": int(ur["calls"] or 0)})

                top_tools = []
                for tr in tool_rows:
                    t_total = int(tr["total_calls"] or 0)
                    t_succ = int(tr["success_calls"] or 0)
                    t_fail = int(tr["failed_calls"] or 0)
                    key = (tr["service_id"], tr["tool_name"])
                    rl = tr["risk_level"] or tool_risk_map.get(key, "")
                    top_tools.append({
                        "service_id": tr["service_id"],
                        "tool_name": tr["tool_name"],
                        "risk_level": rl,
                        "total_calls": t_total,
                        "success_calls": t_succ,
                        "failed_calls": t_fail,
                        "success_rate": round(t_succ / t_total * 100, 1) if t_total > 0 else 0.0,
                        "unique_users": int(tr["unique_users"] or 0),
                        "avg_latency_ms": round(float(tr["avg_latency_ms"] or 0.0), 1),
                        "last_called_at": _normalize_timestamp_str(tr["last_called_at"]) if tr["last_called_at"] else None,
                        "top_users": top_users_by_tool.get(key, []),
                    })

                # 4. Top 员工排行
                cur.execute(
                    f"""
                    SELECT
                        user_id,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COALESCE(SUM(CASE WHEN {rejected_expr} THEN 1 ELSE 0 END), 0) AS rejected_calls,
                        COUNT(DISTINCT (service_id || ':' || tool_name)) AS distinct_tools,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY user_id
                    ORDER BY total_calls DESC, user_id ASC
                    LIMIT ?
                    """,
                    base_params + (safe_limit,),
                )
                top_users = [
                    {
                        "user_id": r["user_id"],
                        "total_calls": int(r["total_calls"] or 0),
                        "success_calls": int(r["success_calls"] or 0),
                        "failed_calls": int(r["failed_calls"] or 0),
                        "rejected_calls": int(r["rejected_calls"] or 0),
                        "distinct_tools": int(r["distinct_tools"] or 0),
                        "last_called_at": _normalize_timestamp_str(r["last_called_at"]) if r["last_called_at"] else None,
                    }
                    for r in cur.fetchall()
                ]

                # 5. 非成功状态分布
                cur.execute(
                    f"""
                    SELECT
                        result_status AS status,
                        COUNT(*) AS count
                    FROM invocation_logs
                    WHERE {where_sql} AND result_status != 'success'
                    GROUP BY result_status
                    ORDER BY count DESC, status ASC
                    """,
                    base_params,
                )
                error_breakdown = [
                    {"status": r["status"], "count": int(r["count"] or 0)}
                    for r in cur.fetchall()
                ]

                return {
                    "range": range_key,
                    "start_at": start_dt.isoformat(),
                    "end_at": end_dt.isoformat(),
                    "summary": summary,
                    "daily_trend": daily_trend,
                    "top_tools": top_tools,
                    "top_users": top_users,
                    "error_breakdown": error_breakdown,
                }

        return await asyncio.to_thread(_sync_op)

    async def get_user_analytics_summary(
        self,
        user_id: str,
        range_key: str = "30d",
    ) -> Dict[str, Any]:
        """按北京时间聚合单员工 MCP 全景画像与异常明细（range: 7d / 30d / 90d）"""
        range_days_map = {"7d": 7, "30d": 30, "90d": 90}
        days_count = range_days_map.get(range_key)
        if days_count is None:
            raise ValueError(f"Unsupported range: {range_key}")

        def _sync_op() -> Dict[str, Any]:
            now_shanghai = datetime.now(SHANGHAI_TZ)
            start_dt = (now_shanghai - timedelta(days=days_count - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            end_dt = now_shanghai
            start_sql = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_sql = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            date_list = [
                (start_dt + timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(days_count)
            ]
            where_sql = (
                "user_id = ? AND datetime(timestamp, '+8 hours') >= ? "
                "AND datetime(timestamp, '+8 hours') <= ?"
            )
            base_params: Tuple[Any, ...] = (user_id, start_sql, end_sql)
            rejected_expr = (
                "(LOWER(result_status) LIKE 'rejected%' OR LOWER(result_status) IN ('denied', 'unauthorized'))"
            )

            with self._get_connection() as conn:
                cur = conn.cursor()

                cur.execute("SELECT id, service_id, name, risk_level FROM tools")
                tool_risk_map: Dict[Tuple[str, str], str] = {}
                for tr in cur.fetchall():
                    rl = str(tr["risk_level"] or "").strip().upper()
                    sid = tr["service_id"]
                    ns_name = f"{sid}__{tr['name']}" if tr["name"] else ""
                    for key_name in (tr["id"], tr["name"], ns_name):
                        if key_name:
                            tool_risk_map[(sid, key_name)] = rl

                # 1. 汇总指标
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COALESCE(SUM(CASE WHEN {rejected_expr} THEN 1 ELSE 0 END), 0) AS rejected_calls,
                        COALESCE(SUM(CASE WHEN UPPER(risk_level) IN ('L2', 'L3') THEN 1 ELSE 0 END), 0) AS high_risk_calls,
                        COUNT(DISTINCT (service_id || ':' || tool_name)) AS distinct_tools,
                        AVG(duration_ms) AS avg_latency_ms,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    """,
                    base_params,
                )
                s_row = cur.fetchone()

                cur.execute(
                    f"""
                    SELECT client_ip, MAX(timestamp) AS latest_ts
                    FROM invocation_logs
                    WHERE {where_sql} AND client_ip IS NOT NULL AND TRIM(client_ip) != ''
                    GROUP BY client_ip
                    ORDER BY latest_ts DESC
                    LIMIT 5
                    """,
                    base_params,
                )
                recent_ips = [r["client_ip"] for r in cur.fetchall()]

                summary = {
                    "total_calls": int(s_row["total_calls"] or 0),
                    "success_calls": int(s_row["success_calls"] or 0),
                    "failed_calls": int(s_row["failed_calls"] or 0),
                    "rejected_calls": int(s_row["rejected_calls"] or 0),
                    "high_risk_calls": int(s_row["high_risk_calls"] or 0),
                    "distinct_tools": int(s_row["distinct_tools"] or 0),
                    "avg_latency_ms": round(float(s_row["avg_latency_ms"] or 0.0), 1),
                    "last_called_at": _normalize_timestamp_str(s_row["last_called_at"]) if s_row["last_called_at"] else None,
                    "recent_ips": recent_ips,
                }

                # 2. 按北京时间日趋势补齐连续日期
                cur.execute(
                    f"""
                    SELECT
                        substr(datetime(timestamp, '+8 hours'), 1, 10) AS log_day,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY log_day
                    """,
                    base_params,
                )
                trend_map = {
                    r["log_day"]: (
                        int(r["total_calls"] or 0),
                        int(r["success_calls"] or 0),
                        int(r["failed_calls"] or 0),
                    )
                    for r in cur.fetchall()
                }
                daily_trend = []
                for d in date_list:
                    tot, succ, fail = trend_map.get(d, (0, 0, 0))
                    daily_trend.append({
                        "date": d,
                        "total_calls": tot,
                        "success_calls": succ,
                        "failed_calls": fail,
                    })

                # 3. 员工最常用工具 Top 10
                cur.execute(
                    f"""
                    SELECT
                        service_id,
                        tool_name,
                        COALESCE(MAX(NULLIF(UPPER(risk_level), '')), '') AS risk_level,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        AVG(duration_ms) AS avg_latency_ms,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY service_id, tool_name
                    ORDER BY total_calls DESC, service_id ASC, tool_name ASC
                    LIMIT 10
                    """,
                    base_params,
                )
                top_tools = []
                for r in cur.fetchall():
                    key = (r["service_id"], r["tool_name"])
                    rl = r["risk_level"] or tool_risk_map.get(key, "")
                    top_tools.append({
                        "service_id": r["service_id"],
                        "tool_name": r["tool_name"],
                        "risk_level": rl,
                        "total_calls": int(r["total_calls"] or 0),
                        "failed_calls": int(r["failed_calls"] or 0),
                        "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 1),
                        "last_called_at": _normalize_timestamp_str(r["last_called_at"]) if r["last_called_at"] else None,
                    })

                # 4. 最近 20 条异常记录
                cur.execute(
                    f"""
                    SELECT
                        id, timestamp, service_id, tool_name, risk_level,
                        result_status, duration_ms, user_question, client_ip
                    FROM invocation_logs
                    WHERE {where_sql} AND result_status != 'success'
                    ORDER BY datetime(timestamp, '+8 hours') DESC
                    LIMIT 20
                    """,
                    base_params,
                )
                recent_anomalies = [
                    {
                        "id": r["id"],
                        "timestamp": _normalize_timestamp_str(r["timestamp"]),
                        "service_id": r["service_id"],
                        "tool_name": r["tool_name"],
                        "risk_level": r["risk_level"] or "",
                        "result_status": r["result_status"],
                        "duration_ms": r["duration_ms"],
                        "user_question": r["user_question"] or "",
                        "client_ip": r["client_ip"] or "",
                    }
                    for r in cur.fetchall()
                ]

                return {
                    "user_id": user_id,
                    "range": range_key,
                    "start_at": start_dt.isoformat(),
                    "end_at": end_dt.isoformat(),
                    "summary": summary,
                    "daily_trend": daily_trend,
                    "top_tools": top_tools,
                    "recent_anomalies": recent_anomalies,
                }

        return await asyncio.to_thread(_sync_op)

    async def get_tool_analytics_summary(
        self,
        service_id: str,
        tool_name: str,
        range_key: str = "30d",
    ) -> Dict[str, Any]:
        """按北京时间聚合单工具 MCP 全景统计、用户排行与最近调用明细（range: 7d / 30d / 90d）"""
        range_days_map = {"7d": 7, "30d": 30, "90d": 90}
        days_count = range_days_map.get(range_key)
        if days_count is None:
            raise ValueError(f"Unsupported range: {range_key}")

        def _sync_op() -> Dict[str, Any]:
            now_shanghai = datetime.now(SHANGHAI_TZ)
            start_dt = (now_shanghai - timedelta(days=days_count - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            end_dt = now_shanghai
            start_sql = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_sql = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            date_list = [
                (start_dt + timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(days_count)
            ]
            where_sql = (
                "service_id = ? AND tool_name = ? "
                "AND datetime(timestamp, '+8 hours') >= ? "
                "AND datetime(timestamp, '+8 hours') <= ?"
            )
            base_params: Tuple[Any, ...] = (service_id, tool_name, start_sql, end_sql)
            rejected_expr = (
                "(LOWER(result_status) LIKE 'rejected%' OR LOWER(result_status) IN ('denied', 'unauthorized'))"
            )

            with self._get_connection() as conn:
                cur = conn.cursor()

                # 兜底读取 tools 表中的当前风险等级（仅在日志快照为空时使用）
                fallback_risk = ""
                cur.execute(
                    """
                    SELECT risk_level FROM tools
                    WHERE service_id = ? AND (id = ? OR name = ? OR (service_id || '__' || name) = ?)
                    LIMIT 1
                    """,
                    (service_id, tool_name, tool_name, tool_name),
                )
                tr = cur.fetchone()
                if tr and tr["risk_level"]:
                    fallback_risk = str(tr["risk_level"]).strip().upper()

                # 1. 汇总指标
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COALESCE(SUM(CASE WHEN {rejected_expr} THEN 1 ELSE 0 END), 0) AS rejected_calls,
                        COUNT(DISTINCT user_id) AS unique_users,
                        AVG(duration_ms) AS avg_latency_ms,
                        COALESCE(MAX(response_bytes), 0) AS max_response_bytes,
                        AVG(response_bytes) AS avg_response_bytes,
                        COALESCE(MAX(NULLIF(UPPER(risk_level), '')), '') AS risk_level,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    """,
                    base_params,
                )
                s_row = cur.fetchone()
                total_calls = int(s_row["total_calls"] or 0)
                success_calls = int(s_row["success_calls"] or 0)
                failed_calls = int(s_row["failed_calls"] or 0)
                rejected_calls = int(s_row["rejected_calls"] or 0)
                summary = {
                    "total_calls": total_calls,
                    "success_calls": success_calls,
                    "failed_calls": failed_calls,
                    "rejected_calls": rejected_calls,
                    "success_rate": round(success_calls / total_calls * 100, 1) if total_calls > 0 else 0.0,
                    "unique_users": int(s_row["unique_users"] or 0),
                    "avg_latency_ms": round(float(s_row["avg_latency_ms"] or 0.0), 1),
                    "max_response_bytes": int(s_row["max_response_bytes"] or 0),
                    "avg_response_bytes": round(float(s_row["avg_response_bytes"] or 0.0), 1),
                    "risk_level": s_row["risk_level"] or fallback_risk,
                    "last_called_at": _normalize_timestamp_str(s_row["last_called_at"]) if s_row["last_called_at"] else None,
                }

                # 2. 按北京时间日趋势补齐连续日期
                cur.execute(
                    f"""
                    SELECT
                        substr(datetime(timestamp, '+8 hours'), 1, 10) AS log_day,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY log_day
                    """,
                    base_params,
                )
                trend_map = {
                    r["log_day"]: (
                        int(r["total_calls"] or 0),
                        int(r["success_calls"] or 0),
                        int(r["failed_calls"] or 0),
                    )
                    for r in cur.fetchall()
                }
                daily_trend = []
                for d in date_list:
                    tot, succ, fail = trend_map.get(d, (0, 0, 0))
                    daily_trend.append({
                        "date": d,
                        "total_calls": tot,
                        "success_calls": succ,
                        "failed_calls": fail,
                    })

                # 3. Top 10 使用该工具的员工
                cur.execute(
                    f"""
                    SELECT
                        user_id,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        AVG(duration_ms) AS avg_latency_ms,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY user_id
                    ORDER BY total_calls DESC, user_id ASC
                    LIMIT 10
                    """,
                    base_params,
                )
                top_users = [
                    {
                        "user_id": r["user_id"],
                        "total_calls": int(r["total_calls"] or 0),
                        "failed_calls": int(r["failed_calls"] or 0),
                        "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 1),
                        "last_called_at": _normalize_timestamp_str(r["last_called_at"]) if r["last_called_at"] else None,
                    }
                    for r in cur.fetchall()
                ]

                # 4. 非成功状态分布
                cur.execute(
                    f"""
                    SELECT
                        result_status AS status,
                        COUNT(*) AS count
                    FROM invocation_logs
                    WHERE {where_sql} AND result_status != 'success'
                    GROUP BY result_status
                    ORDER BY count DESC, status ASC
                    """,
                    base_params,
                )
                error_breakdown = [
                    {"status": r["status"], "count": int(r["count"] or 0)}
                    for r in cur.fetchall()
                ]

                # 5. 最近 20 条调用记录
                cur.execute(
                    f"""
                    SELECT
                        id, timestamp, user_id, client_ip,
                        result_status, duration_ms, response_bytes, user_question
                    FROM invocation_logs
                    WHERE {where_sql}
                    ORDER BY datetime(timestamp, '+8 hours') DESC
                    LIMIT 20
                    """,
                    base_params,
                )
                recent_logs = [
                    {
                        "id": r["id"],
                        "timestamp": _normalize_timestamp_str(r["timestamp"]),
                        "user_id": r["user_id"],
                        "client_ip": r["client_ip"] or "",
                        "result_status": r["result_status"],
                        "duration_ms": r["duration_ms"],
                        "response_bytes": int(r["response_bytes"] or 0),
                        "user_question": r["user_question"] or "",
                    }
                    for r in cur.fetchall()
                ]

                return {
                    "service_id": service_id,
                    "tool_name": tool_name,
                    "range": range_key,
                    "start_at": start_dt.isoformat(),
                    "end_at": end_dt.isoformat(),
                    "summary": summary,
                    "daily_trend": daily_trend,
                    "top_users": top_users,
                    "error_breakdown": error_breakdown,
                    "recent_logs": recent_logs,
                }

        return await asyncio.to_thread(_sync_op)

    async def get_all_users_usage(
        self,
        range_key: str = "30d",
    ) -> Dict[str, Any]:
        """按北京时间聚合指定时间窗内全部有调用记录的员工用量（不截断 LIMIT，range: today / 7d / 30d / 90d）"""
        range_days_map = {"today": 1, "7d": 7, "30d": 30, "90d": 90}
        days_count = range_days_map.get(range_key)
        if days_count is None:
            raise ValueError(f"Unsupported range: {range_key}")

        def _sync_op() -> Dict[str, Any]:
            now_shanghai = datetime.now(SHANGHAI_TZ)
            start_dt = (now_shanghai - timedelta(days=days_count - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            end_dt = now_shanghai
            start_sql = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_sql = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            where_sql = (
                "datetime(timestamp, '+8 hours') >= ? "
                "AND datetime(timestamp, '+8 hours') <= ?"
            )
            rejected_expr = (
                "(LOWER(result_status) LIKE 'rejected%' OR LOWER(result_status) IN ('denied', 'unauthorized'))"
            )

            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    f"""
                    SELECT
                        user_id,
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN result_status = 'success' THEN 1 ELSE 0 END), 0) AS success_calls,
                        COALESCE(SUM(CASE WHEN result_status != 'success' THEN 1 ELSE 0 END), 0) AS failed_calls,
                        COALESCE(SUM(CASE WHEN {rejected_expr} THEN 1 ELSE 0 END), 0) AS rejected_calls,
                        COUNT(DISTINCT (service_id || ':' || tool_name)) AS distinct_tools,
                        MAX(timestamp) AS last_called_at
                    FROM invocation_logs
                    WHERE {where_sql}
                    GROUP BY user_id
                    ORDER BY total_calls DESC, user_id ASC
                    """,
                    (start_sql, end_sql),
                )
                items = [
                    {
                        "user_id": r["user_id"],
                        "total_calls": int(r["total_calls"] or 0),
                        "success_calls": int(r["success_calls"] or 0),
                        "failed_calls": int(r["failed_calls"] or 0),
                        "rejected_calls": int(r["rejected_calls"] or 0),
                        "distinct_tools": int(r["distinct_tools"] or 0),
                        "last_called_at": _normalize_timestamp_str(r["last_called_at"]) if r["last_called_at"] else None,
                    }
                    for r in cur.fetchall()
                ]
                return {
                    "range": range_key,
                    "start_at": start_dt.isoformat(),
                    "end_at": end_dt.isoformat(),
                    "items": items,
                }

        return await asyncio.to_thread(_sync_op)

    async def get_invocation_summary(self) -> Dict[str, int]:
        """汇总全量调用统计（总次数、成功次数、失败/拦截次数）"""
        def _sync_op() -> Dict[str, int]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(CASE WHEN LOWER(result_status) = 'success' THEN 1 ELSE 0 END), 0) AS success_calls
                    FROM invocation_logs
                """)
                row = cur.fetchone()
                total = int(row["total_calls"] or 0)
                success = int(row["success_calls"] or 0)
                return {
                    "calls_total": total,
                    "calls_success": success,
                    "calls_failed": max(0, total - success),
                }

        return await asyncio.to_thread(_sync_op)

    async def get_portal_overview(self, user_id: Optional[str] = None) -> PortalOverview:
        """获取面向门户的真实运行概览与7天调用趋势"""
        from datetime import timedelta

        def _sync_op() -> PortalOverview:
            with self._get_connection() as conn:
                cur = conn.cursor()
                # 1. 已发布可用服务总数与全量服务数
                cur.execute("SELECT id FROM services WHERE status = 'active'")
                active_service_rows = cur.fetchall()
                active_svcs = len(active_service_rows)

                cur.execute("SELECT COUNT(*) as cnt FROM services")
                total_svcs = cur.fetchone()["cnt"]

                # 2. 已发布可用服务的可用工具数与风险等级映射
                cur.execute("""
                    SELECT t.service_id, t.risk_level FROM tools t
                    JOIN services s ON t.service_id = s.id
                    WHERE s.status = 'active'
                """)
                active_tool_rows = cur.fetchall()
                tools_cnt = len(active_tool_rows)

                my_mcp_count = 0
                if user_id and user_id.lower() != "guest":
                    service_risk_lists: Dict[str, List[str]] = {}
                    for tr in active_tool_rows:
                        service_risk_lists.setdefault(tr["service_id"], []).append(tr["risk_level"] or "L0")
                    disabled_ids, granted_ids, latest_reqs = _load_user_access_context(cur, user_id)
                    for sr in active_service_rows:
                        sid = sr["id"]
                        risk = _highest_risk_level(service_risk_lists.get(sid, []))
                        _, eff_enabled = _compute_access_and_effective_status(
                            risk_level=risk,
                            user_id=user_id,
                            user_enabled=(sid not in disabled_ids),
                            has_active_grant=(sid in granted_ids),
                            latest_request_status=latest_reqs.get(sid),
                        )
                        if eff_enabled:
                            my_mcp_count += 1

                # 3. 真实总调用次数
                cur.execute("SELECT COUNT(*) as cnt FROM invocation_logs")
                total_calls = cur.fetchone()["cnt"]

                # 4. 健康率
                health_rate = round((active_svcs / total_svcs * 100), 1) if total_svcs > 0 else 100.0

                # 5. 近 7 日每日调用趋势 (真实数据聚合，无数据展示0)
                now_shanghai = datetime.now(SHANGHAI_TZ)
                days = [(now_shanghai - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
                start_day = days[0]

                cur.execute("""
                    SELECT substr(datetime(timestamp, '+8 hours'), 1, 10) as log_day,
                           COUNT(*) as day_total,
                           COALESCE(SUM(CASE WHEN LOWER(result_status) = 'success' THEN 1 ELSE 0 END), 0) as day_succ
                    FROM invocation_logs
                    WHERE substr(datetime(timestamp, '+8 hours'), 1, 10) >= ?
                    GROUP BY log_day
                """, (start_day,))
                trend_map = {row["log_day"]: (row["day_total"], row["day_succ"]) for row in cur.fetchall()}

                daily_trends = []
                for d in days:
                    tot, succ = trend_map.get(d, (0, 0))
                    daily_trends.append(PortalTrendItem(
                        date=d,
                        calls=tot,
                        success_calls=succ,
                    ))

                return PortalOverview(
                    services_count=active_svcs,
                    tools_count=tools_cnt,
                    total_calls=total_calls,
                    active_services_count=active_svcs,
                    my_mcp_count=my_mcp_count,
                    health_rate=health_rate,
                    daily_trends=daily_trends,
                )

        return await asyncio.to_thread(_sync_op)

    async def get_user_usage(self, user_id: str) -> Dict[str, Any]:
        """按员工 user_id 聚合个人 MCP 调用统计、Top 5 常用服务与近 7 日趋势"""
        from datetime import timedelta

        def _sync_op() -> Dict[str, Any]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                now_shanghai = datetime.now(SHANGHAI_TZ)
                today_str = now_shanghai.strftime("%Y-%m-%d")
                month_str = now_shanghai.strftime("%Y-%m")
                days = [(now_shanghai - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
                start_day = days[0]

                cur.execute("""
                    SELECT
                        COUNT(*) as total_calls,
                        COALESCE(SUM(CASE WHEN substr(datetime(timestamp, '+8 hours'), 1, 10) = ? THEN 1 ELSE 0 END), 0) as today_calls,
                        COALESCE(SUM(CASE WHEN substr(datetime(timestamp, '+8 hours'), 1, 7) = ? THEN 1 ELSE 0 END), 0) as month_calls,
                        COALESCE(SUM(CASE WHEN LOWER(result_status) = 'success' THEN 1 ELSE 0 END), 0) as success_calls
                    FROM invocation_logs
                    WHERE user_id = ?
                """, (today_str, month_str, user_id))
                row = cur.fetchone()
                total_calls = row["total_calls"] if row else 0
                today_calls = row["today_calls"] if row else 0
                month_calls = row["month_calls"] if row else 0
                success_calls = row["success_calls"] if row else 0
                success_rate = round((success_calls / total_calls) * 100, 1) if total_calls > 0 else 0.0

                cur.execute("""
                    SELECT
                        l.service_id as service_id,
                        COALESCE(NULLIF(s.name, ''), l.service_id) as service_name,
                        COUNT(*) as calls,
                        COALESCE(SUM(CASE WHEN LOWER(l.result_status) = 'success' THEN 1 ELSE 0 END), 0) as succ
                    FROM invocation_logs l
                    LEFT JOIN services s ON l.service_id = s.id
                    WHERE l.user_id = ?
                    GROUP BY l.service_id
                    ORDER BY calls DESC, l.service_id ASC
                    LIMIT 5
                """, (user_id,))
                top_services = [
                    {
                        "service_id": item["service_id"],
                        "service_name": item["service_name"],
                        "calls": item["calls"],
                        "success_rate": round((item["succ"] / item["calls"]) * 100, 1) if item["calls"] > 0 else 0.0,
                    }
                    for item in cur.fetchall()
                ]

                cur.execute("""
                    SELECT
                        substr(datetime(timestamp, '+8 hours'), 1, 10) as log_day,
                        COUNT(*) as day_total,
                        COALESCE(SUM(CASE WHEN LOWER(result_status) = 'success' THEN 1 ELSE 0 END), 0) as day_succ
                    FROM invocation_logs
                    WHERE user_id = ? AND substr(datetime(timestamp, '+8 hours'), 1, 10) >= ?
                    GROUP BY log_day
                """, (user_id, start_day))
                trend_map = {r["log_day"]: (r["day_total"], r["day_succ"]) for r in cur.fetchall()}
                daily_trends = [
                    {
                        "date": d,
                        "calls": trend_map.get(d, (0, 0))[0],
                        "success_calls": trend_map.get(d, (0, 0))[1],
                    }
                    for d in days
                ]

                return {
                    "today_calls": today_calls,
                    "month_calls": month_calls,
                    "total_calls": total_calls,
                    "success_rate": success_rate,
                    "top_services": top_services,
                    "daily_trends": daily_trends,
                }

        return await asyncio.to_thread(_sync_op)

    async def list_portal_capabilities(
        self,
        q: Optional[str] = None,
        category: Optional[str] = None,
        sort_by: str = "popular",
        user_id: Optional[str] = None,
    ) -> List[PortalCapabilityCard]:
        """获取门户公开能力卡片列表（严格脱敏、仅 active、真实调用量驱动）"""
        from datetime import timedelta

        def _sync_op() -> List[PortalCapabilityCard]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                now_shanghai = datetime.now(SHANGHAI_TZ)
                seven_days_ago = (now_shanghai - timedelta(days=7)).isoformat()

                disabled_service_ids, granted_service_ids, latest_request_status = _load_user_access_context(
                    cur, user_id
                )

                # 1. 查询所有 active 服务（绝不泄露草稿、未发布或停用服务）
                cur.execute("SELECT * FROM services WHERE status = 'active' ORDER BY created_at ASC")
                service_rows = cur.fetchall()

                # 2. 查询各服务可用工具数量、详情及风险等级
                cur.execute("SELECT id, service_id, name, description, risk_level FROM tools")
                tool_counts: Dict[str, int] = {}
                service_tools: Dict[str, List[Tuple[str, str]]] = {}
                service_risk_lists: Dict[str, List[str]] = {}
                service_tool_meta: Dict[str, List[Tuple[str, str, str]]] = {}
                for r in cur.fetchall():
                    sid = r["service_id"]
                    tool_counts[sid] = tool_counts.get(sid, 0) + 1
                    service_tools.setdefault(sid, []).append((r["name"], r["description"] or ""))
                    service_risk_lists.setdefault(sid, []).append(r["risk_level"] or "L0")
                    service_tool_meta.setdefault(sid, []).append((r["id"], r["name"], r["risk_level"] or "L0"))

                user_granted_tool_ids: Set[str] = set()
                user_pending_tool_ids: Set[str] = set()
                if user_id and user_id.lower() != "guest":
                    cur.execute(
                        "SELECT tool_id FROM user_grants WHERE user_id = ? AND status = 'active'",
                        (user_id,),
                    )
                    user_granted_tool_ids = {r["tool_id"] for r in cur.fetchall()}
                    cur.execute(
                        "SELECT tool_ids FROM permission_requests WHERE user_id = ? AND status = 'pending'",
                        (user_id,),
                    )
                    for pr in cur.fetchall():
                        try:
                            for tid in json.loads(pr["tool_ids"] or "[]"):
                                user_pending_tool_ids.add(str(tid))
                        except Exception:
                            pass

                # 4. 查询各服务的真实调用统计
                cur.execute("""
                    SELECT service_id,
                           COUNT(*) as total_calls,
                           SUM(CASE WHEN datetime(timestamp) >= datetime(?) THEN 1 ELSE 0 END) as recent_calls,
                           MAX(timestamp) as last_active
                    FROM invocation_logs
                    GROUP BY service_id
                """, (seven_days_ago,))
                stats_map = {
                    r["service_id"]: {
                        "total_calls": r["total_calls"],
                        "recent_calls": r["recent_calls"] or 0,
                        "last_active": r["last_active"],
                    }
                    for r in cur.fetchall()
                }

                cards: List[PortalCapabilityCard] = []
                keyword = (q or "").strip().lower()

                for row in service_rows:
                    svc = _row_to_service(row)
                    # 分类筛选
                    if category and category != "全部" and svc.category != category:
                        continue

                    # 关键词匹配（服务名、业务描述、分类、工具名、工具描述）
                    if keyword:
                        name_match = keyword in svc.name.lower()
                        desc_match = keyword in (svc.description or "").lower()
                        cat_match = keyword in (svc.category or "").lower()
                        tools_match = any(
                            keyword in t_name.lower() or keyword in t_desc.lower()
                            for t_name, t_desc in service_tools.get(svc.id, [])
                        )
                        if not (name_match or desc_match or cat_match or tools_match):
                            continue

                    stat = stats_map.get(svc.id, {"total_calls": 0, "recent_calls": 0, "last_active": None})
                    risk_level = _highest_risk_level(service_risk_lists.get(svc.id, []))
                    user_enabled = svc.id not in disabled_service_ids
                    access_status, effective_enabled = _compute_access_and_effective_status(
                        risk_level=risk_level,
                        user_id=user_id,
                        user_enabled=user_enabled,
                        has_active_grant=(svc.id in granted_service_ids),
                        latest_request_status=latest_request_status.get(svc.id),
                    )

                    ungranted_tools, ungranted_tool_ids, ungranted_tool_count, has_new_tools = _compute_ungranted_tools_info(
                        svc.id,
                        service_tool_meta.get(svc.id, []),
                        user_granted_tool_ids,
                        user_pending_tool_ids,
                        user_id,
                    )

                    cards.append(PortalCapabilityCard(
                        id=svc.id,
                        name=svc.name,
                        description=svc.description,
                        category=svc.category,
                        tools_count=tool_counts.get(svc.id, 0),
                        status=svc.status,
                        auth_mode=svc.auth_mode,
                        auth_label=svc.auth_label,
                        auth_guide=svc.auth_guide,
                        auth_entry_url=svc.auth_entry_url,
                        risk_level=risk_level,
                        access_status=access_status,
                        user_enabled=user_enabled,
                        effective_enabled=effective_enabled,
                        ungranted_tools=ungranted_tools,
                        ungranted_tool_ids=ungranted_tool_ids,
                        ungranted_tool_count=ungranted_tool_count,
                        has_new_tools=has_new_tools,
                        call_count=stat["total_calls"],
                        recent_calls_7d=stat["recent_calls"],
                        last_active_at=stat["last_active"],
                        created_at=svc.created_at,
                    ))

                # 排序逻辑
                if sort_by == "popular":
                    cards.sort(key=lambda c: (c.call_count, c.created_at), reverse=True)
                elif sort_by == "recent_active":
                    cards.sort(key=lambda c: (c.last_active_at or c.created_at.isoformat()), reverse=True)
                elif sort_by == "newest":
                    cards.sort(key=lambda c: c.created_at, reverse=True)
                elif sort_by == "name":
                    cards.sort(key=lambda c: c.name)

                return cards

        return await asyncio.to_thread(_sync_op)

    async def get_portal_capability_detail(
        self,
        service_id: str,
        public_gateway_url: str,
    ) -> Optional[PortalCapabilityDetail]:
        """获取单个能力公开详情（严格脱敏、仅 active）"""
        from datetime import timedelta

        def _sync_op() -> Optional[PortalCapabilityDetail]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM services WHERE id = ?", (service_id,))
                row = cur.fetchone()
                if not row:
                    return None
                svc = _row_to_service(row)
                if svc.status != ServiceStatus.ACTIVE:
                    return None

                # 查询该服务的已注册工具
                cur.execute("SELECT * FROM tools WHERE service_id = ? ORDER BY name ASC", (service_id,))
                tool_rows = cur.fetchall()
                tools: List[PortalToolItem] = []
                for tr in tool_rows:
                    schema = {}
                    try:
                        schema = json.loads(tr["input_schema"])
                    except Exception:
                        pass
                    tools.append(PortalToolItem(
                        id=tr["id"],
                        name=tr["name"],
                        namespace_name=f"{service_id}__{tr['name']}",
                        description=tr["description"] or "",
                        risk_level=ToolRiskLevel(tr["risk_level"]),
                        requires_confirmation=bool(tr["requires_confirmation"]),
                        requires_credentials=bool(tr["requires_credentials"]) if "requires_credentials" in tr.keys() else False,
                        input_schema=schema,
                    ))

                # 真实调用统计与 7 日趋势
                now_shanghai = datetime.now(SHANGHAI_TZ)
                seven_days_ago = (now_shanghai - timedelta(days=7)).isoformat()
                cur.execute("""
                    SELECT COUNT(*) as total_calls,
                           SUM(CASE WHEN datetime(timestamp) >= datetime(?) THEN 1 ELSE 0 END) as recent_calls,
                           MAX(timestamp) as last_active
                    FROM invocation_logs
                    WHERE service_id = ?
                """, (seven_days_ago, service_id))
                stat_row = cur.fetchone()
                total_calls = stat_row["total_calls"] if stat_row else 0
                recent_calls = (stat_row["recent_calls"] or 0) if stat_row else 0
                last_active = stat_row["last_active"] if stat_row else None

                days = [(now_shanghai - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
                start_day = days[0]
                cur.execute("""
                    SELECT substr(datetime(timestamp, '+8 hours'), 1, 10) as log_day,
                           COUNT(*) as day_total,
                           COALESCE(SUM(CASE WHEN LOWER(result_status) = 'success' THEN 1 ELSE 0 END), 0) as day_succ
                    FROM invocation_logs
                    WHERE service_id = ? AND substr(datetime(timestamp, '+8 hours'), 1, 10) >= ?
                    GROUP BY log_day
                """, (service_id, start_day))
                trend_map = {r["log_day"]: (r["day_total"], r["day_succ"]) for r in cur.fetchall()}

                daily_trends = []
                for d in days:
                    tot, succ = trend_map.get(d, (0, 0))
                    daily_trends.append(PortalTrendItem(
                        date=d,
                        calls=tot,
                        success_calls=succ,
                    ))

                # 适用场景/示例问法：若数据库中为空，则自动基于已有工具生成友好提示
                examples = svc.usage_examples
                if not examples and tools:
                    examples = [
                        f"帮我查询 {svc.name} 的相关信息",
                        f"使用 {tools[0].name} 分析业务数据",
                    ]

                quickstart_md = _read_quickstart_markdown(svc.id)

                return PortalCapabilityDetail(
                    id=svc.id,
                    name=svc.name,
                    description=svc.description,
                    category=svc.category,
                    version=svc.version,
                    status=svc.status,
                    created_at=svc.created_at,
                    auth_mode=svc.auth_mode,
                    auth_label=svc.auth_label,
                    auth_guide=svc.auth_guide,
                    auth_entry_url=svc.auth_entry_url,
                    credential_schema=svc.credential_schema,
                    usage_examples=examples,
                    quickstart_markdown=quickstart_md,
                    gateway_url=public_gateway_url,
                    protocol="Streamable HTTP",
                    tools=tools,
                    total_calls=total_calls,
                    recent_calls_7d=recent_calls,
                    daily_trends=daily_trends,
                    last_active_at=last_active,
                )

        return await asyncio.to_thread(_sync_op)

    async def grant_tools(
        self, user_id: str, tool_ids: List[str], granted_by: str = "admin", reason: str = ""
    ) -> List[UserGrant]:
        """批量为指定用户授予工具权限"""
        now = _utc_now_iso()

        def _sync_op() -> List[UserGrant]:
            results: List[UserGrant] = []
            with self._get_connection() as conn:
                cur = conn.cursor()
                for tool_id in tool_ids:
                    grant_id = f"grant_{uuid.uuid4().hex[:12]}"
                    cur.execute("""
                        INSERT INTO user_grants (id, user_id, tool_id, granted_by, granted_at, status, reason)
                        VALUES (?, ?, ?, ?, ?, 'active', ?)
                        ON CONFLICT(user_id, tool_id) DO UPDATE SET
                            granted_by = excluded.granted_by,
                            granted_at = excluded.granted_at,
                            reason = excluded.reason,
                            status = 'active'
                    """, (grant_id, user_id, tool_id, granted_by, now, reason))
                    cur.execute(
                        "SELECT id, granted_at FROM user_grants WHERE user_id = ? AND tool_id = ?",
                        (user_id, tool_id),
                    )
                    saved = cur.fetchone()
                    results.append(UserGrant(
                        id=saved["id"] if saved else grant_id,
                        user_id=user_id,
                        tool_id=tool_id,
                        granted_by=granted_by,
                        granted_at=_parse_iso(saved["granted_at"] if saved else now),
                        status="active",
                    ))
                conn.commit()
            return results

        return await asyncio.to_thread(_sync_op)

    async def list_admin_grants(
        self,
        user_id: Optional[str] = None,
        service_id: Optional[str] = None,
        tool_id: Optional[str] = None,
        keyword: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Tuple[List[AdminGrantItem], int]:
        """管理端分页查询已生效的 user_grants 列表"""
        safe_limit = max(1, min(100, limit))
        safe_offset = max(0, offset)

        def _sync_op() -> Tuple[List[AdminGrantItem], int]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                base_from = (
                    "FROM user_grants g "
                    "LEFT JOIN tools t ON (g.tool_id = t.id OR g.tool_id = (t.service_id || '__' || t.name))"
                )
                where_clauses = ["g.status = 'active'"]
                params: List[Any] = []
                if user_id:
                    where_clauses.append("g.user_id = ?")
                    params.append(user_id)
                if service_id:
                    where_clauses.append("t.service_id = ?")
                    params.append(service_id)
                if tool_id:
                    where_clauses.append("g.tool_id = ?")
                    params.append(tool_id)
                if keyword:
                    kw = f"%{keyword}%"
                    where_clauses.append(
                        "(g.user_id LIKE ? OR g.tool_id LIKE ? OR COALESCE(t.name, '') LIKE ? OR COALESCE(t.service_id, '') LIKE ? OR COALESCE(g.reason, '') LIKE ?)"
                    )
                    params.extend([kw, kw, kw, kw, kw])

                where_sql = " WHERE " + " AND ".join(where_clauses)
                cur.execute(f"SELECT COUNT(*) AS cnt {base_from}{where_sql}", tuple(params))
                total = int(cur.fetchone()["cnt"])

                cur.execute(
                    f"""
                    SELECT g.id, g.user_id, g.tool_id, g.granted_by, g.granted_at,
                           COALESCE(g.reason, '') AS reason,
                           COALESCE(t.service_id, '') AS service_id,
                           COALESCE(t.name, '') AS tool_name
                    {base_from}{where_sql}
                    ORDER BY g.granted_at DESC, g.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    tuple(params + [safe_limit, safe_offset]),
                )
                items: List[AdminGrantItem] = []
                for r in cur.fetchall():
                    svc_id = r["service_id"] or (r["tool_id"].split("__", 1)[0] if "__" in r["tool_id"] else "")
                    t_name = r["tool_name"] or (r["tool_id"].split("__", 1)[1] if "__" in r["tool_id"] else r["tool_id"])
                    items.append(
                        AdminGrantItem(
                            id=r["id"],
                            user_id=r["user_id"],
                            tool_id=r["tool_id"],
                            service_id=svc_id,
                            tool_name=t_name,
                            granted_by=r["granted_by"] or "admin",
                            reason=r["reason"] or "",
                            created_at=_to_utc_z_iso(r["granted_at"]),
                        )
                    )
                return items, total

        return await asyncio.to_thread(_sync_op)

    async def admin_direct_grant(
        self,
        user_id: str,
        tool_ids: Optional[List[str]] = None,
        service_id: Optional[str] = None,
        granted_by: str = "admin",
        reason: str = "",
    ) -> List[AdminGrantItem]:
        """管理员主动直接授权（支持按 tool_ids 或按 service_id 下全部非 L0 工具）"""
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            raise ValueError("user_id cannot be empty")

        def _resolve_target_tools() -> List[str]:
            if tool_ids:
                return [tid.strip() for tid in tool_ids if tid and tid.strip()]
            if service_id:
                with self._get_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT id FROM tools WHERE service_id = ? AND risk_level != 'L0' ORDER BY name",
                        (service_id.strip(),),
                    )
                    return [r["id"] for r in cur.fetchall()]
            raise ValueError("Either tool_ids or service_id must be provided")

        target_tool_ids = await asyncio.to_thread(_resolve_target_tools)
        if not target_tool_ids:
            return []

        await self.grant_tools(clean_uid, target_tool_ids, granted_by=granted_by or "admin", reason=reason or "")
        items, _ = await self.list_admin_grants(user_id=clean_uid, limit=100, offset=0)
        target_set = set(target_tool_ids)
        return [item for item in items if item.tool_id in target_set]

    async def revoke_grant_by_id_or_pair(
        self,
        grant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        tool_id: Optional[str] = None,
    ) -> Optional[Dict[str, str]]:
        """按 grant_id 或 (user_id, tool_id) 撤销授权，返回被撤销记录信息"""
        def _sync_op() -> Optional[Dict[str, str]]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                if grant_id:
                    cur.execute(
                        "SELECT id, user_id, tool_id FROM user_grants WHERE id = ? AND status = 'active'",
                        (grant_id,),
                    )
                elif user_id and tool_id:
                    cur.execute(
                        "SELECT id, user_id, tool_id FROM user_grants WHERE user_id = ? AND tool_id = ? AND status = 'active'",
                        (user_id, tool_id),
                    )
                else:
                    return None
                row = cur.fetchone()
                if not row:
                    return None
                cur.execute("UPDATE user_grants SET status = 'revoked' WHERE id = ?", (row["id"],))
                conn.commit()
                return {"id": row["id"], "user_id": row["user_id"], "tool_id": row["tool_id"]}

        return await asyncio.to_thread(_sync_op)

    async def get_user_permissions_view(self, user_id: str) -> UserPermissionsOverview:
        """按服务分组聚合返回指定员工的完整 MCP 工具权限视图"""
        def _sync_op() -> UserPermissionsOverview:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT id, name, status FROM services ORDER BY id")
                services_rows = cur.fetchall()

                cur.execute("SELECT id, service_id, name, description, risk_level FROM tools ORDER BY service_id, name")
                tool_rows = cur.fetchall()

                cur.execute(
                    "SELECT id, tool_id FROM user_grants WHERE user_id = ? AND status = 'active'",
                    (user_id,),
                )
                grant_map: Dict[str, str] = {r["tool_id"]: r["id"] for r in cur.fetchall()}

                cur.execute(
                    "SELECT tool_ids FROM permission_requests WHERE user_id = ? AND status = 'pending'",
                    (user_id,),
                )
                pending_tool_ids: Set[str] = set()
                for pr in cur.fetchall():
                    try:
                        for tid in json.loads(pr["tool_ids"] or "[]"):
                            pending_tool_ids.add(str(tid))
                    except Exception:
                        pass

                tools_by_service: Dict[str, List[UserToolPermissionItem]] = {}
                for tr in tool_rows:
                    tid = tr["id"]
                    tname = tr["name"]
                    sid = tr["service_id"]
                    ns_name = f"{sid}__{tname}"
                    risk = ToolRiskLevel(tr["risk_level"])

                    grant_id: Optional[str] = None
                    if risk == ToolRiskLevel.L0:
                        perm_status = "auto_l0"
                    elif tid in grant_map:
                        perm_status = "granted"
                        grant_id = grant_map[tid]
                    elif ns_name in grant_map:
                        perm_status = "granted"
                        grant_id = grant_map[ns_name]
                    elif tid in pending_tool_ids or ns_name in pending_tool_ids:
                        perm_status = "pending"
                    else:
                        perm_status = "not_granted"

                    tools_by_service.setdefault(sid, []).append(
                        UserToolPermissionItem(
                            tool_id=tid,
                            tool_name=tname,
                            namespace_name=ns_name,
                            description=tr["description"] or "",
                            risk_level=risk,
                            status=perm_status,
                            grant_id=grant_id,
                        )
                    )

                groups: List[UserServicePermissionsGroup] = []
                for sr in services_rows:
                    sid = sr["id"]
                    groups.append(
                        UserServicePermissionsGroup(
                            service_id=sid,
                            service_name=sr["name"] or sid,
                            service_status=ServiceStatus(sr["status"]),
                            tools=tools_by_service.get(sid, []),
                        )
                    )
                return UserPermissionsOverview(user_id=user_id, services=groups)

        return await asyncio.to_thread(_sync_op)

    async def revoke_tool_grant(self, user_id: str, tool_id: str) -> bool:
        """撤销指定用户的工具权限"""
        def _sync_op() -> bool:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE user_grants SET status = 'revoked' WHERE user_id = ? AND tool_id = ?",
                    (user_id, tool_id),
                )
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_sync_op)

    async def get_user_granted_tool_ids(self, user_id: str) -> List[str]:
        """查询用户当前有效授权的所有 tool_id 列表"""
        def _sync_op() -> List[str]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT tool_id FROM user_grants WHERE user_id = ? AND status = 'active'",
                    (user_id,),
                )
                return [row["tool_id"] for row in cur.fetchall()]

        return await asyncio.to_thread(_sync_op)

    async def create_permission_request(
        self, req: PermissionRequestCreate
    ) -> PermissionRequest:
        """提交新的权限申请单，可同步关联或保存个人业务凭据"""
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        tool_ids_json = json.dumps(req.tool_ids, ensure_ascii=False)

        # 若申请中附带了凭据，先安全保存加密绑定
        has_cred = False
        summary_dict = {}
        if req.credentials:
            binding = await self.save_user_binding(req.user_id, req.service_id, req.credentials)
            has_cred = True
            summary_dict = binding.credential_summary
        else:
            # 检查是否此前已有针对该服务的绑定
            existing_binding = await self.get_user_binding(req.user_id, req.service_id)
            if existing_binding and existing_binding.status == "active":
                has_cred = True
                summary_dict = existing_binding.credential_summary

        summary_json = json.dumps(summary_dict, ensure_ascii=False) if summary_dict else "{}"

        def _sync_op() -> PermissionRequest:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO permission_requests 
                    (id, user_id, user_name, service_id, tool_ids, reason, has_credential_binding, credential_summary, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """, (
                    req_id,
                    req.user_id,
                    req.user_name,
                    req.service_id,
                    tool_ids_json,
                    req.reason,
                    1 if has_cred else 0,
                    summary_json,
                    now,
                ))
                conn.commit()

                # 填充 service_name 与 tool_names
                cur.execute("SELECT name FROM services WHERE id = ?", (req.service_id,))
                svc_row = cur.fetchone()
                svc_name = svc_row["name"] if svc_row else req.service_id

                tool_map = {}
                if req.tool_ids:
                    placeholders = ",".join(["?"] * len(req.tool_ids))
                    cur.execute(f"SELECT id, name FROM tools WHERE id IN ({placeholders})", req.tool_ids)
                    tool_map = {r["id"]: r["name"] for r in cur.fetchall()}

                return PermissionRequest(
                    id=req_id,
                    user_id=req.user_id,
                    user_name=req.user_name,
                    service_id=req.service_id,
                    service_name=svc_name,
                    tool_ids=req.tool_ids,
                    tool_names=[tool_map.get(tid, tid) for tid in req.tool_ids],
                    reason=req.reason,
                    has_credential_binding=has_cred,
                    credential_summary=summary_dict if summary_dict else None,
                    status=PermissionRequestStatus.PENDING,
                    created_at=_parse_iso(now),
                )

        return await asyncio.to_thread(_sync_op)

    async def list_permission_requests(
        self,
        user_id: Optional[str] = None,
        status: Optional[PermissionRequestStatus] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[PermissionRequest]:
        """查询权限申请单列表（支持按申请人、状态筛选与可选分页）"""
        def _sync_op() -> List[PermissionRequest]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                query = "SELECT * FROM permission_requests WHERE 1=1"
                params: List[Any] = []
                if user_id:
                    query += " AND user_id = ?"
                    params.append(user_id)
                if status:
                    query += " AND status = ?"
                    params.append(status.value if isinstance(status, PermissionRequestStatus) else str(status))
                query += " ORDER BY created_at DESC"
                if limit is not None:
                    query += " LIMIT ? OFFSET ?"
                    params.extend([max(1, min(500, limit)), max(0, offset)])
                cur.execute(query, params)
                rows = cur.fetchall()

                # 批量获取服务名映射与工具名映射
                cur.execute("SELECT id, name FROM services")
                svc_map = {r["id"]: r["name"] for r in cur.fetchall()}
                cur.execute("SELECT id, name FROM tools")
                tool_map = {r["id"]: r["name"] for r in cur.fetchall()}

                res = []
                for r in rows:
                    res.append(_row_to_permission_request(
                        r,
                        tool_map=tool_map,
                        service_name=svc_map.get(r["service_id"], r["service_id"])
                    ))
                return res

        return await asyncio.to_thread(_sync_op)

    async def review_permission_request(
        self, request_id: str, review: PermissionRequestReview
    ) -> Optional[PermissionRequest]:
        """审批权限申请单：仅待审状态可审批，事务内原子更新状态并写入 user_grants"""
        now = _utc_now_iso()

        def _sync_op() -> Optional[PermissionRequest]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM permission_requests WHERE id = ?", (request_id,))
                row = cur.fetchone()
                if not row:
                    return None

                current_status = row["status"]
                if current_status != PermissionRequestStatus.PENDING.value:
                    raise ValueError(
                        f"Permission request '{request_id}' has already been reviewed (current status: '{current_status}')"
                    )

                status_val = review.status.value if isinstance(review.status, PermissionRequestStatus) else str(review.status)
                cur.execute("""
                    UPDATE permission_requests
                    SET status = ?, reviewed_by = ?, reviewed_at = ?, comment = ?
                    WHERE id = ? AND status = 'pending'
                """, (status_val, review.reviewer, now, review.comment, request_id))
                if cur.rowcount == 0:
                    raise ValueError(f"Concurrent review conflict: request '{request_id}' status changed concurrently.")

                # 若审核通过，同一事务内自动写入 user_grants 授权
                if status_val == PermissionRequestStatus.APPROVED.value:
                    user_id = row["user_id"]
                    req_reason = row["reason"] or ""
                    try:
                        tool_ids = json.loads(row["tool_ids"])
                    except Exception:
                        tool_ids = []
                    for tool_id in tool_ids:
                        grant_id = f"grant_{uuid.uuid4().hex[:12]}"
                        cur.execute("""
                            INSERT INTO user_grants (id, user_id, tool_id, granted_by, granted_at, status, reason)
                            VALUES (?, ?, ?, ?, ?, 'active', ?)
                            ON CONFLICT(user_id, tool_id) DO UPDATE SET
                                granted_by = excluded.granted_by,
                                granted_at = excluded.granted_at,
                                reason = excluded.reason,
                                status = 'active'
                        """, (grant_id, user_id, tool_id, review.reviewer, now, req_reason))

                conn.commit()

                # 返回更新后的记录
                cur.execute("SELECT * FROM permission_requests WHERE id = ?", (request_id,))
                updated_row = cur.fetchone()
                cur.execute("SELECT name FROM services WHERE id = ?", (updated_row["service_id"],))
                svc_row = cur.fetchone()
                svc_name = svc_row["name"] if svc_row else updated_row["service_id"]

                cur.execute("SELECT id, name FROM tools")
                tool_map = {r["id"]: r["name"] for r in cur.fetchall()}

                return _row_to_permission_request(
                    updated_row,
                    tool_map=tool_map,
                    service_name=svc_name
                )

        return await asyncio.to_thread(_sync_op)

    # --- 个人业务凭据管理 (User Credential Bindings) ---

    async def save_user_binding(
        self,
        user_id: str,
        service_id: str,
        credentials: Dict[str, Any],
        credential_schema: Optional[ServiceCredentialSchema] = None,
    ) -> UserServiceBinding:
        """加密保存或更新用户的特定服务业务凭据绑定（状态重置为 active，验证状态为 saved）"""
        from src.governance.crypto import decrypt_credentials, encrypt_credentials, generate_credential_summary

        now = _utc_now_iso()

        def _sync_op() -> UserServiceBinding:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, credential_version, encrypted_credentials FROM user_service_bindings WHERE user_id = ? AND service_id = ?",
                    (user_id, service_id),
                )
                row = cur.fetchone()

                merged_credentials = dict(credentials or {})
                if row and row["encrypted_credentials"]:
                    try:
                        existing_plain = decrypt_credentials(row["encrypted_credentials"])
                        for k, v in existing_plain.items():
                            if k not in merged_credentials or merged_credentials[k] in ("", None):
                                merged_credentials[k] = v
                    except Exception:
                        pass

                encrypted_data = encrypt_credentials(merged_credentials)
                summary_data = generate_credential_summary(merged_credentials)
                summary_json = json.dumps(summary_data, ensure_ascii=False)

                if row:
                    binding_id = row["id"]
                    new_version = row["credential_version"] + 1
                    cur.execute("""
                        UPDATE user_service_bindings
                        SET encrypted_credentials = ?, credential_summary = ?, credential_version = ?,
                            status = 'active', validation_status = 'saved', updated_at = ?
                        WHERE id = ?
                    """, (encrypted_data, summary_json, new_version, now, binding_id))
                else:
                    binding_id = f"usb_{uuid.uuid4().hex[:12]}"
                    new_version = 1
                    cur.execute("""
                        INSERT INTO user_service_bindings (id, user_id, service_id, encrypted_credentials, credential_summary, credential_version, status, validation_status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 'active', 'saved', ?, ?)
                    """, (binding_id, user_id, service_id, encrypted_data, summary_json, new_version, now, now))
                conn.commit()

                return UserServiceBinding(
                    id=binding_id,
                    user_id=user_id,
                    service_id=service_id,
                    credential_summary=summary_data,
                    credential_version=new_version,
                    status="active",
                    validation_status="saved",
                    created_at=_parse_iso(now),
                    updated_at=_parse_iso(now),
                )

        return await asyncio.to_thread(_sync_op)

    async def get_user_binding(
        self, user_id: str, service_id: str
    ) -> Optional[UserServiceBinding]:
        """获取用户针对某服务的脱敏凭据绑定信息（绝对不包含密码）"""
        def _sync_op() -> Optional[UserServiceBinding]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT * FROM user_service_bindings WHERE user_id = ? AND service_id = ?",
                    (user_id, service_id),
                )
                row = cur.fetchone()
                if not row:
                    return None
                summary = {}
                try:
                    summary = json.loads(row["credential_summary"])
                except Exception:
                    pass
                keys = set(row.keys())
                return UserServiceBinding(
                    id=row["id"],
                    user_id=row["user_id"],
                    service_id=row["service_id"],
                    credential_summary=summary,
                    credential_version=row["credential_version"],
                    status=row["status"],
                    validation_status=row["validation_status"] if "validation_status" in keys and row["validation_status"] else ("unbound" if row["status"] == "unbound" else ("invalid" if row["status"] == "invalid" else "saved")),
                    created_at=_parse_iso(row["created_at"]),
                    updated_at=_parse_iso(row["updated_at"]),
                )

        return await asyncio.to_thread(_sync_op)

    async def get_decrypted_credentials(
        self, user_id: str, service_id: str
    ) -> Optional[Tuple[Dict[str, Any], int]]:
        """在受保护的服务端调用上下文解密凭据，返回 (credentials_dict, credential_version)"""
        from src.governance.crypto import decrypt_credentials

        def _sync_op() -> Optional[Tuple[Dict[str, Any], int]]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT encrypted_credentials, credential_version, status FROM user_service_bindings WHERE user_id = ? AND service_id = ?",
                    (user_id, service_id),
                )
                row = cur.fetchone()
                if not row or row["status"] != "active":
                    return None
                plain = decrypt_credentials(row["encrypted_credentials"])
                return plain, row["credential_version"]

        return await asyncio.to_thread(_sync_op)

    async def unbind_user_service(self, user_id: str, service_id: str) -> bool:
        """解绑凭据：置状态为 unbound 并递增版本号，使下游会话立即失效"""
        now = _utc_now_iso()

        def _sync_op() -> bool:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    UPDATE user_service_bindings
                    SET status = 'unbound', validation_status = 'unbound', credential_version = credential_version + 1, updated_at = ?
                    WHERE user_id = ? AND service_id = ?
                """, (now, user_id, service_id))
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_sync_op)

    async def update_binding_status(
        self, user_id: str, service_id: str, status: str, validation_status: Optional[str] = None
    ) -> bool:
        """更新凭据绑定状态与验证状态（如 verified / invalid）"""
        now = _utc_now_iso()
        val_status = validation_status or status

        def _sync_op() -> bool:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    UPDATE user_service_bindings
                    SET status = ?, validation_status = ?, updated_at = ?
                    WHERE user_id = ? AND service_id = ?
                """, (status, val_status, now, user_id, service_id))
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_sync_op)

    async def list_user_bindings(self, user_id: str) -> List[UserServiceBinding]:
        """查询用户当前所有的个人业务凭据绑定列表（脱敏）"""
        def _sync_op() -> List[UserServiceBinding]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT * FROM user_service_bindings WHERE user_id = ? ORDER BY updated_at DESC",
                    (user_id,),
                )
                rows = cur.fetchall()
                results = []
                for r in rows:
                    summary = {}
                    try:
                        summary = json.loads(r["credential_summary"])
                    except Exception:
                        pass
                    keys = set(r.keys())
                    results.append(
                        UserServiceBinding(
                            id=r["id"],
                            user_id=r["user_id"],
                            service_id=r["service_id"],
                            credential_summary=summary,
                            credential_version=r["credential_version"],
                            status=r["status"],
                            validation_status=r["validation_status"] if "validation_status" in keys and r["validation_status"] else "saved",
                            created_at=_parse_iso(r["created_at"]),
                            updated_at=_parse_iso(r["updated_at"]),
                        )
                    )
                return results

        return await asyncio.to_thread(_sync_op)

    async def get_user_mcp_summary(self, user_id: str) -> List[Dict[str, Any]]:
        """获取用户'我添加的 MCP'综合状态视图 (ADR-011)

        聚合用户已获批工具、待审批工具、服务声明、当前个人凭据验证状态（已保存/已验证/登录失效/已解绑）与下游可达性
        """
        def _sync_op() -> List[Dict[str, Any]]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                # 1. 查询该用户的所有有效授权工具
                cur.execute("SELECT tool_id FROM user_grants WHERE user_id = ? AND status = 'active'", (user_id,))
                granted_tool_ids = {r["tool_id"] for r in cur.fetchall()}

                # 2. 查询该用户的所有待审批申请
                cur.execute(
                    "SELECT service_id, tool_ids FROM permission_requests WHERE user_id = ? AND status = 'pending'",
                    (user_id,),
                )
                pending_reqs = cur.fetchall()
                pending_tool_map: Dict[str, List[str]] = {}
                for pr in pending_reqs:
                    sid = pr["service_id"]
                    try:
                        tids = json.loads(pr["tool_ids"])
                    except Exception:
                        tids = []
                    pending_tool_map.setdefault(sid, []).extend(tids)

                # 3. 查询该用户的凭据绑定
                cur.execute("SELECT * FROM user_service_bindings WHERE user_id = ?", (user_id,))
                binding_rows = cur.fetchall()
                binding_map: Dict[str, sqlite3.Row] = {r["service_id"]: r for r in binding_rows}

                # 4. 统计涉及的所有服务 ID（含全员自动放行的 active L0 服务）
                cur.execute("SELECT id, service_id, name, requires_credentials, risk_level FROM tools")
                all_tools_map = {}
                service_risk_lists: Dict[str, List[str]] = {}
                service_tool_meta: Dict[str, List[Tuple[str, str, str]]] = {}
                for r in cur.fetchall():
                    tid = r["id"]
                    sid = r["service_id"]
                    all_tools_map[tid] = (
                        sid,
                        r["name"],
                        bool(r["requires_credentials"]) if "requires_credentials" in r.keys() else False,
                    )
                    service_risk_lists.setdefault(sid, []).append(r["risk_level"] or "L0")
                    service_tool_meta.setdefault(sid, []).append((tid, r["name"], r["risk_level"] or "L0"))

                cur.execute("SELECT id FROM services WHERE status = 'active'")
                active_l0_service_ids = {
                    r["id"]
                    for r in cur.fetchall()
                    if _highest_risk_level(service_risk_lists.get(r["id"], [])) == ToolRiskLevel.L0
                }

                service_ids = set(binding_map.keys()) | set(pending_tool_map.keys()) | active_l0_service_ids
                for gtid in granted_tool_ids:
                    if gtid in all_tools_map:
                        service_ids.add(all_tools_map[gtid][0])

                if not service_ids:
                    return []

                placeholders = ",".join(["?"] * len(service_ids))
                cur.execute(f"SELECT * FROM services WHERE id IN ({placeholders})", list(service_ids))
                service_rows = cur.fetchall()

                disabled_service_ids, granted_service_ids, latest_request_status = _load_user_access_context(
                    cur, user_id
                )

                items = []
                for s_row in service_rows:
                    sid = s_row["id"]
                    svc = _row_to_service(s_row)
                    binding_row = binding_map.get(sid)

                    # 计算该用户在该服务下已获批/待审批的工具
                    approved_ids = [
                        gtid
                        for gtid in granted_tool_ids
                        if gtid in all_tools_map and all_tools_map[gtid][0] == sid
                    ]
                    if _highest_risk_level(service_risk_lists.get(sid, [])) == ToolRiskLevel.L0:
                        for tid, (t_sid, _t_name, _req_cred) in all_tools_map.items():
                            if t_sid == sid and tid not in approved_ids:
                                approved_ids.append(tid)
                    pending_ids = [
                        ptid
                        for ptid in pending_tool_map.get(sid, [])
                        if ptid in all_tools_map and all_tools_map[ptid][0] == sid
                    ]
                    approved = [all_tools_map[gtid][1] for gtid in approved_ids]
                    pending = [all_tools_map[ptid][1] for ptid in pending_ids]

                    # 凭据要求落实到具体工具：仅当用户涉及的工具中有需凭据工具或用户已有绑定记录时，才判定需要凭据
                    any_user_tool_requires_cred = any(
                        all_tools_map[tid][2] for tid in (approved_ids + pending_ids)
                    )
                    requires_cred = bool(svc.credential_schema and svc.credential_schema.enabled) and (
                        any_user_tool_requires_cred or binding_row is not None
                    )
                    # 计算凭据状态: not_required / missing / unbound / invalid / saved / verified
                    if not requires_cred:
                        cred_status = "not_required"
                        cred_summary = {}
                        version = 0
                        up_at = None
                    elif not binding_row:
                        cred_status = "missing"
                        cred_summary = {}
                        version = 0
                        up_at = None
                    else:
                        b_keys = set(binding_row.keys())
                        b_status = binding_row["status"]
                        b_val = binding_row["validation_status"] if "validation_status" in b_keys and binding_row["validation_status"] else "saved"
                        if b_status == "unbound":
                            cred_status = "unbound"
                        elif b_status == "invalid" or b_val == "invalid":
                            cred_status = "invalid"
                        elif b_val == "verified":
                            cred_status = "verified"
                        else:
                            cred_status = "saved"
                        try:
                            cred_summary = json.loads(binding_row["credential_summary"])
                        except Exception:
                            cred_summary = {}
                        if isinstance(cred_summary, dict):
                            display_label = ""
                            display_value = ""
                            if svc.credential_schema and svc.credential_schema.fields:
                                for field in svc.credential_schema.fields:
                                    if not field.secret:
                                        val = cred_summary.get(field.field_name)
                                        if val not in (None, ""):
                                            display_label = field.label
                                            display_value = str(val)
                                            break
                            if not display_value and cred_summary.get("username"):
                                display_label = "业务账号"
                                display_value = str(cred_summary["username"])
                            if display_label and display_value:
                                cred_summary["display_label"] = display_label
                                cred_summary["display_value"] = display_value
                        version = binding_row["credential_version"]
                        up_at = _to_utc_z_iso(binding_row["updated_at"])

                    downstream_avail = "unavailable" if svc.status != ServiceStatus.ACTIVE else (svc.downstream_status or "available")
                    risk_level = _highest_risk_level(service_risk_lists.get(sid, []))
                    user_enabled = sid not in disabled_service_ids
                    access_status, effective_enabled = _compute_access_and_effective_status(
                        risk_level=risk_level,
                        user_id=user_id,
                        user_enabled=user_enabled,
                        has_active_grant=(sid in granted_service_ids),
                        latest_request_status=latest_request_status.get(sid),
                    )

                    ungranted_tools, ungranted_tool_ids, ungranted_tool_count, has_new_tools = _compute_ungranted_tools_info(
                        sid,
                        service_tool_meta.get(sid, []),
                        granted_tool_ids,
                        set(pending_tool_map.get(sid, [])),
                        user_id,
                    )

                    items.append({
                        "service_id": sid,
                        "service_name": svc.name,
                        "category": svc.category,
                        "endpoint_url": svc.endpoint_url,
                        "requires_credentials": requires_cred,
                        "credential_status": cred_status,
                        "service_status": svc.status.value,
                        "downstream_status": downstream_avail,
                        "downstream_error": svc.downstream_error,
                        "credential_summary": cred_summary,
                        "credential_version": version,
                        "approved_tools": approved,
                        "pending_tools": pending,
                        "ungranted_tools": ungranted_tools,
                        "ungranted_tool_ids": ungranted_tool_ids,
                        "ungranted_tool_count": ungranted_tool_count,
                        "has_new_tools": has_new_tools,
                        "risk_level": risk_level,
                        "access_status": access_status,
                        "user_enabled": user_enabled,
                        "effective_enabled": effective_enabled,
                        "updated_at": up_at,
                    })

                return items

        return await asyncio.to_thread(_sync_op)

    async def set_user_revocation(
        self,
        emp_no: str,
        is_active: bool,
        revoked_before: Optional[int] = None,
        reason: str = "",
    ) -> Dict[str, Any]:
        """写入或更新员工 JWT / ide-client Token 吊销与停用水位线"""
        now = _utc_now_iso()

        def _sync_op() -> Dict[str, Any]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT emp_no, is_active, revoked_before FROM user_revocations WHERE emp_no = ?",
                    (emp_no,),
                )
                existing = cur.fetchone()
                old_cutoff = int(existing["revoked_before"] or 0) if existing else 0
                if revoked_before is None:
                    new_cutoff = old_cutoff
                else:
                    new_cutoff = max(old_cutoff, int(revoked_before))

                active_int = 1 if is_active else 0
                if existing:
                    cur.execute(
                        """
                        UPDATE user_revocations
                        SET is_active = ?, revoked_before = ?, reason = ?, updated_at = ?
                        WHERE emp_no = ?
                        """,
                        (active_int, new_cutoff, reason, now, emp_no),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO user_revocations (emp_no, is_active, revoked_before, reason, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (emp_no, active_int, new_cutoff, reason, now),
                    )
                conn.commit()
                return {
                    "emp_no": emp_no,
                    "is_active": bool(active_int),
                    "revoked_before": new_cutoff,
                    "reason": reason,
                    "updated_at": now,
                }

        return await asyncio.to_thread(_sync_op)

    async def get_user_revocation(self, emp_no: str) -> Optional[Dict[str, Any]]:
        """查询员工本地吊销水位线记录"""
        def _sync_op() -> Optional[Dict[str, Any]]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT emp_no, is_active, revoked_before, reason, updated_at FROM user_revocations WHERE emp_no = ?",
                    (emp_no,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                return {
                    "emp_no": row["emp_no"],
                    "is_active": bool(row["is_active"]),
                    "revoked_before": int(row["revoked_before"] or 0),
                    "reason": row["reason"] or "",
                    "updated_at": _to_utc_z_iso(row["updated_at"]),
                }

        return await asyncio.to_thread(_sync_op)

    async def is_token_revoked(self, emp_no: str, token_iat: int) -> bool:
        """检查用户是否被停用或 Token 签发时间早于吊销水位线"""
        if not emp_no or emp_no.lower() == "guest":
            return False
        rec = await self.get_user_revocation(emp_no)
        if not rec:
            return False
        if not rec["is_active"]:
            return True
        if rec["revoked_before"] > 0 and int(token_iat or 0) <= rec["revoked_before"]:
            return True
        return False

    async def get_user_disabled_service_ids(self, user_id: str) -> Set[str]:
        """获取当前用户在个人装配开关中显式关闭的服务 ID 集合（无记录默认开启）"""
        if not user_id or user_id.lower() == "guest":
            return set()

        def _sync_op() -> Set[str]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT service_id FROM user_enabled_services WHERE user_id = ? AND enabled = 0",
                    (user_id,),
                )
                return {r["service_id"] for r in cur.fetchall()}

        return await asyncio.to_thread(_sync_op)

    async def get_user_service_access_status(
        self,
        user_id: str,
        service_id: str,
    ) -> Tuple[ToolRiskLevel, str, bool, bool]:
        """获取指定用户对某服务的风险等级、授权态、个人开关态与最终生效态"""
        def _sync_op() -> Tuple[ToolRiskLevel, str, bool, bool]:
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT risk_level FROM tools WHERE service_id = ?", (service_id,))
                risk_level = _highest_risk_level([r["risk_level"] or "L0" for r in cur.fetchall()])
                disabled_ids, granted_ids, latest_reqs = _load_user_access_context(cur, user_id)
                user_enabled = service_id not in disabled_ids
                access_status, effective_enabled = _compute_access_and_effective_status(
                    risk_level=risk_level,
                    user_id=user_id,
                    user_enabled=user_enabled,
                    has_active_grant=(service_id in granted_ids),
                    latest_request_status=latest_reqs.get(service_id),
                )
                return risk_level, access_status, user_enabled, effective_enabled

        return await asyncio.to_thread(_sync_op)

    async def set_user_service_enabled(
        self,
        user_id: str,
        service_id: str,
        enabled: bool,
    ) -> Dict[str, Any]:
        """更新当前用户对指定 MCP 服务的个人装配开关"""
        now = _utc_now_iso()
        enabled_int = 1 if enabled else 0

        def _sync_op() -> Dict[str, Any]:
            with self._get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO user_enabled_services (user_id, service_id, enabled, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, service_id)
                    DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at
                    """,
                    (user_id, service_id, enabled_int, now),
                )
                conn.commit()
                return {
                    "user_id": user_id,
                    "service_id": service_id,
                    "enabled": bool(enabled),
                    "updated_at": now,
                }

        return await asyncio.to_thread(_sync_op)
