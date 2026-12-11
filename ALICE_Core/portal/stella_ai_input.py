"""Natural-language & audio schedule/deadline extraction via local AI for Stella."""
from __future__ import annotations

import base64
import calendar
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from hub.gpu_lock import acquire_gpu_lock

logger = logging.getLogger("ALICE_Core.StellaAiInput")

_JST = timezone(timedelta(hours=9))
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_VOICE_ENV_PYTHON = _PROJECT_ROOT / "myenv" / "voice_env" / "bin" / "python"

OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
STELLA_AI_OLLAMA_URL = os.environ.get("STELLA_AI_OLLAMA_URL", f"{OLLAMA_BASE_URL}/api/chat")
STELLA_AI_MODEL = os.environ.get("STELLA_AI_MODEL", "gemma4:e4b")
STELLA_AI_AUDIO_MODEL = os.environ.get("STELLA_AI_AUDIO_MODEL", STELLA_AI_MODEL)
STELLA_AI_AUDIO_ENGINE = os.environ.get("STELLA_AI_AUDIO_ENGINE", "gemma4").strip().lower()
STELLA_AI_THINK = os.environ.get("STELLA_AI_THINK", "false").strip().lower() in ("1", "true", "yes")
STELLA_AI_TIMEOUT_SEC = int(os.environ.get("STELLA_AI_TIMEOUT_SEC", "120"))

MAX_AI_TEXT_LENGTH = 2000
MAX_AI_AUDIO_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_AI_AUDIO_DURATION_SEC = 65
MIN_AI_AUDIO_DURATION_SEC = 0.2
MAX_AI_JOBS = 20
AI_JOB_TTL_SEC = 3600

_WEEKDAYS_JA = "月火水木金土日"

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

_STATUS_ALIASES: dict[str, str] = {
    "REMOTE": "REMOTE",
    "在宅": "REMOTE",
    "テレワーク": "REMOTE",
    "リモート": "REMOTE",
    "BUSINESS": "BUSINESS",
    "出張": "BUSINESS",
    "OUTING": "OUTING",
    "外出": "OUTING",
    "DIRECT_IN": "DIRECT_IN",
    "直行": "DIRECT_IN",
    "DIRECT_OUT": "DIRECT_OUT",
    "直退": "DIRECT_OUT",
    "直帰": "DIRECT_OUT",
    "VACATION": "VACATION",
    "有休": "VACATION",
    "有給": "VACATION",
    "休暇": "VACATION",
    "全休": "VACATION",
    "休み": "VACATION",
    "AM_OFF": "AM_OFF",
    "AM休": "AM_OFF",
    "午前休": "AM_OFF",
    "午前有休": "AM_OFF",
    "PM_OFF": "PM_OFF",
    "PM休": "PM_OFF",
    "午後休": "PM_OFF",
    "午後有休": "PM_OFF",
    "HOLIDAY_WORK": "HOLIDAY_WORK",
    "休出": "HOLIDAY_WORK",
    "休日出勤": "HOLIDAY_WORK",
}

_JOBS_LOCK = threading.Lock()
_AI_JOBS: dict[str, dict[str, Any]] = {}


class StellaAiInputError(Exception):
    """Raised when Stella AI input validation or execution fails."""


def _month_end_date(d: date) -> date:
    last_day = calendar.monthrange(d.year, d.month)[1]
    return date(d.year, d.month, last_day)


def _normalize_name_key(val: str) -> str:
    return re.sub(r"[\s　]+", "", str(val or "")).lower()


def _parse_json_response(content: str) -> dict[str, Any] | None:
    text = (content or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _build_system_prompt(
    today: date,
    members: list[dict[str, Any]],
    default_member_id: str,
    include_transcript: bool = False,
) -> str:
    this_monday = today - timedelta(days=today.weekday())
    this_sunday = this_monday + timedelta(days=6)
    next_monday = this_monday + timedelta(days=7)
    next_sunday = this_monday + timedelta(days=13)
    after_next_monday = this_monday + timedelta(days=14)
    after_next_sunday = this_monday + timedelta(days=20)
    month_end = _month_end_date(today)

    cal_lines = []
    for offset in range(-7, 46):
        d = today + timedelta(days=offset)
        cal_lines.append(f"{d.isoformat()} ({_WEEKDAYS_JA[d.weekday()]})")
    cal_str = "\n".join(cal_lines)

    member_lines = []
    default_member_label = default_member_id
    for m in members:
        mid = str(m.get("id", "")).strip()
        mname = str(m.get("name", "")).strip()
        dept = str(m.get("dept", "")).strip()
        title = str(m.get("title", "")).strip()
        meta = "・".join(p for p in (dept, title) if p)
        member_lines.append(f"- {mid}: {mname}" + (f" ({meta})" if meta else ""))
        if mid == default_member_id:
            default_member_label = f"{mid} ({mname})"
    members_str = "\n".join(member_lines) if member_lines else "- (メンバー未登録)"

    transcript_schema = '  "transcript": "音声の文字起こし全文",\n' if include_transcript else ""
    audio_note = (
        "- 音声内の人名は上記の「メンバー一覧」の苗字・氏名を優先して正確に聞き取り、`transcript` に自然な日本語で文字起こしを含めてください。\n"
        "- 音声が無音・雑音のみで言葉が聞き取れない場合や予定の話が含まれない場合は、メンバー一覧から推測して創作せず、必ず `transcript` を空文字 `""` にし、`entries` と `deadlines` も空配列 `[]` を返してください。\n"
        if include_transcript
        else ""
    )

    return f"""あなたは職場ホワイトボード「Stella」の入力支援AIです。
ユーザーの日本語入力から、メンバーの勤怠・行動予定（entries）と職場の共有締切・行事（deadlines）を抽出し、必ず指定されたJSON形式のみを返してください。

## 基準日と相対日付ルール
今日: {today.isoformat()} ({_WEEKDAYS_JA[today.weekday()]})
- 今週: {this_monday.isoformat()} (月) 〜 {this_sunday.isoformat()} (日)
- 来週: {next_monday.isoformat()} (月) 〜 {next_sunday.isoformat()} (日)
- 再来週: {after_next_monday.isoformat()} (月) 〜 {after_next_sunday.isoformat()} (日)
- 月末: {month_end.isoformat()} ({_WEEKDAYS_JA[month_end.weekday()]})
※複数日にまたがる予定（例: 火〜木、月・水）は、必ず1日ごとに個別の entry に展開してください。

## 日付・曜日対応表（今日から-7日〜+45日）
{cal_str}

## メンバー一覧
{members_str}
※主語（誰の予定か）が省略された場合は、デフォルトメンバー {default_member_label} の予定として扱ってください。

## ステータスコード一覧 (code)
- REMOTE: 在宅（テレワーク・リモート）
- BUSINESS: 出張
- OUTING: 外出（上記以外の外出）
- DIRECT_IN: 直行
- DIRECT_OUT: 直退（直帰）
- VACATION: 有休（全休・有給・休暇）
- AM_OFF: AM休（午前休）
- PM_OFF: PM休（午後休）
- HOLIDAY_WORK: 休出（休日出勤）

## 出力JSONスキーマ
{{
{transcript_schema}  "entries": [
    {{
      "memberId": "EMP005",
      "date": "YYYY-MM-DD",
      "code": "BUSINESS",
      "time": "",
      "place": "大阪"
    }}
  ],
  "deadlines": [
    {{
      "date": "YYYY-MM-DD",
      "title": "経費精算"
    }}
  ]
}}

## 注意事項
{audio_note}- `place` には行き先・相手先・補足のみを入れ、ステータス名（「出張」「直退」「在宅」など）を重複して書かないでください。
- `time` は時刻や時間帯の指定がある場合のみ入れ（例: "13:00", "09:30", "AM", "PM"）、指定がなければ空文字 `""` にしてください。
- 締切・提出物・職場共通行事は `entries` ではなく `deadlines` に入れてください。
- JSON以外の説明文やマークダウン装飾は一切出力しないでください。
"""


def _resolve_member_id(
    raw_val: Any,
    members: list[dict[str, Any]],
    fallback_id: str,
    warnings: list[str],
) -> str:
    raw = str(raw_val or "").strip()
    id_map = {str(m.get("id", "")).strip(): str(m.get("id", "")).strip() for m in members if m.get("id")}
    id_lower_map = {k.lower(): k for k in id_map}

    if raw in id_map:
        return raw
    if raw.lower() in id_lower_map:
        return id_lower_map[raw.lower()]

    key = _normalize_name_key(raw)
    if key:
        for m in members:
            mid = str(m.get("id", "")).strip()
            mname = str(m.get("name", "")).strip()
            if _normalize_name_key(mname) == key:
                return mid
        for m in members:
            mid = str(m.get("id", "")).strip()
            mname = str(m.get("name", "")).strip()
            parts = [p for p in re.split(r"[\s　]+", mname) if p]
            if any(_normalize_name_key(p) == key for p in parts):
                return mid
            mkey = _normalize_name_key(mname)
            if mkey and (key in mkey or mkey in key):
                return mid

    if raw:
        warnings.append(f"メンバー '{raw}' を特定できなかったため、既定メンバー({fallback_id})に割り当てました。")
    return fallback_id


def _resolve_status_code(raw_val: Any, warnings: list[str]) -> str:
    raw = str(raw_val or "").strip()
    upper = raw.upper()
    if upper in _ALLOWED_STATUS_CODES:
        return upper
    if raw in _STATUS_ALIASES:
        return _STATUS_ALIASES[raw]
    if upper in _STATUS_ALIASES:
        return _STATUS_ALIASES[upper]
    for alias, code in _STATUS_ALIASES.items():
        if alias in raw:
            return code
    warnings.append(f"種別 '{raw or '(空)'}' を認識できなかったため「外出(OUTING)」として読み込みました。")
    return "OUTING"


def _normalize_ai_result(
    parsed: dict[str, Any],
    members: list[dict[str, Any]],
    default_member_id: str,
    elapsed_sec: float,
    transcript: str | None = None,
    audio_duration_sec: float | None = None,
    engine: str = "text",
    model_name: str = STELLA_AI_MODEL,
) -> dict[str, Any]:
    warnings: list[str] = []
    valid_ids = [str(m.get("id", "")).strip() for m in members if str(m.get("id", "")).strip()]
    fallback_id = default_member_id if default_member_id in valid_ids else (valid_ids[0] if valid_ids else "")

    norm_entries: list[dict[str, str]] = []
    raw_entries = parsed.get("entries")
    if isinstance(raw_entries, list):
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            raw_date = str(item.get("date", "") or "").strip()
            try:
                parsed_date = date.fromisoformat(raw_date)
            except ValueError:
                warnings.append(f"動静の日付 '{raw_date}' を解釈できないためスキップしました。")
                continue
            if not fallback_id and not members:
                warnings.append("メンバーが登録されていないため動静をスキップしました。")
                continue

            member_id = _resolve_member_id(
                item.get("memberId") or item.get("member") or item.get("name"),
                members,
                fallback_id,
                warnings,
            )
            code = _resolve_status_code(item.get("code") or item.get("status"), warnings)
            time_str = str(item.get("time", "") or "").strip()[:24]
            place_str = str(item.get("place") or item.get("detail") or "").strip()[:80]
            norm_entries.append(
                {
                    "memberId": member_id,
                    "date": parsed_date.isoformat(),
                    "code": code,
                    "time": time_str,
                    "place": place_str,
                }
            )

    norm_deadlines: list[dict[str, str]] = []
    raw_deadlines = parsed.get("deadlines")
    if isinstance(raw_deadlines, list):
        for item in raw_deadlines:
            if not isinstance(item, dict):
                continue
            raw_date = str(item.get("date", "") or "").strip()
            try:
                parsed_date = date.fromisoformat(raw_date)
            except ValueError:
                warnings.append(f"締切の日付 '{raw_date}' を解釈できないためスキップしました。")
                continue
            title = str(item.get("title", "") or "").strip()[:120]
            if not title:
                warnings.append(f"締切({parsed_date.isoformat()})のタイトルが空のためスキップしました。")
                continue
            norm_deadlines.append({"date": parsed_date.isoformat(), "title": title})

    if not norm_entries and not norm_deadlines:
        warnings.append("予定や締切を抽出できませんでした。日付や内容を変えて再試行してください。")

    resolved_transcript = transcript
    if resolved_transcript is None and "transcript" in parsed:
        raw_t = parsed.get("transcript")
        resolved_transcript = str(raw_t).strip() if raw_t is not None else ""

    out: dict[str, Any] = {
        "entries": norm_entries,
        "deadlines": norm_deadlines,
        "warnings": warnings[:20],
        "model": model_name,
        "engine": engine,
        "elapsedSec": round(elapsed_sec, 2),
    }
    if resolved_transcript is not None:
        out["transcript"] = resolved_transcript[:MAX_AI_TEXT_LENGTH]
    if audio_duration_sec is not None:
        out["audioDurationSec"] = round(audio_duration_sec, 2)
    return out


def _post_ollama_chat(model: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": STELLA_AI_THINK,
        "format": "json",
        "keep_alive": "5m",
        "options": {"temperature": 0.1},
    }
    try:
        resp = requests.post(STELLA_AI_OLLAMA_URL, json=payload, timeout=STELLA_AI_TIMEOUT_SEC)
    except requests.RequestException as exc:
        raise StellaAiInputError(f"Ollamaサーバー({STELLA_AI_OLLAMA_URL})への接続に失敗しました: {exc}") from exc

    if resp.status_code != 200:
        raise StellaAiInputError(f"Ollamaエラー (HTTP {resp.status_code}): {resp.text[:240]}")

    data = resp.json()
    content = ""
    if isinstance(data, dict):
        msg = data.get("message")
        if isinstance(msg, dict):
            content = str(msg.get("content", "") or "")
        elif "response" in data:
            content = str(data.get("response", "") or "")

    parsed = _parse_json_response(content)
    if parsed is None:
        raise StellaAiInputError("AIの応答をJSONとして解析できませんでした。入力表現を変えて再試行してください。")
    return parsed


def _call_ollama_text(system_prompt: str, user_text: str) -> dict[str, Any]:
    return _post_ollama_chat(
        STELLA_AI_MODEL,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
    )


def _call_ollama_audio(system_prompt: str, wav_bytes: bytes) -> dict[str, Any]:
    wav_b64 = base64.b64encode(wav_bytes).decode("ascii")
    return _post_ollama_chat(
        STELLA_AI_AUDIO_MODEL,
        [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": "添付した音声をそのまま聞き取り、聞こえた内容の文字起こし（transcript）と予定・締切のJSONを返してください。無音や聞き取れない場合は推測せず空配列と空文字を返してください。",
                "images": [wav_b64],
            },
        ],
    )


def _convert_audio_to_wav16k(filename: str, raw_bytes: bytes) -> tuple[bytes, float]:
    """Convert uploaded audio bytes into 16kHz mono 16-bit PCM WAV using ffmpeg."""
    raw_ext = Path(filename or "").suffix.lower()
    safe_ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext) else ".webm"

    with tempfile.TemporaryDirectory(prefix="stella_audio_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        in_path = tmp_path / f"input{safe_ext}"
        out_path = tmp_path / "audio_16k.wav"
        in_path.write_bytes(raw_bytes)

        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(in_path),
            "-t",
            str(MAX_AI_AUDIO_DURATION_SEC),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            "-f",
            "wav",
            str(out_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception as exc:
            raise StellaAiInputError(
                "音声ファイルの変換に失敗しました。対応形式（WebM/WAV/MP3/M4A/OGG）でお試しください。"
            ) from exc

        if proc.returncode != 0 or not out_path.exists():
            logger.warning("ffmpeg conversion failed (%s): %s", proc.returncode, (proc.stderr or "")[:300])
            raise StellaAiInputError(
                "音声ファイルの変換に失敗しました。対応形式（WebM/WAV/MP3/M4A/OGG）でお試しください。"
            )

        try:
            with wave.open(str(out_path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate() or 16000
                duration_sec = frames / float(rate)
        except Exception as exc:
            raise StellaAiInputError("変換後の音声データの読み取りに失敗しました。") from exc

        if duration_sec < MIN_AI_AUDIO_DURATION_SEC:
            raise StellaAiInputError("音声が短すぎます。もう少しはっきり話してから停止してください。")

        return out_path.read_bytes(), duration_sec


def _transcribe_with_whisper(wav_bytes: bytes, members: list[dict[str, Any]]) -> str:
    """Fallback transcription using ALICE_Transcript's voice_env faster-whisper."""
    if not _VOICE_ENV_PYTHON.exists():
        raise StellaAiInputError("Whisper実行環境 (voice_env) が見つかりません。")

    names = [str(m.get("name", "")).strip() for m in members if str(m.get("name", "")).strip()]
    vocab = "在宅 出張 外出 直行 直退 有休 午前休 午後休 休出 締切"
    initial_prompt = " ".join(names + [vocab]).strip()

    with tempfile.TemporaryDirectory(prefix="stella_whisper_") as tmp_dir:
        wav_path = Path(tmp_dir) / "clip.wav"
        wav_path.write_bytes(wav_bytes)
        py_script = (
            "import json, sys; "
            "from faster_whisper import WhisperModel; "
            "m = WhisperModel('deepdml/faster-whisper-large-v3-turbo-ct2', device='cuda', compute_type='float16', local_files_only=True); "
            "segs, _ = m.transcribe(sys.argv[1], language='ja', beam_size=5, vad_filter=True, initial_prompt=sys.argv[2]); "
            "print(json.dumps({'text': ''.join(s.text for s in segs).strip()}, ensure_ascii=False))"
        )
        try:
            proc = subprocess.run(
                [str(_VOICE_ENV_PYTHON), "-c", py_script, str(wav_path), initial_prompt],
                capture_output=True,
                text=True,
                timeout=90,
            )
        except Exception as exc:
            raise StellaAiInputError(f"Whisper文字起こしに失敗しました: {exc}") from exc

        if proc.returncode != 0:
            raise StellaAiInputError(f"Whisper文字起こしエラー: {(proc.stderr or '')[:240]}")

        last_line = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
        try:
            data = json.loads(last_line)
            return str(data.get("text", "") or "").strip()
        except json.JSONDecodeError as exc:
            raise StellaAiInputError("Whisper出力の解析に失敗しました。") from exc


def _cleanup_old_jobs() -> None:
    now = time.time()
    expired = [jid for jid, job in _AI_JOBS.items() if now - job.get("created_ts", 0) > AI_JOB_TTL_SEC]
    for jid in expired:
        _AI_JOBS.pop(jid, None)
    if len(_AI_JOBS) > MAX_AI_JOBS:
        ordered = sorted(_AI_JOBS.items(), key=lambda kv: kv[1].get("created_ts", 0))
        for jid, _ in ordered[: len(_AI_JOBS) - MAX_AI_JOBS]:
            _AI_JOBS.pop(jid, None)


def _enqueue_ai_job(
    worker_fn: Callable[[Callable[[str, int], None]], dict[str, Any]],
) -> str:
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _cleanup_old_jobs()
        _AI_JOBS[job_id] = {
            "jobId": job_id,
            "status": "queued",
            "progressText": "解析ジョブを準備中...",
            "progressPct": 10,
            "result": None,
            "error": None,
            "created_ts": time.time(),
        }

    def update_progress(msg: str, pct: int) -> None:
        with _JOBS_LOCK:
            job = _AI_JOBS.get(job_id)
            if job:
                job["status"] = "running"
                job["progressText"] = msg
                job["progressPct"] = pct

    def runner() -> None:
        try:
            result = worker_fn(update_progress)
            with _JOBS_LOCK:
                job = _AI_JOBS.get(job_id)
                if job:
                    job["status"] = "done"
                    job["progressText"] = "解析完了"
                    job["progressPct"] = 100
                    job["result"] = result
        except Exception as exc:
            logger.exception("Stella AI input job %s failed", job_id)
            with _JOBS_LOCK:
                job = _AI_JOBS.get(job_id)
                if job:
                    job["status"] = "error"
                    job["progressText"] = "解析エラー"
                    job["progressPct"] = 100
                    job["error"] = str(exc)

    thread = threading.Thread(target=runner, daemon=True, name=f"stella-ai-{job_id}")
    thread.start()
    return job_id


def _prepare_members(default_member_id: str, board_snapshot: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    members = [dict(m) for m in (board_snapshot.get("members") or []) if isinstance(m, dict)]
    valid_ids = [str(m.get("id", "")).strip() for m in members if str(m.get("id", "")).strip()]
    resolved_default = default_member_id.strip()
    if resolved_default not in valid_ids:
        resolved_default = valid_ids[0] if valid_ids else ""
    return members, resolved_default


def start_text_parse_job(
    text: str,
    default_member_id: str,
    board_snapshot: dict[str, Any],
) -> str:
    """Enqueue an async natural-language schedule extraction job and return its jobId."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise StellaAiInputError("解析する文章を入力してください。")
    if len(cleaned) > MAX_AI_TEXT_LENGTH:
        raise StellaAiInputError(f"入力文章が長すぎます（最大{MAX_AI_TEXT_LENGTH}文字）。")

    members, resolved_default = _prepare_members(default_member_id, board_snapshot)

    def worker(update_progress: Callable[[str, int], None]) -> dict[str, Any]:
        update_progress("GPU待機中...", 20)
        today = datetime.now(_JST).date()
        system_prompt = _build_system_prompt(today, members, resolved_default, include_transcript=False)

        t0 = time.monotonic()
        with acquire_gpu_lock(timeout=180.0, step_name="stella_ai_input"):
            update_progress(f"{STELLA_AI_MODEL} で予定を抽出中...", 55)
            parsed = _call_ollama_text(system_prompt, cleaned)
        elapsed = time.monotonic() - t0

        update_progress("抽出結果を検証中...", 90)
        return _normalize_ai_result(
            parsed,
            members,
            resolved_default,
            elapsed,
            engine="text",
            model_name=STELLA_AI_MODEL,
        )

    return _enqueue_ai_job(worker)


def start_audio_parse_job(
    filename: str,
    raw_bytes: bytes,
    default_member_id: str,
    board_snapshot: dict[str, Any],
) -> str:
    """Enqueue an async audio schedule extraction job and return its jobId."""
    if not raw_bytes:
        raise StellaAiInputError("音声ファイルが空です。")
    if len(raw_bytes) > MAX_AI_AUDIO_BYTES:
        raise StellaAiInputError("音声ファイルサイズが上限（15MB）を超えています。")

    members, resolved_default = _prepare_members(default_member_id, board_snapshot)

    def worker(update_progress: Callable[[str, int], None]) -> dict[str, Any]:
        update_progress("音声を変換中...", 15)
        wav_bytes, duration_sec = _convert_audio_to_wav16k(filename, raw_bytes)

        update_progress("GPU待機中...", 30)
        today = datetime.now(_JST).date()

        t0 = time.monotonic()
        transcript_text: str | None = None
        if STELLA_AI_AUDIO_ENGINE == "whisper":
            system_prompt = _build_system_prompt(today, members, resolved_default, include_transcript=False)
            with acquire_gpu_lock(timeout=180.0, step_name="stella_ai_audio"):
                update_progress("Whisper で文字起こし中...", 45)
                transcript_text = _transcribe_with_whisper(wav_bytes, members)
                if not transcript_text:
                    raise StellaAiInputError("音声から言葉を認識できませんでした。もう一度お試しください。")
                update_progress(f"{STELLA_AI_MODEL} で予定を抽出中...", 70)
                parsed = _call_ollama_text(system_prompt, transcript_text)
            used_engine = "whisper"
            used_model = f"whisper+{STELLA_AI_MODEL}"
        else:
            system_prompt = _build_system_prompt(today, members, resolved_default, include_transcript=True)
            with acquire_gpu_lock(timeout=180.0, step_name="stella_ai_audio"):
                update_progress(f"{STELLA_AI_AUDIO_MODEL} で音声を聞き取り・抽出中...", 55)
                parsed = _call_ollama_audio(system_prompt, wav_bytes)
            used_engine = "gemma4"
            used_model = STELLA_AI_AUDIO_MODEL
        elapsed = time.monotonic() - t0

        update_progress("抽出結果を検証中...", 90)
        return _normalize_ai_result(
            parsed,
            members,
            resolved_default,
            elapsed,
            transcript=transcript_text,
            audio_duration_sec=duration_sec,
            engine=used_engine,
            model_name=used_model,
        )

    return _enqueue_ai_job(worker)


def get_ai_job(job_id: str) -> dict[str, Any] | None:
    """Return a snapshot of the AI input job status without internal timestamps."""
    with _JOBS_LOCK:
        job = _AI_JOBS.get(job_id)
        if not job:
            return None
        return {
            "jobId": job["jobId"],
            "status": job["status"],
            "progressText": job["progressText"],
            "progressPct": job["progressPct"],
            "result": job["result"],
            "error": job["error"],
        }
