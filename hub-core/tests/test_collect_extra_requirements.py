# -*- coding: utf-8 -*-
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
SCRIPT_PATH = ROOT_DIR / "scripts" / "collect_extra_requirements.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("collect_extra_requirements", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_collect_extra_requirements_normalizes_names_and_computes_diff(tmp_path: Path):
    mod = _load_module()

    runner_req = tmp_path / "services" / "runner" / "requirements.txt"
    runner_req.parent.mkdir(parents=True)
    runner_req.write_text(
        "\n".join([
            "# base",
            "FastAPI>=0.115.0",
            "python_dotenv>=1.0.0",
            "uvicorn[standard]>=0.30.0",
        ]),
        encoding="utf-8",
    )

    svc_a = tmp_path / "services" / "svc-a" / "requirements.txt"
    svc_a.parent.mkdir(parents=True)
    svc_a.write_text(
        "\n".join([
            "fastapi>=0.115.0",
            "python-dotenv>=1.0.0",
            "pdfplumber>=0.11.0  # inline comment",
        ]),
        encoding="utf-8",
    )

    svc_b = tmp_path / "services" / "svc-b" / "requirements.txt"
    svc_b.parent.mkdir(parents=True)
    svc_b.write_text(
        "\n".join([
            "uvicorn>=0.30.0",
            "PDFPlumber>=0.11.0",
            "some_custom_pkg==1.2.3; python_version >= '3.10'",
        ]),
        encoding="utf-8",
    )

    extras = mod.collect_extra_requirements(runner_req, tmp_path / "services")
    assert extras == [
        "pdfplumber>=0.11.0",
        "some_custom_pkg==1.2.3; python_version >= '3.10'",
    ]


def test_collect_extra_requirements_cli_output_and_check_flag(tmp_path: Path):
    mod = _load_module()

    runner_req = tmp_path / "services" / "runner" / "requirements.txt"
    runner_req.parent.mkdir(parents=True)
    runner_req.write_text("httpx>=0.27.0\n", encoding="utf-8")

    svc_ok = tmp_path / "services" / "svc-ok" / "requirements.txt"
    svc_ok.parent.mkdir(parents=True)
    svc_ok.write_text("httpx>=0.27.0\n", encoding="utf-8")

    out_file = tmp_path / "extra.txt"
    rc_empty = mod.main([
        "--runner-req", str(runner_req),
        "--services-dir", str(tmp_path / "services"),
        "-o", str(out_file),
        "--check",
    ])
    assert rc_empty == 1
    assert out_file.read_text(encoding="utf-8") == ""

    svc_extra = tmp_path / "services" / "svc-extra" / "requirements.txt"
    svc_extra.parent.mkdir(parents=True)
    svc_extra.write_text("pdfplumber>=0.11.0\n", encoding="utf-8")

    rc_has = mod.main([
        "--runner-req", str(runner_req),
        "--services-dir", str(tmp_path / "services"),
        "-o", str(out_file),
        "--check",
    ])
    assert rc_has == 0
    assert out_file.read_text(encoding="utf-8") == "pdfplumber>=0.11.0\n"
