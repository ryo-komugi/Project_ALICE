"""Company calendar, Japanese public holidays, and import/export helpers for Stella."""
from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import date, timedelta
from typing import Any

from portal.stella_import import (
    MAX_IMPORT_BYTES,
    StellaImportError,
    _col_index_to_letters,
    _normalize_header,
    _read_csv_rows,
    _read_xlsx_rows,
    _sanitize_xml_text,
)

MAX_CALENDAR_DAYS = 1000

_CAL_HEADER_ALIASES: dict[str, set[str]] = {
    "date": {"日付", "年月日", "日", "休日", "対象日", "date", "day"},
    "type": {"区分", "種別", "種類", "タイプ", "判定", "type", "kind", "category"},
    "name": {"名称", "休日名", "祝日名", "内容", "摘要", "備考", "メモ", "name", "title", "label", "note"},
}

_WORKDAY_TYPE_KEYWORDS = ("稼働", "出勤", "出社", "work")


def _parse_flexible_date(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None

    # Excel serial date (integer or float-like string)
    if re.fullmatch(r"\d{5}(?:\.\d+)?", text):
        serial = int(float(text))
        if 35000 <= serial <= 75000:
            return (date(1899, 12, 30) + timedelta(days=serial)).isoformat()

    # ISO-like: 2026-05-04, 2026/5/4, 2026.5.4
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:\b|T|\s|$)", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None

    # Japanese date: 2026年5月4日
    m_jp = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日", text)
    if m_jp:
        try:
            return date(int(m_jp.group(1)), int(m_jp.group(2)), int(m_jp.group(3))).isoformat()
        except ValueError:
            return None

    return None


def _clean_day_items(raw_items: Any) -> dict[str, str]:
    by_date: dict[str, str] = {}
    if not isinstance(raw_items, list):
        return by_date
    for item in raw_items:
        if isinstance(item, dict):
            iso = _parse_flexible_date(str(item.get("date", "")))
            name = str(item.get("name", "") or "").replace("\r", " ").replace("\n", " ").strip()[:60]
        elif isinstance(item, str):
            iso = _parse_flexible_date(item)
            name = ""
        else:
            continue
        if not iso:
            continue
        # Keep non-empty name if repeated
        if iso not in by_date or name:
            by_date[iso] = name
    return by_date


def normalize_calendar_data(raw: Any) -> dict[str, list[dict[str, str]]]:
    """Normalize Stella company calendar payload, resolving overlaps toward workdays."""
    if not isinstance(raw, dict):
        return {"holidays": [], "workdays": []}

    workday_map = _clean_day_items(raw.get("workdays"))
    holiday_map = _clean_day_items(raw.get("holidays"))

    # Workday override wins if the same date appears in both lists
    for iso in workday_map:
        holiday_map.pop(iso, None)

    holidays = [{"date": d, "name": holiday_map[d]} for d in sorted(holiday_map)[:MAX_CALENDAR_DAYS]]
    workdays = [{"date": d, "name": workday_map[d]} for d in sorted(workday_map)[:MAX_CALENDAR_DAYS]]
    return {"holidays": holidays, "workdays": workdays}


def merge_calendar_for_range(
    existing: Any,
    incoming: Any,
    start_date: str,
    end_date: str,
) -> dict[str, list[dict[str, str]]]:
    """Replace calendar entries within [start_date, end_date] while preserving dates outside the range."""
    base = normalize_calendar_data(existing)
    inc = normalize_calendar_data(incoming)

    kept_holidays = [
        item for item in base["holidays"]
        if item["date"] < start_date or item["date"] > end_date
    ]
    kept_workdays = [
        item for item in base["workdays"]
        if item["date"] < start_date or item["date"] > end_date
    ]
    in_range_holidays = [
        item for item in inc["holidays"]
        if start_date <= item["date"] <= end_date
    ]
    in_range_workdays = [
        item for item in inc["workdays"]
        if start_date <= item["date"] <= end_date
    ]
    return normalize_calendar_data({
        "holidays": kept_holidays + in_range_holidays,
        "workdays": kept_workdays + in_range_workdays,
    })


def is_working_day(target_date: date | str, calendar_data: dict[str, Any] | None) -> bool:
    """Return True if target_date is a working day under company calendar rules."""
    if isinstance(target_date, str):
        parsed = _parse_flexible_date(target_date)
        if not parsed:
            raise ValueError(f"Invalid date: {target_date}")
        d_obj = date.fromisoformat(parsed)
    else:
        d_obj = target_date

    iso = d_obj.isoformat()
    cal = calendar_data or {}
    workday_dates = {item.get("date") for item in cal.get("workdays", []) if isinstance(item, dict)}
    if iso in workday_dates:
        return True

    holiday_dates = {item.get("date") for item in cal.get("holidays", []) if isinstance(item, dict)}
    if iso in holiday_dates:
        return False

    return d_obj.weekday() < 5


def _nth_monday(year: int, month: int, nth: int) -> date:
    first = date(year, month, 1)
    offset = (0 - first.weekday()) % 7
    return first + timedelta(days=offset + (nth - 1) * 7)


def _vernal_equinox_day(year: int) -> int:
    return int(20.8431 + 0.242194 * (year - 1980) - int((year - 1980) / 4))


def _autumnal_equinox_day(year: int) -> int:
    return int(23.2488 + 0.242194 * (year - 1980) - int((year - 1980) / 4))


def compute_japan_holidays(year: int) -> list[dict[str, str]]:
    """Compute Japanese national & substitute holidays for a given year (2000-2099)."""
    if year < 2000 or year > 2099:
        raise ValueError("Year must be between 2000 and 2099")

    base: dict[date, str] = {
        date(year, 1, 1): "元日",
        _nth_monday(year, 1, 2): "成人の日",
        date(year, 2, 11): "建国記念の日",
        date(year, 2, 23): "天皇誕生日",
        date(year, 3, _vernal_equinox_day(year)): "春分の日",
        date(year, 4, 29): "昭和の日",
        date(year, 5, 3): "憲法記念日",
        date(year, 5, 4): "みどりの日",
        date(year, 5, 5): "こどもの日",
        _nth_monday(year, 7, 3): "海の日",
        date(year, 8, 11): "山の日",
        _nth_monday(year, 9, 3): "敬老の日",
        date(year, 9, _autumnal_equinox_day(year)): "秋分の日",
        _nth_monday(year, 10, 2): "スポーツの日",
        date(year, 11, 3): "文化の日",
        date(year, 11, 23): "勤労感謝の日",
    }

    # Citizens' holiday (国民の休日): weekday sandwiched between two national holidays
    citizens_days: dict[date, str] = {}
    for d in sorted(base):
        nxt = d + timedelta(days=2)
        mid = d + timedelta(days=1)
        if nxt in base and mid not in base and mid.weekday() != 6:
            citizens_days[mid] = "国民の休日"
    base.update(citizens_days)

    # Substitute holidays (振替休日)
    substitutes: dict[date, str] = {}
    all_so_far = set(base.keys())
    for d in sorted(base):
        if d.weekday() == 6:  # Sunday
            sub = d + timedelta(days=1)
            while sub in all_so_far:
                sub += timedelta(days=1)
            substitutes[sub] = "振替休日"
            all_so_far.add(sub)
    base.update(substitutes)

    return [{"date": d.isoformat(), "name": base[d]} for d in sorted(base)]


def compute_japan_holidays_for_range(
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
) -> list[dict[str, str]]:
    """Return Japanese public holidays falling within [start_year/start_month .. end_year/end_month]."""
    start_d = date(start_year, start_month, 1)
    if end_month == 12:
        end_d = date(end_year, 12, 31)
    else:
        end_d = date(end_year, end_month + 1, 1) - timedelta(days=1)

    results: list[dict[str, str]] = []
    for y in range(start_year, end_year + 1):
        for item in compute_japan_holidays(y):
            d = date.fromisoformat(item["date"])
            if start_d <= d <= end_d:
                results.append(item)
    return results


def _match_cal_header(text: str) -> str | None:
    key = _normalize_header(text)
    if not key:
        return None
    for field, aliases in _CAL_HEADER_ALIASES.items():
        if key in aliases:
            return field
    return None


def _detect_cal_header(rows: list[list[str]]) -> tuple[int, dict[str, int]] | None:
    for r_idx in range(min(len(rows), 10)):
        row = rows[r_idx]
        mapping: dict[str, int] = {}
        for c_idx, cell in enumerate(row):
            field = _match_cal_header(cell)
            if field and field not in mapping:
                mapping[field] = c_idx
        if "date" in mapping:
            return r_idx, mapping
    return None


def parse_calendar_file(filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """Parse an uploaded .xlsx or .csv file into company holidays and special workdays."""
    if not raw_bytes:
        raise StellaImportError("ファイルが空です。")
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise StellaImportError("ファイルサイズが上限（5MB）を超えています。")

    lower = (filename or "").strip().lower()
    is_zip = raw_bytes[:4] == b"PK\x03\x04"

    if lower.endswith(".xlsx") or (not lower.endswith(".csv") and is_zip):
        rows, sheet_name = _read_xlsx_rows(raw_bytes)
        fmt = "xlsx"
    elif lower.endswith(".xls"):
        raise StellaImportError("旧Excel形式（.xls）には未対応です。.xlsx または .csv 形式で保存してください。")
    else:
        rows = _read_csv_rows(raw_bytes)
        sheet_name = ""
        fmt = "csv"

    if not rows:
        raise StellaImportError("ファイル内にデータが見つかりませんでした。")

    detected = _detect_cal_header(rows)
    if detected is not None:
        header_idx, col_map = detected
        start_row = header_idx + 1
        has_header = True
    else:
        col_map = {"date": 0, "type": 1, "name": 2}
        start_row = 0
        has_header = False

    holidays: list[dict[str, str]] = []
    workdays: list[dict[str, str]] = []
    warnings: list[str] = []

    for r_idx in range(start_row, len(rows)):
        row = rows[r_idx]
        if not any((c or "").strip() for c in row):
            continue
        d_col = col_map.get("date", 0)
        raw_date = row[d_col] if d_col < len(row) else ""
        iso = _parse_flexible_date(raw_date)
        if not iso:
            warnings.append(f"{r_idx + 1}行目: 日付「{raw_date}」を認識できないためスキップしました。")
            continue

        t_col = col_map.get("type")
        raw_type = (row[t_col] if t_col is not None and t_col < len(row) else "").strip()
        n_col = col_map.get("name")
        raw_name = (row[n_col] if n_col is not None and n_col < len(row) else "").strip()[:60]

        is_work = any(kw in raw_type.lower() for kw in _WORKDAY_TYPE_KEYWORDS)
        if not has_header and not raw_name and raw_type and not is_work and "休" not in raw_type:
            raw_name = raw_type[:60]
        entry = {"date": iso, "name": raw_name}
        if is_work:
            workdays.append(entry)
        else:
            holidays.append(entry)

    normalized = normalize_calendar_data({"holidays": holidays, "workdays": workdays})
    if not normalized["holidays"] and not normalized["workdays"]:
        raise StellaImportError("有効な日付行が見つかりませんでした。「日付 / 区分 / 名称」形式、または日付列を入力してください。")

    return {
        "holidays": normalized["holidays"],
        "workdays": normalized["workdays"],
        "warnings": warnings[:20],
        "detectedFormat": fmt,
        "sheetName": sheet_name,
    }


def _calendar_rows_for_export(calendar_data: dict[str, Any]) -> list[list[str]]:
    cal = normalize_calendar_data(calendar_data)
    combined: list[tuple[str, str, str]] = []
    for h in cal["holidays"]:
        combined.append((h["date"], "会社休日", h.get("name", "")))
    for w in cal["workdays"]:
        combined.append((w["date"], "特別稼働日", w.get("name", "")))
    combined.sort(key=lambda x: x[0])
    return [[d, kind, name] for d, kind, name in combined]


def export_calendar_csv(calendar_data: dict[str, Any]) -> bytes:
    """Export company holidays & special workdays as UTF-8 BOM CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["日付", "区分", "名称"])
    for row in _calendar_rows_for_export(calendar_data):
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def export_calendar_xlsx(calendar_data: dict[str, Any]) -> bytes:
    """Export company holidays & special workdays as zero-dependency .xlsx."""
    headers = ["日付", "区分", "名称"]
    all_rows = [headers] + _calendar_rows_for_export(calendar_data)

    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(all_rows, start=1):
        style_id = "1" if r_idx == 1 else "2"
        cell_xml_parts: list[str] = []
        for c_idx, val in enumerate(row):
            ref = f"{_col_index_to_letters(c_idx)}{r_idx}"
            escaped = _sanitize_xml_text(val)
            cell_xml_parts.append(
                f'<c r="{ref}" t="inlineStr" s="{style_id}"><is><t xml:space="preserve">{escaped}</t></is></c>'
            )
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cell_xml_parts)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<cols>'
        '<col min="1" max="1" width="15" customWidth="1"/>'
        '<col min="2" max="2" width="16" customWidth="1"/>'
        '<col min="3" max="3" width="28" customWidth="1"/>'
        '</cols>'
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        '</worksheet>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Yu Gothic UI"/></font>'
        '<font><b/><sz val="11"/><color rgb="FF1E293B"/><name val="Yu Gothic UI"/></font>'
        '</fonts>'
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/></patternFill></fill>'
        '</fills>'
        '<borders count="2">'
        '<border><left/><right/><top/><bottom/><diagonal/></border>'
        '<border>'
        '<left style="thin"><color rgb="FFCBD5E1"/></left>'
        '<right style="thin"><color rgb="FFCBD5E1"/></right>'
        '<top style="thin"><color rgb="FFCBD5E1"/></top>'
        '<bottom style="thin"><color rgb="FFCBD5E1"/></bottom>'
        '<diagonal/>'
        '</border>'
        '</borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="49" fontId="1" fillId="2" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>'
        '<xf numFmtId="49" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>'
        '</cellXfs>'
        '</styleSheet>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="会社カレンダー" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()

