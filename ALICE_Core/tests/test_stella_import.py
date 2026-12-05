"""Unit and endpoint tests for Stella .xlsx / .csv member list import and export."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile

from portal import stella
from portal.stella_import import (
    MAX_MEMBERS,
    StellaImportError,
    export_members_csv,
    export_members_xlsx,
    parse_member_file,
)


def _build_custom_xlsx(shared_strings_xml: str, sheet_xml: str, sheet_name: str = "名簿") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '</Types>',
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>',
        )
        zf.writestr(
            "xl/workbook.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets>'
            f'</workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>',
        )
        if shared_strings_xml:
            zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_xlsx_export_and_import_roundtrip():
    members = [
        {"id": "00123", "name": "浅野 拓哉", "dept": "第1設計G", "title": "SL"},
        {"id": "EMP002", "name": "野津 誓吾", "dept": "第1設計G", "title": "G長"},
    ]
    xlsx_bytes = export_members_xlsx(members)
    result = parse_member_file("members.xlsx", xlsx_bytes)
    assert result.detected_format == "xlsx"
    assert result.sheet_name == "メンバー一覧"
    assert result.header_detected is True
    assert result.warnings == []
    assert result.members == members


def test_csv_export_and_import_roundtrip_and_cp932():
    members = [
        {"id": "00123", "name": "水野 高之", "dept": "所長室", "title": "副所長"},
        {"id": "EMP004", "name": "成瀬 玲志", "dept": "第1設計G", "title": "SL"},
    ]
    csv_bytes = export_members_csv(members)
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    result = parse_member_file("members.csv", csv_bytes)
    assert result.detected_format == "csv"
    assert result.members == members

    # Shift-JIS (CP932) + alias headers + extra column
    sjis_csv = "社員番号,名前,部署,備考,職位\r\n1001,山田 太郎,第2設計G,メモ,課長\r\n".encode("cp932")
    res_sjis = parse_member_file("roster.csv", sjis_csv)
    assert res_sjis.members == [{"id": "1001", "name": "山田 太郎", "dept": "第2設計G", "title": "課長"}]


def test_xlsx_strips_japanese_phonetic_and_handles_sparse_cells_and_split_names():
    sst = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<si><t>社員名簿 2026</t></si>'
        '<si><t>社員番号</t></si>'
        '<si><t>姓</t></si>'
        '<si><t>名</t></si>'
        '<si><t>グループ</t></si>'
        '<si><t>役職</t></si>'
        '<si><t>浅野</t><rPh sb="0" eb="2"><t>アサノ</t></rPh></si>'
        '<si><t>拓哉</t><rPh sb="0" eb="2"><t>タクヤ</t></rPh></si>'
        '<si><t>第1設計G</t></si>'
        '<si><t>SL</t></si>'
        '</sst>'
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        '<row r="2">'
        '<c r="A2" t="s"><v>1</v></c>'
        '<c r="B2" t="s"><v>2</v></c>'
        '<c r="C2" t="s"><v>3</v></c>'
        '<c r="D2" t="s"><v>4</v></c>'
        '<c r="E2" t="s"><v>5</v></c>'
        '</row>'
        '<row r="3">'
        '<c r="A3"><v>1001.0</v></c>'
        '<c r="B3" t="s"><v>6</v></c>'
        '<c r="C3" t="s"><v>7</v></c>'
        '<c r="E3" t="s"><v>9</v></c>'
        '</row>'
        '</sheetData>'
        '</worksheet>'
    )
    xlsx_bytes = _build_custom_xlsx(sst, sheet, sheet_name="社員一覧")
    res = parse_member_file("custom.xlsx", xlsx_bytes)
    assert res.sheet_name == "社員一覧"
    assert res.members == [{"id": "1001", "name": "浅野 拓哉", "dept": "", "title": "SL"}]


def test_import_validation_errors():
    dup_csv = "社員ID,氏名\nEMP001,A\nEMP001,B\n".encode("utf-8")
    with pytest.raises(StellaImportError, match="重複"):
        parse_member_file("dup.csv", dup_csv)

    with pytest.raises(StellaImportError, match="旧Excel"):
        parse_member_file("old.xls", b"\xd0\xcf\x11\xe0")

    too_many = "社員ID,氏名\n" + "\n".join(f"E{i:04d},User{i}" for i in range(MAX_MEMBERS + 1))
    with pytest.raises(StellaImportError, match="上限"):
        parse_member_file("big.csv", too_many.encode("utf-8"))


@pytest.mark.anyio
async def test_stella_endpoints_import_export_and_id_tracking(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(stella.config, "DIR_RUNTIME", str(tmp_path))

    board = await stella.get_stella_board()
    original_members = board["members"]
    original_entries = board["cellEntries"]

    # Export xlsx and verify it parses right back
    exp_payload = stella.StellaMemberExportPayload(
        format="xlsx",
        members=[stella.StellaMember(**m) for m in original_members],
    )
    exp_resp = await stella.export_stella_members(exp_payload)
    assert exp_resp.status_code == 200
    assert "spreadsheetml" in exp_resp.media_type
    parsed_back = parse_member_file("exported.xlsx", exp_resp.body)
    assert parsed_back.members == original_members

    # Import reordered/updated CSV via endpoint (preview only, must not mutate saved board)
    reordered_csv = (
        "社員ID,氏名,所属,役職\n"
        "EMP005,浅野 拓哉,第2設計G,GL\n"
        "EMP001,水野 高之,所長室,所長\n"
        "EMP999,新入 社員,第1設計G,担当\n"
    ).encode("utf-8-sig")
    upload = UploadFile(filename="update.csv", file=io.BytesIO(reordered_csv))
    imp_data = await stella.import_stella_members(upload)
    assert [m["id"] for m in imp_data["members"]] == ["EMP005", "EMP001", "EMP999"]
    assert imp_data["detectedFormat"] == "csv"

    # Saved board must remain unchanged until explicit save
    still_init = await stella.get_stella_board()
    assert still_init["members"] == original_members

    # Save reordered list while keeping existing cellEntries keyed by member ID
    save_payload = stella.StellaBoardPayload(
        boardTitle=board["boardTitle"],
        members=[stella.StellaMember(**m) for m in imp_data["members"]],
        cellEntries={
            k: [stella.StellaCellEntry(**e) for e in v]
            for k, v in original_entries.items()
        },
        deadlines=[stella.StellaDeadline(**d) for d in board["deadlines"]],
    )
    saved = await stella.save_stella_board(save_payload)
    assert [m["id"] for m in saved["members"]] == ["EMP005", "EMP001", "EMP999"]
    assert saved["cellEntries"] == original_entries

    # Invalid upload raises 400
    bad_upload = UploadFile(filename="bad.xlsx", file=io.BytesIO(b"not-a-zip"))
    with pytest.raises(HTTPException) as exc_info:
        await stella.import_stella_members(bad_upload)
    assert exc_info.value.status_code == 400

