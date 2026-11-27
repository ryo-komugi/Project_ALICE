"""Anonymous public timeline and optional administrative feedback tools."""
import asyncio
import json
import hmac
import os
import subprocess
import sys
import threading
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from repository import feedback_repository as repository

router = APIRouter()
_classifier_slots = threading.BoundedSemaphore(1)
_classifier = Path(__file__).resolve().parents[2] / "ALICE_Feedback" / "classify.py"


def classify_message(message_id, body):
    if not _classifier_slots.acquire(blocking=False):
        return  # Stay unclassified rather than accumulating inference jobs.
    try:
        result = subprocess.run([sys.executable, str(_classifier)], input=json.dumps({"message": body}),
                                text=True, capture_output=True, timeout=45, check=True)
        category = json.loads(result.stdout)["category"]
        if category in repository.CATEGORIES and category != "未分類":
            repository.update_category(message_id, category, "ai")
    except (subprocess.SubprocessError, OSError, ValueError, KeyError):
        pass  # Message is already persisted as 未分類.
    finally:
        _classifier_slots.release()


async def read_body(request, max_bytes=8192):
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
        raise HTTPException(403, "この画面から送信し直してください。")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "この画面から送信し直してください。")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "JSON形式で送信してください。")
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > max_bytes:
            raise HTTPException(413, "入力が長すぎます。")
    try:
        body = json.loads(data)
        if not isinstance(body, dict):
            raise ValueError()
        return body
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "入力内容を確認してください。")


@router.post("/echo/api/messages", status_code=201)
async def submit_feedback(request: Request, background_tasks: BackgroundTasks):
    data = await read_body(request)
    body = data.get("message")
    if not isinstance(body, str) or not 1 <= len(body.strip()) <= 400:
        raise HTTPException(422, "メッセージは1〜400文字で入力してください。")
    body = body.strip()
    key = data.get("request_key")
    try:
        key = str(UUID(key))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, "送信情報が無効です。画面を開き直してください。")
    try:
        message_id, created = await asyncio.to_thread(repository.submit, body, key, is_public=True)
    except ValueError as error:
        raise HTTPException(409, str(error))
    if created:
        background_tasks.add_task(classify_message, message_id, body)
    return {"status": "sent"}


@router.get("/echo/api/messages")
def public_feedback(q: str = Query("", max_length=400), page: int = Query(1, ge=1, le=100000)):
    return JSONResponse(repository.public_messages(q, page), headers={"Cache-Control": "no-store"})


def verify_delete_pin(data):
    expected = os.environ.get("ECHO_DELETE_PIN", "0000")
    pin = data.get("pin")
    if not expected or not isinstance(pin, str) or not hmac.compare_digest(pin.encode(), expected.encode()):
        raise HTTPException(403, "暗証番号が違います。")


@router.post("/echo/api/moderation/open")
async def open_deletion_mode(request: Request):
    verify_delete_pin(await read_body(request))
    rows = await asyncio.to_thread(repository.deletion_candidates)
    return JSONResponse({"messages": rows}, headers={"Cache-Control": "no-store"})


@router.post("/echo/api/moderation/delete")
async def delete_selection(request: Request):
    data = await read_body(request, max_bytes=8 * 1024 * 1024)
    verify_delete_pin(data)
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids or not all(type(i) is int and 0 < i < 2**63 for i in ids):
        raise HTTPException(422, "削除する投稿を選択してください。")
    deleted = await asyncio.to_thread(repository.delete_public_messages, ids)
    return {"deleted": deleted}


@router.get("/admin/feedback", include_in_schema=False)
def feedback_admin_page():
    return FileResponse(Path(__file__).parent / "templates" / "feedback_admin.html", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    })


@router.get("/admin/api/feedback")
def feedback_list(q: str = Query("", max_length=1000), category: str = "", page: int = Query(1, ge=1, le=100000)):
    if category and category not in repository.CATEGORIES:
        raise HTTPException(422, "カテゴリが無効です。")
    return JSONResponse(repository.list_messages(q, category, page), headers={"Cache-Control": "no-store"})


@router.patch("/admin/api/feedback/{message_id}/category")
async def feedback_category(message_id: int, request: Request):
    data = await read_body(request)
    category = data.get("category")
    if category not in repository.CATEGORIES:
        raise HTTPException(422, "カテゴリが無効です。")
    if not repository.update_category(message_id, category):
        raise HTTPException(404, "投稿が見つかりません。")
    return {"status": "updated"}
