"""Tests for Stella company calendar, Japanese public holidays, and Vision OCR pipeline."""
from __future__ import annotations

import io
import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image, ImageDraw

from portal import stella, stella_calendar, stella_calendar_ocr


def test_japan_holidays_2026_includes_citizens_and_substitute_holidays():
    h_2026 = stella_calendar.compute_japan_holidays(2026)
    by_date = {item["date"]: item["name"] for item in h_2026}

    assert by_date["2026-01-01"] == "元日"
    assert by_date["2026-01-12"] == "成人の日"
    assert by_date["2026-03-20"] == "春分の日"
    # 2026-05-03 (Sun) -> substitute on 2026-05-06 (Wed)
    assert by_date["2026-05-06"] == "振替休日"
    # 2026-09-21 (Respect for the Aged) + 2026-09-23 (Autumnal Equinox) -> 2026-09-22 Citizens' Holiday
    assert by_date["2026-09-21"] == "敬老の日"
    assert by_date["2026-09-22"] == "国民の休日"
    assert by_date["2026-09-23"] == "秋分の日"

    # Fiscal year range 2026-04 .. 2027-03
    fy_2026 = stella_calendar.compute_japan_holidays_for_range(2026, 4, 2027, 3)
    fy_dates = {item["date"] for item in fy_2026}
    assert "2026-01-01" not in fy_dates
    assert "2026-04-29" in fy_dates
    assert "2027-01-01" in fy_dates
    assert "2027-03-21" in fy_dates


def test_is_working_day_precedence():
    cal = {
        "holidays": [{"date": "2026-08-13", "name": "夏季休暇"}],
        "workdays": [{"date": "2026-12-05", "name": "土曜出勤"}],
    }
    # Normal weekday
    assert stella_calendar.is_working_day(date(2026, 12, 4), cal) is True
    # Company holiday on weekday
    assert stella_calendar.is_working_day(date(2026, 8, 13), cal) is False
    # Normal Sunday
    assert stella_calendar.is_working_day(date(2026, 12, 6), cal) is False
    # Special workday on Saturday
    assert stella_calendar.is_working_day(date(2026, 12, 5), cal) is True

    # If same date appears in both, normalization resolves toward workday
    norm = stella_calendar.normalize_calendar_data({
        "holidays": [{"date": "2026-12-05", "name": "休日"}],
        "workdays": [{"date": "2026-12-05", "name": "出勤"}],
    })
    assert norm["holidays"] == []
    assert norm["workdays"] == [{"date": "2026-12-05", "name": "出勤"}]


def test_calendar_xlsx_csv_roundtrip_and_excel_serial_date():
    cal = {
        "holidays": [
            {"date": "2026-05-04", "name": "GW"},
            {"date": "2026-08-13", "name": "夏季休暇"},
        ],
        "workdays": [
            {"date": "2026-07-18", "name": "土曜出勤"},
        ],
    }
    xlsx_bytes = stella_calendar.export_calendar_xlsx(cal)
    parsed_xlsx = stella_calendar.parse_calendar_file("holidays.xlsx", xlsx_bytes)
    assert parsed_xlsx["holidays"] == cal["holidays"]
    assert parsed_xlsx["workdays"] == cal["workdays"]

    csv_bytes = stella_calendar.export_calendar_csv(cal)
    parsed_csv = stella_calendar.parse_calendar_file("holidays.csv", csv_bytes)
    assert parsed_csv["holidays"] == cal["holidays"]
    assert parsed_csv["workdays"] == cal["workdays"]

    # Excel serial number 46146 -> 2026-05-04
    serial_csv = "日付,区分,名称\n46146,会社休日,GW\n2026/7/18,特別稼働日,土曜出勤\n".encode("cp932")
    parsed_serial = stella_calendar.parse_calendar_file("serial.csv", serial_csv)
    assert parsed_serial["holidays"] == [{"date": "2026-05-04", "name": "GW"}]
    assert parsed_serial["workdays"] == [{"date": "2026-07-18", "name": "土曜出勤"}]


def test_pdf_rendering_with_pypdfium2():
    assert stella_calendar_ocr.is_pdf_supported() is True
    img = Image.new("RGB", (600, 800), "white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 40), "2026 Company Calendar", fill="black")
    pdf_buf = io.BytesIO()
    img.save(pdf_buf, format="PDF")

    pages = stella_calendar_ocr.render_document_to_images("calendar.pdf", pdf_buf.getvalue())
    assert len(pages) == 1
    assert pages[0].mode == "RGB"
    assert pages[0].width > 600 and pages[0].height > 800


def test_two_pass_ocr_pipeline_and_verification_mocked(monkeypatch):
    @contextmanager
    def _dummy_lock(*args, **kwargs):
        yield

    monkeypatch.setattr(stella_calendar_ocr, "acquire_gpu_lock", _dummy_lock)

    calls = []

    def _fake_ollama(image, system_prompt, user_prompt, model=None):
        calls.append(user_prompt)
        if len(calls) == 1:
            # Pass 1 overview: 2026-01 .. 2026-12 (52*2 + 1? Let's compute exact weekends in 2026: 104 days)
            # 2026-01-01 is Thu -> 365 days; 52 weeks (104 weekend days) + Thu -> 104 weekend days
            return {
                "calendar_type": "annual_grid",
                "start_year": 2026,
                "start_month": 1,
                "end_year": 2026,
                "end_month": 12,
                "reported_annual_holidays": 105,
                "holiday_visual_rule": "赤色網掛け",
                "workday_visual_rule": "白背景",
            }
        # Pass 2 slices: deliberately include a normal Saturday (2026-12-05) in weekday_holidays to test filtering,
        # plus real weekday holidays (2026-01-01, 2026-05-04) and 1 Saturday workday (2026-07-18)
        return {
            "weekday_holidays": [
                {"date": "2026-01-01", "name": "元日"},
                {"date": "2026-05-04", "name": "みどりの日"},
                {"date": "2026-12-05", "name": "誤認識された土曜"},
            ],
            "weekend_workdays": [
                {"date": "2026-07-18", "name": "土曜出勤"},
                {"date": "2026-07-20", "name": "誤認識された平日"},
            ],
        }

    monkeypatch.setattr(stella_calendar_ocr, "_call_ollama_vision", _fake_ollama)

    img = Image.new("RGB", (800, 1100), "white")
    png_buf = io.BytesIO()
    img.save(png_buf, format="PNG")

    res = stella_calendar_ocr.analyze_calendar_document(
        "cal_2026.png",
        png_buf.getvalue(),
        hint="赤色が休日",
        target_year=2026,
    )
    # 1 overview + 3 vertical slices for portrait image
    assert len(calls) == 4
    assert [h["date"] for h in res["holidays"]] == ["2026-01-01", "2026-05-04"]
    assert [w["date"] for w in res["workdays"]] == ["2026-07-18"]
    # 2026 has 104 weekend days + 2 weekday holidays - 1 weekend workday = 105 -> matches reported 105!
    assert res["verification"]["reported"] == 105
    assert res["verification"]["calculated"] == 105
    assert res["verification"]["status"] == "matched"


@pytest.mark.anyio
async def test_stella_board_calendar_backward_compat_and_endpoints(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(stella.config, "DIR_RUNTIME", str(tmp_path))

    # Write legacy stella_board.json without 'calendar' key
    legacy_file = tmp_path / "stella_board.json"
    legacy_file.write_text(
        json.dumps({
            "boardTitle": "Legacy",
            "members": [{"id": "EMP001", "name": "浅野 拓哉", "dept": "第1設計G", "title": "SL"}],
            "cellEntries": {},
            "deadlines": [],
        }),
        encoding="utf-8",
    )

    loaded = await stella.get_stella_board()
    assert loaded["calendar"] == {"holidays": [], "workdays": []}

    # Save with HOLIDAY_WORK entry & company calendar
    payload = stella.StellaBoardPayload(
        boardTitle="大江事業所メンバー",
        members=[stella.StellaMember(id="EMP001", name="浅野 拓哉", dept="第1設計G", title="SL")],
        cellEntries={
            "EMP001_2026-12-05": [
                stella.StellaCellEntry(id="e1", code="HOLIDAY_WORK", time="09:00", place="大江"),
            ],
        },
        deadlines=[],
        calendar=stella.StellaCalendarPayload(
            holidays=[stella.StellaCalendarDay(date="2026-12-29", name="年末休暇")],
            workdays=[stella.StellaCalendarDay(date="2026-12-05", name="特別稼働日")],
        ),
    )
    saved = await stella.save_stella_board(payload)
    assert saved["cellEntries"]["EMP001_2026-12-05"][0]["code"] == "HOLIDAY_WORK"
    assert saved["calendar"]["holidays"] == [{"date": "2026-12-29", "name": "年末休暇"}]

    # Saving without calendar preserves existing calendar
    payload_no_cal = stella.StellaBoardPayload(
        boardTitle="大江事業所メンバー",
        members=[stella.StellaMember(id="EMP001", name="浅野 拓哉", dept="第1設計G", title="SL")],
        cellEntries={},
        deadlines=[],
    )
    saved_preserve = await stella.save_stella_board(payload_no_cal)
    assert saved_preserve["calendar"] == saved["calendar"]

    # Japan holidays endpoint
    jp = await stella.get_japan_public_holidays(start_year=2026, start_month=4, end_year=2027, end_month=3)
    assert any(h["date"] == "2026-09-22" for h in jp["holidays"])

    # Capabilities endpoint
    caps = await stella.get_stella_ocr_capabilities()
    assert caps["pdfSupported"] is True
    assert "gemma4" in caps["model"]

    # Export & import calendar endpoints
    exp = await stella.export_stella_holidays(stella.StellaCalendarExportPayload(format="xlsx"))
    assert exp.status_code == 200
    imp = await stella.import_stella_holidays(UploadFile(filename="cal.xlsx", file=io.BytesIO(exp.body)))
    assert imp["holidays"] == [{"date": "2026-12-29", "name": "年末休暇"}]
    assert imp["workdays"] == [{"date": "2026-12-05", "name": "特別稼働日"}]

    # Missing OCR job returns 404
    with pytest.raises(HTTPException) as exc:
        await stella.poll_stella_calendar_ocr("nonexistent")
    assert exc.value.status_code == 404


def test_merge_calendar_for_range_preserves_other_fiscal_years():
    existing = {
        "holidays": [
            {"date": "2026-05-04", "name": "みどりの日"},
            {"date": "2026-08-13", "name": "夏季休暇"},
            {"date": "2027-01-01", "name": "元日"},
            {"date": "2027-05-03", "name": "旧2027データ"},
        ],
        "workdays": [
            {"date": "2026-07-18", "name": "土曜出勤2026"},
            {"date": "2027-07-17", "name": "旧2027出勤"},
        ],
    }
    incoming_fy2027 = {
        "holidays": [
            {"date": "2027-04-29", "name": "昭和の日"},
            {"date": "2028-01-01", "name": "元日"},
        ],
        "workdays": [
            {"date": "2027-10-09", "name": "土曜出勤2027"},
        ],
    }

    merged = stella_calendar.merge_calendar_for_range(
        existing,
        incoming_fy2027,
        "2027-04-01",
        "2028-03-31",
    )
    assert merged["holidays"] == [
        {"date": "2026-05-04", "name": "みどりの日"},
        {"date": "2026-08-13", "name": "夏季休暇"},
        {"date": "2027-01-01", "name": "元日"},
        {"date": "2027-04-29", "name": "昭和の日"},
        {"date": "2028-01-01", "name": "元日"},
    ]
    assert merged["workdays"] == [
        {"date": "2026-07-18", "name": "土曜出勤2026"},
        {"date": "2027-10-09", "name": "土曜出勤2027"},
    ]


def test_ocr_replace_bounds_for_single_month_and_fiscal_annual(monkeypatch):
    @contextmanager
    def _dummy_lock(*args, **kwargs):
        yield

    monkeypatch.setattr(stella_calendar_ocr, "acquire_gpu_lock", _dummy_lock)

    img = Image.new("RGB", (600, 400), "white")
    png_buf = io.BytesIO()
    img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    # Case 1: single_month (2026-08)
    responses_single = iter([
        {
            "calendar_type": "single_month",
            "start_year": 2026,
            "start_month": 8,
            "end_year": 2026,
            "end_month": 8,
            "reported_annual_holidays": None,
            "holiday_visual_rule": "赤",
            "workday_visual_rule": "白",
        },
        {
            "weekday_holidays": [{"date": "2026-08-13", "name": "夏季休暇"}],
            "weekend_workdays": [],
        },
    ])
    monkeypatch.setattr(
        stella_calendar_ocr,
        "_call_ollama_vision",
        lambda *a, **kw: next(responses_single),
    )
    res_single = stella_calendar_ocr.analyze_calendar_document("aug.png", png_bytes, target_year=2026)
    assert res_single["period"]["replaceStartDate"] == "2026-08-01"
    assert res_single["period"]["replaceEndDate"] == "2026-08-31"

    # Case 2: fiscal annual_grid (2027-04 .. 2028-03)
    responses_fy = iter([
        {
            "calendar_type": "annual_grid",
            "start_year": 2027,
            "start_month": 4,
            "end_year": 2028,
            "end_month": 3,
            "reported_annual_holidays": 120,
            "holiday_visual_rule": "赤",
            "workday_visual_rule": "白",
        },
        {"weekday_holidays": [{"date": "2027-04-29", "name": "昭和の日"}], "weekend_workdays": []},
        {"weekday_holidays": [{"date": "2028-01-01", "name": ""}], "weekend_workdays": []},
    ])
    monkeypatch.setattr(
        stella_calendar_ocr,
        "_call_ollama_vision",
        lambda *a, **kw: next(responses_fy),
    )
    res_fy = stella_calendar_ocr.analyze_calendar_document("fy2027.png", png_bytes, target_year=2027)
    assert res_fy["period"]["mode"] == "fiscal"
    assert res_fy["period"]["displayYear"] == 2027
    assert res_fy["period"]["replaceStartDate"] == "2027-04-01"
    assert res_fy["period"]["replaceEndDate"] == "2028-03-31"
