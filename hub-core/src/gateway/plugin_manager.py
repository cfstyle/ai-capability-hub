"""MCP 插件生命周期与自主发布管理器 (Plugin Manager)

提供业务 MCP 插件包的校验、解压、进程/容器部署、存活探测与动态挂载全生命周期管理。
支持双模式自适应：
1. Docker 容器模式：若检测到 Docker 守护进程，则自动启动微服务容器加入 hub-internal 网络。
2. 进程托管模式：开发与无 Docker 环境下，自适应分配可用端口拉起子进程，并持久化 PID 监控。
"""

from __future__ import annotations

import asyncio
import importlib.metadata as importlib_metadata
import io
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import httpx
from pydantic import TypeAdapter, ValidationError

from src.registry.models import EnvFieldSchema, validate_env_schema

logger = logging.getLogger(__name__)

SERVICE_ID_REGEX = re.compile(r"^[a-z][a-z0-9_-]{1,62}$")
_ENV_SCHEMA_ADAPTER = TypeAdapter(List[EnvFieldSchema])
STARTUP_TIMEOUT_SECONDS = 30
_REQ_NAME_SPLIT_RE = re.compile(r"[\s\[<>=!~@;]")
_PEP503_RE = re.compile(r"[-_.]+")
_STARTUP_LOG_BUFFER_BYTES = 2048
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api_key|apikey|credential|credentials|authorization)\b(\s*[:=]\s*)([^\s,;\"']+)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]+")


class PluginValidationError(Exception):
    """插件包校验异常"""
    pass


class PluginManager:
    """管理 MCP 插件包的解压、自测、部署与生命周期"""

    def __init__(self, services_dir: Optional[Path] = None) -> None:
        if services_dir:
            self.services_dir = Path(services_dir)
        elif os.getenv("SERVICES_DIR"):
            self.services_dir = Path(os.getenv("SERVICES_DIR"))
        else:
            # 容器与本机环境自适应探测
            app_services = Path("/app/services")
            if app_services.exists():
                self.services_dir = app_services
            else:
                self.services_dir = Path(__file__).resolve().parent.parent.parent.parent / "services"

        self.services_dir.mkdir(parents=True, exist_ok=True)
        self.shared_packages_dir = Path(os.getenv("HUB_SHARED_PACKAGES_DIR", "/shared-packages"))
        self.public_wheels_dir = Path(os.getenv("HUB_WHEELS_DIR", "/wheels"))
        self._running_processes: Dict[str, subprocess.Popen] = {}
        self._service_locks: Dict[str, asyncio.Lock] = {}
        self._reserved_ports: set[int] = set()

    def service_lock(self, service_id: str) -> asyncio.Lock:
        return self._service_locks.setdefault(service_id, asyncio.Lock())

    def service_directory(self, service_id: str) -> Path:
        if not SERVICE_ID_REGEX.fullmatch(service_id):
            raise PluginValidationError("插件服务 ID 不合规")
        directory = self.services_dir.resolve() / service_id
        if directory.is_symlink() or directory.resolve() != directory:
            raise PluginValidationError("插件目录无效")
        return directory

    @staticmethod
    def parse_env_schema(manifest: Dict[str, Any]) -> List[EnvFieldSchema]:
        try:
            return validate_env_schema(_ENV_SCHEMA_ADAPTER.validate_python(manifest.get("env_schema", [])))
        except (ValidationError, ValueError):
            raise PluginValidationError("env_schema 无效，请检查变量名、保留项、重复声明和默认值") from None

    @staticmethod
    def is_docker_available() -> bool:
        """检测宿主机 Docker 守护进程是否正常连通"""
        if not shutil.which("docker"):
            return False
        try:
            res = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _port_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    def find_available_port(self, start_port: int = 8085, max_attempts: int = 50) -> int:
        """寻找一个本地未占用的端口"""
        for port in range(start_port, start_port + max_attempts):
            if port not in self._reserved_ports and self._port_available(port):
                return port
        raise RuntimeError(f"在 {start_port}~{start_port + max_attempts} 范围内未找到可用端口")

    def inspect_plugin_zip(self, zip_bytes: bytes) -> Dict[str, Any]:
        """安全预检 ZIP 压缩包，提取并校验 manifest.json 与 server.py"""
        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                file_list = zf.namelist()

                # 1. 过滤与安全检查（防路径遍历）
                for name in file_list:
                    if name.startswith("/") or ".." in name or name.startswith("\\") or ":" in name:
                        raise PluginValidationError(f"压缩包包含非法文件路径: {name}")

                # 2. 定位 manifest.json 与 server.py（允许包含单层包装目录）
                manifest_file = None
                server_file = None
                prefix = ""

                for name in file_list:
                    parts = [p for p in name.replace("\\", "/").split("/") if p]
                    if len(parts) == 1:
                        if parts[0] == "manifest.json":
                            manifest_file = name
                        elif parts[0] == "server.py":
                            server_file = name
                    elif len(parts) == 2:
                        # 兼容 zip 内部有单层主目录的情况 (如 python-mcp-demo/manifest.json)
                        if parts[1] == "manifest.json":
                            manifest_file = name
                            prefix = parts[0] + "/"
                        elif parts[1] == "server.py":
                            server_file = name

                if not manifest_file:
                    raise PluginValidationError("压缩包内缺少必须的契约文件: manifest.json")
                if not server_file:
                    raise PluginValidationError("压缩包内缺少核心入口文件: server.py")

                if server_file.replace("\\", "/") != f"{prefix}server.py":
                    raise PluginValidationError("manifest.json 与 server.py 必须位于同一目录")
                normalized_files = {
                    name.replace("\\", "/") for name in file_list if not name.endswith("/")
                }
                has_quickstart = f"{prefix}QUICKSTART.md" in normalized_files
                req_key = f"{prefix}requirements.txt"
                requirements_bytes = zf.read(req_key) if req_key in normalized_files else None
                zip_wheels = sorted(
                    Path(norm).name
                    for norm in normalized_files
                    if norm.startswith(f"{prefix}wheels/") and norm.lower().endswith(".whl")
                )
                py_sources: Dict[str, str] = {}
                for name in file_list:
                    norm = name.replace("\\", "/")
                    if norm.endswith("/") or not norm.endswith(".py"):
                        continue
                    rel = norm[len(prefix):] if (prefix and norm.startswith(prefix)) else norm
                    if rel.startswith("tests/") or "/tests/" in rel:
                        continue
                    try:
                        py_sources[rel] = zf.read(name).decode("utf-8", errors="ignore")
                    except Exception:
                        pass
                return self._inspect_plugin_files(
                    zf.read(manifest_file), zf.read(server_file), prefix,
                    len(normalized_files),
                    has_quickstart=has_quickstart,
                    py_sources=py_sources,
                    requirements_bytes=requirements_bytes,
                    zip_wheels=zip_wheels,
                )
        except zipfile.BadZipFile:
            raise PluginValidationError("无效的 ZIP 压缩文件格式")

    @staticmethod
    def _validate_fastmcp_header_contract(
        manifest: Dict[str, Any],
        server_source: str,
        py_sources: Dict[str, str],
        warnings: List[str],
    ) -> None:
        """静态门禁：通过 AST 扫描全部源码，严禁混用 mcp.server.* 并校验凭据头读取实现。"""
        import ast

        all_sources = {"server.py": server_source, **py_sources}
        forbidden_prefixes = ("mcp.server.fastmcp", "mcp.server.mcpserver")
        for filename, src in all_sources.items():
            try:
                tree = ast.parse(src, filename=filename)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    mod = node.module.strip()
                    if any(mod == p or mod.startswith(f"{p}.") for p in forbidden_prefixes):
                        raise PluginValidationError(
                            f"检测到违规导入（{filename}）：严禁引入 {mod}。"
                            "共享底座同时装有 fastmcp 与官方 mcp，混用会导致请求上下文隔离与请求头丢失。"
                            "请唯一使用 'from fastmcp import FastMCP' 并通过 fastmcp.server.dependencies.get_http_request().headers 读取请求头。"
                        )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = (alias.name or "").strip()
                        if any(mod == p or mod.startswith(f"{p}.") for p in forbidden_prefixes):
                            raise PluginValidationError(
                                f"检测到违规导入（{filename}）：严禁引入 {mod}。"
                                "请唯一使用 'from fastmcp import FastMCP'。"
                            )

        tools = manifest.get("tools") or []
        has_cred_tool = any(isinstance(t, dict) and bool(t.get("requires_credentials")) for t in tools)
        if has_cred_tool:
            reads_cred_header = any(
                "x-hub-user-credentials" in src.lower() for src in all_sources.values()
            )
            if not reads_cred_header:
                raise PluginValidationError(
                    "manifest.json 声明了 requires_credentials=true 的工具，但源码中未检测到读取 "
                    "X-Hub-User-Credentials 请求头的实现。请按规范通过 get_http_request().headers 读取个人凭据。"
                )

        uses_bare_get_headers = any(
            "get_http_headers()" in src and "get_http_request" not in src and "include_all=True" not in src
            for src in all_sources.values()
        )
        if uses_bare_get_headers:
            warnings.append(
                "检测到裸调用 get_http_headers()，建议改用 fastmcp.server.dependencies.get_http_request().headers"
                "（或 get_http_headers(include_all=True)），避免网关自定义请求头被过滤"
            )

    @staticmethod
    def _normalize_pkg_name(name: str) -> str:
        return _PEP503_RE.sub("-", name.strip()).lower()

    @classmethod
    def _parse_requirements_specs(cls, req_text: str) -> List[Tuple[str, str]]:
        """解析 requirements.txt，返回去重后的 [(原始声明, 规范化包名), ...]。"""
        parsed: List[Tuple[str, str]] = []
        seen: Set[str] = set()
        for raw in req_text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if " #" in line:
                line = line.split(" #", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            no_marker = line.split(";", 1)[0].strip()
            if not no_marker:
                continue
            pkg = _REQ_NAME_SPLIT_RE.split(no_marker, maxsplit=1)[0].strip()
            norm = cls._normalize_pkg_name(pkg) if pkg else ""
            if norm and norm not in seen:
                seen.add(norm)
                parsed.append((line, norm))
        return parsed

    def _installed_packages(self) -> Set[str]:
        """结合 importlib.metadata 与 /shared-packages 检测运行环境已安装 Python 包。"""
        search_paths: List[str] = []
        seen_paths: Set[str] = set()
        candidates: List[str] = [p for p in sys.path if p]
        if self.shared_packages_dir.is_dir():
            candidates.append(str(self.shared_packages_dir))
        for item in candidates:
            if item not in seen_paths:
                seen_paths.add(item)
                search_paths.append(item)

        installed: Set[str] = set()
        try:
            for dist in importlib_metadata.distributions(path=search_paths):
                name = dist.metadata.get("Name") if dist.metadata else None
                if not name:
                    name = getattr(dist, "name", None)
                if isinstance(name, str) and name.strip():
                    installed.add(self._normalize_pkg_name(name))
        except Exception as exc:
            logger.warning("Failed to scan installed distributions: %s", exc)
        return installed

    @classmethod
    def _wheel_packages(cls, wheel_names: Iterable[str]) -> Set[str]:
        pkgs: Set[str] = set()
        for whl in wheel_names:
            stem = Path(whl).name
            if "-" in stem and stem.lower().endswith(".whl"):
                pkgs.add(cls._normalize_pkg_name(stem.split("-", 1)[0]))
        return pkgs

    @staticmethod
    def _redact_secrets(text: str, env_values: Optional[Dict[str, str]]) -> str:
        redacted = text
        if env_values:
            secret_vals = sorted(
                {str(v) for v in env_values.values() if isinstance(v, str) and len(v) >= 2},
                key=len,
                reverse=True,
            )
            for val in secret_vals:
                redacted = redacted.replace(val, "***")
        redacted = _BEARER_RE.sub("Bearer ***", redacted)
        redacted = _SECRET_KV_RE.sub(r"\1\2***", redacted)
        return redacted

    def _install_offline_dependencies(
        self,
        staging_dir: Path,
        parsed_reqs: List[Tuple[str, str]],
        installed: Set[str],
    ) -> None:
        """将底座外额外依赖离线安装到插件私有 <service_dir>/.deps 目录。"""
        extra_reqs = [(raw, norm) for raw, norm in parsed_reqs if norm not in installed]
        if not extra_reqs:
            return

        staging_wheels_dir = staging_dir / "wheels"
        bundled_whls = sorted(staging_wheels_dir.glob("*.whl")) if staging_wheels_dir.is_dir() else []
        bundled_pkgs = self._wheel_packages(p.name for p in bundled_whls)
        public_whls = sorted(self.public_wheels_dir.glob("*.whl")) if self.public_wheels_dir.is_dir() else []
        public_pkgs = self._wheel_packages(p.name for p in public_whls)

        missing = [norm for _, norm in extra_reqs if norm not in bundled_pkgs and norm not in public_pkgs]
        if missing:
            raise PluginValidationError(
                f"缺少运行依赖（既不在运行环境也不在离线 wheels 目录中）: {', '.join(missing)}"
            )

        deps_dir = staging_dir / ".deps"
        deps_dir.mkdir(parents=True, exist_ok=True)
        base_cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-cache-dir",
            "--target",
            str(deps_dir),
        ]
        if staging_wheels_dir.is_dir():
            base_cmd.extend(["--find-links", str(staging_wheels_dir)])
        if self.public_wheels_dir.is_dir():
            base_cmd.extend(["--find-links", str(self.public_wheels_dir)])

        if bundled_whls:
            res = subprocess.run(
                [*base_cmd, "--no-deps", *[str(p) for p in bundled_whls]],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "").strip()
                raise PluginValidationError(f"随包离线依赖安装失败: {err[:300]}")

        remaining_specs = [raw for raw, norm in extra_reqs if norm not in bundled_pkgs]
        if remaining_specs:
            res = subprocess.run(
                [*base_cmd, *remaining_specs],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                # 底座已预装传递依赖时回退 --no-deps 安装
                res_nodeps = subprocess.run(
                    [*base_cmd, "--no-deps", *remaining_specs],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if res_nodeps.returncode != 0:
                    err = (res_nodeps.stderr or res_nodeps.stdout or res.stderr or "").strip()
                    raise PluginValidationError(f"公共离线依赖安装失败: {err[:300]}")

    def _inspect_plugin_files(
        self,
        manifest_bytes: bytes,
        server_bytes: bytes,
        prefix: str,
        file_count: int,
        has_quickstart: bool = False,
        py_sources: Optional[Dict[str, str]] = None,
        requirements_bytes: Optional[bytes] = None,
        zip_wheels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise PluginValidationError(f"manifest.json 解析失败: {exc}") from exc

        if not isinstance(manifest, dict) or not isinstance(manifest.get("service_id"), str):
            raise PluginValidationError("manifest.json 需要声明插件服务 ID")
        service_id = manifest["service_id"].strip()
        if not SERVICE_ID_REGEX.fullmatch(service_id):
            raise PluginValidationError(
                f"manifest.json 中的 service_id '{service_id}' 不合规：必须小写字母开头，仅含字母、数字、下划线、连字符(2-63字符)"
            )
        env_schema = self.parse_env_schema(manifest)
        try:
            server_source = server_bytes.decode("utf-8")
            compile(server_source, "server.py", "exec")
        except (SyntaxError, UnicodeError) as exc:
            raise PluginValidationError(f"server.py 存在 Python 语法错误: {exc}") from exc
        warnings: List[str] = []
        if not has_quickstart:
            warnings.append("缺少 QUICKSTART.md（面向业务员工的快速上手教程），建议补充后再发布；老包可继续发布")
        self._validate_fastmcp_header_contract(manifest, server_source, py_sources or {}, warnings)

        bundled_wheels = sorted(zip_wheels or [])
        missing_dependencies: List[str] = []
        missing_specs: List[str] = []
        if requirements_bytes is not None:
            req_text = requirements_bytes.decode("utf-8", errors="ignore")
            parsed_reqs = self._parse_requirements_specs(req_text)
            if parsed_reqs:
                installed = self._installed_packages()
                zip_wheel_pkgs = self._wheel_packages(bundled_wheels)
                public_wheels = (
                    [p.name for p in self.public_wheels_dir.glob("*.whl")]
                    if self.public_wheels_dir.is_dir()
                    else []
                )
                public_wheel_pkgs = self._wheel_packages(public_wheels)
                available_pkgs = installed | zip_wheel_pkgs | public_wheel_pkgs
                for raw_spec, norm_name in parsed_reqs:
                    if norm_name not in available_pkgs:
                        missing_dependencies.append(norm_name)
                        missing_specs.append(raw_spec)

        recommended_pack_cmd = ""
        if missing_dependencies:
            warnings.append(
                f"检测到缺失运行依赖（既不在运行环境也不在离线 wheels 目录中）: {', '.join(missing_dependencies)}"
            )
            quoted_specs = " ".join(shlex.quote(spec) for spec in missing_specs)
            recommended_pack_cmd = (
                "python3 pack.py  # 或手动补齐离线包: "
                "pip download --only-binary=:all: --python-version 3.11 "
                "--platform manylinux2014_x86_64 --platform any -d wheels/ "
                f"{quoted_specs}"
            )

        return {
            "valid": True,
            "service_id": service_id,
            "name": manifest.get("name", service_id),
            "version": manifest.get("version", "1.0.0"),
            "description": manifest.get("description", ""),
            "author": manifest.get("author", ""),
            "port": manifest.get("port", 8000),
            "tools": manifest.get("tools", []),
            "file_count": file_count,
            "prefix": prefix,
            "manifest": manifest,
            "env_schema": [field.model_dump(mode="json") for field in env_schema],
            "warnings": warnings,
            "missing_dependencies": missing_dependencies,
            "bundled_wheels": bundled_wheels,
            "recommended_pack_cmd": recommended_pack_cmd,
        }

    def inspect_plugin_dir(self, service_dir: Path) -> Dict[str, Any]:
        directory = self.service_directory(service_dir.name)
        if service_dir.resolve() != directory:
            raise PluginValidationError("插件目录无效")
        files = [directory / name for name in ("manifest.json", "server.py")]
        for path in files:
            if path.is_symlink() or not path.is_file():
                raise PluginValidationError(f"插件目录缺少有效的 {path.name}")
        manifest_bytes, server_bytes = (path.read_bytes() for path in files)
        has_quickstart = (directory / "QUICKSTART.md").is_file()
        req_file = directory / "requirements.txt"
        requirements_bytes = req_file.read_bytes() if req_file.is_file() and not req_file.is_symlink() else None
        wheels_dir = directory / "wheels"
        zip_wheels = (
            sorted(p.name for p in wheels_dir.glob("*.whl") if p.is_file() and not p.is_symlink())
            if wheels_dir.is_dir() and not wheels_dir.is_symlink()
            else []
        )
        py_sources: Dict[str, str] = {}
        for py_file in directory.rglob("*.py"):
            rel = py_file.relative_to(directory).as_posix()
            if rel.startswith(("tests/", ".deps/")) or "/tests/" in rel or py_file.is_symlink():
                continue
            try:
                py_sources[rel] = py_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                pass
        return self._inspect_plugin_files(
            manifest_bytes, server_bytes, "", len(files),
            has_quickstart=has_quickstart,
            py_sources=py_sources,
            requirements_bytes=requirements_bytes,
            zip_wheels=zip_wheels,
        )

    def extract_plugin(self, zip_bytes: bytes, target_service_id: str) -> Tuple[Path, Dict[str, Any]]:
        """在隐藏临时目录解压并校验插件，按需离线安装 .deps 后原子替换目标目录"""
        inspect_info = self.inspect_plugin_zip(zip_bytes)
        prefix = inspect_info["prefix"]

        target_dir = self.service_directory(target_service_id)
        services_root = self.services_dir.resolve()
        rand_suffix = uuid.uuid4().hex[:8]
        staging_dir = services_root / f".{target_service_id}.staging.{rand_suffix}"
        backup_dir = services_root / f".{target_service_id}.bak.{rand_suffix}"

        staging_dir.mkdir(parents=True, exist_ok=True)
        staging_resolved = staging_dir.resolve()
        moved_to_backup = False
        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                for member in zf.infolist():
                    filename = member.filename.replace("\\", "/")
                    if prefix and filename.startswith(prefix):
                        rel_name = filename[len(prefix):]
                    else:
                        rel_name = filename

                    if not rel_name or rel_name.endswith("/"):
                        continue

                    if rel_name == ".deps" or rel_name.startswith(".deps/"):
                        raise PluginValidationError("插件包包含保留的运行时路径")
                    dest_file = staging_dir / rel_name
                    if not dest_file.resolve().is_relative_to(staging_resolved) or dest_file.name in {".pid", "service.log"}:
                        raise PluginValidationError("插件包包含保留的运行时路径")
                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as src, open(dest_file, "wb") as dst:
                        dst.write(src.read())

            req_file = staging_dir / "requirements.txt"
            if req_file.is_file():
                parsed_reqs = self._parse_requirements_specs(
                    req_file.read_text(encoding="utf-8", errors="ignore")
                )
                if parsed_reqs:
                    self._install_offline_dependencies(
                        staging_dir,
                        parsed_reqs,
                        self._installed_packages(),
                    )

            try:
                if target_dir.exists():
                    os.replace(target_dir, backup_dir)
                    moved_to_backup = True
                os.replace(staging_dir, target_dir)
            except Exception:
                if moved_to_backup and backup_dir.exists() and not target_dir.exists():
                    os.replace(backup_dir, target_dir)
                raise

            if moved_to_backup and backup_dir.exists():
                shutil.rmtree(backup_dir)
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

        return target_dir, inspect_info["manifest"]

    async def start_service_process(
        self,
        service_id: str,
        service_dir: Path,
        allocated_port: Optional[int] = None,
        env_values: Optional[Dict[str, str]] = None,
        env_keys: Optional[set[str]] = None,
        contains_secrets: bool = False,
    ) -> Tuple[str, int]:
        """拉起插件进程并等待健康就绪，返回 (endpoint_url, pid)"""
        server_py = service_dir / "server.py"
        if not server_py.is_file() or not server_py.resolve().is_relative_to(service_dir.resolve()):
            raise FileNotFoundError("未找到有效的插件入口 server.py")
        await asyncio.to_thread(self.stop_service, service_id)
        port = allocated_port
        if not port or port in self._reserved_ports or not self._port_available(port):
            port = self.find_available_port()
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() not in (env_keys or set())
            and not key.upper().startswith(("HUB_", "RGONE_"))
            and key.upper() not in {"JWT_SECRET", "ADMIN_API_KEY"}
        }
        env.update(env_values or {})
        env["MCP_HOST"] = "127.0.0.1"
        env["MCP_PORT"] = str(port)
        env["MCP_SERVICE_NAME"] = f"{service_id}-mcp"
        env["PYTHONUNBUFFERED"] = "1"
        env["FASTMCP_CHECK_FOR_UPDATES"] = "off"
        # 注入共享临时产物目录与对外下载基址（供 echarts-viz PNG / office-doc 产物直出）
        from src.api.artifacts import resolve_artifacts_dir, resolve_public_artifacts_url
        artifacts_dir = resolve_artifacts_dir()
        try:
            artifacts_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        env["HUB_ARTIFACTS_DIR"] = str(artifacts_dir)
        env["HUB_PUBLIC_ARTIFACTS_URL"] = resolve_public_artifacts_url()

        deps_dir = service_dir / ".deps"
        if deps_dir.is_symlink():
            raise PluginValidationError("插件依赖目录路径无效")
        python_paths: List[str] = [str(deps_dir.resolve())]
        shared_dir = self.shared_packages_dir
        python_paths.append(str(shared_dir.resolve()) if shared_dir.exists() else str(shared_dir))
        if env.get("PYTHONPATH"):
            python_paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(python_paths)

        self._reserved_ports.add(port)
        health_url = f"http://127.0.0.1:{port}/healthz"
        endpoint_url = f"http://127.0.0.1:{port}/mcp"
        log_file = None
        tail_buf = bytearray()
        buf_lock = threading.Lock()
        log_active = False
        reader_thread: Optional[threading.Thread] = None

        try:
            if not contains_secrets:
                log_path = service_dir / "service.log"
                if log_path.is_symlink():
                    raise PluginValidationError("插件日志路径无效")
                log_file = log_path.open("w", encoding="utf-8")
                log_active = True

            proc = subprocess.Popen(
                [sys.executable, "-u", str(server_py.resolve())], cwd=str(service_dir), env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            def _drain_output() -> None:
                assert proc.stdout is not None
                try:
                    for chunk in iter(proc.stdout.readline, b""):
                        with buf_lock:
                            if log_active and log_file is not None:
                                log_file.write(chunk.decode("utf-8", errors="replace"))
                                log_file.flush()
                            tail_buf.extend(chunk)
                            if len(tail_buf) > _STARTUP_LOG_BUFFER_BYTES:
                                del tail_buf[:-_STARTUP_LOG_BUFFER_BYTES]
                except Exception:
                    pass

            reader_thread = threading.Thread(target=_drain_output, daemon=True)
            reader_thread.start()

            self._running_processes[service_id] = proc
            pid_file = service_dir / ".pid"
            if pid_file.is_symlink():
                raise PluginValidationError("插件 PID 路径无效")
            pid_file.write_text(str(proc.pid), encoding="utf-8")
            deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
            async with httpx.AsyncClient(trust_env=False) as client:
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        if reader_thread is not None:
                            await asyncio.to_thread(reader_thread.join, 1.0)
                        with buf_lock:
                            raw_tail = bytes(tail_buf).decode("utf-8", errors="replace")
                        redacted_tail = self._redact_secrets(raw_tail, env_values)
                        lines = [line.strip() for line in redacted_tail.splitlines() if line.strip()]
                        summary = lines[-1][:300] if lines else ""
                        if summary:
                            raise RuntimeError(f"插件进程启动后退出: {summary}")
                        raise RuntimeError("插件进程启动后退出")
                    try:
                        response = await client.get(health_url, timeout=1.0)
                        if response.status_code == 200 and proc.poll() is None:
                            return endpoint_url, proc.pid
                    except httpx.RequestError:
                        pass
                    await asyncio.sleep(0.25)
            raise TimeoutError("插件进程未通过健康检查")
        except BaseException:
            await asyncio.to_thread(self.stop_service, service_id)
            raise
        finally:
            self._reserved_ports.discard(port)
            with buf_lock:
                log_active = False
                if log_file is not None:
                    log_file.close()
                    log_file = None

    def stop_service(self, service_id: str) -> None:
        """停止指定的子服务进程"""
        proc = self._running_processes.pop(service_id, None)
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        # A persisted PID may have been reused by an unrelated process.
        try:
            (self.service_directory(service_id) / ".pid").unlink(missing_ok=True)
        except (OSError, PluginValidationError):
            logger.warning("Unable to remove plugin PID marker for %s", service_id)

    def stop_all_services(self) -> None:
        for service_id in tuple(self._running_processes):
            try:
                self.stop_service(service_id)
            except (OSError, subprocess.SubprocessError):
                logger.warning("Unable to stop managed plugin %s", service_id)

    def is_service_running(self, service_id: str) -> bool:
        process = self._running_processes.get(service_id)
        return process is not None and process.poll() is None

    def generate_demo_template_zip(self) -> io.BytesIO:
        """将 demo 脚手架动态压缩为 ZIP 包供用户下载"""
        demo_dir = self.services_dir / "python-mcp-demo"
        if not demo_dir.exists():
            raise FileNotFoundError(f"脚手架模板目录不存在: {demo_dir}")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(demo_dir):
                # 排除缓存和临时文件
                dirs[:] = [
                    d for d in dirs
                    if d not in ["__pycache__", ".pytest_cache", ".git", ".venv", "venv", "dist", ".mypy_cache", ".ruff_cache"]
                ]
                for f in files:
                    low = f.lower()
                    if f.endswith((".pyc", ".pyo", ".log")) or ((low == ".env" or low.startswith(".env.")) and low != ".env.example"):
                        continue
                    full_path = Path(root) / f
                    rel_path = full_path.relative_to(demo_dir)
                    zf.write(full_path, arcname=str(rel_path))

        buf.seek(0)
        return buf


# 单例全局插件管理器
plugin_manager = PluginManager()
