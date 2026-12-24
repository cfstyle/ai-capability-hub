# -*- coding: utf-8 -*-
"""L1 确定性回归测试 CLI：批量验证 daas-biz admin-ext/dry-run 与只读 MCP 工具契约。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_EVALS_DIR = Path(__file__).resolve().parent
if str(_EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(_EVALS_DIR))

from common import (  # noqa: E402
    AchClient,
    EvalConfig,
    is_tool_allowed_readonly,
    load_eval_config,
)

_SHANGHAI_TZ = timezone(timedelta(hours=8))


def _evaluate_dry_run_case(case: dict[str, Any], resp: dict[str, Any]) -> list[str]:
    expect = case.get("expect") or {}
    errors: list[str] = []

    if "ok" in expect and bool(resp.get("ok")) != bool(expect["ok"]):
        errors.append(f"ok expected={expect['ok']} actual={resp.get('ok')}")
    if "scope" in expect and str(resp.get("scope") or "") != str(expect["scope"]):
        errors.append(f"scope expected={expect['scope']!r} actual={resp.get('scope')!r}")
    if "datasource_allowed" in expect and bool(resp.get("datasource_allowed")) != bool(expect["datasource_allowed"]):
        errors.append(
            f"datasource_allowed expected={expect['datasource_allowed']} actual={resp.get('datasource_allowed')}"
        )

    auth_tables = resp.get("authorized_tables") or {}
    auth_total = auth_tables.get("total_authorized")
    if auth_total is None:
        auth_total = auth_tables.get("total", len(auth_tables.get("tables") or auth_tables.get("items") or []))
    if "min_authorized_tables" in expect and int(auth_total or 0) < int(expect["min_authorized_tables"]):
        errors.append(f"authorized_tables expected>={expect['min_authorized_tables']} actual={auth_total}")

    sql_res = resp.get("sql_result") or {}
    if "sql_ok" in expect and bool(sql_res.get("ok")) != bool(expect["sql_ok"]):
        errors.append(f"sql_ok expected={expect['sql_ok']} actual={sql_res.get('ok')}")

    if "denial_reason_contains" in expect:
        needle = str(expect["denial_reason_contains"])
        hay = f"{sql_res.get('denial_reason') or ''} {resp.get('error') or ''} {sql_res.get('refusal') or ''}"
        if needle.lower() not in hay.lower():
            errors.append(f"denial_reason missing {needle!r}, actual={hay.strip()!r}")

    if "rewritten_sql_contains" in expect:
        rewritten = str(sql_res.get("rewritten_sql") or "").lower()
        for token in expect["rewritten_sql_contains"]:
            if str(token).lower() not in rewritten:
                errors.append(f"rewritten_sql missing {token!r}, actual={sql_res.get('rewritten_sql')!r}")

    return errors


def _evaluate_tool_test_case(case: dict[str, Any], resp: dict[str, Any]) -> list[str]:
    expect = case.get("expect") or {}
    errors: list[str] = []

    if "is_error" in expect and bool(resp.get("is_error")) != bool(expect["is_error"]):
        errors.append(f"is_error expected={expect['is_error']} actual={resp.get('is_error')}")
    if "status" in expect and str(resp.get("status") or "") != str(expect["status"]):
        errors.append(f"status expected={expect['status']!r} actual={resp.get('status')!r}")
    if "max_duration_ms" in expect and float(resp.get("duration_ms") or 0) > float(expect["max_duration_ms"]):
        errors.append(f"duration_ms expected<={expect['max_duration_ms']} actual={resp.get('duration_ms')}")
    if "result_contains" in expect:
        serialized = json.dumps(resp.get("result"), ensure_ascii=False).lower()
        for token in expect["result_contains"]:
            if str(token).lower() not in serialized:
                errors.append(f"result missing {token!r}")

    return errors


async def run_l1_suite(
    cases: list[dict[str, Any]],
    ach_client: AchClient,
    config: EvalConfig,
    run_id: str | None = None,
) -> dict[str, Any]:
    """执行整套 L1 回归用例并返回结构化结果。"""
    rid = run_id or f"l1_{datetime.now(_SHANGHAI_TZ).strftime('%Y%m%d_%H%M%S')}"
    suite_start = time.perf_counter()
    results: list[dict[str, Any]] = []

    for case in cases:
        cid = str(case.get("case_id") or "unnamed")
        cname = str(case.get("name") or cid)
        ctype = str(case.get("type") or "daas_biz_dry_run")
        emp_no = str(case.get("emp_no") or "").strip()
        inp = case.get("input") or {}
        t0 = time.perf_counter()

        errors: list[str] = []
        actual: dict[str, Any] = {}
        try:
            if ctype == "daas_biz_dry_run":
                actual = await ach_client.dry_run_daas_biz(
                    simulate_emp_no=emp_no,
                    sql=str(inp.get("sql") or ""),
                    datasource=str(inp.get("datasource") or ""),
                    schema=str(inp.get("schema") or ""),
                    keyword=str(inp.get("keyword") or ""),
                )
                errors = _evaluate_dry_run_case(case, actual)
            elif ctype == "tool_test":
                tool_id = str(inp.get("tool_id") or "").strip()
                allowed, reason = is_tool_allowed_readonly(
                    tool_id,
                    config.readonly_tool_allowlist,
                    config.blocked_tool_keywords,
                )
                if not allowed:
                    errors = [f"SAFETY_BLOCK: {reason}"]
                    actual = {"blocked_by_eval_guard": True, "reason": reason}
                else:
                    actual = await ach_client.test_tool(
                        tool_id=tool_id,
                        arguments=inp.get("arguments") or {},
                        simulate_emp_no=emp_no,
                        eval_meta={"run_id": rid, "case_id": cid, "model": "l1-runner", "track": "l1"},
                    )
                    errors = _evaluate_tool_test_case(case, actual)
            else:
                errors = [f"Unsupported case type: {ctype}"]
        except Exception as exc:
            errors = [f"EXCEPTION: {exc}"]
            actual = {"exception": str(exc)}

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        results.append(
            {
                "case_id": cid,
                "name": cname,
                "type": ctype,
                "emp_no": emp_no,
                "passed": len(errors) == 0,
                "errors": errors,
                "duration_ms": elapsed_ms,
                "actual": actual,
                "expect": case.get("expect") or {},
            }
        )

    total_ms = round((time.perf_counter() - suite_start) * 1000, 2)
    passed_count = sum(1 for r in results if r["passed"])
    return {
        "run_id": rid,
        "generated_at": datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds"),
        "total": len(results),
        "passed": passed_count,
        "failed": len(results) - passed_count,
        "total_duration_ms": total_ms,
        "results": results,
    }


def render_l1_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# L1 确定性回归测试报告（`{report['run_id']}`）",
        "",
        f"- **生成时间**：{report['generated_at']}",
        f"- **总计**：{report['total']} ｜ **通过**：{report['passed']} ｜ **失败**：{report['failed']} ｜ **总耗时**：{report['total_duration_ms']} ms",
        "",
        "| Case ID | 用例名称 | 类型 | 结果 | 耗时 (ms) | 说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in report["results"]:
        status = "✅ PASS" if r["passed"] else "❌ FAIL"
        note = "—" if r["passed"] else "; ".join(r["errors"]).replace("|", "\\|")
        lines.append(f"| `{r['case_id']}` | {r['name']} | `{r['type']}` | {status} | {r['duration_ms']} | {note} |")

    failed = [r for r in report["results"] if not r["passed"]]
    if failed:
        lines.extend(["", "## 失败明细", ""])
        for r in failed:
            lines.append(f"### `{r['case_id']}` — {r['name']}")
            lines.append(f"- **错误原因**：{'; '.join(r['errors'])}")
            lines.append(f"- **期望**：`{json.dumps(r['expect'], ensure_ascii=False)}`")
            lines.append("```json")
            lines.append(json.dumps(r["actual"], ensure_ascii=False, indent=2)[:2000])
            lines.append("```")
            lines.append("")
    return "\n".join(lines) + "\n"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run ACH L1 deterministic regression evals.")
    parser.add_argument("--config", default=None, help="Optional config JSON path.")
    parser.add_argument("--cases", required=True, help="Path to L1 cases JSON file.")
    parser.add_argument("--output", default=None, help="Optional Markdown report output path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    config = load_eval_config(args.config)
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    if not isinstance(cases, list):
        print("Cases file must contain a JSON array.", file=sys.stderr)
        return 2

    client = AchClient(config)
    report = asyncio.run(run_l1_suite(cases, client, config))
    md = render_l1_markdown(report)

    for r in report["results"]:
        mark = "PASS" if r["passed"] else "FAIL"
        detail = "" if r["passed"] else f" :: {'; '.join(r['errors'])}"
        print(f"[{mark}] {r['case_id']} ({r['duration_ms']}ms){detail}")
    print(f"\nSummary: {report['passed']}/{report['total']} passed in {report['total_duration_ms']}ms")

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        print(f"Markdown report written to: {out_path}")

    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
