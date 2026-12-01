#!/usr/bin/env python3
"""Package a service directory as a ZIP accepted by the MCP upload endpoint."""
import argparse
import json
import py_compile
import re
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "services"
SERVICE_ID = re.compile(r"[a-z][a-z0-9_-]{1,62}")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")
EXCLUDED = {"__pycache__", ".pytest_cache", ".git", ".venv", "venv", "node_modules", "dist", ".ds_store", ".pid"}


def included(path: Path) -> bool:
    return all(
        part.lower() not in EXCLUDED
        and not part.lower().endswith((".pyc", ".pyo", ".log", ".pid"))
        and (not (part.lower() == ".env" or part.lower().startswith(".env.")) or part == ".env.example")
        for part in path.parts
    )


def package(service_id: str) -> Path:
    if not SERVICE_ID.fullmatch(service_id):
        raise ValueError(f"Invalid service ID: {service_id}")
    directory = SERVICES / service_id
    if directory.is_symlink():
        raise ValueError(f"Symlinked service directory: {service_id}")
    manifest_path = directory / "manifest.json"
    entry = directory / "server.py"
    if any(path.is_symlink() or not path.is_file() for path in (manifest_path, entry)):
        raise ValueError(f"{service_id} requires manifest.json and server.py")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("service_id") != service_id:
        raise ValueError(f"{service_id}: manifest service_id does not match")
    version = manifest.get("version", "1.0.0")
    if not isinstance(version, str) or not VERSION.fullmatch(version) or ".." in version:
        raise ValueError(f"{service_id}: invalid version")
    if not isinstance(manifest.get("env_schema", []), list) or not isinstance(manifest.get("tools", []), list):
        raise ValueError(f"{service_id}: env_schema and tools must be arrays")

    output = ROOT / "dist" / f"{service_id}-v{version}.zip"
    output.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        py_compile.compile(str(entry), cfile=str(Path(scratch) / "server.pyc"), doraise=True)
        archive = Path(scratch) / output.name
        with ZipFile(archive, "w", ZIP_DEFLATED) as zip_file:
            for path in sorted(directory.rglob("*")):
                relative = path.relative_to(directory)
                if not included(relative):
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
                    raise ValueError(f"{service_id}: unsafe path {relative}")
                if path.is_file():
                    archive_name = (Path(service_id) / relative).as_posix()
                    if any(token in archive_name for token in ("..", ":", chr(92))):
                        raise ValueError(f"{service_id}: unsafe ZIP path {relative}")
                    zip_file.write(path, archive_name)
        archive.replace(output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service_id", nargs="?")
    parser.add_argument("--builtin", action="store_true")
    args = parser.parse_args()
    if args.builtin == bool(args.service_id):
        parser.error("specify a service_id or --builtin")
    try:
        if args.builtin:
            entries = json.loads((SERVICES / "builtin-services.json").read_text(encoding="utf-8"))["services"]
            ids = [entry["service_id"] for entry in entries if entry.get("enabled") is True]
        else:
            ids = [args.service_id]
        for service_id in ids:
            print(package(service_id))
    except (OSError, TypeError, ValueError, KeyError, py_compile.PyCompileError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
