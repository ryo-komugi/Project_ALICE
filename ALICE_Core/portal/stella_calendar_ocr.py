"""PDF / image company calendar OCR using local Ollama Vision (gemma4:12b) and GPU lock."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import threading
import time
import uuid
from datetime import date, timedelta
from typing import Any, Callable

import requests
from PIL import Image, ImageOps

from hub.gpu_lock import acquire_gpu_lock
from portal.stella_calendar import _parse_flexible_date, normalize_calendar_data

logger = logging.getLogger("ALICE_Core.StellaCalendarOCR")

STELLA_OCR_OLLAMA_URL = os.getenv("STELLA_OCR_OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
STELLA_OCR_MODEL = os.getenv("STELLA_OCR_MODEL", "gemma4:12b")
STELLA_OCR_TIMEOUT_SEC = int(os.getenv("STELLA_OCR_TIMEOUT_SEC", "180"))
MAX_OCR_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_PDF_PAGES = 2
MAX_IMAGE_LONG_EDGE = 1600
MAX_OCR_JOBS = 20
OCR_JOB_TTL_SEC = 3600

_JOBS_LOCK = threading.Lock()
_OCR_JOBS: dict[str, dict[str, Any]] = {}


class StellaCalendarOcrError(RuntimeError):
    """Raised when document rendering or Vision LLM parsing fails."""


def is_pdf_supported() -> bool:
    """Return True if pypdfium2 is available in the current Python environment."""
    try:
        import pypdfium2  # noqa: F401
        return True
    except ImportError:
        return False


def _resize_for_vision(img: Image.Image, max_edge: int = MAX_IMAGE_LONG_EDGE) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_edge:
        return img
    scale = max_edge / float(longest)
    new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
    return img.resize(new_size, Image.Resampling.LANCZOS)


def _image_to_base64_png(img: Image.Image) -> str:
    resized = _resize_for_vision(img)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def render_document_to_images(filename: str, raw_bytes: bytes) -> list[Image.Image]:
    """Convert an uploaded PDF or image file into normalized RGB PIL Images."""
    if not raw_bytes:
        raise StellaCalendarOcrError("ファイルが空です。")
    if len(raw_bytes) > MAX_OCR_UPLOAD_BYTES:
        raise StellaCalendarOcrError("ファイルサイズが上限（15MB）を超えています。")

    lower = (filename or "").strip().lower()
    is_pdf = lower.endswith(".pdf") or raw_bytes[:5] == b"%PDF-"

    if is_pdf:
        try:
            import pypdfium2
        except ImportError as exc:
            raise StellaCalendarOcrError(
                "この環境ではPDF変換ライブラリ(pypdfium2)が未導入です。"
                "カレンダーをスクリーンショット等で画像(PNG/JPG)にしてアップロードまたはCtrl+Vで貼り付けてください。"
            ) from exc

        doc = None
        try:
            doc = pypdfium2.PdfDocument(raw_bytes)
            page_count = len(doc)
            if page_count <= 0:
                raise StellaCalendarOcrError("PDF内にページが見つかりませんでした。")
            images: list[Image.Image] = []
            render_scale = 240.0 / 72.0
            for idx in range(min(page_count, MAX_PDF_PAGES)):
                page = doc[idx]
                try:
                    bitmap = page.render(scale=render_scale)
                    pil_img = bitmap.to_pil().convert("RGB")
                    images.append(pil_img)
                finally:
                    page.close()
            return images
        except StellaCalendarOcrError:
            raise
        except Exception as exc:
            raise StellaCalendarOcrError(f"PDFの読み込みに失敗しました: {exc}") from exc
        finally:
            if doc is not None:
                try:
                    doc.close()
                except Exception:
                    pass

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img = ImageOps.exif_transpose(img).convert("RGB")
        return [img]
    except Exception as exc:
        raise StellaCalendarOcrError(
            "画像を読み込めませんでした。PDF、PNG、JPG、WebP形式のファイルをお試しください。"
        ) from exc


def slice_calendar_image(img: Image.Image) -> list[tuple[str, Image.Image]]:
    """Slice a full-year calendar image into overlapping horizontal bands."""
    w, h = img.size
    if h >= w:
        bands = [
            ("上段", 0.00, 0.40),
            ("中段", 0.30, 0.70),
            ("下段", 0.60, 1.00),
        ]
    else:
        bands = [
            ("上半分", 0.00, 0.58),
            ("下半分", 0.42, 1.00),
        ]

    slices: list[tuple[str, Image.Image]] = []
    for label, y0_ratio, y1_ratio in bands:
        y0 = max(0, int(round(h * y0_ratio)))
        y1 = min(h, int(round(h * y1_ratio)))
        if y1 - y0 < 10:
            continue
        slices.append((label, img.crop((0, y0, w, y1))))
    return slices or [("全体", img)]


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {}


def _call_ollama_vision(
    image: Image.Image,
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
) -> dict[str, Any]:
    target_model = model or STELLA_OCR_MODEL
    payload = {
        "model": target_model,
        "stream": False,
        "think": False,
        "format": "json",
        "keep_alive": "5m",
        "options": {
            "temperature": 0.0,
            "num_ctx": 8192,
        },
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": user_prompt,
                "images": [_image_to_base64_png(image)],
            },
        ],
    }

    try:
        resp = requests.post(STELLA_OCR_OLLAMA_URL, json=payload, timeout=STELLA_OCR_TIMEOUT_SEC)
    except requests.RequestException as exc:
        raise StellaCalendarOcrError(f"Ollamaサーバー({STELLA_OCR_OLLAMA_URL})への接続に失敗しました: {exc}") from exc

    if resp.status_code != 200:
        raise StellaCalendarOcrError(f"Ollamaエラー (HTTP {resp.status_code}): {resp.text[:240]}")

    data = resp.json()
    content = ""
    if isinstance(data, dict):
        msg = data.get("message")
        if isinstance(msg, dict):
            content = str(msg.get("content", "") or "")
        elif "response" in data:
            content = str(data.get("response", "") or "")

    parsed = _parse_json_response(content)
    if not parsed:
        raise StellaCalendarOcrError("AIの応答をJSONとして解析できませんでした。画像の解像度や補足ヒントを見直して再試行してください。")
    return parsed


def _to_int_or_none(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _build_pass1_prompts(hint: str, target_year: int | None) -> tuple[str, str]:
    system_prompt = (
        "あなたは日本の企業カレンダー画像を解析する精密OCRアシスタントです。"
        "必ず指定されたJSON形式のみで回答してください。"
    )
    year_hint = f"想定年/年度: {target_year}" if target_year else "想定年/年度: 画像内の表記から読み取る"
    user_hint = f"ユーザー補足: {hint.strip()}" if hint.strip() else "ユーザー補足: なし"
    user_prompt = (
        "この会社カレンダー全体の構造・対象期間・凡例・年間休日数を読み取り、次のJSONで返してください。\n"
        f"{year_hint}\n{user_hint}\n"
        "JSONスキーマ:\n"
        "{\n"
        '  "calendar_type": "annual_grid | single_month | list",\n'
        '  "start_year": 2026,\n'
        '  "start_month": 4,\n'
        '  "end_year": 2027,\n'
        '  "end_month": 3,\n'
        '  "reported_annual_holidays": 121,\n'
        '  "holiday_visual_rule": "休日の見た目（例：赤色・網掛け・グレー背景など）",\n'
        '  "workday_visual_rule": "稼働日の見た目（例：黒文字・白背景など）"\n'
        "}\n"
        "不明な数値は null にしてください。"
    )
    return system_prompt, user_prompt


def _build_pass2_prompts(
    overview: dict[str, Any],
    hint: str,
    band_label: str,
    page_idx: int,
    total_pages: int,
) -> tuple[str, str]:
    system_prompt = (
        "あなたは日本の会社カレンダーから休日・特別稼働日を抽出する精密OCRアシスタントです。"
        "基本は土日＝休日・平日＝稼働日とし、例外日（平日の会社休日と土日の特別稼働日）のみをJSONで返してください。"
    )
    sy = overview.get("start_year")
    sm = overview.get("start_month")
    ey = overview.get("end_year")
    em = overview.get("end_month")
    period_desc = f"{sy}年{sm}月〜{ey}年{em}月" if all(isinstance(x, int) for x in (sy, sm, ey, em)) else "画像内の年月"
    hol_rule = str(overview.get("holiday_visual_rule") or "網掛け・色付き・赤文字などの休日表示")
    work_rule = str(overview.get("workday_visual_rule") or "白地・通常文字などの稼働日表示")
    user_hint = f"\nユーザー補足: {hint.strip()}" if hint.strip() else ""

    user_prompt = (
        f"対象ページ: {page_idx + 1}/{total_pages}（領域: {band_label}）\n"
        f"対象期間: {period_desc}\n"
        f"休日の見た目: {hol_rule}\n"
        f"稼働日の見た目: {work_rule}"
        f"{user_hint}\n\n"
        "厳守ルール:\n"
        "1. この切り出し画像の中で見切れている月（全日付・曜日が揃っていない月）は無視し、完全に映っている月のみ読み取ってください。\n"
        "2. 通常の土曜日・日曜日の休日は出力しないでください。\n"
        "3. 月曜〜金曜（平日）なのに会社休日になっている日（祝日・GW・夏季休暇・年末年始・会社独自休日）だけを weekday_holidays に入れてください。\n"
        "4. 土曜・日曜なのに稼働日（出勤日）になっている日だけを weekend_workdays に入れてください。\n"
        "5. 年月が跨ぐ場合（例：年度カレンダーの1月〜3月は翌年）は西暦を正確に付けてください。\n\n"
        "JSONスキーマ:\n"
        "{\n"
        '  "weekday_holidays": [{"date": "YYYY-MM-DD", "name": "祝日名や休日名（不明なら空文字）"}],\n'
        '  "weekend_workdays": [{"date": "YYYY-MM-DD", "name": "特別稼働日などの名称（不明なら空文字）"}]\n'
        "}"
    )
    return system_prompt, user_prompt


def _extract_entries(items: Any, want_weekend: bool, warnings: list[str]) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    if not isinstance(items, list):
        return results
    for item in items:
        if isinstance(item, dict):
            raw_date = str(item.get("date", "") or "")
            raw_name = str(item.get("name", "") or "").strip()[:60]
        elif isinstance(item, str):
            raw_date = item
            raw_name = ""
        else:
            continue

        iso = _parse_flexible_date(raw_date)
        if not iso:
            warnings.append(f"不正な日付「{raw_date}」を除外しました。")
            continue

        d_obj = date.fromisoformat(iso)
        is_wknd = d_obj.weekday() >= 5
        if want_weekend and not is_wknd:
            warnings.append(f"平日の特別稼働日候補「{iso}」は土日稼働日抽出対象外のためスキップしました。")
            continue
        if not want_weekend and is_wknd:
            # Normal weekend date hallucinated into weekday_holidays -> silently filter
            continue

        results.append({"date": iso, "name": raw_name})
    return results


def _resolve_period_bounds(overview: dict[str, Any], target_year: int | None, holidays: list[dict[str, str]]) -> tuple[int, int, int, int]:
    sy = _to_int_or_none(overview.get("start_year"))
    sm = _to_int_or_none(overview.get("start_month"))
    ey = _to_int_or_none(overview.get("end_year"))
    em = _to_int_or_none(overview.get("end_month"))

    if sy and sm and ey and em and 1 <= sm <= 12 and 1 <= em <= 12 and (ey, em) >= (sy, sm):
        return sy, sm, ey, em

    if target_year:
        return target_year, 4, target_year + 1, 3

    if holidays:
        dates = [date.fromisoformat(h["date"]) for h in holidays]
        min_d, max_d = min(dates), max(dates)
        if min_d.month >= 4 and max_d.year > min_d.year:
            return min_d.year, 4, min_d.year + 1, 3
        return min_d.year, 1, min_d.year, 12

    today = date.today()
    return today.year, 1, today.year, 12


def _verify_annual_holiday_count(
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
    holidays: list[dict[str, str]],
    workdays: list[dict[str, str]],
    reported: int | None,
) -> dict[str, Any]:
    start_d = date(start_year, start_month, 1)
    if end_month == 12:
        end_d = date(end_year, 12, 31)
    else:
        end_d = date(end_year, end_month + 1, 1) - timedelta(days=1)

    holiday_set = {h["date"] for h in holidays}
    workday_set = {w["date"] for w in workdays}

    weekend_count = 0
    weekday_holiday_count = 0
    weekend_workday_count = 0

    cur = start_d
    while cur <= end_d:
        iso = cur.isoformat()
        is_wknd = cur.weekday() >= 5
        if is_wknd:
            weekend_count += 1
            if iso in workday_set:
                weekend_workday_count += 1
        else:
            if iso in holiday_set:
                weekday_holiday_count += 1
        cur += timedelta(days=1)

    calculated = weekend_count + weekday_holiday_count - weekend_workday_count
    if reported is None or reported <= 0:
        return {
            "reported": None,
            "calculated": calculated,
            "status": "unknown",
            "message": f"対象期間の集計休日数: {calculated}日（土日{weekend_count}日 + 平日休日{weekday_holiday_count}日 - 土日稼働{weekend_workday_count}日）",
        }

    diff = calculated - reported
    if diff == 0:
        return {
            "reported": reported,
            "calculated": calculated,
            "status": "matched",
            "message": f"記載の年間休日 {reported}日 と完全一致しました（{calculated}日）。",
        }
    direction = f"{abs(diff)}日多い" if diff > 0 else f"{abs(diff)}日少ない"
    return {
        "reported": reported,
        "calculated": calculated,
        "status": "mismatch",
        "message": f"記載の年間休日 {reported}日 に対し、検出結果は {calculated}日 です（{direction}ためミニカレンダーで確認してください）。",
    }


def analyze_calendar_document(
    filename: str,
    raw_bytes: bytes,
    hint: str = "",
    target_year: int | None = None,
    progress_cb: Callable[[str, int], None] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Run two-pass Vision LLM calendar extraction under the shared GPU lock."""
    def report(text: str, pct: int) -> None:
        if progress_cb:
            progress_cb(text, pct)

    report("PDF/画像を変換中...", 8)
    images = render_document_to_images(filename, raw_bytes)

    report("GPU処理の順番待ち中...", 15)
    warnings: list[str] = []
    all_holidays: list[dict[str, str]] = []
    all_workdays: list[dict[str, str]] = []

    with acquire_gpu_lock(timeout=180.0, step_name="stella_calendar_ocr"):
        report("Pass 1: カレンダー全体の構造・凡例を解析中...", 25)
        sys1, usr1 = _build_pass1_prompts(hint, target_year)
        overview = _call_ollama_vision(images[0], sys1, usr1, model=model)

        cal_type = str(overview.get("calendar_type") or "annual_grid")
        tasks: list[tuple[int, str, Image.Image]] = []
        for p_idx, page_img in enumerate(images):
            if cal_type == "annual_grid":
                for band_label, band_img in slice_calendar_image(page_img):
                    tasks.append((p_idx, band_label, band_img))
            else:
                tasks.append((p_idx, "全体", page_img))

        total_tasks = max(1, len(tasks))
        for t_idx, (p_idx, band_label, band_img) in enumerate(tasks):
            pct = 35 + int((t_idx / total_tasks) * 55)
            report(f"Pass 2: {band_label}（{t_idx + 1}/{total_tasks}）を読み取り中...", pct)
            sys2, usr2 = _build_pass2_prompts(overview, hint, band_label, p_idx, len(images))
            chunk_res = _call_ollama_vision(band_img, sys2, usr2, model=model)
            all_holidays.extend(_extract_entries(chunk_res.get("weekday_holidays"), want_weekend=False, warnings=warnings))
            all_workdays.extend(_extract_entries(chunk_res.get("weekend_workdays"), want_weekend=True, warnings=warnings))

    report("結果を統合・検算中...", 94)
    normalized = normalize_calendar_data({"holidays": all_holidays, "workdays": all_workdays})
    sy, sm, ey, em = _resolve_period_bounds(overview, target_year, normalized["holidays"])
    reported_cnt = _to_int_or_none(overview.get("reported_annual_holidays"))
    verification = _verify_annual_holiday_count(
        sy, sm, ey, em, normalized["holidays"], normalized["workdays"], reported_cnt
    )

    def _month_end_date(y: int, m: int) -> date:
        if m == 12:
            return date(y, 12, 31)
        return date(y, m + 1, 1) - timedelta(days=1)

    cal_type_str = str(overview.get("calendar_type") or "annual_grid")
    replace_start = date(sy, sm, 1)
    replace_end = _month_end_date(ey, em)

    if cal_type_str == "single_month":
        p1_sy = _to_int_or_none(overview.get("start_year"))
        p1_sm = _to_int_or_none(overview.get("start_month"))
        p1_ey = _to_int_or_none(overview.get("end_year"))
        p1_em = _to_int_or_none(overview.get("end_month"))
        if (
            p1_sy and p1_sm and p1_ey and p1_em
            and p1_sy == p1_ey and p1_sm == p1_em
            and 1 <= p1_sm <= 12
        ):
            replace_start = date(p1_sy, p1_sm, 1)
            replace_end = _month_end_date(p1_ey, p1_em)
            sy, sm, ey, em = p1_sy, p1_sm, p1_ey, p1_em
        else:
            all_dates = [
                date.fromisoformat(x["date"])
                for x in (normalized["holidays"] + normalized["workdays"])
            ]
            unique_ym = {(d.year, d.month) for d in all_dates}
            if len(unique_ym) == 1:
                uy, um = next(iter(unique_ym))
                replace_start = date(uy, um, 1)
                replace_end = _month_end_date(uy, um)
                sy, sm, ey, em = uy, um, uy, um

    mode_str = "fiscal" if (sm == 4 and em == 3 and ey == sy + 1) else "calendar"
    display_year = (sy if sm >= 4 else sy - 1) if mode_str == "fiscal" else sy

    return {
        "holidays": normalized["holidays"],
        "workdays": normalized["workdays"],
        "period": {
            "startYear": sy,
            "startMonth": sm,
            "endYear": ey,
            "endMonth": em,
            "mode": mode_str,
            "displayYear": display_year,
            "replaceStartDate": replace_start.isoformat(),
            "replaceEndDate": replace_end.isoformat(),
        },
        "overview": {
            "calendarType": str(overview.get("calendar_type") or "annual_grid"),
            "holidayRule": str(overview.get("holiday_visual_rule") or ""),
            "workdayRule": str(overview.get("workday_visual_rule") or ""),
        },
        "verification": verification,
        "warnings": warnings[:20],
        "model": model or STELLA_OCR_MODEL,
    }


def _cleanup_old_jobs() -> None:
    now = time.time()
    expired = [jid for jid, job in _OCR_JOBS.items() if now - job.get("created_ts", 0) > OCR_JOB_TTL_SEC]
    for jid in expired:
        _OCR_JOBS.pop(jid, None)
    if len(_OCR_JOBS) > MAX_OCR_JOBS:
        ordered = sorted(_OCR_JOBS.items(), key=lambda kv: kv[1].get("created_ts", 0))
        for jid, _ in ordered[: len(_OCR_JOBS) - MAX_OCR_JOBS]:
            _OCR_JOBS.pop(jid, None)


def start_ocr_job(filename: str, raw_bytes: bytes, hint: str = "", target_year: int | None = None) -> str:
    """Enqueue an async calendar OCR job and return its jobId."""
    if not raw_bytes:
        raise StellaCalendarOcrError("ファイルが空です。")
    if len(raw_bytes) > MAX_OCR_UPLOAD_BYTES:
        raise StellaCalendarOcrError("ファイルサイズが上限（15MB）を超えています。")

    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _cleanup_old_jobs()
        _OCR_JOBS[job_id] = {
            "jobId": job_id,
            "status": "queued",
            "progressText": "解析ジョブを準備中...",
            "progressPct": 5,
            "result": None,
            "error": None,
            "created_ts": time.time(),
        }

    def update_progress(text: str, pct: int) -> None:
        with _JOBS_LOCK:
            job = _OCR_JOBS.get(job_id)
            if job:
                job["status"] = "running"
                job["progressText"] = text
                job["progressPct"] = pct

    def worker() -> None:
        try:
            update_progress("解析を開始します...", 5)
            result = analyze_calendar_document(
                filename=filename,
                raw_bytes=raw_bytes,
                hint=hint,
                target_year=target_year,
                progress_cb=update_progress,
            )
            with _JOBS_LOCK:
                job = _OCR_JOBS.get(job_id)
                if job:
                    job["status"] = "done"
                    job["progressText"] = "解析完了"
                    job["progressPct"] = 100
                    job["result"] = result
        except Exception as exc:
            logger.exception("Stella calendar OCR job %s failed", job_id)
            with _JOBS_LOCK:
                job = _OCR_JOBS.get(job_id)
                if job:
                    job["status"] = "error"
                    job["progressText"] = "解析エラー"
                    job["progressPct"] = 100
                    job["error"] = str(exc)

    thread = threading.Thread(target=worker, daemon=True, name=f"stella-ocr-{job_id}")
    thread.start()
    return job_id


def get_ocr_job(job_id: str) -> dict[str, Any] | None:
    """Return a snapshot of the OCR job status without internal timestamps."""
    with _JOBS_LOCK:
        job = _OCR_JOBS.get(job_id)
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

