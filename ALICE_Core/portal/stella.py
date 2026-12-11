"""Shared whiteboard and deadline storage API for the Stella navigator."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field

import config
from portal.stella_ai_input import (
    MAX_AI_AUDIO_BYTES,
    StellaAiInputError,
    get_ai_job,
    start_audio_parse_job,
    start_text_parse_job,
)
from portal.stella_calendar import (
    compute_japan_holidays_for_range,
    export_calendar_csv,
    export_calendar_xlsx,
    normalize_calendar_data,
    parse_calendar_file,
)
from portal.stella_calendar_ocr import (
    MAX_OCR_UPLOAD_BYTES,
    STELLA_OCR_MODEL,
    StellaCalendarOcrError,
    get_ocr_job,
    is_pdf_supported,
    start_ocr_job,
)
from portal.stella_import import (
    MAX_IMPORT_BYTES,
    StellaImportError,
    export_members_csv,
    export_members_xlsx,
    parse_member_file,
)

router = APIRouter(tags=["Stella"])

_JST = timezone(timedelta(hours=9))
_LOCK = threading.Lock()
_ALLOWED_STATUS_CODES = {
    "REMOTE",
    "BUSINESS",
    "OUTING",
    "DIRECT_IN",
    "DIRECT_OUT",
    "VACATION",
    "AM_OFF",
    "PM_OFF",
    "HOLIDAY_WORK",
}


class StellaMember(BaseModel):
    id: str = Field(..., min_length=1, max_length=40)
    name: str = Field(..., min_length=1, max_length=80)
    dept: str = Field(default="", max_length=80)
    title: str = Field(default="", max_length=40)


class StellaCellEntry(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    code: str = Field(..., min_length=1, max_length=24)
    time: str = Field(default="", max_length=24)
    place: str = Field(default="", max_length=80)


class StellaDeadline(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    date: str = Field(..., min_length=10, max_length=10)
    title: str = Field(..., min_length=1, max_length=120)
    done: bool = False


class StellaCalendarDay(BaseModel):
    date: str = Field(..., min_length=10, max_length=10)
    name: str = Field(default="", max_length=60)


class StellaCalendarPayload(BaseModel):
    holidays: list[StellaCalendarDay] = Field(default_factory=list)
    workdays: list[StellaCalendarDay] = Field(default_factory=list)


class StellaBoardPayload(BaseModel):
    boardTitle: str = Field(default="大江事業所メンバー", min_length=1, max_length=80)
    members: list[StellaMember] = Field(default_factory=list)
    cellEntries: dict[str, list[StellaCellEntry]] = Field(default_factory=dict)
    deadlines: list[StellaDeadline] = Field(default_factory=list)
    calendar: StellaCalendarPayload | None = None


class StellaMemberExportPayload(BaseModel):
    format: str = Field(default="xlsx", pattern="^(xlsx|csv)$")
    members: list[StellaMember] | None = None


class StellaCalendarExportPayload(BaseModel):
    format: str = Field(default="xlsx", pattern="^(xlsx|csv)$")
    calendar: StellaCalendarPayload | None = None


class StellaAiParseTextPayload(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    defaultMemberId: str = Field(default="", max_length=40)


def _board_file_path() -> Path:
    runtime_dir = Path(config.DIR_RUNTIME)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    return runtime_dir / "stella_board.json"


def _now_iso() -> str:
    return datetime.now(_JST).isoformat(timespec="seconds")


def _default_board() -> dict[str, Any]:
    today = datetime.now(_JST).date()
    monday = today - timedelta(days=today.weekday())
    d0 = monday.isoformat()
    d1 = (monday + timedelta(days=1)).isoformat()
    d2 = (monday + timedelta(days=2)).isoformat()
    d3 = (monday + timedelta(days=3)).isoformat()
    d4 = (monday + timedelta(days=4)).isoformat()

    return {
        "boardTitle": "大江事業所メンバー",
        "members": [
            {"id": "EMP001", "name": "水野 高之", "dept": "所長室", "title": "副所長"},
            {"id": "EMP002", "name": "野津 誓吾", "dept": "第1設計G", "title": "G長"},
            {"id": "EMP003", "name": "西尾 澪", "dept": "第1設計G", "title": "GL"},
            {"id": "EMP004", "name": "成瀬 玲志", "dept": "第1設計G", "title": "SL"},
            {"id": "EMP005", "name": "浅野 拓哉", "dept": "第1設計G", "title": "SL"},
        ],
        "cellEntries": {
            f"EMP001_{d0}": [{"id": "e1", "code": "BUSINESS", "time": "", "place": "大阪支社"}],
            f"EMP001_{d1}": [{"id": "e2", "code": "BUSINESS", "time": "", "place": "大阪支社"}],
            f"EMP002_{d0}": [
                {"id": "e3", "code": "REMOTE", "time": "AM", "place": ""},
                {"id": "e4", "code": "DIRECT_OUT", "time": "13:00", "place": "本社"},
            ],
            f"EMP003_{d2}": [{"id": "e5", "code": "VACATION", "time": "", "place": ""}],
            f"EMP004_{d3}": [{"id": "e6", "code": "DIRECT_IN", "time": "09:30", "place": "小牧工場"}],
            f"EMP005_{d1}": [{"id": "e7", "code": "DIRECT_OUT", "time": "13:00", "place": "本社"}],
            f"EMP005_{d4}": [{"id": "e8", "code": "PM_OFF", "time": "", "place": ""}],
        },
        "deadlines": [
            {"id": "dl1", "date": (today + timedelta(days=2)).isoformat(), "title": "月次経費精算 申請締切", "done": False},
            {"id": "dl2", "date": (today + timedelta(days=4)).isoformat(), "title": "勤務表 提出締め (17:00)", "done": False},
        ],
        "calendar": {"holidays": [], "workdays": []},
        "updatedAt": _now_iso(),
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="stella_board_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_board() -> dict[str, Any]:
    path = _board_file_path()
    if not path.exists():
        data = _default_board()
        _atomic_write_json(path, data)
        return data
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Invalid board JSON root")
        raw["calendar"] = normalize_calendar_data(raw.get("calendar"))
        return raw
    except Exception:
        data = _default_board()
        _atomic_write_json(path, data)
        return data


@router.get("/stella/api/board", include_in_schema=False)
async def get_stella_board():
    """Return the shared Stella whiteboard state."""
    with _LOCK:
        return _load_board()


@router.put("/stella/api/board", include_in_schema=False)
async def save_stella_board(payload: StellaBoardPayload):
    """Persist the shared Stella whiteboard state."""
    if len(payload.members) > 200:
        raise HTTPException(status_code=400, detail="メンバー数が上限(200名)を超えています")
    if len(payload.deadlines) > 200:
        raise HTTPException(status_code=400, detail="締切件数が上限(200件)を超えています")

    cleaned_entries: dict[str, list[dict[str, str]]] = {}
    for key, entries in payload.cellEntries.items():
        if not isinstance(key, str) or "_" not in key or len(key) > 64:
            continue
        valid_list = []
        for entry in entries[:10]:
            if entry.code not in _ALLOWED_STATUS_CODES:
                continue
            valid_list.append({
                "id": entry.id.strip(),
                "code": entry.code,
                "time": entry.time.strip(),
                "place": entry.place.strip(),
            })
        if valid_list:
            cleaned_entries[key] = valid_list

    cleaned_deadlines = []
    for dl in payload.deadlines:
        try:
            date.fromisoformat(dl.date)
        except ValueError:
            continue
        cleaned_deadlines.append({
            "id": dl.id.strip(),
            "date": dl.date,
            "title": dl.title.strip(),
            "done": bool(dl.done),
        })

    with _LOCK:
        if payload.calendar is not None:
            calendar_data = normalize_calendar_data(payload.calendar.model_dump())
        else:
            existing = _load_board()
            calendar_data = normalize_calendar_data(existing.get("calendar"))

        data = {
            "boardTitle": payload.boardTitle.strip() or "大江事業所メンバー",
            "members": [
                {
                    "id": m.id.strip(),
                    "name": m.name.strip(),
                    "dept": m.dept.strip(),
                    "title": m.title.strip(),
                }
                for m in payload.members
            ],
            "cellEntries": cleaned_entries,
            "deadlines": cleaned_deadlines,
            "calendar": calendar_data,
            "updatedAt": _now_iso(),
        }
        _atomic_write_json(_board_file_path(), data)
    return data


@router.post("/stella/api/members/import", include_in_schema=False)
async def import_stella_members(file: UploadFile = File(...)):
    """Parse an uploaded .xlsx or .csv member list without mutating saved state."""
    raw_bytes = await file.read(MAX_IMPORT_BYTES + 1)
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=400, detail="ファイルサイズが上限（5MB）を超えています。")
    try:
        result = parse_member_file(file.filename or "", raw_bytes)
    except StellaImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "members": result.members,
        "warnings": result.warnings,
        "detectedFormat": result.detected_format,
        "sheetName": result.sheet_name,
        "headerDetected": result.header_detected,
    }


@router.post("/stella/api/members/export", include_in_schema=False)
async def export_stella_members(payload: StellaMemberExportPayload):
    """Export the current or draft Stella member list as .xlsx or .csv."""
    if payload.members is not None:
        rows = [
            {
                "id": m.id.strip(),
                "name": m.name.strip(),
                "dept": m.dept.strip(),
                "title": m.title.strip(),
            }
            for m in payload.members
        ]
    else:
        with _LOCK:
            rows = _load_board().get("members", [])

    stamp = datetime.now(_JST).strftime("%Y%m%d")
    if payload.format == "csv":
        content = export_members_csv(rows)
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="stella_members_{stamp}.csv"'
            },
        )

    content = export_members_xlsx(rows)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="stella_members_{stamp}.xlsx"'
        },
    )


@router.get("/stella/api/holidays/japan", include_in_schema=False)
async def get_japan_public_holidays(
    start_year: int = Query(..., ge=2000, le=2099),
    start_month: int = Query(1, ge=1, le=12),
    end_year: int = Query(..., ge=2000, le=2099),
    end_month: int = Query(12, ge=1, le=12),
):
    """Return Japanese national & substitute holidays within the requested month range."""
    if (end_year, end_month) < (start_year, start_month):
        raise HTTPException(status_code=400, detail="終了年月は開始年月以降にしてください。")
    if (end_year - start_year) * 12 + (end_month - start_month) > 36:
        raise HTTPException(status_code=400, detail="一度に取得できる範囲は36ヶ月までです。")
    return {
        "holidays": compute_japan_holidays_for_range(start_year, start_month, end_year, end_month),
    }


@router.post("/stella/api/holidays/import", include_in_schema=False)
async def import_stella_holidays(file: UploadFile = File(...)):
    """Parse an uploaded .xlsx or .csv company calendar file without mutating saved state."""
    raw_bytes = await file.read(MAX_IMPORT_BYTES + 1)
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=400, detail="ファイルサイズが上限（5MB）を超えています。")
    try:
        return parse_calendar_file(file.filename or "", raw_bytes)
    except StellaImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/stella/api/holidays/export", include_in_schema=False)
async def export_stella_holidays(payload: StellaCalendarExportPayload):
    """Export the current or draft company calendar as .xlsx or .csv."""
    if payload.calendar is not None:
        cal_data = normalize_calendar_data(payload.calendar.model_dump())
    else:
        with _LOCK:
            cal_data = normalize_calendar_data(_load_board().get("calendar"))

    stamp = datetime.now(_JST).strftime("%Y%m%d")
    if payload.format == "csv":
        content = export_calendar_csv(cal_data)
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="stella_holidays_{stamp}.csv"'
            },
        )

    content = export_calendar_xlsx(cal_data)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="stella_holidays_{stamp}.xlsx"'
        },
    )


@router.get("/stella/api/holidays/ocr-capabilities", include_in_schema=False)
async def get_stella_ocr_capabilities():
    """Return whether PDF rendering and Vision OCR are ready in this environment."""
    return {
        "pdfSupported": is_pdf_supported(),
        "model": STELLA_OCR_MODEL,
        "maxUploadBytes": MAX_OCR_UPLOAD_BYTES,
    }


@router.post("/stella/api/holidays/parse-document", status_code=202, include_in_schema=False)
async def start_stella_calendar_ocr(
    file: UploadFile = File(...),
    hint: str = Form(default=""),
    target_year: int | None = Form(default=None),
):
    """Start an async Vision OCR job for a company calendar PDF or image."""
    raw_bytes = await file.read(MAX_OCR_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_OCR_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="ファイルサイズが上限（15MB）を超えています。")
    try:
        job_id = start_ocr_job(
            filename=file.filename or "",
            raw_bytes=raw_bytes,
            hint=hint,
            target_year=target_year,
        )
    except StellaCalendarOcrError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"jobId": job_id, "status": "queued"}


@router.get("/stella/api/holidays/parse-document/{job_id}", include_in_schema=False)
async def poll_stella_calendar_ocr(job_id: str):
    """Return status and parsed result for a calendar OCR job."""
    job = get_ocr_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="解析ジョブが見つかりません（有効期限切れの可能性があります）。")
    return job


@router.post("/stella/api/ai-input/parse-text", status_code=202, include_in_schema=False)
async def start_stella_ai_text_parse(payload: StellaAiParseTextPayload):
    """Start an async AI schedule/deadline extraction job from natural-language text."""
    with _LOCK:
        board = _load_board()
    try:
        job_id = start_text_parse_job(
            text=payload.text,
            default_member_id=payload.defaultMemberId,
            board_snapshot=board,
        )
    except StellaAiInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"jobId": job_id, "status": "queued"}


@router.post("/stella/api/ai-input/parse-audio", status_code=202, include_in_schema=False)
async def start_stella_ai_audio_parse(
    file: UploadFile = File(...),
    defaultMemberId: str = Form(default=""),
):
    """Start an async AI schedule/deadline extraction job from uploaded/recorded audio."""
    raw_bytes = await file.read(MAX_AI_AUDIO_BYTES + 1)
    if len(raw_bytes) > MAX_AI_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="音声ファイルサイズが上限（15MB）を超えています。")
    with _LOCK:
        board = _load_board()
    try:
        job_id = start_audio_parse_job(
            filename=file.filename or "recording.webm",
            raw_bytes=raw_bytes,
            default_member_id=defaultMemberId,
            board_snapshot=board,
        )
    except StellaAiInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"jobId": job_id, "status": "queued"}


@router.get("/stella/api/ai-input/jobs/{job_id}", include_in_schema=False)
async def poll_stella_ai_input_job(job_id: str):
    """Return status and extracted entries/deadlines for an AI input job."""
    job = get_ai_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="解析ジョブが見つかりません（有効期限切れの可能性があります）。")
    return job
