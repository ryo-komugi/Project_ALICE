"""Public Rabbit-Hole landing page and navigator directory."""
import json
import re
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter(tags=["Rabbit-Hole"])
UI_DIR = Path(__file__).resolve().parents[2] / "ALICE_UI"
NAVIGATORS_DIR = UI_DIR / "ALICE_Navigators"
RABBIT_HOLE_DIR = UI_DIR / "Rabbit-Hole"
RABBIT_HOLE_PAGE = RABBIT_HOLE_DIR / "index.html"
FOREST_PREVIEW_PAGE = RABBIT_HOLE_DIR / "forest_preview.html"
RABBIT_HOLE_MANIFEST = RABBIT_HOLE_DIR / "manifest.json"

SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
LOCAL_PATH_PATTERN = re.compile(r"^/(?!/)[A-Za-z0-9_./-]{1,240}$")


@router.get("/rabbit-hole", include_in_schema=False)
@router.get("/rabbit-hole/", include_in_schema=False)
async def rabbit_hole_home():
    return FileResponse(
        RABBIT_HOLE_PAGE,
        headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        },
    )



@router.get("/rabbit-hole/manifest.json", include_in_schema=False)
async def rabbit_hole_manifest():
    return FileResponse(
        RABBIT_HOLE_MANIFEST,
        media_type="application/manifest+json",
        headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )

@router.get("/rabbit-hole/forest-preview", include_in_schema=False)
async def forest_animation_preview():
    """Standalone preview of the proposed forest passage animation."""
    return FileResponse(
        FOREST_PREVIEW_PAGE,
        headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        },
    )


@router.get("/rabbit-hole/api/navigators", include_in_schema=False)
async def list_navigators():
    navigators = []
    if not NAVIGATORS_DIR.is_dir():
        return {"navigators": navigators}

    for directory in NAVIGATORS_DIR.iterdir():
        if not directory.is_dir():
            continue
        slug = directory.name.casefold()
        if not SLUG_PATTERN.fullmatch(slug):
            continue
        manifest_path = directory / "navigator.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        name = manifest.get("name")
        description = manifest.get("description")
        path = manifest.get("path")
        image = manifest.get("image", "")
        order = manifest.get("order", 1000)
        if not all(isinstance(value, str) for value in (name, description, path, image)):
            continue
        if not isinstance(order, int):
            continue
        if not name.strip() or not LOCAL_PATH_PATTERN.fullmatch(path) or ".." in path.split("/"):
            continue
        if image and (not LOCAL_PATH_PATTERN.fullmatch(image) or ".." in image.split("/")):
            continue
        navigators.append({
            "id": slug,
            "name": name[:80],
            "description": description[:240],
            "path": path,
            "image": image,
            "order": order,
        })
    navigators.sort(key=lambda navigator: (navigator["order"], navigator["name"].casefold()))
    return {"navigators": navigators}


def _classify_job_navigator(job) -> str:
    """Classify a queued or running Core job as 'kureha' or 'noel'."""
    wf = [str(s).lower() for s in (getattr(job, "workflow", None) or [])]
    if "minutes" in wf or "summary" in wf:
        return "kureha"
    return "noel"


@router.get("/rabbit-hole/api/queue-status", include_in_schema=False)
async def rabbit_hole_queue_status():
    """Return the real-time queue status of ALICE Core."""
    try:
        from hub.container import core_worker, job_queue
        current = core_worker.current_job if core_worker else None
        queued_jobs = list(job_queue.get_queued_jobs()) if job_queue else []
        queued_count = len(queued_jobs)
    except Exception:
        current = None
        queued_jobs = []
        queued_count = 0

    active_jobs = ([current] if current is not None else []) + queued_jobs
    noel_waiting = sum(1 for j in active_jobs if _classify_job_navigator(j) == "noel")
    kureha_waiting = sum(1 for j in active_jobs if _classify_job_navigator(j) == "kureha")

    is_busy = current is not None
    total_waiting = (1 if is_busy else 0) + queued_count

    if total_waiting == 0:
        message = "ただ今、待ちなし！すぐ使えるよ"
    else:
        message = "ただ今、順番にご案内中！"

    return {
        "is_busy": is_busy,
        "queue_length": queued_count,
        "total_waiting": total_waiting,
        "noel_waiting": noel_waiting,
        "kureha_waiting": kureha_waiting,
        "message": message,
    }
