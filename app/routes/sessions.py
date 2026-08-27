"""
sessions.py — Chat Session API Routes

CRUD operations for chat sessions, protected by authentication.
"""

import logging
import secrets
import os

from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Any, List, Literal, Optional

from app.middleware import require_auth
from app.database.queries import (
    create_session, get_user_sessions, get_session_by_id,
    rename_session, toggle_pin_session, delete_session,
    get_session_messages, documents_not_owned_by, import_guest_session,
    get_message_by_id, get_message_variants, insert_message_variant,
    set_active_variant, get_chunk_memory_turn, remap_chunk_memory_message,
    set_session_share, clear_session_share, get_session_share_token,
    get_latest_session_message, get_paired_message,
)
# Nothing is ever deleted from chat_messages (see CLAUDE.md rules) — the UI's own
# history fetch must not silently cap below that promise. Shares the same ceiling
# chat.py uses for its own "replay everything unsummarized" fetch (Batch 3b), so the
# two never disagree about what "everything" means for one session.
from app.routes.chat import MESSAGE_FETCH_CEILING, ChatRequest, _generate_chat_stream

router = APIRouter()
logger = logging.getLogger(__name__)

# Guest sessions are bounded by what fits in localStorage; this is just a hard
# ceiling so an import can never become an unbounded transaction.
MAX_IMPORT_MESSAGES = 200


# ── Request Models ───────────────────────────────────────────

class CreateSessionRequest(BaseModel):
    title: str = Field(default="New Chat", max_length=255)


class UpdateSessionRequest(BaseModel):
    title: Optional[str] = None
    toggle_pin: Optional[bool] = None


class ImportAttachment(BaseModel):
    document_id: str
    display_name: Optional[str] = None
    mime_type: Optional[str] = None
    s3_key: Optional[str] = None


class ImportMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=100_000)
    sources: Optional[Any] = None
    attachments: Optional[List[ImportAttachment]] = None


class ImportSessionRequest(BaseModel):
    messages: List[ImportMessage] = Field(min_length=1, max_length=MAX_IMPORT_MESSAGES)


# ── Routes ───────────────────────────────────────────────────

@router.get("")
async def list_sessions(user=Depends(require_auth)):
    """Lists all sessions for the authenticated user."""
    sessions = await get_user_sessions(user["id"])
    return {"sessions": sessions}


@router.post("")
async def new_session(request: CreateSessionRequest, user=Depends(require_auth)):
    """Creates a new chat session."""
    session = await create_session(user["id"], request.title)
    if not session:
        raise HTTPException(status_code=500, detail="Failed to create session.")
    return {"session": session}


@router.get("/{session_id}")
async def get_session(session_id: str, user=Depends(require_auth)):
    """Gets a specific session by ID."""
    session = await get_session_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found.")
    if session["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Access denied.")
    return {"session": session}


@router.get("/{session_id}/messages")
async def get_messages(session_id: str, user=Depends(require_auth)):
    """Gets the message history for a specific session."""
    session = await get_session_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found.")
    if session["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Access denied.")
    
    messages = await get_session_messages(session_id, limit=MESSAGE_FETCH_CEILING)
    return {"messages": messages}


@router.patch("/{session_id}")
async def update_session(session_id: str, request: UpdateSessionRequest, user=Depends(require_auth)):
    """Updates a session (rename or toggle pin)."""
    session = await get_session_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found.")
    if session["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Access denied.")

    if request.title is not None:
        await rename_session(session_id, request.title)
    if request.toggle_pin:
        await toggle_pin_session(session_id)

    updated = await get_session_by_id(session_id)
    return {"session": updated}


@router.delete("/{session_id}")
async def remove_session(session_id: str, user=Depends(require_auth)):
    """Deletes a chat session."""
    session = await get_session_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found.")
    if session["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Access denied.")

    await delete_session(session_id)
    return {"message": "Session deleted."}


@router.post("/import")
async def import_session(request: ImportSessionRequest, user=Depends(require_auth)):
    """Migrates a guest's local chat history into a persistent, owned session.

    `role` is already constrained to the values the DB CHECK constraint accepts by
    the request model, so a bad row is rejected before any write happens. Attachments
    are re-checked against ownership here — a client-supplied `document_id` for
    another user's document is dropped rather than imported, since session ownership
    is the only gate `build_parts` relies on to decide a history attachment is safe
    to hand back to Gemini.
    """
    all_doc_ids = list({
        att.document_id
        for m in request.messages
        for att in (m.attachments or [])
    })
    unreadable = set(await documents_not_owned_by(all_doc_ids, user["id"])) if all_doc_ids else set()

    messages = []
    for m in request.messages:
        kept_attachments = [
            att.model_dump() for att in (m.attachments or [])
            if att.document_id not in unreadable
        ]
        messages.append({
            "role": m.role,
            "content": m.text,
            "sources": m.sources,
            "attachments": kept_attachments or None,
        })

    first_user_text = next((m["content"] for m in messages if m["role"] == "user"), "Imported chat")
    title = first_user_text.strip()[:60] or "Imported chat"

    session = await import_guest_session(user["id"], title, messages)
    return {"session": session}


# ── Message variants: Redo (regenerate) + Edit ───────────────────────────────
# See CLAUDE.md governing constraints — nothing is ever deleted, a redo/edit inserts
# a new row into the same variant chain (regenerated_from_id always points at the
# chain's ROOT) and deactivates the sibling(s), never overwrites or removes one.

def _own_session_or_403(session: Optional[dict], user: dict) -> dict:
    if not session:
        raise HTTPException(status_code=404, detail="Session not found.")
    if session["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Access denied.")
    return session


async def _own_message_or_404(session_id: str, message_id: str) -> dict:
    target = await get_message_by_id(message_id)
    if not target or target["session_id"] != session_id:
        raise HTTPException(status_code=404, detail="Message not found in this session.")
    return target


@router.get("/{session_id}/messages/{message_id}/variants")
async def list_message_variants(session_id: str, message_id: str, user=Depends(require_auth)):
    """Lightweight lookup the frontend calls lazily to decide whether a message
    needs the ◀▶ switcher — a plain message renders with no extra request at all."""
    session = _own_session_or_403(await get_session_by_id(session_id), user)
    target = await _own_message_or_404(session_id, message_id)
    variants = await get_message_variants(target["root_id"])
    return {"variants": variants}


@router.patch("/{session_id}/messages/{message_id}/activate")
async def activate_message_variant(session_id: str, message_id: str, user=Depends(require_auth)):
    """Switches which variant in a chain is active — the ◀▶ switcher. No generation.

    Also cascades to the paired row of the OTHER role (the user turn this reply
    answered, or the reply this turn produced) so the two stay in sync: without
    this, switching an assistant reply back to an older variant left whichever
    user text was most recently active rendered above it — including a stale
    edited prompt no longer paired with the reply now on screen."""
    session = _own_session_or_403(await get_session_by_id(session_id), user)
    target = await _own_message_or_404(session_id, message_id)
    await set_active_variant(target["root_id"], message_id)

    want_role = "user" if target["role"] == "assistant" else "assistant"
    paired = await get_paired_message(session_id, target["created_at"], want_role)
    if paired:
        await set_active_variant(paired["root_id"], paired["id"])

    return {"message_id": message_id}


@router.post("/{session_id}/messages/{message_id}/regenerate")
async def regenerate_message(
    session_id: str, message_id: str, background_tasks: BackgroundTasks, user=Depends(require_auth),
):
    """Redo: re-answers the question that produced this assistant reply. Reuses
    chat.py's full streaming pipeline (`_generate_chat_stream`) — same SSE contract
    as a normal send — but feeds it the EXISTING preceding user turn instead of a
    new one, and persists the result as a new variant of this chain instead of a
    plain insert (see `assistant_root_id`/`existing_user_message_id` on that
    function)."""
    session = _own_session_or_403(await get_session_by_id(session_id), user)
    target = await _own_message_or_404(session_id, message_id)
    if target["role"] != "assistant":
        raise HTTPException(status_code=400, detail="Only an assistant reply can be redone.")
    if not target["is_active"]:
        raise HTTPException(status_code=409, detail="Activate this variant before redoing it.")

    messages = await get_session_messages(session_id, limit=MESSAGE_FETCH_CEILING)
    idx = next((i for i, m in enumerate(messages) if m["id"] == message_id), None)
    if idx is None or idx == 0 or messages[idx - 1]["role"] != "user":
        raise HTTPException(status_code=400, detail="No preceding question found to redo.")
    user_msg = messages[idx - 1]

    document_ids = [a.get("document_id") for a in (user_msg.get("attachments") or []) if a.get("document_id")]
    if document_ids:
        forbidden = await documents_not_owned_by(document_ids, user["id"])
        if forbidden:
            raise HTTPException(status_code=403, detail="One or more attached files are not available to you.")

    chat_request = ChatRequest(question=user_msg["content"], session_id=session_id, top_k=5)
    fixed_chunk_turn = await get_chunk_memory_turn(session_id)
    recent_messages = messages[:idx - 1]

    return StreamingResponse(
        _generate_chat_stream(
            chat_request, background_tasks, user, session, session_id,
            session.get("session_summary", ""), recent_messages, document_ids, [],
            existing_user_message_id=user_msg["id"],
            assistant_root_id=target["root_id"],
            fixed_chunk_turn=fixed_chunk_turn,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class EditMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=50_000)


@router.post("/{session_id}/messages/{message_id}/edit")
async def edit_message(
    session_id: str, message_id: str, body: EditMessageRequest,
    background_tasks: BackgroundTasks, user=Depends(require_auth),
):
    """Edits the user's own message text, then immediately cascades into the same
    regenerate flow for the assistant turn that followed it — one request, one SSE
    stream, matching the reference UI ("edit → save → watch a fresh answer stream
    in"). Scoped to the session's single latest user message only (see CLAUDE.md /
    the plan) — an earlier message would mean true branching, out of scope here."""
    session = _own_session_or_403(await get_session_by_id(session_id), user)
    target = await _own_message_or_404(session_id, message_id)
    if target["role"] != "user":
        raise HTTPException(status_code=400, detail="Only a user message can be edited.")

    messages = await get_session_messages(session_id, limit=MESSAGE_FETCH_CEILING)
    idx = next((i for i, m in enumerate(messages) if m["id"] == message_id), None)
    if idx is None:
        raise HTTPException(status_code=400, detail="Activate this variant before editing it.")
    if any(m["role"] == "user" for m in messages[idx + 1:]):
        raise HTTPException(status_code=400, detail="Only the most recent message can be edited.")
    if idx == len(messages) - 1 or messages[idx + 1]["role"] != "assistant":
        raise HTTPException(status_code=400, detail="No assistant reply to regenerate yet.")
    following = messages[idx + 1]

    document_ids = [a.get("document_id") for a in (target.get("attachments") or []) if a.get("document_id")]
    if document_ids:
        forbidden = await documents_not_owned_by(document_ids, user["id"])
        if forbidden:
            raise HTTPException(status_code=403, detail="One or more attached files are not available to you.")

    new_user_id = await insert_message_variant(
        root_id=target["root_id"], session_id=session_id, role="user",
        content=body.text, attachments=target.get("attachments"),
    )
    await remap_chunk_memory_message(session_id, message_id, new_user_id)

    chat_request = ChatRequest(question=body.text, session_id=session_id, top_k=5)
    fixed_chunk_turn = await get_chunk_memory_turn(session_id)
    recent_messages = messages[:idx]

    return StreamingResponse(
        _generate_chat_stream(
            chat_request, background_tasks, user, session, session_id,
            session.get("session_summary", ""), recent_messages, document_ids, [],
            existing_user_message_id=new_user_id,
            assistant_root_id=following["root_id"],
            fixed_chunk_turn=fixed_chunk_turn,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Share chat ────────────────────────────────────────────────────────────
# See CLAUDE.md governing constraints: the public view is served from the
# FRONTEND's own domain (a Next.js route calling the public backend endpoint below),
# never a bare backend URL — so no CORS change is needed here.

class ShareRequest(BaseModel):
    public: bool


@router.post("/{session_id}/share")
async def share_session(session_id: str, body: ShareRequest, user=Depends(require_auth)):
    """`public=true`: creates (or reuses) a share token and bumps the shared boundary
    to the session's current latest message — "only messages up to this point" means
    later messages the owner sends simply aren't on the existing link; re-sharing
    just moves the boundary forward without changing the URL. `public=false` ("Keep
    private") is a REAL revoke: the token is cleared and the old URL 404s."""
    _own_session_or_403(await get_session_by_id(session_id), user)

    if not body.public:
        await clear_session_share(session_id)
        return {"public": False}

    latest = await get_latest_session_message(session_id)
    if not latest:
        raise HTTPException(status_code=400, detail="Nothing to share yet.")

    token = await get_session_share_token(session_id) or secrets.token_urlsafe(24)
    await set_session_share(session_id, token, latest["id"])
    return {"public": True, "token": token}
