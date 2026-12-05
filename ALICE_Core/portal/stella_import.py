"""Zero-dependency .xlsx and .csv member list import/export for Stella."""
from __future__ import annotations

import csv
import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

MAX_IMPORT_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_XML_BYTES = 20 * 1024 * 1024  # 20 MB uncompressed guard
MAX_MEMBERS = 200
MAX_SCAN_ROWS = 2000

_HEADER_ALIASES: dict[str, set[str]] = {
    "id": {
        "社員id", "id", "社員番号", "従業員番号", "従業員id", "社員コード",
        "職員番号", "職員id", "番号", "empid", "employeeid", "staffid", "no", "no.",
    },
    "name": {
        "氏名", "名前", "社員名", "メンバー名", "フルネーム", "氏名漢字",
        "お名前", "name", "fullname", "membername",
    },
    "last_name": {"姓", "苗字", "名字", "lastname", "familyname", "surname"},
    "first_name": {"名", "下の名前", "firstname", "givenname"},
    "dept": {
        "所属", "部署", "部署名", "所属部署", "グループ", "グループ名",
        "課", "チーム", "部門", "dept", "department", "group", "section", "team",
    },
    "title": {
        "役職", "役職名", "職位", "肩書", "肩書き", "ポジション",
        "title", "role", "position",
    },
}


class StellaImportError(ValueError):
    """Raised when an uploaded member file cannot be parsed or validated."""


@dataclass
class MemberImportResult:
    members: list[dict[str, str]]
    warnings: list[str]
    detected_format: str
    sheet_name: str = ""
    header_detected: bool = False


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _normalize_header(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "").strip().lower()
    norm = re.sub(r"\([^)]*\)", "", norm)
    norm = re.sub(r"[\s_\-\/　]+", "", norm)
    return norm


def _match_header_field(text: str) -> str | None:
    key = _normalize_header(text)
    if not key:
        return None
    for field, aliases in _HEADER_ALIASES.items():
        if key in aliases:
            return field
    return None


def _col_ref_to_index(cell_ref: str) -> int | None:
    match = re.match(r"^([A-Za-z]+)", cell_ref or "")
    if not match:
        return None
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _extract_xml_text_no_phonetic(elem: ET.Element) -> str:
    """Extract visible text from <si> or <is>, excluding Japanese <rPh> phonetic runs."""
    parts: list[str] = []
    for child in elem:
        lname = _local_name(child.tag)
        if lname == "rPh":
            continue
        if lname == "t":
            parts.append(child.text or "")
        elif lname == "r":
            for sub in child:
                if _local_name(sub.tag) == "t":
                    parts.append(sub.text or "")
    return "".join(parts)


def _read_zip_member_limited(zf: zipfile.ZipFile, name: str) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > MAX_XML_BYTES:
        raise StellaImportError("Excelファイル内部のデータサイズが大きすぎます。")
    data = zf.read(name)
    if len(data) > MAX_XML_BYTES:
        raise StellaImportError("Excelファイル内部のデータサイズが大きすぎます。")
    return data


def _resolve_first_sheet(zf: zipfile.ZipFile) -> tuple[str, str]:
    """Return (sheet_name, zip_entry_path) for the first visible worksheet."""
    names = set(zf.namelist())
    if "xl/workbook.xml" in names:
        wb_root = ET.fromstring(_read_zip_member_limited(zf, "xl/workbook.xml"))
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = ET.fromstring(_read_zip_member_limited(zf, "xl/_rels/workbook.xml.rels"))
            for rel in rels_root:
                if _local_name(rel.tag) != "Relationship":
                    continue
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    if target.startswith("/"):
                        resolved = target.lstrip("/")
                    elif target.startswith("xl/"):
                        resolved = target
                    else:
                        resolved = f"xl/{target}"
                    rels_map[rid] = resolved

        candidates: list[tuple[bool, str, str]] = []
        for elem in wb_root.iter():
            if _local_name(elem.tag) != "sheet":
                continue
            sheet_name = elem.attrib.get("name", "Sheet1")
            state = elem.attrib.get("state", "visible")
            rid = ""
            for attr_k, attr_v in elem.attrib.items():
                if _local_name(attr_k) == "id":
                    rid = attr_v
                    break
            target_path = rels_map.get(rid, "")
            if target_path and target_path in names:
                is_visible = state not in ("hidden", "veryHidden")
                candidates.append((is_visible, sheet_name, target_path))

        for is_visible, sheet_name, target_path in candidates:
            if is_visible:
                return sheet_name, target_path
        if candidates:
            return candidates[0][1], candidates[0][2]

    for fallback in ("xl/worksheets/sheet1.xml",):
        if fallback in names:
            return "Sheet1", fallback

    ws_files = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
    if ws_files:
        return "Sheet1", ws_files[0]

    raise StellaImportError("Excelファイル内にワークシートが見つかりませんでした。")


def _normalize_numeric_str(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if re.fullmatch(r"-?\d+\.0+", val):
        return val.split(".", 1)[0]
    return val


def _read_xlsx_rows(raw_bytes: bytes) -> tuple[list[list[str]], str]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise StellaImportError("有効な .xlsx ファイルではありません（古い .xls 形式の場合は .xlsx または .csv で保存し直してください）。") from exc

    with zf:
        sheet_name, sheet_path = _resolve_first_sheet(zf)
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst_root = ET.fromstring(_read_zip_member_limited(zf, "xl/sharedStrings.xml"))
            for child in sst_root:
                if _local_name(child.tag) == "si":
                    shared_strings.append(_extract_xml_text_no_phonetic(child))

        sheet_root = ET.fromstring(_read_zip_member_limited(zf, sheet_path))
        rows: list[list[str]] = []
        for elem in sheet_root.iter():
            if _local_name(elem.tag) != "row":
                continue
            if len(rows) >= MAX_SCAN_ROWS:
                break
            row_values: dict[int, str] = {}
            next_col = 0
            for cell in elem:
                if _local_name(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r", "")
                col_idx = _col_ref_to_index(ref)
                if col_idx is None:
                    col_idx = next_col
                next_col = col_idx + 1

                cell_type = cell.attrib.get("t", "")
                val = ""
                if cell_type == "inlineStr":
                    for sub in cell:
                        if _local_name(sub.tag) == "is":
                            val = _extract_xml_text_no_phonetic(sub)
                            break
                else:
                    v_text = ""
                    for sub in cell:
                        if _local_name(sub.tag) == "v":
                            v_text = sub.text or ""
                            break
                    if cell_type == "s":
                        try:
                            s_idx = int(v_text)
                            val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                        except ValueError:
                            val = ""
                    elif cell_type in ("str", "b", "e"):
                        val = v_text
                    else:
                        val = _normalize_numeric_str(v_text)
                row_values[col_idx] = val

            if not row_values:
                rows.append([])
            else:
                max_col = max(row_values.keys())
                rows.append([row_values.get(i, "") for i in range(max_col + 1)])

    return rows, sheet_name


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "cp932", "utf-8"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _read_csv_rows(raw_bytes: bytes) -> list[list[str]]:
    text = _decode_csv_bytes(raw_bytes)
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = "\t" if ("\t" in first_line and "," not in first_line) else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows: list[list[str]] = []
    for row in reader:
        if len(rows) >= MAX_SCAN_ROWS:
            break
        rows.append(row)
    return rows


def _detect_header_mapping(rows: list[list[str]]) -> tuple[int, dict[str, int]] | None:
    scan_limit = min(len(rows), 10)
    for row_idx in range(scan_limit):
        row = rows[row_idx]
        mapping: dict[str, int] = {}
        for col_idx, cell in enumerate(row):
            field = _match_header_field(cell)
            if field and field not in mapping:
                mapping[field] = col_idx
        has_name = ("name" in mapping) or ("last_name" in mapping)
        if len(mapping) >= 2 and ("id" in mapping or has_name):
            return row_idx, mapping
    return None


def _clean_cell(row: list[str], idx: int | None, max_len: int) -> str:
    if idx is None or idx < 0 or idx >= len(row):
        return ""
    val = (row[idx] or "").replace("\r", " ").replace("\n", " ").strip()
    return val[:max_len]


def _parse_rows_to_members(
    rows: list[list[str]],
    detected_format: str,
    sheet_name: str = "",
) -> MemberImportResult:
    if not rows:
        raise StellaImportError("ファイル内にデータが見つかりませんでした。")

    detected = _detect_header_mapping(rows)
    if detected is not None:
        header_row_idx, col_map = detected
        start_row = header_row_idx + 1
        header_detected = True
    else:
        col_map = {"id": 0, "name": 1, "dept": 2, "title": 3}
        start_row = 0
        header_detected = False

    members: list[dict[str, str]] = []
    warnings: list[str] = []
    seen_ids: dict[str, int] = {}

    for row_idx in range(start_row, len(rows)):
        row = rows[row_idx]
        if not any((c or "").strip() for c in row):
            continue

        excel_row_num = row_idx + 1
        emp_id = _clean_cell(row, col_map.get("id"), 40)

        if "name" in col_map:
            name = _clean_cell(row, col_map.get("name"), 80)
        else:
            last_n = _clean_cell(row, col_map.get("last_name"), 40)
            first_n = _clean_cell(row, col_map.get("first_name"), 40)
            name = " ".join(p for p in (last_n, first_n) if p)[:80]

        dept = _clean_cell(row, col_map.get("dept"), 80)
        title = _clean_cell(row, col_map.get("title"), 40)

        if not emp_id or not name:
            warnings.append(f"{excel_row_num}行目: 社員IDまたは氏名が空のためスキップしました。")
            continue

        if emp_id in seen_ids:
            raise StellaImportError(
                f"社員ID「{emp_id}」が重複しています（{seen_ids[emp_id]}行目と{excel_row_num}行目）。重複を解消してから再取込してください。"
            )
        seen_ids[emp_id] = excel_row_num

        members.append({
            "id": emp_id,
            "name": name,
            "dept": dept,
            "title": title,
        })

        if len(members) > MAX_MEMBERS:
            raise StellaImportError(f"メンバー数が上限（{MAX_MEMBERS}名）を超えています。")

    if not members:
        raise StellaImportError(
            "有効なメンバー行が見つかりませんでした。1行目に「社員ID / 氏名 / 所属 / 役職」の見出しを置くか、左から順にデータを入力してください。"
        )

    return MemberImportResult(
        members=members,
        warnings=warnings[:20],
        detected_format=detected_format,
        sheet_name=sheet_name,
        header_detected=header_detected,
    )


def parse_member_file(filename: str, raw_bytes: bytes) -> MemberImportResult:
    """Parse an uploaded .xlsx or .csv file into Stella member dictionaries."""
    if not raw_bytes:
        raise StellaImportError("ファイルが空です。")
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise StellaImportError("ファイルサイズが上限（5MB）を超えています。")

    lower_name = (filename or "").strip().lower()
    is_zip_sig = raw_bytes[:4] == b"PK\x03\x04"

    if lower_name.endswith(".xlsx") or (not lower_name.endswith(".csv") and is_zip_sig):
        rows, sheet_name = _read_xlsx_rows(raw_bytes)
        return _parse_rows_to_members(rows, detected_format="xlsx", sheet_name=sheet_name)

    if lower_name.endswith(".csv") or lower_name.endswith(".tsv") or not is_zip_sig:
        if lower_name.endswith(".xls"):
            raise StellaImportError("旧Excel形式（.xls）には未対応です。.xlsx または .csv 形式で保存してから取り込んでください。")
        rows = _read_csv_rows(raw_bytes)
        return _parse_rows_to_members(rows, detected_format="csv")

    raise StellaImportError("対応していないファイル形式です。.xlsx または .csv ファイルを選択してください。")


def export_members_csv(members: list[dict[str, Any]]) -> bytes:
    """Export Stella members to UTF-8 with BOM CSV (Excel-safe)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["社員ID", "氏名", "所属", "役職"])
    for m in members:
        writer.writerow([
            str(m.get("id", "")).strip(),
            str(m.get("name", "")).strip(),
            str(m.get("dept", "")).strip(),
            str(m.get("title", "")).strip(),
        ])
    return buf.getvalue().encode("utf-8-sig")


def _col_index_to_letters(idx: int) -> str:
    letters = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def _sanitize_xml_text(text: str) -> str:
    # XML 1.0 disallows most control chars except tab/LF/CR
    cleaned = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", text or "")
    return xml_escape(cleaned)


def export_members_xlsx(members: list[dict[str, Any]]) -> bytes:
    """Export Stella members to a valid, zero-dependency .xlsx workbook."""
    headers = ["社員ID", "氏名", "所属", "役職"]
    all_rows = [headers] + [
        [
            str(m.get("id", "")).strip(),
            str(m.get("name", "")).strip(),
            str(m.get("dept", "")).strip(),
            str(m.get("title", "")).strip(),
        ]
        for m in members
    ]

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
        '<col min="1" max="1" width="14" customWidth="1"/>'
        '<col min="2" max="2" width="22" customWidth="1"/>'
        '<col min="3" max="3" width="22" customWidth="1"/>'
        '<col min="4" max="4" width="16" customWidth="1"/>'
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
        '<sheets><sheet name="メンバー一覧" sheetId="1" r:id="rId1"/></sheets>'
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

