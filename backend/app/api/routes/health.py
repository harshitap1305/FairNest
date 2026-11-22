"""Health, admin, and reporting routes."""

from fastapi import APIRouter, Depends

from app.api.deps import get_db

# ── health ────────────────────────────────────────────────────────────────────
router = APIRouter(tags=["health"])


@router.get("/metrics")
async def metrics():
    from fastapi.responses import Response

    from app.core.metrics import render

    return Response(render(), media_type="text/plain; version=0.0.4")


@router.get("/health/live")
async def live():
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(db=Depends(get_db)):
    try:
        await db.command("ping")
        return {"status": "ok", "db": "connected"}
    except Exception:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=503, content={"status": "error", "detail": "Database unavailable"}
        )
