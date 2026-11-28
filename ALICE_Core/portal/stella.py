"""Shared whiteboard and deadline storage API for the Stella navigator."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import config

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


class StellaBoardPayload(BaseModel):
    boardTitle: str = Field(default="大江事業所メンバー", min_length=1, max_length=80)
    members: list[StellaMember] = Field(default_factory=list)
    cellEntries: dict[str, list[StellaCellEntry]] = Field(default_factory=dict)
    deadlines: list[StellaDeadline] = Field(default_factory=list)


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
        "updatedAt": _now_iso(),
    }

    with _LOCK:
        _atomic_write_json(_board_file_path(), data)
    return data
