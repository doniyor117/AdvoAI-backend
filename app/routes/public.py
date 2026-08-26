"""
public.py — Public Configuration API Routes

Public endpoints for fetching UI copy and global settings
needed by the frontend before authentication.
"""

import logging
import mimetypes
import os
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from typing import Dict

from app.database.queries import (
    get_all_settings, get_session_by_share_token, get_session_messages_up_to,
    attachment_belongs_to_shared_range,
)
from app.services.storage import download_file_from_s3

router = APIRouter()
logger = logging.getLogger(__name__)

@router.get("/settings")
async def get_public_settings() -> Dict[str, str]:
    """
    Returns public UI copy and settings required by the frontend.
    Only returns specific UI keys to prevent leaking internal configurations.
    """
    settings = await get_all_settings()

    public_keys = {
        "ui_support_email",
        "global_notification",
        "global_notification_type"
    }

    return {k: v for k, v in settings.items() if k in public_keys}


# ── Shared chat (real "Share chat", read-only, no login) ────────────────────
# The one other fully-open surface in this file besides /settings. Deliberately
# excludes user_id/email from every payload here — only title + messages +
# attachments + sources ever leave this route.

@router.get("/shared-chat/{share_token}")
async def get_shared_chat(share_token: str):
    session = await get_session_by_share_token(share_token)
    if not session or not session.get("shared_through_message_id"):
        raise HTTPException(status_code=404, detail="This shared chat is unavailable.")

    messages = await get_session_messages_up_to(session["id"], session["shared_through_message_id"])
    return {
        "title": session.get("title") or "Shared chat",
        "messages": messages,
    }


@router.get("/shared-chat/{share_token}/file/{s3_key:path}")
async def get_shared_chat_file(share_token: str, s3_key: str):
    """Proxies an attachment from a shared chat's own visible range — mirrors
    `/api/chat/file/{s3_key}/raw`'s R2-CORS workaround, but with a share-scoped
    ownership check instead of a login: a valid token must not become a skeleton key
    for an arbitrary s3_key, so the key must actually belong to an attachment on a
    message within THIS session's shared (is_active, up-to-boundary) range."""
    session = await get_session_by_share_token(share_token)
    if not session or not session.get("shared_through_message_id"):
        raise HTTPException(status_code=404, detail="This shared chat is unavailable.")

    allowed = await attachment_belongs_to_shared_range(
        session["id"], session["shared_through_message_id"], s3_key
    )
    if not allowed:
        raise HTTPException(status_code=404, detail="File not found in this shared chat.")

    tmp_path = await download_file_from_s3(s3_key)
    if not tmp_path:
        raise HTTPException(status_code=404, detail="File not found or storage is not configured.")

    filename = s3_key.split("_", 1)[-1] if "_" in s3_key else s3_key
    mime_type, _ = mimetypes.guess_type(filename)

    def _cleanup():
        try:
            os.remove(tmp_path)
        except Exception:
            pass

    return FileResponse(
        tmp_path,
        media_type=mime_type or "application/octet-stream",
        filename=filename,
        background=BackgroundTask(_cleanup),
    )
