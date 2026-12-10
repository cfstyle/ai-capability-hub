#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
解析 services/runner/requirements.txt 与所有 services/*/requirements.txt，
自动计算超出 mcp-runner 底座的增量 Python 依赖清单。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Iterable, List, Set

_NAME_SPLIT_RE = re.compile(r"[\s\[<>=!~@;]")
_PEP503_RE = re.compile(r"[-_.]+")


def normalize_package_name(name: str) -> str:
    """按 PEP 503 规范化 Python 包名（小写并将 -, _, . 统一为 -）。"""
    return _PEP503_RE.sub("-", name.strip()).lower()


def extract_package_name(spec: str) -> str:
    """从单条 requirement 声明中提取规范化包名；注释、空行及 pip 选项行返回空字符串。"""
    line = spec.strip()
    if not line or line.startswith("#"):
        return ""
    if " #" in line:
        line = line.split(" #", 1)[0].strip()
    if not line or line.startswith("-"):
        return ""
    # 去掉环境标记
    line = line.split(";", 1)[0].strip()
    if not line:
        return ""
    pkg = _NAME_SPLIT_RE.split(line, maxsplit=1)[0].strip()
    return normalize_package_name(pkg) if pkg else ""


def parse_requirements_lines(lines: Iterable[str]) -> List[str]:
    """清洗并保留有效 requirement 行（去除行内注释与空行，忽略 -r/-c/-- 等控制指令）。"""
    cleaned: List[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        cleaned.append(line)
    return cleaned


def collect_extra_requirements(
    runner_req_path: Path,
    services_dir: Path,
) -> List[str]:
    """计算所有 services/*/requirements.txt 中超出 runner 底座的增量依赖列表。"""
    base_packages: Set[str] = set()
    if runner_req_path.is_file():
        for line in parse_requirements_lines(runner_req_path.read_text(encoding="utf-8").splitlines()):
            norm = extract_package_name(line)
            if norm:
                base_packages.add(norm)

    extras_by_name: dict[str, str] = {}
    if services_dir.is_dir():
        for req_file in sorted(services_dir.glob("*/requirements.txt")):
            if req_file.resolve() == runner_req_path.resolve():
                continue
            for line in parse_requirements_lines(req_file.read_text(encoding="utf-8").splitlines()):
                norm = extract_package_name(line)
                if not norm or norm in base_packages:
                    continue
                if norm not in extras_by_name:
                    extras_by_name[norm] = line

    return list(extras_by_name.values())


def main(argv: List[str] | None = None) -> int:
    root_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="收集超出 mcp-runner 底座的增量 Python 依赖")
    parser.add_argument(
        "--runner-req",
        type=Path,
        default=root_dir / "services" / "runner" / "requirements.txt",
        help="runner 底座 requirements.txt 路径",
    )
    parser.add_argument(
        "--services-dir",
        type=Path,
        default=root_dir / "services",
        help="内置服务根目录",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="输出 extra-requirements.txt 路径（不传则打印到标准输出）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="检查模式：存在增量依赖退出码 0，无增量依赖退出码 1",
    )
    args = parser.parse_args(argv)

    extras = collect_extra_requirements(args.runner_req, args.services_dir)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        content = ("\n".join(extras) + "\n") if extras else ""
        args.output.write_text(content, encoding="utf-8")
    else:
        for item in extras:
            print(item)

    if args.check:
        return 0 if extras else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
