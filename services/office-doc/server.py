"""通用办公文档 MCP 服务 (office-doc v1.0.0)

提供 Word/Excel/PPT 确定性解析、报表清洗聚合与规范排版导出能力。
"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union
from urllib.parse import quote

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

# =============================================================================
# 基础配置
# =============================================================================
SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "office-doc")
SERVICE_VERSION = "1.0.0"
HOST = os.getenv("MCP_HOST", "127.0.0.1")
PORT = int(os.getenv("MCP_PORT", "8092"))
BEIJING_TZ = timezone(timedelta(hours=8))
MAX_BYTES = int(os.getenv("OFFICE_DOC_MAX_BYTES", str(20 * 1024 * 1024)))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(SERVICE_NAME)

mcp = FastMCP(SERVICE_NAME)

_SAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")
_NUM_CLEAN_RE = re.compile(r"[,，\s￥$¥€]")

_PPT_THEMES: Dict[str, Dict[str, Tuple[int, int, int]]] = {
    "bank_blue": {
        "primary": (20, 56, 118),
        "accent": (30, 94, 255),
        "soft_bg": (241, 245, 252),
        "text": (30, 41, 59),
        "muted": (100, 116, 139),
        "table_alt": (244, 247, 252),
    },
    "emerald": {
        "primary": (15, 118, 110),
        "accent": (16, 185, 129),
        "soft_bg": (240, 253, 250),
        "text": (30, 41, 59),
        "muted": (71, 85, 105),
        "table_alt": (236, 253, 245),
    },
    "classic": {
        "primary": (44, 62, 80),
        "accent": (185, 28, 28),
        "soft_bg": (248, 250, 252),
        "text": (31, 41, 55),
        "muted": (100, 116, 139),
        "table_alt": (243, 244, 246),
    },
}


# =============================================================================
# 健康探针
# =============================================================================
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "healthy",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "timestamp": datetime.now(BEIJING_TZ).isoformat(),
        },
        status_code=200,
    )


# =============================================================================
# 通用辅助函数
# =============================================================================
def _artifacts_dir() -> Path:
    return Path((os.getenv("HUB_ARTIFACTS_DIR") or "/app/data/artifacts").strip())


def _public_artifacts_url() -> str:
    return (os.getenv("HUB_PUBLIC_ARTIFACTS_URL") or "http://127.0.0.1:8080/artifacts").strip().rstrip("/")


def _sanitize_filename(name: Optional[str], fallback: str, suffix: str) -> str:
    raw = (name or fallback or "document").strip()
    if raw.lower().endswith(suffix.lower()):
        raw = raw[: -len(suffix)]
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("._") or fallback
    cleaned = cleaned[:80]
    return f"{cleaned}{suffix}"


def _prepare_artifact_path(filename: str) -> Tuple[str, Path, str]:
    artifact_id = uuid.uuid4().hex
    target_dir = _artifacts_dir() / artifact_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / filename
    encoded_name = quote(filename, safe="")
    url = f"{_public_artifacts_url()}/{artifact_id}/{encoded_name}"
    return artifact_id, target_path, url


def _coerce_json(value: Any, expected: type) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return value
        try:
            parsed = json.loads(s)
            if isinstance(parsed, expected):
                return parsed
        except Exception:
            return value
    return value


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return None
        return float(val)
    text = str(val).strip()
    if not text or text in {"-", "--", "N/A", "n/a", "null", "None", "无"}:
        return None
    cleaned = _NUM_CLEAN_RE.sub("", text)
    if cleaned.endswith("%"):
        cleaned = cleaned[:-1]
    try:
        num = float(cleaned)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except ValueError:
        return None


def _round_num(val: float, digits: int = 4) -> Union[int, float]:
    r = round(val, digits)
    return int(r) if float(r).is_integer() else r


def _escape_md_cell(val: Any) -> str:
    return str("" if val is None else val).replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _rows_to_markdown(headers: Sequence[str], rows: Sequence[Sequence[Any]], max_rows: int = 50) -> str:
    if not headers:
        return ""
    head = "| " + " | ".join(_escape_md_cell(h) for h in headers) + " |"
    sep = "| " + " | ".join("---" for _ in headers) + " |"
    lines = [head, sep]
    for row in rows[:max_rows]:
        padded = list(row) + [""] * max(0, len(headers) - len(row))
        lines.append("| " + " | ".join(_escape_md_cell(c) for c in padded[: len(headers)]) + " |")
    if len(rows) > max_rows:
        lines.append(f"\n（预览前 {max_rows} 行，共 {len(rows)} 行）")
    return "\n".join(lines)


def _parse_markdown_table(text: str) -> List[Dict[str, Any]]:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    pipe_lines = [ln for ln in lines if "|" in ln]
    if len(pipe_lines) < 2:
        return []

    def split_row(row_str: str) -> List[str]:
        s = row_str.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip() for c in s.split("|")]

    headers = split_row(pipe_lines[0])
    if not headers or all(not h for h in headers):
        return []
    start_idx = 1
    sep_cells = split_row(pipe_lines[1])
    if sep_cells and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in sep_cells if c):
        start_idx = 2
    records: List[Dict[str, Any]] = []
    for ln in pipe_lines[start_idx:]:
        cells = split_row(ln)
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        row = {headers[i]: cells[i] for i in range(len(headers)) if headers[i]}
        if any(str(v).strip() for v in row.values()):
            records.append(row)
    return records


def _parse_csv_or_tsv(text: str) -> List[Dict[str, Any]]:
    stripped = text.strip()
    if not stripped:
        return []
    first = stripped.splitlines()[0]
    delimiter = "\t" if "\t" in first else ","
    reader = csv.DictReader(io.StringIO(stripped), delimiter=delimiter)
    out: List[Dict[str, Any]] = []
    for row in reader:
        cleaned = {
            str(k).strip(): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items()
            if k is not None and str(k).strip()
        }
        if cleaned and any(str(v).strip() for v in cleaned.values()):
            out.append(cleaned)
    return out


def _load_records(
    data: Optional[Union[List[Dict[str, Any]], str]],
    table_text: Optional[str],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if data is not None:
        coerced = _coerce_json(data, list)
        if isinstance(coerced, str):
            md_rows = _parse_markdown_table(coerced)
            if md_rows:
                return md_rows, None
            csv_rows = _parse_csv_or_tsv(coerced)
            if csv_rows:
                return csv_rows, None
        if not isinstance(coerced, list) or not coerced:
            return [], "data 必须是非空的对象数组。"
        rows = [r for r in coerced if isinstance(r, dict) and r]
        if not rows:
            return [], "data 中未包含有效字典记录。"
        return rows, None

    if table_text and table_text.strip():
        raw = table_text.strip()
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    return parsed, None
            except Exception:
                pass
        md_rows = _parse_markdown_table(raw)
        if md_rows:
            return md_rows, None
        csv_rows = _parse_csv_or_tsv(raw)
        if csv_rows:
            return csv_rows, None
        return [], "无法解析 table_text，请提供标准 Markdown 管道表格或 CSV/TSV 文本。"

    return [], "请至少提供 data 或 table_text 之一。"


def _is_path_allowed(file_path: Path) -> bool:
    """安全白名单：仅允许访问临时目录或 HUB_ARTIFACTS_DIR 下的文件。"""
    try:
        resolved = file_path.resolve()
    except OSError:
        return False
    allowed_roots = [Path(tempfile.gettempdir()).resolve(), _artifacts_dir().resolve()]
    extra = (os.getenv("OFFICE_DOC_ALLOWED_DIRS") or "").strip()
    if extra:
        for item in extra.split(os.pathsep):
            if item.strip():
                try:
                    allowed_roots.append(Path(item.strip()).resolve())
                except OSError:
                    continue
    return any(resolved.is_relative_to(root) for root in allowed_roots)


def _display_width(value: Any) -> int:
    text = str("" if value is None else value)
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 127 else 1
    return width


def _write_excel_workbook_file(
    *,
    sheets: List[Dict[str, Any]],
    filename: Optional[str],
    fallback_title: str = "report",
) -> Tuple[str, Path, str, Dict[str, Any]]:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    default_ws = wb.active
    wb.remove(default_ws)

    header_fill = PatternFill(start_color="143876", end_color="143876", fill_type="solid")
    header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    summary_fill = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
    summary_font = Font(name="Microsoft YaHei", size=10, bold=True, color="1E3A8A")
    thin_side = Side(border_style="thin", color="CBD5E1")
    grid_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    sheet_summaries: List[Dict[str, Any]] = []
    used_names: set[str] = set()

    for idx, spec in enumerate(sheets):
        raw_name = re.sub(r"[\[\]:*?/\\]", "_", str(spec.get("name") or f"Sheet{idx + 1}")).strip()[:31] or f"Sheet{idx + 1}"
        sheet_name = raw_name
        suffix_num = 2
        while sheet_name in used_names:
            base = raw_name[: 31 - len(f"_{suffix_num}")]
            sheet_name = f"{base}_{suffix_num}"
            suffix_num += 1
        used_names.add(sheet_name)

        ws = wb.create_sheet(title=sheet_name)
        headers = [str(h) for h in (spec.get("headers") or [])]
        rows = spec.get("rows") or []
        summary_row = bool(spec.get("summary_row", False))
        number_formats = spec.get("number_formats") or {}

        if not headers and rows and isinstance(rows[0], dict):
            headers = list(rows[0].keys())

        # 表头
        for c_idx, h in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=c_idx, value=h)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = grid_border
        ws.row_dimensions[1].height = 24

        # 数据行
        numeric_cols: set[int] = set()
        for r_idx, row in enumerate(rows, start=2):
            if isinstance(row, dict):
                row_vals = [row.get(h, "") for h in headers]
            else:
                row_vals = list(row)
            for c_idx in range(1, len(headers) + 1):
                val = row_vals[c_idx - 1] if c_idx - 1 < len(row_vals) else ""
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    numeric_cols.add(c_idx)
                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                cell.font = body_font
                cell.border = grid_border
                col_name = headers[c_idx - 1]
                fmt = number_formats.get(col_name) or number_formats.get(str(c_idx))
                if fmt:
                    cell.number_format = str(fmt)
                elif isinstance(val, float):
                    cell.number_format = "#,##0.00"
                elif isinstance(val, int) and not isinstance(val, bool):
                    cell.number_format = "#,##0"
                cell.alignment = Alignment(
                    horizontal="right" if isinstance(val, (int, float)) and not isinstance(val, bool) else "left",
                    vertical="center",
                )

        # 汇总行（=SUM(...)）
        last_data_row = 1 + len(rows)
        if summary_row and headers and rows:
            sum_row_idx = last_data_row + 1
            for c_idx, h in enumerate(headers, start=1):
                cell = ws.cell(row=sum_row_idx, column=c_idx)
                cell.fill = summary_fill
                cell.font = summary_font
                cell.border = grid_border
                if c_idx == 1 and c_idx not in numeric_cols:
                    cell.value = "合计"
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif c_idx in numeric_cols:
                    col_letter = get_column_letter(c_idx)
                    cell.value = f"=SUM({col_letter}2:{col_letter}{last_data_row})"
                    fmt = number_formats.get(h) or number_formats.get(str(c_idx))
                    cell.number_format = str(fmt) if fmt else "#,##0.00"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                else:
                    cell.value = ""

        # 冻结首行 + 自动筛选 + 自适应列宽
        ws.freeze_panes = "A2"
        if headers:
            last_col_letter = get_column_letter(len(headers))
            ws.auto_filter.ref = f"A1:{last_col_letter}{max(1, last_data_row)}"
            for c_idx, h in enumerate(headers, start=1):
                col_letter = get_column_letter(c_idx)
                max_w = _display_width(h) + 4
                for row in rows[:200]:
                    val = row.get(h, "") if isinstance(row, dict) else (row[c_idx - 1] if c_idx - 1 < len(row) else "")
                    max_w = max(max_w, _display_width(val) + 3)
                ws.column_dimensions[col_letter].width = min(max(max_w, 12), 48)

        sheet_summaries.append({"name": sheet_name, "rows": len(rows), "columns": len(headers)})

    safe_name = _sanitize_filename(filename, fallback_title, ".xlsx")
    artifact_id, target_path, download_url = _prepare_artifact_path(safe_name)
    wb.save(str(target_path))
    return safe_name, target_path, download_url, {"artifact_id": artifact_id, "sheets": sheet_summaries}


# =============================================================================
# Tool 1: 解析读取 Office 文档 (.pptx / .pdf / .docx / .xlsx / .xls)
# =============================================================================
@mcp.tool()
async def read_office_document(
    filename: str,
    file_base64: Optional[str] = None,
    file_path: Optional[str] = None,
    max_chars: int = 30000,
    sheet_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    解析读取 .pptx / .pdf / .docx / .xlsx / .xls 办公文档并输出结构化文本与表格（含扫描件 PDF 自动识别）。

    适用场景：提取 PPT 幻灯片与备注、PDF 合同/报告正文、Word 文档与表格、Excel 工作表预览。
    触发关键词：读取文档、解析PPT、解析PDF、读Word、读Excel、提取表格、扫描件识别、read_office_document。
    工具优先级：用户提供文档 Base64 或安全白名单路径需要结构化提取内容时，必须**优先调用本工具**；严禁编造未提取到的文档内容。

    Args:
        filename: 原始文件名（必须含扩展名，如 "汇报.pptx" 或 "合同.pdf"）。
        file_base64: 文件内容的 Base64 编码字符串（与 file_path 二选一）。
        file_path: 本地文件绝对路径（仅限系统临时目录或 HUB_ARTIFACTS_DIR 白名单内）。
        max_chars: 返回正文的最大字符数（默认 30000）。
        sheet_name: 仅 Excel 生效，指定要重点展开预览的 Sheet 名称。
    """
    suffix = Path((filename or "").strip()).suffix.lower()
    if suffix not in {".pptx", ".pdf", ".docx", ".xlsx", ".xls"}:
        return {
            "success": False,
            "error_code": "UNSUPPORTED_FORMAT",
            "message": f"不支持的文件格式 '{suffix or '无'}'，仅支持 .pptx/.pdf/.docx/.xlsx/.xls。",
        }

    raw_bytes: Optional[bytes] = None
    if file_base64 and file_base64.strip():
        payload = file_base64.strip()
        if payload.startswith("data:") and "," in payload:
            payload = payload.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(payload, validate=False)
        except Exception:
            return {"success": False, "error_code": "INVALID_BASE64", "message": "file_base64 不是有效的 Base64 数据。"}
    elif file_path and file_path.strip():
        p = Path(file_path.strip())
        if not _is_path_allowed(p):
            return {"success": False, "error_code": "PATH_FORBIDDEN", "message": "file_path 不在允许的临时目录或产物白名单内。"}
        if not p.is_file():
            return {"success": False, "error_code": "FILE_NOT_FOUND", "message": f"文件不存在: {filename}"}
        raw_bytes = p.read_bytes()
    else:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "请提供 file_base64 或 file_path 之一。"}

    if len(raw_bytes) > MAX_BYTES:
        return {"success": False, "error_code": "FILE_TOO_LARGE", "message": f"文件大小超过上限 {MAX_BYTES // (1024 * 1024)} MB。"}

    limit = max(500, min(int(max_chars or 30000), 100000))
    meta: Dict[str, Any] = {"filename": filename, "format": suffix, "size_bytes": len(raw_bytes)}
    parts: List[str] = []

    try:
        if suffix == ".pptx":
            from pptx import Presentation

            prs = Presentation(io.BytesIO(raw_bytes))
            meta["slides_count"] = len(prs.slides)
            for idx, slide in enumerate(prs.slides, start=1):
                slide_lines: List[str] = [f"## 第 {idx} 页"]
                for shape in slide.shapes:
                    if shape.has_table:
                        tbl = shape.table
                        rows = [[cell.text.strip() for cell in r.cells] for r in tbl.rows]
                        if rows:
                            slide_lines.append(_rows_to_markdown(rows[0], rows[1:], max_rows=100))
                    elif shape.has_text_frame:
                        txt = "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
                        if txt:
                            slide_lines.append(txt)
                if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                    notes = slide.notes_slide.notes_text_frame.text.strip()
                    if notes:
                        slide_lines.append(f"> 演讲者备注: {notes}")
                parts.append("\n\n".join(slide_lines))

        elif suffix == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw_bytes))
            num_pages = len(reader.pages)
            meta["pages_count"] = num_pages
            total_chars = 0
            for idx, page in enumerate(reader.pages, start=1):
                txt = (page.extract_text() or "").strip()
                total_chars += len(re.sub(r"\s+", "", txt))
                parts.append(f"## 第 {idx} 页\n\n{txt}")
            avg_chars = (total_chars / num_pages) if num_pages > 0 else 0
            is_scanned = num_pages > 0 and avg_chars < 30
            meta["avg_chars_per_page"] = round(avg_chars, 1)
            meta["is_likely_scanned"] = is_scanned
            if is_scanned:
                meta["warning"] = "该 PDF 可提取文本极少，极可能是扫描件图片 PDF，请勿自行猜测内容，建议先做 OCR 识别。"

        elif suffix == ".docx":
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph

            doc = Document(io.BytesIO(raw_bytes))
            body_elem = doc.element.body
            para_map = {p._element: p for p in doc.paragraphs}
            table_map = {t._element: t for t in doc.tables}
            for child in body_elem.iterchildren():
                if child in para_map:
                    p: Paragraph = para_map[child]
                    text = p.text.strip()
                    if not text:
                        continue
                    style_name = (p.style.name or "") if p.style else ""
                    if style_name.startswith("Heading "):
                        lvl_raw = style_name.replace("Heading ", "").strip()
                        lvl = int(lvl_raw) if lvl_raw.isdigit() else 2
                        parts.append(f"{'#' * min(max(lvl, 1), 6)} {text}")
                    else:
                        parts.append(text)
                elif child in table_map:
                    tbl: Table = table_map[child]
                    rows = [[c.text.strip() for c in r.cells] for r in tbl.rows]
                    if rows:
                        parts.append(_rows_to_markdown(rows[0], rows[1:], max_rows=100))

        elif suffix == ".xlsx":
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
            try:
                meta["sheets"] = list(wb.sheetnames)
                targets = [sheet_name] if (sheet_name and sheet_name in wb.sheetnames) else list(wb.sheetnames)
                for sname in targets:
                    ws = wb[sname]
                    all_rows = list(ws.iter_rows(values_only=True))
                    non_empty = [list(r) for r in all_rows if any(c is not None and str(c).strip() != "" for c in r)]
                    if not non_empty:
                        parts.append(f"## Sheet: {sname}\n\n（空工作表）")
                        continue
                    headers = [str(c if c is not None else "") for c in non_empty[0]]
                    preview_rows = non_empty[1:]
                    parts.append(
                        f"## Sheet: {sname}（{len(preview_rows)} 行 × {len(headers)} 列）\n\n"
                        + _rows_to_markdown(headers, preview_rows, max_rows=50)
                    )
            finally:
                wb.close()

        elif suffix == ".xls":
            import xlrd

            book = xlrd.open_workbook(file_contents=raw_bytes)
            meta["sheets"] = book.sheet_names()
            targets = [sheet_name] if (sheet_name and sheet_name in book.sheet_names()) else book.sheet_names()
            for sname in targets:
                ws = book.sheet_by_name(sname)
                if ws.nrows == 0:
                    parts.append(f"## Sheet: {sname}\n\n（空工作表）")
                    continue
                headers = [str(ws.cell_value(0, c)) for c in range(ws.ncols)]
                preview_rows = [[ws.cell_value(r, c) for c in range(ws.ncols)] for r in range(1, ws.nrows)]
                parts.append(
                    f"## Sheet: {sname}（{len(preview_rows)} 行 × {len(headers)} 列）\n\n"
                    + _rows_to_markdown(headers, preview_rows, max_rows=50)
                )
    except Exception as exc:
        logger.warning("Failed to parse %s: %s", filename, exc)
        return {"success": False, "error_code": "PARSE_FAILED", "message": f"解析文件失败: {type(exc).__name__}"}

    full_text = "\n\n".join(parts).strip()
    truncated = len(full_text) > limit
    if truncated:
        full_text = full_text[:limit] + f"\n\n...（已截断，原文本共 {len(full_text)} 字符）"
    return {
        "success": True,
        "meta": meta,
        "truncated": truncated,
        "content": full_text,
    }


# =============================================================================
# Tool 2: 生成规范排版 Word 文档 (.docx)
# =============================================================================
@mcp.tool()
async def generate_word_doc(
    title: str,
    sections: Union[List[Dict[str, Any]], str],
    subtitle: Optional[str] = None,
    header_text: Optional[str] = None,
    footer_text: Optional[str] = None,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """
    生成排版规范的 A4 Word 报告/公文/会议纪要 (.docx)，并返回可直接点击下载的链接。

    适用场景：需要将分析结论、会议纪要、尽调报告、方案材料导出为正式 Word 文档。
    触发关键词：生成Word、导出docx、写报告导出、会议纪要文档、下载Word、generate_word_doc。
    工具优先级：用户要求导出或下载 Word/.docx 文档时，必须**优先调用本工具**生成真实可下载文件。

    Args:
        title: 文档主标题（必填）。
        sections: 章节数组，每项支持 heading、level(1-3)、paragraphs(列表)、bullets(列表)、table({headers, rows})。
        subtitle: 可选副标题或发文日期/部门说明。
        header_text: 可选页眉文案。
        footer_text: 可选页脚文案。
        filename: 可选导出文件名（不含或含 .docx 后缀）。
    """
    if not title or not title.strip():
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "title 不能为空。"}
    parsed_sections = _coerce_json(sections, list)
    if not isinstance(parsed_sections, list) or not parsed_sections:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "sections 必须是非空数组。"}

    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Cm, Pt, RGBColor

    def _set_cn_font(run: Any, font_name: str = "Microsoft YaHei", size_pt: Optional[float] = None, bold: Optional[bool] = None, color: Optional[RGBColor] = None) -> None:
        run.font.name = font_name
        r_pr = run._element.get_or_add_rPr()
        r_fonts = r_pr.find(qn("w:rFonts"))
        if r_fonts is None:
            r_fonts = OxmlElement("w:rFonts")
            r_pr.insert(0, r_fonts)
        r_fonts.set(qn("w:eastAsia"), font_name)
        r_fonts.set(qn("w:ascii"), font_name)
        r_fonts.set(qn("w:hAnsi"), font_name)
        if size_pt is not None:
            run.font.size = Pt(size_pt)
        if bold is not None:
            run.bold = bold
        if color is not None:
            run.font.color.rgb = color

    doc = Document()
    section0 = doc.sections[0]
    section0.page_width = Cm(21.0)
    section0.page_height = Cm(29.7)
    section0.top_margin = Cm(2.4)
    section0.bottom_margin = Cm(2.2)
    section0.left_margin = Cm(2.4)
    section0.right_margin = Cm(2.4)

    if header_text and header_text.strip():
        hp = section0.header.paragraphs[0]
        hp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        hr = hp.add_run(header_text.strip())
        _set_cn_font(hr, size_pt=9, color=RGBColor(100, 116, 139))

    if footer_text and footer_text.strip():
        fp = section0.footer.paragraphs[0]
        fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        fr = fp.add_run(footer_text.strip())
        _set_cn_font(fr, size_pt=9, color=RGBColor(100, 116, 139))

    # 主标题
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(4)
    p_title.paragraph_format.space_after = Pt(8)
    r_title = p_title.add_run(title.strip())
    _set_cn_font(r_title, size_pt=20, bold=True, color=RGBColor(20, 56, 118))

    if subtitle and subtitle.strip():
        p_sub = doc.add_paragraph()
        p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_sub.paragraph_format.space_after = Pt(16)
        r_sub = p_sub.add_run(subtitle.strip())
        _set_cn_font(r_sub, size_pt=11, color=RGBColor(100, 116, 139))

    heading_styles = {
        1: (14.5, RGBColor(20, 56, 118), 14, 6),
        2: (12.5, RGBColor(30, 64, 175), 10, 4),
        3: (11.5, RGBColor(51, 65, 85), 8, 3),
    }

    for sec in parsed_sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or "").strip()
        if heading:
            lvl = max(1, min(3, int(sec.get("level") or 1)))
            sz, color, sb, sa = heading_styles[lvl]
            ph = doc.add_paragraph()
            ph.paragraph_format.space_before = Pt(sb)
            ph.paragraph_format.space_after = Pt(sa)
            rh = ph.add_run(heading)
            _set_cn_font(rh, size_pt=sz, bold=True, color=color)

        for para_text in sec.get("paragraphs") or []:
            txt = str(para_text or "").strip()
            if not txt:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.45
            p.paragraph_format.space_after = Pt(6)
            r = p.add_run(txt)
            _set_cn_font(r, size_pt=10.5, color=RGBColor(30, 41, 59))

        for bullet_text in sec.get("bullets") or []:
            txt = str(bullet_text or "").strip()
            if not txt:
                continue
            pb = doc.add_paragraph()
            pb.paragraph_format.left_indent = Cm(0.7)
            pb.paragraph_format.line_spacing = 1.35
            pb.paragraph_format.space_after = Pt(3)
            rb = pb.add_run(f"• {txt}")
            _set_cn_font(rb, size_pt=10.5, color=RGBColor(30, 41, 59))

        tbl_spec = sec.get("table")
        if isinstance(tbl_spec, dict) and tbl_spec.get("headers"):
            headers = [str(h) for h in tbl_spec["headers"]]
            rows = tbl_spec.get("rows") or []
            tbl = doc.add_table(rows=1 + len(rows), cols=len(headers))
            tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
            tbl.style = "Table Grid"
            for c_idx, h in enumerate(headers):
                cell = tbl.cell(0, c_idx)
                cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="DBEAFE"/>'))
                cp = cell.paragraphs[0]
                cp.alignment = WD_ALIGN_PARAGRAPH.CENTER
                cr = cp.add_run(h)
                _set_cn_font(cr, size_pt=10, bold=True, color=RGBColor(20, 56, 118))
            for r_idx, row in enumerate(rows, start=1):
                for c_idx in range(len(headers)):
                    val = row[c_idx] if isinstance(row, (list, tuple)) and c_idx < len(row) else (row.get(headers[c_idx], "") if isinstance(row, dict) else "")
                    cell = tbl.cell(r_idx, c_idx)
                    cp = cell.paragraphs[0]
                    cr = cp.add_run(str("" if val is None else val))
                    _set_cn_font(cr, size_pt=9.5, color=RGBColor(30, 41, 59))
            doc.add_paragraph().paragraph_format.space_after = Pt(4)

    safe_name = _sanitize_filename(filename, title.strip(), ".docx")
    artifact_id, target_path, download_url = _prepare_artifact_path(safe_name)
    doc.save(str(target_path))

    return {
        "success": True,
        "artifact_id": artifact_id,
        "filename": safe_name,
        "download_url": download_url,
        "markdown_link": f"[下载 {safe_name}]({download_url})",
        "sections_count": len(parsed_sections),
        "render_hint": "请在最终回复中原样输出 markdown_link 供用户点击下载该 Word 文档。",
    }


# =============================================================================
# Tool 3: 生成多 Sheet 格式化 Excel 工作簿 (.xlsx)
# =============================================================================
@mcp.tool()
async def generate_excel_workbook(
    sheets: Union[List[Dict[str, Any]], str],
    title: Optional[str] = None,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """
    生成多 Sheet 格式化 Excel 报表 (.xlsx)，内置深蓝表头、冻结首行、自动筛选、自适应列宽与可选 SUM 汇总行。

    适用场景：将分析结果、明细清单、对比指标导出为专业格式化 Excel 文件供下载。
    触发关键词：生成Excel、导出xlsx、导出表格、下载Excel、报表导出、generate_excel_workbook。
    工具优先级：用户要求导出或下载 Excel/.xlsx 文件时，必须**优先调用本工具**。

    Args:
        sheets: 工作表数组，每项含 name、headers、rows、可选 summary_row(bool)、number_formats(dict)。
        title: 可选默认工作簿名称（filename 未指定时用于生成文件名）。
        filename: 可选导出文件名（不含或含 .xlsx 后缀）。
    """
    parsed_sheets = _coerce_json(sheets, list)
    if not isinstance(parsed_sheets, list) or not parsed_sheets:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "sheets 必须是非空数组。"}

    safe_name, _path, download_url, info = _write_excel_workbook_file(
        sheets=parsed_sheets,
        filename=filename,
        fallback_title=(title or "excel_report").strip(),
    )
    return {
        "success": True,
        "artifact_id": info["artifact_id"],
        "filename": safe_name,
        "download_url": download_url,
        "markdown_link": f"[下载 {safe_name}]({download_url})",
        "sheets": info["sheets"],
        "render_hint": "请在最终回复中原样输出 markdown_link 供用户点击下载该 Excel 文件。",
    }


# =============================================================================
# Tool 4: 生成 16:9 商务风 PowerPoint 演示文稿 (.pptx)
# =============================================================================
@mcp.tool()
async def generate_ppt_deck(
    title: str,
    slides: Union[List[Dict[str, Any]], str],
    subtitle: Optional[str] = None,
    author: Optional[str] = None,
    theme: Literal["bank_blue", "emerald", "classic"] = "bank_blue",
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """
    生成 16:9 商务风 PowerPoint 演示文稿 (.pptx)，包含封面、多种内容版式、页码、备注与收尾页。

    适用场景：汇报材料、经营分析演示、项目结题/方案路演 PPT 一键生成与导出下载。
    触发关键词：生成PPT、导出pptx、做幻灯片、汇报PPT、下载PPT、generate_ppt_deck。
    工具优先级：用户要求生成或导出 PPT/.pptx 文件时，必须**优先调用本工具**。

    Args:
        title: 演示文稿主标题（必填）。
        slides: 内容页数组，每项支持 layout(bullets|two_column|table|kpi|summary)、title、points、left_points、right_points、table({headers, rows})、kpis([{label, value, note}])、notes。
        subtitle: 可选封面副标题。
        author: 可选作者/部门名称。
        theme: 配色主题：bank_blue（金融蓝，默认）、emerald（翡翠绿）、classic（经典商务）。
        filename: 可选导出文件名（不含或含 .pptx 后缀）。
    """
    if not title or not title.strip():
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "title 不能为空。"}
    parsed_slides = _coerce_json(slides, list)
    if not isinstance(parsed_slides, list) or not parsed_slides:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "slides 必须是非空数组。"}

    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches, Pt

    palette = _PPT_THEMES.get((theme or "bank_blue").strip().lower(), _PPT_THEMES["bank_blue"])
    c_primary = RGBColor(*palette["primary"])
    c_accent = RGBColor(*palette["accent"])
    c_soft = RGBColor(*palette["soft_bg"])
    c_text = RGBColor(*palette["text"])
    c_muted = RGBColor(*palette["muted"])
    c_alt = RGBColor(*palette["table_alt"])
    c_white = RGBColor(255, 255, 255)

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    def _set_bg(slide: Any, color: RGBColor) -> None:
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = color

    def _add_rect(slide: Any, x: float, y: float, w: float, h: float, color: RGBColor) -> Any:
        shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
        shp.fill.solid()
        shp.fill.fore_color.rgb = color
        shp.line.fill.background()
        return shp

    def _add_text(slide: Any, x: float, y: float, w: float, h: float, text: str, size: float = 16, bold: bool = False, color: RGBColor = c_text, align: Any = PP_ALIGN.LEFT) -> Any:
        tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = tb.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        p.alignment = align
        r = p.add_run()
        r.text = text
        r.font.name = "Microsoft YaHei"
        r.font.size = Pt(size)
        r.font.bold = bold
        r.font.color.rgb = color
        return tb

    # 1. 封面页
    cover = prs.slides.add_slide(blank)
    _set_bg(cover, c_primary)
    _add_rect(cover, 0, 0, 0.35, 7.5, c_accent)
    _add_text(cover, 1.0, 2.2, 11.2, 1.6, title.strip(), size=40, bold=True, color=c_white)
    if subtitle and subtitle.strip():
        _add_text(cover, 1.0, 3.9, 10.5, 0.8, subtitle.strip(), size=20, color=RGBColor(219, 234, 254))
    meta_line = "  |  ".join(x for x in [(author or "").strip(), datetime.now(BEIJING_TZ).strftime("%Y年%m月")] if x)
    if meta_line:
        _add_text(cover, 1.0, 5.8, 10.0, 0.5, meta_line, size=14, color=RGBColor(191, 219, 254))

    total_pages = len(parsed_slides) + 2

    # 2. 内容页
    for idx, spec in enumerate(parsed_slides, start=1):
        if not isinstance(spec, dict):
            continue
        slide = prs.slides.add_slide(blank)
        _set_bg(slide, c_white)
        _add_rect(slide, 0, 0, 13.333, 0.14, c_accent)
        _add_rect(slide, 0.7, 1.18, 11.933, 0.02, c_soft)
        page_title = str(spec.get("title") or f"第 {idx} 节").strip()
        _add_text(slide, 0.7, 0.42, 11.5, 0.7, page_title, size=24, bold=True, color=c_primary)
        _add_text(slide, 11.8, 7.0, 1.0, 0.35, f"{idx + 1} / {total_pages}", size=10, color=c_muted, align=PP_ALIGN.RIGHT)
        if author and author.strip():
            _add_text(slide, 0.7, 7.0, 6.0, 0.35, author.strip(), size=10, color=c_muted)

        layout = str(spec.get("layout") or "bullets").strip().lower()
        points = [str(p) for p in (spec.get("points") or []) if str(p).strip()]

        if layout == "two_column":
            left_pts = [str(p) for p in (spec.get("left_points") or []) if str(p).strip()]
            right_pts = [str(p) for p in (spec.get("right_points") or []) if str(p).strip()]
            _add_rect(slide, 0.7, 1.5, 5.75, 5.1, c_soft)
            _add_rect(slide, 6.88, 1.5, 5.75, 5.1, c_soft)
            left_text = "\n\n".join(f"▪ {p}" for p in left_pts) or "（左栏要点）"
            right_text = "\n\n".join(f"▪ {p}" for p in right_pts) or "（右栏要点）"
            _add_text(slide, 1.0, 1.85, 5.15, 4.5, left_text, size=15, color=c_text)
            _add_text(slide, 7.18, 1.85, 5.15, 4.5, right_text, size=15, color=c_text)

        elif layout == "kpi":
            kpis = [k for k in (spec.get("kpis") or []) if isinstance(k, dict)][:4]
            if kpis:
                gap = 0.35
                card_w = (11.933 - gap * (len(kpis) - 1)) / len(kpis)
                for k_i, k in enumerate(kpis):
                    cx = 0.7 + k_i * (card_w + gap)
                    _add_rect(slide, cx, 1.7, card_w, 2.5, c_soft)
                    _add_rect(slide, cx, 1.7, card_w, 0.1, c_accent)
                    _add_text(slide, cx + 0.25, 2.0, card_w - 0.5, 0.5, str(k.get("label") or ""), size=14, color=c_muted, align=PP_ALIGN.CENTER)
                    _add_text(slide, cx + 0.2, 2.55, card_w - 0.4, 0.9, str(k.get("value") or "-"), size=30, bold=True, color=c_primary, align=PP_ALIGN.CENTER)
                    if k.get("note"):
                        _add_text(slide, cx + 0.25, 3.55, card_w - 0.5, 0.45, str(k["note"]), size=11, color=c_muted, align=PP_ALIGN.CENTER)
            if points:
                _add_text(slide, 0.7, 4.55, 11.9, 2.1, "\n".join(f"▪ {p}" for p in points), size=15, color=c_text)

        elif layout == "table" and isinstance(spec.get("table"), dict):
            tbl_spec = spec["table"]
            headers = [str(h) for h in (tbl_spec.get("headers") or [])]
            rows = tbl_spec.get("rows") or []
            if headers:
                shape_tbl = slide.shapes.add_table(1 + len(rows), len(headers), Inches(0.7), Inches(1.6), Inches(11.933), Inches(min(4.8, 0.55 * (1 + len(rows)))))
                tbl = shape_tbl.table
                for c_i, h in enumerate(headers):
                    cell = tbl.cell(0, c_i)
                    cell.fill.solid()
                    cell.fill.fore_color.rgb = c_primary
                    p = cell.text_frame.paragraphs[0]
                    p.alignment = PP_ALIGN.CENTER
                    r = p.add_run()
                    r.text = h
                    r.font.name = "Microsoft YaHei"
                    r.font.size = Pt(12)
                    r.font.bold = True
                    r.font.color.rgb = c_white
                for r_i, row in enumerate(rows, start=1):
                    for c_i in range(len(headers)):
                        val = row[c_i] if isinstance(row, (list, tuple)) and c_i < len(row) else (row.get(headers[c_i], "") if isinstance(row, dict) else "")
                        cell = tbl.cell(r_i, c_i)
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = c_alt if r_i % 2 == 0 else c_white
                        p = cell.text_frame.paragraphs[0]
                        r = p.add_run()
                        r.text = str("" if val is None else val)
                        r.font.name = "Microsoft YaHei"
                        r.font.size = Pt(11)
                        r.font.color.rgb = c_text

        elif layout == "summary":
            _add_rect(slide, 0.7, 1.65, 11.933, 4.7, c_soft)
            _add_rect(slide, 0.7, 1.65, 0.14, 4.7, c_accent)
            body = "\n\n".join(f"{p_i}. {p}" for p_i, p in enumerate(points, start=1)) or "核心结论总结"
            _add_text(slide, 1.15, 2.05, 11.1, 4.0, body, size=17, color=c_primary)

        else:
            body = "\n\n".join(f"▪ {p}" for p in points) or "（本页暂无要点）"
            _add_text(slide, 0.9, 1.65, 11.5, 4.9, body, size=16.5, color=c_text)

        notes = str(spec.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    # 3. 尾页
    closing = prs.slides.add_slide(blank)
    _set_bg(closing, c_primary)
    _add_rect(closing, 0, 7.32, 13.333, 0.18, c_accent)
    _add_text(closing, 1.0, 2.9, 11.333, 1.2, "谢谢聆听 · 敬请指导", size=38, bold=True, color=c_white, align=PP_ALIGN.CENTER)
    _add_text(closing, 1.0, 4.3, 11.333, 0.6, title.strip(), size=16, color=RGBColor(219, 234, 254), align=PP_ALIGN.CENTER)

    safe_name = _sanitize_filename(filename, title.strip(), ".pptx")
    artifact_id, target_path, download_url = _prepare_artifact_path(safe_name)
    prs.save(str(target_path))

    return {
        "success": True,
        "artifact_id": artifact_id,
        "filename": safe_name,
        "download_url": download_url,
        "markdown_link": f"[下载 {safe_name}]({download_url})",
        "slides_count": len(prs.slides),
        "theme": theme,
        "render_hint": "请在最终回复中原样输出 markdown_link 供用户点击下载该 PPT 演示文稿。",
    }


# =============================================================================
# Tool 5: 报表确定性清洗、筛选、分组汇总与导出 .xlsx
# =============================================================================
def _match_filter(row: Dict[str, Any], flt: Dict[str, Any]) -> bool:
    field = str(flt.get("field") or "").strip()
    op = str(flt.get("op") or "eq").strip().lower()
    target = flt.get("value")
    actual = row.get(field)

    if op in ("eq", "==", "="):
        a_num, t_num = _to_float(actual), _to_float(target)
        if a_num is not None and t_num is not None:
            return a_num == t_num
        return str(actual or "").strip() == str(target or "").strip()
    if op in ("ne", "!="):
        a_num, t_num = _to_float(actual), _to_float(target)
        if a_num is not None and t_num is not None:
            return a_num != t_num
        return str(actual or "").strip() != str(target or "").strip()
    if op == "contains":
        return str(target or "").strip().lower() in str(actual or "").strip().lower()
    if op == "in" and isinstance(target, (list, tuple, set)):
        return str(actual or "").strip() in {str(x).strip() for x in target}

    a_num, t_num = _to_float(actual), _to_float(target)
    if a_num is None or t_num is None:
        return False
    if op in ("gt", ">"):
        return a_num > t_num
    if op in ("gte", ">="):
        return a_num >= t_num
    if op in ("lt", "<"):
        return a_num < t_num
    if op in ("lte", "<="):
        return a_num <= t_num
    return True


@mcp.tool()
async def transform_excel_data(
    data: Optional[Union[List[Dict[str, Any]], str]] = None,
    table_text: Optional[str] = None,
    filters: Optional[Union[List[Dict[str, Any]], str]] = None,
    group_by: Optional[Union[List[str], str]] = None,
    aggregations: Optional[Union[List[Dict[str, Any]], str]] = None,
    sort_by: Optional[Union[Dict[str, Any], str]] = None,
    export_excel: bool = True,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """
    对表格数据进行纯 Python 确定性清洗、筛选、分组汇总（sum/avg/count/min/max）与排序，避免大模型口算误差，可选导出格式化 .xlsx。

    适用场景：按支行/部门/产品分组汇总指标、条件过滤明细、多维聚合计算并一键导出 Excel。
    触发关键词：数据清洗、分组汇总、聚合统计、表格筛选、透视汇总、导出汇总Excel、transform_excel_data。
    工具优先级：涉及表格数值计算、分组求均值/总和或筛选导出时，必须**优先调用本工具**，严禁手算或心算汇总结果。

    Args:
        data: 结构化对象数组（与 table_text 二选一）。
        table_text: Markdown 管道表格或 CSV/TSV 文本（与 data 二选一）。
        filters: 可选过滤条件列表，每项为 {field, op(eq|ne|gt|gte|lt|lte|contains|in), value}。
        group_by: 可选分组列名列表，例如 ["片区"] 或 ["支行", "产品"]。
        aggregations: 可选聚合规则列表，每项为 {field, func(sum|avg|count|min|max), alias}。
        sort_by: 可选排序规则 {field, order("asc"|"desc")}。
        export_excel: 是否同时生成格式化 .xlsx 下载文件（默认 True）。
        filename: 可选导出文件名。
    """
    records, err = _load_records(data, table_text)
    if err:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": err}

    parsed_filters = _coerce_json(filters, list) if filters is not None else []
    parsed_group_by = _coerce_json(group_by, list) if group_by is not None else []
    parsed_aggs = _coerce_json(aggregations, list) if aggregations is not None else []
    parsed_sort = _coerce_json(sort_by, dict) if sort_by is not None else None

    if isinstance(parsed_filters, list) and parsed_filters:
        working = [r for r in records if all(_match_filter(r, f) for f in parsed_filters if isinstance(f, dict))]
    else:
        working = list(records)

    group_cols = [str(g).strip() for g in (parsed_group_by or []) if str(g).strip()]
    agg_specs = [a for a in (parsed_aggs or []) if isinstance(a, dict) and str(a.get("field") or "").strip()]

    result_rows: List[Dict[str, Any]] = []
    if group_cols or agg_specs:
        buckets: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
        for row in working:
            key = tuple(str(row.get(gc, "")).strip() for gc in group_cols) if group_cols else ("__ALL__",)
            buckets.setdefault(key, []).append(row)

        for key, items in buckets.items():
            out_row: Dict[str, Any] = {}
            for i, gc in enumerate(group_cols):
                out_row[gc] = key[i]
            if not agg_specs:
                out_row["记录数"] = len(items)
            else:
                for spec in agg_specs:
                    field = str(spec["field"]).strip()
                    func = str(spec.get("func") or "sum").strip().lower()
                    alias = str(spec.get("alias") or f"{field}_{func}").strip()
                    nums = [n for n in (_to_float(it.get(field)) for it in items) if n is not None]
                    if func == "count":
                        out_row[alias] = len([it for it in items if it.get(field) not in (None, "")])
                    elif not nums:
                        out_row[alias] = 0
                    elif func == "sum":
                        out_row[alias] = _round_num(sum(nums), 4)
                    elif func == "avg":
                        out_row[alias] = _round_num(sum(nums) / len(nums), 4)
                    elif func == "min":
                        out_row[alias] = _round_num(min(nums), 4)
                    elif func == "max":
                        out_row[alias] = _round_num(max(nums), 4)
                    else:
                        out_row[alias] = _round_num(sum(nums), 4)
            result_rows.append(out_row)
    else:
        result_rows = working

    if isinstance(parsed_sort, dict) and parsed_sort.get("field"):
        sf = str(parsed_sort["field"]).strip()
        desc = str(parsed_sort.get("order") or "asc").strip().lower() == "desc"

        def _sort_key(r: Dict[str, Any]) -> Tuple[int, Any]:
            val = r.get(sf)
            num = _to_float(val)
            if num is not None:
                return (0, num)
            return (1, str(val or ""))

        result_rows.sort(key=_sort_key, reverse=desc)

    headers: List[str] = []
    seen: set[str] = set()
    for row in result_rows:
        for k in row.keys():
            if k not in seen:
                seen.add(k)
                headers.append(k)

    table_rows = [[row.get(h, "") for h in headers] for row in result_rows]
    md_preview = _rows_to_markdown(headers, table_rows, max_rows=50)

    response: Dict[str, Any] = {
        "success": True,
        "input_rows": len(records),
        "filtered_rows": len(working),
        "output_rows": len(result_rows),
        "headers": headers,
        "rows": result_rows,
        "markdown_table": md_preview,
    }

    if export_excel and headers:
        safe_name, _path, download_url, info = _write_excel_workbook_file(
            sheets=[{"name": "汇总结果", "headers": headers, "rows": result_rows, "summary_row": bool(group_cols or agg_specs)}],
            filename=filename,
            fallback_title="transformed_data",
        )
        response["artifact_id"] = info["artifact_id"]
        response["filename"] = safe_name
        response["download_url"] = download_url
        response["markdown_link"] = f"[下载 {safe_name}]({download_url})"
        response["render_hint"] = "请展示 markdown_table 汇总结果并在回复末尾附上 markdown_link 下载链接。"

    return response


if __name__ == "__main__":
    logger.info("Starting %s v%s on %s:%s", SERVICE_NAME, SERVICE_VERSION, HOST, PORT)
    mcp.run(transport="streamable-http", host=HOST, port=PORT)
