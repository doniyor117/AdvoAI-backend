"""
chat.py — RAG Chat API Route

Receives a user's question, determines intent (conversational vs RAG),
runs the pipeline, maintains a Hybrid Sliding Window chat history,
and returns the grounded answer.
"""

import json
import logging
import os
import re
import tempfile
import asyncio
import mimetypes
import uuid
from typing import Optional, Dict, Any, List

from fastapi import APIRouter, HTTPException, Depends, Request, BackgroundTasks, UploadFile, File
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

from app.services.rag_pipeline import retrieve_context
from app.services.llm_client import get_llm_client, EmptyLLMResponse
from app.services.converter import (
    CONVERTIBLE_MIME_TYPES,
    convert_to_markdown,
    save_markdown_as_tempfile,
)
from app.services.rate_limiter import check_upload_limit
from app.services.storage import upload_file_to_s3, download_file_from_s3, generate_presigned_url
from app.middleware import require_rate_limit, get_current_user, require_auth as require_auth_dep
from app.database.queries import (
    get_session_by_id, update_session_summary, update_summarized_through,
    create_session, rename_session,
    insert_message, get_session_messages,
    log_router_analytics, create_uploaded_document, get_uploaded_documents,
    documents_not_owned_by, delete_message,
    get_session_chunk_memory, bump_chunk_memory_turn,
    upsert_session_chunk_memory, prune_session_chunk_memory, CHUNK_MEMORY_WINDOW,
    mark_chunk_memory_turn_message, get_oldest_chunk_memory_message_id,
    insert_message_variant, get_chunk_memory_turn,
    get_message_by_id, insert_message_report,
)
from app.services.converter import fetch_and_convert_url
from app.services.web_search import perform_web_search
from app.services.docgen import render_contract, render_contract_pdf, contract_to_markdown, DOCX_MIME, PDF_MIME
from app.services.templates import get_template
import re
import shutil

router = APIRouter()
logger = logging.getLogger(__name__)

# Supported MIME types for file upload
# Grouped by category for clarity
SUPPORTED_MIME_TYPES = {
    # ── Legal documents (text-based, converted via MarkItDown if needed) ─────
    "application/pdf",
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/html",                                                                # → converted to MD
    "application/msword",                                                       # .doc → converted to MD
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # .docx → converted to MD
    "application/rtf",                                                          # .rtf → converted to MD
    "text/rtf",                                                                 # .rtf (alt MIME)
    # ── Images (evidence, scans, screenshots) ───────────────────────────────
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
}

# Human-readable labels for error messages
_MIME_LABELS = {
    "application/pdf": "PDF",
    "text/plain": "plain text (.txt)",
    "text/markdown": "Markdown (.md)",
    "text/csv": "CSV",
    "text/html": "HTML",
    "application/msword": "Word document (.doc)",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word document (.docx)",
    "application/rtf": "RTF",
    "text/rtf": "RTF",
    "image/png": "PNG image",
    "image/jpeg": "JPEG image",
    "image/webp": "WebP image",
    "image/gif": "GIF image",
}

# Helpful suggestions for common rejected types
_REJECTION_HINTS = {
    "video/": "Videos are not supported. Please describe what you need help with instead.",
    "audio/": "Audio files are not supported.",
    "application/vnd.ms-excel": "Excel files are not supported. Please export your spreadsheet as CSV.",
    "application/vnd.openxmlformats-officedocument.spreadsheetml": "Excel files are not supported. Please export as CSV.",
    "application/vnd.ms-powerpoint": "PowerPoint files are not supported. Please export as PDF.",
    "application/vnd.openxmlformats-officedocument.presentationml": "PowerPoint files are not supported. Please export as PDF.",
    "application/zip": "ZIP archives are not supported. Please upload individual files.",
    "application/x-rar": "RAR archives are not supported. Please upload individual files.",
    "application/octet-stream": "Binary files are not supported. Please convert to a supported format (PDF, DOCX, TXT).",
}

def _get_rejection_hint(mime: str) -> str:
    """Returns a helpful error message for a rejected MIME type."""
    for prefix, hint in _REJECTION_HINTS.items():
        if mime.startswith(prefix) or mime == prefix:
            return hint
    return f"File type '{mime}' is not supported. Accepted types: PDF, DOCX, DOC, TXT, MD, CSV, RTF, HTML, and images (PNG, JPEG, WebP, GIF)."


_EXTENSION_MIMES = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".html": "text/html",
    ".htm": "text/html",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".rtf": "application/rtf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _resolve_mime(content_type: str, filename: str) -> str:
    """Falls back to the file extension when the browser reports nothing useful.

    Browsers frequently send an empty type or application/octet-stream for .docx on
    Linux and Android. The client accepts those on extension, so the server rejecting
    them on content_type alone produced a 415 whose message listed DOCX as supported.
    """
    base = (content_type or "").split(";")[0].strip().lower()
    if base and base != "application/octet-stream" and base in SUPPORTED_MIME_TYPES:
        return base
    ext = os.path.splitext(filename or "")[1].lower()
    return _EXTENSION_MIMES.get(ext, base)


def _sse(event: str, data: Dict[str, Any]) -> bytes:
    """Formats one Server-Sent Event. `\n\n` is the SSE frame terminator the browser's
    EventSource/reader parser splits on — everything here is UTF-8 JSON, never raw text
    that could itself contain a blank line and desync the frame boundary."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8")


# Answers are generated in full server-side (citation-block stripping and the hidden
# per-citation quote parser both require the complete text — see CLAUDE.md's "Deferred
# — Batch 5" for why true token-level streaming isn't safe here) and then replayed to
# the client as word-chunk `delta` events, purely for the incremental-reveal UX. Small
# enough that a fast answer still reads as "typed", large enough not to spam the
# connection on a long one.
_STREAM_WORDS_PER_CHUNK = 3
_STREAM_CHUNK_DELAY_SECONDS = 0.02


async def _stream_answer_text(text: str):
    """Yields `delta` SSE events replaying `text` a few words at a time."""
    words = text.split(" ")
    for i in range(0, len(words), _STREAM_WORDS_PER_CHUNK):
        chunk = " ".join(words[i:i + _STREAM_WORDS_PER_CHUNK])
        if i + _STREAM_WORDS_PER_CHUNK < len(words):
            chunk += " "
        yield _sse("delta", {"text": chunk})
        await asyncio.sleep(_STREAM_CHUNK_DELAY_SECONDS)


async def _rollback_user_message(message_id: Optional[str]) -> None:
    """Removes a pre-saved user turn after the request failed.

    The turn is written before generation so a mid-flight reload still shows it, but
    leaving it behind on failure meant every retry appended another copy of the same
    question to the transcript.
    """
    if not message_id:
        return
    try:
        await delete_message(message_id)
    except Exception:
        logger.warning(f"Could not roll back pre-saved user message {message_id}")


def _is_uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _citation_label(doc: dict) -> str:
    """Human label for a citation chip: the code's name, plus which part of it."""
    root = doc.get("root_title") or "Untitled Document"
    idx = doc.get("part_index")
    # part_title is "{Title} (Part N)"; show the code name and the part number only,
    # so the chip reads "Mehnat kodeksi — 3-qism" rather than repeating the full title.
    if isinstance(idx, int) and idx > 0:
        return f"{root} ({idx + 1})"
    return root


def _citation_url(doc: dict) -> str:
    src = doc.get("source_url")
    if src and src != "#":
        return src
    doc_id = doc.get("source_doc_id")
    return f"https://lex.uz/docs/{doc_id}" if doc_id else "#"


_CITATION_BLOCK_RE = re.compile(r"<!--CITATIONS:(\[.*?\])-->\s*$", re.DOTALL)


def _extract_citation_quotes(answer: str, num_refs: int) -> tuple[str, Dict[int, str]]:
    """Strips the model's hidden `<!--CITATIONS:[...]-->` block from its raw answer
    and returns (visible_answer, {ref_index (1-based): verbatim_quote}).

    Malformed or missing blocks degrade to an empty map rather than raising —
    the caller then falls back to today's whole-part citation behavior, per the
    plan's explicit fallback rule, instead of the user losing citations entirely
    over a model formatting slip.
    """
    match = _CITATION_BLOCK_RE.search(answer)
    if not match:
        return answer, {}

    visible = answer[:match.start()].rstrip()
    quotes: Dict[int, str] = {}
    try:
        parsed = json.loads(match.group(1))
        for entry in parsed:
            ref = entry.get("ref")
            quote = entry.get("quote")
            if isinstance(ref, int) and 1 <= ref <= num_refs and isinstance(quote, str) and quote.strip():
                quotes[ref] = quote.strip()
    except (json.JSONDecodeError, TypeError, AttributeError):
        logger.warning("Malformed citation block from model; falling back to whole-part citations")
        return visible, {}

    return visible, quotes


def _build_citations(
    rag_result: dict,
    is_conversational: bool,
    ref_quotes: Optional[Dict[int, str]] = None,
    fresh_ids: Optional[set] = None,
) -> list:
    """One entry per matched document part, deduplicated by part id.

    `kind` ('corpus' | 'web') tells the frontend how to open a citation: corpus
    citations resolve through `/api/documents/{id}/full`, web citations open
    `source_url` directly and must never be mistaken for a vetted legal source.

    `ref_quotes` maps a part's 1-based position in `parent_documents` (the same
    order the "[REF n]" tags were assigned in) to the verbatim excerpt the model
    said it actually used. When present and non-empty, a retrieved-but-unused
    part (no quote) is dropped entirely rather than shown as if it were relied
    on — "Huquqiy bazamizdan (N)" then reflects what was actually cited.

    `fresh_ids` — since Batch 3, `parent_documents` here is the MERGED session
    chunk memory window (this turn's fresh retrieval + parts from earlier turns
    still in the window), not just what this turn searched for. When the quote
    block is missing/unparseable (`ref_quotes` empty), the fallback must not cite
    the whole merged window — that would surface parts from turns ago that this
    specific answer never touched, the exact "wrong section highlighted" bug this
    feature exists to fix. So the fallback is restricted to `fresh_ids` (this
    turn's own matches) when given; older memory-only parts are never citable
    without an explicit quote pointing at them.
    """
    if is_conversational:
        return []
    seen, out = set(), []
    for i, doc in enumerate(rag_result.get("parent_documents", [])):
        part_id = doc.get("id")
        if part_id in seen:
            continue
        quote = ref_quotes.get(i + 1) if ref_quotes else None
        if ref_quotes:
            if quote is None:
                continue
        elif fresh_ids is not None and part_id not in fresh_ids:
            continue
        seen.add(part_id)
        cit = {
            "id": doc.get("source_doc_id"),
            "part_id": part_id,
            "title": _citation_label(doc),
            "source_url": _citation_url(doc),
            "text": doc.get("full_markdown") or "",
            "kind": doc.get("kind", "corpus"),
        }
        if quote:
            cit["quote"] = quote
        out.append(cit)
    return out


def safe_citations_for_storage(
    rag_result: dict,
    is_conversational: bool,
    ref_quotes: Optional[Dict[int, str]] = None,
    fresh_ids: Optional[set] = None,
) -> list:
    """Citation metadata for the `sources` column.

    Same shape as the live citations so a reloaded chat renders identically, minus
    `text`: a part is 20k+ chars and there can be several per answer, so persisting
    the bodies would bloat every row. `quote` is kept — it's short by construction.
    """
    return [
        {k: v for k, v in cit.items() if k != "text"}
        for cit in _build_citations(rag_result, is_conversational, ref_quotes, fresh_ids)
    ]


def _read_text_file(path: str) -> str:
    """Reads an already-textual upload off disk, tolerating imperfect encodings."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _gemini_expiry(uploaded_file: Any):
    """Real expiry from the Files API response, falling back to the documented 48h."""
    from datetime import datetime, timedelta, timezone
    raw = getattr(uploaded_file, "expiration_time", None)
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) + timedelta(hours=48)


def _file_state_name(file: Any) -> str:
    """Normalises a Gemini FileState to its bare name, e.g. 'ACTIVE'.

    google-genai returns an enum whose str() is 'FileState.ACTIVE', so the old
    `str(state).upper() in ("ACTIVE", ...)` check was ALWAYS false — every upload
    burned the full 30s timeout and then proceeded with an unverified file.
    """
    state = getattr(file, "state", None)
    if state is None:
        return "ACTIVE"  # older responses omit state entirely; treat as ready
    return str(getattr(state, "name", state)).upper()


async def _await_file_active(client: Any, file: Any, max_wait_seconds: int = 30) -> Any:
    """Polls a freshly uploaded Gemini file until it leaves PROCESSING.

    Raises HTTPException if the file fails to process — previously the loop just
    logged a warning and handed a non-ACTIVE file to generate_content.
    """
    waited = 0
    while _file_state_name(file) == "PROCESSING":
        if waited >= max_wait_seconds:
            raise HTTPException(
                status_code=504,
                detail="The file is taking too long to process. Please try again, "
                       "or upload a smaller file.",
            )
        await asyncio.sleep(1)
        waited += 1
        file = await client.client.aio.files.get(name=file.name)
        logger.debug(f"File state: {file.state} (waited {waited}s)")

    state = _file_state_name(file)
    if state == "FAILED":
        raise HTTPException(
            status_code=422,
            detail="The AI service could not process this file. It may be corrupted "
                   "or in an unsupported sub-format.",
        )

    logger.info(f"File ready in {waited}s: {file.name} | state={state}")
    return file


# Generous safety ceiling on how many messages a single fetch pulls — not a design
# cap. Batch 3b's autocompaction is what's supposed to keep a real session's
# unsummarized tail well under this; this constant only exists so one pathological
# session can't make a single query pull in an unbounded number of rows.
MESSAGE_FETCH_CEILING = 2000


async def _unsummarized_messages(session_id: str, summarized_through_message_id: Optional[str]) -> list:
    """Every message not yet folded into `session_summary`, chronological — this is
    what gets replayed to the LLM each turn. Replaces the old fixed 12-message replay
    cap: with autocompaction (Batch 3b) now controlling actual payload size via real
    token estimation, an arbitrary message-count cap on top of it would just silently
    hide history that compaction hasn't decided needs summarizing yet."""
    all_messages = await get_session_messages(session_id, limit=MESSAGE_FETCH_CEILING)
    if not summarized_through_message_id:
        return all_messages
    idx = next((i for i, m in enumerate(all_messages) if m["id"] == summarized_through_message_id), None)
    return all_messages[idx + 1:] if idx is not None else all_messages


class FileAttachment(BaseModel):
    """An attachment on the current turn.

    `document_id` is the modern form and the only one that survives across turns.

    The Gemini-handle fields are legacy. They are still ACCEPTED, but note the limit
    of that compatibility: text documents (docx/doc/rtf/csv/html) now return
    `uri: null`, and an old client bundle filters attachments on `f.uri`, so such a
    client will silently drop a .docx it just uploaded. Images and PDFs still carry a
    uri and keep working. This self-heals on refresh; it is a rollout window, not a
    supported mode.
    """
    document_id: Optional[str] = Field(default=None, description="uploaded_documents.id")
    uri: Optional[str] = Field(default=None, description="Legacy Google GenAI File URI")
    mime_type: Optional[str] = Field(default=None, description="MIME type of the file")
    name: Optional[str] = Field(default=None, description="Legacy internal Google file name")
    display_name: Optional[str] = Field(default=None, description="Original filename")
    s3_key: Optional[str] = Field(default=None, description="S3/R2 storage key for persistent access")

class ChatRequest(BaseModel):
    question: str = Field(default="", description="The legal question to ask AdvoAI.")
    session_id: Optional[str] = Field(default=None, description="Chat session ID for conversation continuity.")
    top_k: int = Field(default=5, description="Number of chunks to retrieve.")
    attachments: Optional[List[FileAttachment]] = Field(default=None, description="Optional list of attached files.")
    use_web_search: bool = Field(
        default=False,
        description=(
            "Deprecated since Batch 4 — web search is now router-decided per question, "
            "with the user's account-level `web_search_enabled` preference (PATCH "
            "/api/auth/me/web-search) acting as a veto. This field is accepted for "
            "older clients but no longer read."
        ),
    )

# Batch 3b — autocompaction. Nothing is ever deleted: every chat_messages row stays
# in the DB and keeps rendering in the UI forever. Compaction only shrinks what gets
# SENT to the LLM, by folding older turns into `session_summary` (the existing
# archive-summary mechanism, reused as-is) and advancing
# `summarized_through_message_id` so they're skipped on future turns and future
# compaction passes. The old `delete_oldest_message`/`MAX_WINDOW_MESSAGES` retention
# path predated this requirement and directly conflicted with it — removed entirely,
# not worked around.
AUTOCOMPACT_TOKEN_THRESHOLD = 500_000
# How many messages immediately before the memory-window anchor stay verbatim even
# though they're outside the chunk-memory window itself — confirmed with the user
# specifically because the window is measured in fresh-retrieval TURNS (not a fixed
# message count), so "the window" alone doesn't pin down a message boundary on its own.
AUTOCOMPACT_VERBATIM_BUFFER = 5


def _render_message_for_archive(msg: dict) -> str:
    line = f"{msg['role'].capitalize()}: {msg['content']}"
    # Record that a document was involved, otherwise folding a message into the
    # summary erases every trace that it ever existed.
    names = [a.get("display_name") for a in (msg.get("attachments") or [])
             if isinstance(a, dict) and a.get("display_name")]
    if names:
        line += f"\n[attached: {', '.join(names)}]"
    return line


async def _background_history_maintenance(
    session_id: str,
    question: str,
    client: Any,
    recent_messages: list,
    session_summary: str
):
    """
    Runs in the background to (maybe) compact old history into the archive summary
    and generate session titles, preventing long blocking API responses.
    """
    try:
        # Auto-title on first message
        if not recent_messages:  # If it was empty before this query
            try:
                title = await client.generate_title(question)
                await rename_session(session_id, title)
            except Exception as te:
                logger.warning(f"Title generation failed: {te}")

        # ── Autocompaction ───────────────────────────────────
        # Estimate what NEXT turn's payload would look like from here: the current
        # chunk-memory window's text + the not-yet-summarized message history +
        # the running summary. (The fixed system prompt's own token cost is
        # comparatively tiny and constant, so it's not part of what's being measured
        # for growth — only counted implicitly via the ~500k headroom.)
        memory_rows = await get_session_chunk_memory(session_id)
        memory_text = "\n\n".join(m.get("full_markdown") or "" for m in memory_rows)
        history_text = "\n\n".join(_render_message_for_archive(m) for m in recent_messages)
        combined = f"{session_summary}\n\n{memory_text}\n\n{history_text}"

        # A real count_tokens call hits the Gemini API — worth paying for the actual
        # trigger decision, not worth paying on every turn of every chat just to
        # conclude "nowhere close." 2 chars/token is a deliberately conservative
        # (low) estimate — Cyrillic/Uzbek legal prose tends to run MORE tokens per
        # char than English, not fewer — so this gate only ever skips the real call
        # when it's genuinely impossible to be near the threshold, never the reverse.
        if len(combined) < AUTOCOMPACT_TOKEN_THRESHOLD * 2:
            return

        estimated_tokens = await client.estimate_tokens(combined)
        logger.info(f"Session {session_id} estimated payload: {estimated_tokens:,} tokens")

        if estimated_tokens <= AUTOCOMPACT_TOKEN_THRESHOLD:
            return

        # Anchor: the oldest message that fetched/re-matched a part still in the
        # chunk-memory window. Everything from AUTOCOMPACT_VERBATIM_BUFFER messages
        # before that anchor onward must survive verbatim — it's what the model needs
        # to keep answering follow-ups grounded in the chunks it can still see.
        anchor_id = await get_oldest_chunk_memory_message_id(session_id)
        all_messages = await get_session_messages(session_id, limit=MESSAGE_FETCH_CEILING)

        if anchor_id:
            anchor_idx = next((i for i, m in enumerate(all_messages) if m["id"] == anchor_id), None)
        else:
            anchor_idx = None

        if anchor_idx is not None:
            verbatim_start = max(0, anchor_idx - AUTOCOMPACT_VERBATIM_BUFFER)
        else:
            # No chunk memory anchor (conversational-only session, or memory already
            # empty) — fall back to keeping the same trailing buffer verbatim.
            verbatim_start = max(0, len(all_messages) - AUTOCOMPACT_VERBATIM_BUFFER)

        # Already-summarized messages must never be re-folded — find where the last
        # compaction pass left off and only summarize what's genuinely new since then.
        summarized_through_idx = -1
        session = await get_session_by_id(session_id)
        summarized_through_id = session.get("summarized_through_message_id") if session else None
        if summarized_through_id:
            found = next((i for i, m in enumerate(all_messages) if m["id"] == summarized_through_id), None)
            if found is not None:
                summarized_through_idx = found

        to_fold = all_messages[summarized_through_idx + 1: verbatim_start]
        if not to_fold:
            return  # Everything that could be folded already has been.

        folded_text = "\n\n".join(_render_message_for_archive(m) for m in to_fold)
        new_summary = await client.summarize_archive(
            old_messages=folded_text,
            previous_summary=session_summary,
        )
        await update_session_summary(session_id, new_summary)
        await update_summarized_through(session_id, to_fold[-1]["id"])
        logger.info(
            f"Session {session_id} compacted {len(to_fold)} message(s) into the archive "
            f"summary (payload was {estimated_tokens:,} tokens)"
        )

    except Exception as se:
        logger.warning(f"History update background task failed: {se}")

async def _run_generate_contract_tool(client: Any, args: Dict[str, Any], user: Optional[dict]) -> Dict[str, Any]:
    """Executes a `generate_contract` tool call: drafts, renders, persists, and returns
    the reply text (the draft's own `chat_note`) plus the file attachment to show.

    Reuses the exact same drafting/rendering/persistence path as `POST
    /api/documents/draft` — the only difference is where the request originated.
    """
    contract_type = (args.get("contract_type") or "").strip() or "General Agreement"
    answers = args.get("answers") or {}
    if not isinstance(answers, dict):
        answers = {}
    language = args.get("language") or "uz"
    fmt = args.get("format") if args.get("format") in ("docx", "pdf") else "docx"

    template_text = get_template(contract_type)

    legal_context = ""
    try:
        rag = await retrieve_context(
            question=f"{contract_type} shartnoma majburiy shartlari talablari",
            top_k=3,
        )
        legal_context = rag.get("context_markdown", "") or ""
    except Exception:
        logger.exception("RAG lookup failed while tool-drafting; continuing without legal context")

    contract = await client.draft_contract(
        template_text=template_text,
        contract_type=contract_type,
        answers=answers,
        legal_context=legal_context,
        language=language,
    )

    tmp_dir = None
    try:
        if fmt == "pdf":
            path = render_contract_pdf(contract)
            mime_type = PDF_MIME
        else:
            path = render_contract(contract)
            mime_type = DOCX_MIME
        tmp_dir = os.path.dirname(path)
        file_name = os.path.basename(path)

        s3_key = await upload_file_to_s3(path, file_name, mime_type)
        if not s3_key:
            raise RuntimeError("Document storage is not configured")

        markdown = contract_to_markdown(contract)
        document_id = await create_uploaded_document(
            user_id=user["id"] if user else None,
            display_name=file_name,
            original_mime=mime_type,
            kind="text",
            extracted_text=markdown,
            s3_key=s3_key,
        )

        return {
            "chat_note": contract.get("chat_note") or "Here is your draft. Please review it carefully.",
            "attachment": {
                "document_id": document_id,
                "display_name": file_name,
                "mime_type": mime_type,
                "s3_key": s3_key,
            },
        }
    finally:
        if tmp_dir and os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/upload")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    user: Optional[dict] = Depends(get_current_user)
):
    """
    Uploads a file to Google GenAI for multimodal analysis.

    Pipeline:
      1. Validate MIME type against curated whitelist
      2. Enforce 10MB size limit
      3. For convertible types (HTML, DOC, DOCX, RTF, CSV): convert to clean Markdown via MarkItDown
      4. Upload final file (original or converted .md) to Gemini Files API
      5. Wait for ACTIVE state (required for documents)
      6. Return URI, MIME type, and display name to frontend
    """
    MAX_FILE_SIZE_MB = 10
    MAX_FILE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

    original_tmp_path: Optional[str] = None
    converted_tmp_path: Optional[str] = None

    try:
        client = await get_llm_client()

        # ── 1. Validate MIME type ────────────────────────────
        base_mime = _resolve_mime(file.content_type or "", file.filename or "")

        if base_mime not in SUPPORTED_MIME_TYPES:
            logger.info(
                f"Rejected upload '{file.filename}': browser sent "
                f"content_type={file.content_type!r}, resolved to {base_mime!r}"
            )
            raise HTTPException(
                status_code=415,
                detail=_get_rejection_hint(base_mime)
            )

        is_image = base_mime.startswith("image/")
        upload_type = "image" if is_image else "doc"
        await check_upload_limit(request, user, upload_type)

        # ── 2. Stream to temp file and validate size ────────
        display_name = file.filename or "uploaded_file"
        ext = os.path.splitext(display_name)[1] or ".bin"

        CHUNK = 1024 * 1024  # 1 MB

        def _open_tmp(suffix: str) -> str:
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            tmp.close()
            return tmp.name

        original_tmp_path = await asyncio.to_thread(_open_tmp, ext)

        total = 0
        with open(original_tmp_path, "wb") as fout:
            while True:
                chunk = await file.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large. Maximum allowed size is {MAX_FILE_SIZE_MB}MB."
                    )
                fout.write(chunk)

        logger.info(f"Processing upload: '{display_name}' ({base_mime}, {total:,} bytes)")

        # ── 4. Convert if needed (MarkItDown) ───────────────
        # Text-ish documents become Markdown and are stored as TEXT. They are never sent
        # to the Gemini Files API, which is what used to make them expire after 48h or
        # become unreadable (403) once ApiKeyManager rotated to a different key.
        upload_path = original_tmp_path
        upload_mime = base_mime
        upload_display_name = display_name
        markdown_text: Optional[str] = None

        if base_mime in CONVERTIBLE_MIME_TYPES:
            markdown_text = await convert_to_markdown(original_tmp_path, base_mime, display_name)
            if markdown_text:
                converted_tmp_path = await save_markdown_as_tempfile(markdown_text, display_name)
                upload_path = converted_tmp_path
                upload_mime = "text/markdown"
                upload_display_name = os.path.splitext(display_name)[0] + ".md"
                logger.info(f"Converted '{display_name}' to Markdown ({len(markdown_text):,} chars)")
        elif base_mime in ("text/plain", "text/markdown"):
            # Already text — read it straight off disk, no conversion needed.
            markdown_text = await asyncio.to_thread(_read_text_file, original_tmp_path)

        is_text_doc = markdown_text is not None and markdown_text.strip() != ""
        kind = "text" if is_text_doc else "media"

        # ── 5. Persist the ORIGINAL file to S3/R2 (used for faithful previews/
        # downloads and for media re-minting) — never the converted Markdown, or a
        # .docx upload's S3 copy would silently be a .md file. ──
        s3_key = await upload_file_to_s3(original_tmp_path, display_name, base_mime)
        if not s3_key and not is_text_doc:
            logger.warning(
                f"S3/R2 is not configured — media file '{display_name}' has no durable copy "
                f"and will become unreadable once its Gemini handle expires."
            )

        # ── 6. Media only: upload to Gemini Files API ────────
        gemini_uri = gemini_name = gemini_mime = None
        gemini_expires_at = None
        if not is_text_doc:
            uploaded_file = await client.client.aio.files.upload(
                file=upload_path,
                config={
                    "display_name": upload_display_name,
                    "mime_type": upload_mime,
                }
            )
            uploaded_file = await _await_file_active(client, uploaded_file)
            gemini_uri = uploaded_file.uri
            gemini_name = uploaded_file.name
            gemini_mime = uploaded_file.mime_type or upload_mime
            gemini_expires_at = _gemini_expiry(uploaded_file)

        # ── 7. Record in the durable document store ──────────
        document_id = await create_uploaded_document(
            user_id=user["id"] if user else None,
            display_name=display_name,   # always the ORIGINAL filename
            original_mime=base_mime,     # always the ORIGINAL mime, even when `kind='text'`
                                          # holds a Markdown conversion — the S3 copy is the
                                          # real file, and previews must match its actual bytes
            kind=kind,
            extracted_text=markdown_text if is_text_doc else None,
            s3_key=s3_key,
            gemini_uri=gemini_uri,
            gemini_name=gemini_name,
            gemini_mime=gemini_mime,
            gemini_expires_at=gemini_expires_at,
        )

        return {
            "document_id": document_id,
            "kind": kind,
            "display_name": display_name,  # Always show the original filename to the user
            "mime_type": base_mime,        # the ORIGINAL type, so the UI shows "DOCX"
            "s3_key": s3_key,
            # Legacy fields. Populated only for media — text documents no longer touch
            # the Files API, so a stale client that filters on `uri` will drop them.
            # See FileAttachment for the rollout caveat.
            "uri": gemini_uri,
            "name": gemini_name,
        }

    except HTTPException:
        raise
    except ValueError as ve:
        # MarkItDown conversion errors — user-friendly message
        logger.warning(f"Conversion error for '{file.filename}': {ve}")
        raise HTTPException(status_code=422, detail=str(ve))
    except Exception as e:
        logger.error(f"File upload failed: {e}")
        raise HTTPException(status_code=500, detail=f"File upload failed: {str(e)}")
    finally:
        # Always clean up temp files
        for path in [original_tmp_path, converted_tmp_path]:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass

@router.post("/")
async def ask_advoai(
    request: ChatRequest,
    background_tasks: BackgroundTasks,
    user: dict = Depends(require_rate_limit)
):
    """
    Core RAG chatbot endpoint with Hybrid History. Streams the response as
    Server-Sent Events — see `_generate_chat_stream` for the event contract.

    Session resolution and attachment-ownership checks happen here, BEFORE the
    StreamingResponse is created, so they still return a normal HTTP error status
    (403/500). Once the stream starts the status code is locked to 200 — any
    failure past this point becomes a terminal `error` SSE event instead, handled
    inside `_generate_chat_stream`'s own try/except.
    """
    try:
        logger.info(f"Processing chat request: {request.question[:50]}...")

        # ── 1. Resolve session & fetch hybrid history ───────
        session = None
        session_summary = ""
        recent_messages = []

        if request.session_id and user:
            session = await get_session_by_id(request.session_id)
            if session and session["user_id"] != user["id"]:
                raise HTTPException(status_code=403, detail="Access denied to this session.")
        elif user and not request.session_id:
            session = await create_session(user["id"])
            logger.info(f"Auto-created session: {session['id']}")

        session_id = session["id"] if session else None

        if session_id:
            session_summary = session.get("session_summary", "")
            recent_messages = await _unsummarized_messages(
                session_id, session.get("summarized_through_message_id")
            )

        # ── 1b. Resolve this turn's attachments (needed BEFORE routing) ──
        document_ids = [att.document_id for att in (request.attachments or []) if att.document_id]
        legacy_attachments = [att for att in (request.attachments or [])
                              if not att.document_id and att.uri]

        # document_ids arrive straight from the client, so ownership must be checked
        # here. (History rehydration needs no check — session ownership already gates it.)
        if document_ids:
            forbidden = await documents_not_owned_by(document_ids, user["id"] if user else None)
            if forbidden:
                raise HTTPException(
                    status_code=403,
                    detail="One or more attached files are not available to you.",
                )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Chat API error during session setup")
        raise HTTPException(status_code=500, detail="An error occurred while processing your request.")

    return StreamingResponse(
        _generate_chat_stream(
            request, background_tasks, user, session, session_id,
            session_summary, recent_messages, document_ids, legacy_attachments,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Reverse-proxy buffering can silently defeat SSE that streams fine in
            # local dev — this header disables it on whatever reverse proxy the
            # deployment sits behind (Railway's edge today). See CLAUDE.md.
            "X-Accel-Buffering": "no",
        },
    )


async def _generate_chat_stream(
    request: ChatRequest,
    background_tasks: BackgroundTasks,
    user: Optional[dict],
    session: Optional[dict],
    session_id: Optional[str],
    session_summary: str,
    recent_messages: list,
    document_ids: list,
    legacy_attachments: list,
    *,
    # Set by /regenerate and /edit (sessions.py) to reuse this exact pipeline
    # instead of duplicating it. `existing_user_message_id` skips the pre-save
    # insert (the user turn already exists — regenerate reuses it unchanged,
    # edit inserts its own variant before calling in). `assistant_root_id`
    # persists the answer as a new variant of that chain instead of a plain
    # insert. `fixed_chunk_turn` reuses the CURRENT chunk-memory turn instead of
    # bumping it again — a redo/edit re-runs retrieval for what is conceptually
    # the SAME turn, and a second bump would age the 3-turn memory window
    # prematurely (see CLAUDE.md governing constraints).
    existing_user_message_id: Optional[str] = None,
    assistant_root_id: Optional[str] = None,
    fixed_chunk_turn: Optional[int] = None,
):
    """Runs RAG retrieval + generation and yields Server-Sent Events:

    - `status`    {"stage": "searching_corpus" | "searching_web" | "drafting"} —
      sent before a slow step so the wait isn't silent; any stage may be skipped.
    - `delta`     {"text": "..."} — the finished answer, replayed word-chunk by
      word-chunk (see `_stream_answer_text` for why this isn't genuine token-level
      streaming: the hidden citation-quote block and the citation list itself both
      require the complete answer first — CLAUDE.md's "Deferred — Batch 5").
    - `citations` {"citations": [...]} — sent once, after the answer is complete.
    - `done`      {session_id, model_used, intent, metadata, attachments} —
      terminal success event.
    - `error`     {"detail": "...", "status_code": N} — terminal failure event;
      the HTTP response itself stays 200 since headers were already sent.
    """
    try:
        client = await get_llm_client()

        # ── 2. Intent Routing ───────────────────────────────
        # The router used to receive only "[User attached N file(s)]" — a count, never
        # content. It therefore could not tell an employment contract from a selfie, and
        # bucketed attachment turns into an intent that skipped retrieval entirely. Give
        # it the actual text so it can classify and build a search query from the subject
        # matter of the document.
        document_excerpts = []
        router_media_parts = []
        if document_ids:
            try:
                from app.services.attachments import build_parts
                media_ids = []
                for doc in await get_uploaded_documents(document_ids):
                    if doc.get("extracted_text"):
                        document_excerpts.append({
                            "display_name": doc["display_name"],
                            "text": doc["extracted_text"],
                        })
                    elif doc.get("kind") == "media":
                        media_ids.append(doc["id"])
                # Images and PDFs carry no extracted text, so give the router the file
                # itself rather than a bare count — otherwise "is this legal?" over a
                # scanned contract misroutes exactly as .docx used to.
                if media_ids:
                    router_media_parts = await build_parts(client, media_ids)
            except Exception:
                logger.exception("Could not load attachments for routing; routing on text alone")

        router_question = request.question
        if request.attachments and not document_excerpts and not router_media_parts:
            router_question += f" [User attached {len(request.attachments)} file(s)]"

        import time
        start_router = time.monotonic()
        routing_data = await client.route_query(
            router_question,
            recent_messages=recent_messages if session_id else None,
            document_excerpts=document_excerpts,
            media_parts=router_media_parts,
        )
        router_time_ms = int((time.monotonic() - start_router) * 1000)
        
        intent = routing_data.get("intent", "legal_rag")
        search_query = routing_data.get("search_query", request.question)
        ideal_top_k = routing_data.get("ideal_top_k", request.top_k)
        
        # Override Top-K if enabled in settings
        from app.database.queries import get_setting
        override_enabled = await get_setting("override_rag_top_k") == "true"
        if override_enabled:
            global_top_k = await get_setting("rag_top_k")
            if global_top_k and global_top_k.isdigit():
                ideal_top_k = int(global_top_k)
                logger.info(f"Overriding Top-K with global setting: {ideal_top_k}")

        # Hard clamp to 5, after any router/admin override — session chunk memory
        # (below) is what keeps a multi-turn conversation grounded without repeated
        # large fetches, so per-turn retrieval never needs to go higher than this.
        ideal_top_k = min(ideal_top_k, 5)

        # "document_request" (drafting) skips retrieval exactly like conversational does:
        # the legal corpus rarely matches a drafting request directly, so routing it
        # through the RAG no-results guard would bail out before the model ever gets a
        # chance to call the generate_contract tool. The tool's own execution does its
        # own targeted retrieve_context() lookup regardless (see
        # _run_generate_contract_tool), so no grounding is lost by skipping it here.
        is_conversational = intent in ("conversational", "document_request")
        logger.info(f"Query routed as: {intent} | Optimized Search Query: {search_query} | Ideal Top-K: {ideal_top_k} | Router Time: {router_time_ms}ms | Router Model: {client.router_model}")


        # ── 2.5 Extract & Fetch URLs from Prompt ────────────
        url_pattern = re.compile(r'http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\(\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+')
        urls = list(set(url_pattern.findall(request.question)))
        url_contexts = []
        url_parents = []
        if urls:
            logger.info(f"Detected {len(urls)} URLs in prompt. Fetching...")
            fetch_tasks = [fetch_and_convert_url(url) for url in urls]
            results = await asyncio.gather(*fetch_tasks, return_exceptions=True)
            for idx, (url, res) in enumerate(zip(urls, results), start=1):
                if isinstance(res, str):
                    url_contexts.append(f"### Content from {url}\n{res}")
                    url_parents.append({
                        # A stable non-uuid "id" — matches the web_parents convention
                        # (`web-{provider}-{idx}`) — so `_build_citations`'s seen-id
                        # dedup keeps every fetched URL instead of collapsing them onto
                        # a shared `None`, and the memory merge below has a real key to
                        # index this entry by.
                        "id": f"url-{idx}",
                        "source_doc_id": f"url-{url}",
                        "root_title": f"Webpage: {url}",
                        "source_url": url,
                        "full_markdown": res,
                        "kind": "web",
                    })
                else:
                    logger.warning(f"Failed to fetch {url}: {res}")

        # ── 3. RAG retrieval pipeline (if needed) ───────────
        rag_result = {}
        # Ids matched by THIS turn's own search (as opposed to riding along from the
        # session memory window) — see _build_citations for why the no-quote fallback
        # is restricted to these.
        fresh_ids: Optional[set] = None
        # The router used to be able to return `create_contract` / `compare_contracts`,
        # and both branches SKIPPED retrieval. In production that made them a dumping
        # ground for any turn with an attachment: "Bu shartnomada qonunga zid shartlar
        # bormi?" ("does this contract contain unlawful clauses?") was classified
        # compare_contracts and answered with ZERO statutes in context — 17% of all turns
        # received no legal grounding this way. Compare and Draft are now explicit
        # endpoints in documents.py, so the router no longer needs to guess them and
        # both intents have been removed from ROUTER_SYSTEM_PROMPT.
        #
        # A stale model or a cached prompt override could still emit them, so treat any
        # non-conversational intent as a retrieval intent rather than trusting the label.
        if intent in ("create_contract", "compare_contracts"):
            logger.warning(
                f"Router returned legacy intent '{intent}'; treating as legal_rag. "
                f"Check custom_router_prompt if this persists."
            )
            intent = "legal_rag"
            is_conversational = False

        # ── 3.2 Session chunk memory (Batch 3) ────────────────
        # A rolling window of the ACTUAL TEXT of parts retrieved earlier in this
        # conversation, keyed per session — see schema_unified.sql V7 and
        # CLAUDE.md "Findings" for why storing content (not just ids) is what makes
        # the dedup below safe. Guests have no session row to hang this on and keep
        # today's stateless behavior. `chunk_memory_turn` ticks once per
        # fresh-retrieval turn (not per message, not per wall-clock time) — a
        # conversational follow-up reads the window without advancing or pruning it.
        memory_rows: list = []
        chunk_memory_turn: Optional[int] = None
        memory_markdown = ""
        if session_id:
            if is_conversational:
                memory_rows = await get_session_chunk_memory(session_id)
            elif fixed_chunk_turn is not None:
                # Redo/edit: same turn as before, not a new one — read the turn
                # without bumping it (upserting fresh matches below still refreshes
                # their LRU clock at this turn, which is correct; it just doesn't
                # advance the counter a second time).
                chunk_memory_turn = fixed_chunk_turn
                memory_rows = await get_session_chunk_memory(session_id)
            else:
                chunk_memory_turn = await bump_chunk_memory_turn(session_id)
                await prune_session_chunk_memory(session_id, chunk_memory_turn, CHUNK_MEMORY_WINDOW)
                memory_rows = await get_session_chunk_memory(session_id)

        if is_conversational and memory_rows:
            # No REF tags here — conversational turns get no citation block and no
            # dropdown (see prompts.py Mode B "Session Memory Exception" and
            # CLAUDE.md rules). This is prose context only.
            memory_markdown = "\n\n---\n\n".join(
                f"Document: {p.get('root_title') or p.get('title') or ''}\n"
                f"Part: {p.get('title') or ''}\n\n{p.get('full_markdown') or ''}"
                for p in memory_rows
            )

        # ── 3.5 Router-decided live web search (Batch 4) ─────
        # The router (route_query, above) already decided per-question whether this
        # needs live web info — that's the trigger now, not a manual per-request flag.
        # The user's own toggle is a VETO ONLY: it can force search off, but a user
        # leaving it on never forces search on for a question the router didn't flag.
        # `request.use_web_search` is accepted for backward compatibility with older
        # frontend builds but no longer drives the decision.
        # Skipped on conversational turns: nothing is retrieved for them, so a web
        # result injected there would be cited with no corresponding grounding check —
        # the same false-provenance shape as showing a citation for an unretrieved
        # answer. Guests can't spend the API key's search quota (no per-account
        # preference to check, and no session to attribute usage to).
        needs_web = bool(routing_data.get("needs_web", False))
        web_parents: list = []
        if (needs_web and not is_conversational and user is not None
                and user.get("web_search_enabled", True)):
            yield _sse("status", {"stage": "searching_web"})
            try:
                web_parents = await perform_web_search(search_query)
            except Exception:
                logger.exception("Web search failed; continuing without it")

        if not is_conversational:
            # We always run RAG if it's not conversational, even with attachments!
            # Gemini 3 has a massive context window, so token overflow is not a concern.
            # `already_cached`: if the vector search re-matches a part already sitting
            # in session memory, skip re-fetching its text from document_parts — this
            # is the "don't re-load the same chunk from the DB" half of session memory;
            # the merge below is the separate "don't re-inject it twice" half.
            yield _sse("status", {"stage": "searching_corpus"})
            rag_result = await retrieve_context(
                question=search_query,
                top_k=ideal_top_k,
                already_cached={m["id"]: m for m in memory_rows},
            )

            # Guard: no corpus documents, no URL context, no web results, AND nothing
            # usable already sitting in session memory (a fresh search that comes up
            # empty on a topic still under active discussion shouldn't dead-end the
            # turn — the memory window below is merged in either way).
            if (not rag_result.get("parent_documents") and not url_contexts
                    and not web_parents and not memory_rows):
                # If there are attachments, we still want the LLM to process them!
                if not request.attachments:
                    no_results_text = (
                        "I couldn't find any relevant legal documents in my database to "
                        "answer this question. Please try rephrasing or asking about a "
                        "different topic."
                    )
                    async for ev in _stream_answer_text(no_results_text):
                        yield ev
                    yield _sse("citations", {"citations": []})
                    yield _sse("done", {
                        "session_id": session_id,
                        "model_used": None,
                        "intent": intent,
                        "metadata": {
                            "context_length_chars": 0,
                            "prompt_length_chars": 0,
                            "chunks_used": 0,
                            "documents_used": 0,
                        },
                        "attachments": [],
                    })
                    return

        # Inject web search results into the rag result
        if web_parents:
            web_markdown = "\n\n".join(
                f"#### {p['title']}\n{p['full_markdown']}" for p in web_parents
            )
            # Scoped instruction (only present when web results actually exist) rather
            # than a permanent addition to SYSTEM_PROMPT — the domain filter (Exa
            # `includeDomains`, web_search.py) already restricts results to the
            # confirmed domain list, but can't express a ranking WITHIN it.
            web_header = (
                "### Live Web Search Results\n"
                "(Prefer official government sources — lex.uz, gov.uz, prezident.uz, "
                "parliament.gov.uz, senat.uz, minjust.uz, soliq.uz, cbu.uz, stat.uz — "
                "over general news coverage below when they cover the same fact. If a "
                "claim rests only on a news source, say so rather than stating it with "
                "the same confidence as an official one.)\n\n"
            )
            existing_context = rag_result.get("context_markdown", "")
            rag_result["context_markdown"] = (
                f"{existing_context}\n\n{web_header}{web_markdown}"
                if existing_context else f"{web_header}{web_markdown}"
            )
            rag_result["parent_documents"] = rag_result.get("parent_documents", []) + web_parents

        # Inject URL context into the rag result
        if url_contexts:
            combined_url_text = "\n\n".join(url_contexts)
            existing_context = rag_result.get("context_markdown", "")
            rag_result["context_markdown"] = existing_context + "\n\n" + combined_url_text if existing_context else combined_url_text

            # Add them as sources with proper metadata for citations
            parents = rag_result.get("parent_documents", [])
            parents.extend(url_parents)
            rag_result["parent_documents"] = parents

        # Merge this turn's freshly retrieved parts with the (already-pruned) memory
        # window, fresh copies winning on id collision. `fresh_this_turn` — NOT the
        # merged list — is what gets upserted below: a part only sitting in memory
        # because an earlier turn used it must not have its LRU clock refreshed just
        # for silently riding along in this turn's context.
        if not is_conversational:
            fresh_this_turn = rag_result.get("parent_documents", [])
            fresh_ids = {p.get("id") for p in fresh_this_turn}
            merged_by_id: Dict[str, Any] = {p.get("id"): p for p in memory_rows}
            for p in fresh_this_turn:
                merged_by_id[p.get("id")] = p
            merged_by_id.pop(None, None)
            rag_result["parent_documents"] = list(merged_by_id.values())

            if session_id and fresh_this_turn:
                # Only real corpus parts belong in session_chunk_memory — its part_id
                # column is uuid, and web/URL results are ephemeral, re-fetched-per-turn
                # content anyway (their `id`s are synthetic strings like "web-exa-1" /
                # "url-2", not uuids, which would otherwise fail the ::uuid cast in
                # queries.upsert_session_chunk_memory and 500 the whole request).
                cacheable = [
                    p for p in fresh_this_turn
                    if (p.get("kind") or "corpus") == "corpus" and _is_uuid(p.get("id"))
                ]
                if cacheable:
                    await upsert_session_chunk_memory(session_id, chunk_memory_turn, cacheable)

        # Rebuild context_markdown with a stable [REF n] tag per part, numbered in the
        # exact order `_build_citations` below iterates `parent_documents` — this is what
        # lets the model name a specific REF in its hidden citation block (see
        # CITATION_QUOTE_INSTRUCTION) and have it resolve unambiguously back to a
        # part_id, instead of the model guessing at titles the frontend then can't match.
        if not is_conversational and rag_result.get("parent_documents"):
            rag_result["context_markdown"] = "\n\n---\n\n".join(
                f"[REF {i + 1}] Document: {p.get('root_title') or p.get('title') or ''}\n"
                f"Part: {p.get('title') or ''}\n\n{p.get('full_markdown') or ''}"
                for i, p in enumerate(rag_result["parent_documents"])
            )

        # ── 4. Verify legacy inline attachments ─────────────
        # document_ids were resolved and ownership-checked in §1b (the router needs them).
        # Documents from the durable store need no liveness check: text documents are read
        # straight from Postgres, and media handles are re-minted on demand inside
        # build_parts(). Only legacy inline Gemini URIs still need one.
        for att in legacy_attachments:
            if not att.name:
                continue
            try:
                await client.client.aio.files.get(name=att.name)
            except Exception as e:
                logger.warning(f"Legacy Gemini file {att.name} is not accessible: {e}")
                raise HTTPException(
                    status_code=410,
                    detail=f"'{att.display_name or 'The attached file'}' is no longer available. "
                           f"Please attach it again.",
                )

        # ── 5a. Pre-save user message so reloads show it mid-processing ──
        # Persist EVERY attachment, keyed by document_id. The old code filtered on
        # `if att.s3_key`, so when R2 was unconfigured the attachment vanished from
        # history entirely — the chat showed a file the model could never see again.
        attachment_meta = None
        user_message_id: Optional[str] = existing_user_message_id
        # Only a message inserted DURING this call gets rolled back on failure — a
        # regenerate/edit's `existing_user_message_id` was already a settled part of
        # history before this request started (or edit's own route already committed
        # its variant), so an /regenerate or /edit failure must never delete it.
        newly_inserted_user_message_id: Optional[str] = None
        if session_id and existing_user_message_id is None:
            try:
                if request.attachments:
                    attachment_meta = [
                        {
                            "document_id": att.document_id,
                            "s3_key": att.s3_key or None,
                            "display_name": att.display_name,
                            "mime_type": att.mime_type,
                        }
                        for att in request.attachments
                    ] or None
                user_message_id = await insert_message(
                    session_id, "user", request.question, attachments=attachment_meta)
                newly_inserted_user_message_id = user_message_id
                # Backfill which message this turn's memory upsert (§3.2, which ran
                # before this message existed) belongs to — see mark_chunk_memory_turn_message.
                if chunk_memory_turn is not None:
                    await mark_chunk_memory_turn_message(session_id, chunk_memory_turn, user_message_id)
            except Exception as se:
                logger.warning(f"Pre-save user message failed (non-fatal): {se}")

        # ── 5b. Generate answer with Main LLM ───────────────
        # The user turn was pre-saved above so a mid-flight reload still shows it.
        # If generation fails we must remove it again, or each retry appends another
        # copy of the same question to the transcript.
        llm_time_ms = None
        try:
            start_llm = time.monotonic()
            llm_result = await client.ask(
                question=request.question,
                structured_history=recent_messages,
                context_markdown=rag_result.get("context_markdown", ""),
                session_summary=session_summary,
                is_conversational=is_conversational,
                attachments=legacy_attachments,
                document_ids=document_ids,
                memory_markdown=memory_markdown,
            )
            llm_time_ms = int((time.monotonic() - start_llm) * 1000)
            logger.info(f"✅ Main LLM ({client.main_model}) generation completed in {llm_time_ms}ms")
        except (OSError, ConnectionError) as net_err:
            logger.error(f"LLM network error (DNS/connection): {net_err}")
            raise HTTPException(
                status_code=503,
                detail="Unable to reach the AI service. Please check your internet connection and try again."
            )
        except EmptyLLMResponse as empty_err:
            logger.error(f"LLM returned no text (finish_reason={empty_err.finish_reason})")
            if empty_err.finish_reason == "MAX_TOKENS":
                detail = ("The response was too long to complete. Please ask about a "
                          "narrower part of the document.")
            elif empty_err.finish_reason in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
                detail = ("The AI declined to answer this request. Please rephrase your "
                          "question.")
            else:
                detail = ("The AI returned an empty response. Please try again or "
                          "rephrase your question.")
            raise HTTPException(status_code=502, detail=detail)
        except Exception as llm_err:
            err_str = str(llm_err)
            # Only a genuine context-window overflow is a "file too large" problem.
            # The old check also swallowed every INVALID_ARGUMENT — and, by falling
            # through, every 403 PERMISSION_DENIED from a stale file URI became an
            # opaque 500. Log the real error and report something actionable.
            logger.exception("Main LLM generation failed")
            if "token count exceeds" in err_str or "exceeds the maximum number of tokens" in err_str:
                raise HTTPException(
                    status_code=413,
                    detail="The attached file is too large for the AI to process in a single request. Please try a smaller file or ask about a specific section of the document."
                )
            if "PERMISSION_DENIED" in err_str or "NOT_FOUND" in err_str:
                raise HTTPException(
                    status_code=410,
                    detail="One of the attached files is no longer available to the AI. "
                           "Please attach it again."
                )
            raise

        # ── 5b-2. Execute a document-generation tool call, if the model made one ──
        # Two-request sequence, not two turns: `ask()` above already spent its one
        # request deciding whether to call the tool (Gemini rejects `tools` and
        # `response_schema` on the same request); this is the second request, which
        # fills in the structured contract. `chat_note` from that call IS the reply —
        # no third "narrate the result" call is needed.
        generated_attachment = None
        tool_call = llm_result.get("tool_call")
        if tool_call and tool_call.get("name") == "generate_contract":
            yield _sse("status", {"stage": "drafting"})
            try:
                generated = await _run_generate_contract_tool(client, tool_call.get("args") or {}, user)
                llm_result["answer"] = generated["chat_note"]
                generated_attachment = generated["attachment"]
            except Exception:
                logger.exception("generate_contract tool call failed")
                llm_result["answer"] = (
                    "I couldn't generate the document just now. Please try again, or "
                    "describe what you need and I'll draft it."
                )

        # ── 5b-3. Pull the model's hidden per-citation quotes out of its raw answer ──
        # Must run before the tool-call branch's own note ever reaches the user, but
        # after it, since a generated `chat_note` has no citation block of its own and
        # extracting from it would just no-op (num_refs check still guards this safely
        # either way). See CITATION BLOCK rule in prompts.py for the wire format.
        num_refs = len(rag_result.get("parent_documents", [])) if not is_conversational else 0
        llm_result["answer"], ref_quotes = _extract_citation_quotes(llm_result["answer"], num_refs)

        # ── 5c. Save assistant reply & run history maintenance ─
        new_assistant_message_id: Optional[str] = None
        if session_id:
            try:
                # Persist citations too — the `sources` column existed but was never
                # written, so a cross-device reload silently lost every citation.
                sources_payload = safe_citations_for_storage(rag_result, is_conversational, ref_quotes, fresh_ids)
                if assistant_root_id:
                    # Redo (or edit's auto-cascade): a new variant of the existing
                    # chain, not a plain insert — the superseded answer stays in the
                    # DB, just deactivated (nothing is ever deleted).
                    new_assistant_message_id = await insert_message_variant(
                        root_id=assistant_root_id, session_id=session_id, role="assistant",
                        content=llm_result["answer"], sources=sources_payload,
                        attachments=[generated_attachment] if generated_attachment else None,
                    )
                else:
                    new_assistant_message_id = await insert_message(
                        session_id, "assistant", llm_result["answer"],
                        sources=sources_payload,
                        attachments=[generated_attachment] if generated_attachment else None,
                    )

                # Check sliding window size and summarize in background
                background_tasks.add_task(
                    _background_history_maintenance,
                    session_id=session_id,
                    question=request.question,
                    client=client,
                    recent_messages=recent_messages,
                    session_summary=session_summary
                )

            except Exception as se:
                logger.warning(f"Message insert failed (non-fatal): {se}")
                
        # Log analytics in the background
        background_tasks.add_task(
            log_router_analytics,
            session_id,
            request.question,
            intent,
            search_query,
            ideal_top_k,
            router_time_ms,
            llm_time_ms
        )

        # ── 6. Format response for frontend ─────────────────
        # One citation per matched PART, not per document. Deduplicating by
        # source_doc_id meant three matched parts of the Labour Code collapsed into a
        # single chip showing whichever row Postgres happened to return first — so the
        # panel often displayed a section the answer never used, and the other two
        # genuinely-cited passages were dropped silently.
        safe_citations = _build_citations(rag_result, is_conversational, ref_quotes, fresh_ids)

        async for ev in _stream_answer_text(llm_result["answer"]):
            yield ev
        yield _sse("citations", {"citations": safe_citations})
        yield _sse("done", {
            "session_id": session_id,
            "model_used": llm_result["model"],
            "intent": intent,
            "metadata": {
                "context_length_chars": llm_result["context_length"],
                "prompt_length_chars": llm_result["prompt_length"],
                "chunks_used": len(rag_result.get("matched_chunks", [])),
                "documents_used": len(rag_result.get("parent_documents", [])),
            },
            "attachments": [generated_attachment] if generated_attachment else [],
            # Real server-side ids, so the frontend can address THIS turn's
            # messages in future Redo/Edit/Report calls instead of only the
            # client-generated placeholder id it created for the streaming bubble.
            "user_message_id": user_message_id,
            "message_id": new_assistant_message_id,
        })
        return

    except HTTPException as he:
        await _rollback_user_message(locals().get("newly_inserted_user_message_id"))
        yield _sse("error", {"detail": he.detail, "status_code": he.status_code})
        return
    except ValueError:
        await _rollback_user_message(locals().get("newly_inserted_user_message_id"))
        logger.exception("Configuration error")
        yield _sse("error", {
            "detail": "Server configuration error. Ensure API keys are set.",
            "status_code": 500,
        })
        return
    except Exception:
        await _rollback_user_message(locals().get("newly_inserted_user_message_id"))
        logger.exception("Chat API error")
        yield _sse("error", {
            "detail": "An error occurred while processing your request.",
            "status_code": 500,
        })
        return


class ReportMessageRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=2000)


@router.post("/{message_id}/report")
async def report_message(message_id: str, body: ReportMessageRequest, user: dict = Depends(require_auth_dep)):
    """Report legal issue — authenticated-only (see CLAUDE.md guest-gating decision),
    so `require_auth` rather than the optional `get_current_user` pattern; the
    frontend never shows this action to a guest, so there is no path to defend.

    Registered here, before the greedy `/file/{s3_key:path}` routes below — a
    single non-greedy path segment doesn't actually collide with them (different
    method, different shape), but this keeps the file's own documented route-order
    rule intact for whatever greedy route gets added next.
    """
    target = await get_message_by_id(message_id)
    if not target:
        raise HTTPException(status_code=404, detail="Message not found.")
    session = await get_session_by_id(target["session_id"])
    if not session or session["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Access denied.")
    report_id = await insert_message_report(message_id, target["session_id"], user["id"], body.reason)
    return {"id": report_id}


@router.get("/file/{s3_key:path}/raw")
async def get_attachment_raw(s3_key: str, request: Request):
    """
    Streams the actual file bytes through this backend, rather than redirecting to
    an R2 presigned URL.

    R2 buckets have no CORS policy by default, which blocks the browser's `fetch()`
    (used by DocxViewer to get a Blob to render, and by the frontend's forced-download
    helper) even though a plain `<a href>`/`<iframe src>` navigation to the same URL
    works fine — navigation isn't subject to CORS, `fetch()` is. Proxying through our
    own API sidesteps needing to configure bucket-level CORS at all, since this
    backend's CORS is already correctly set up for the frontend's origin.

    Registered BEFORE the sibling `/file/{s3_key:path}` route below: that route's
    `:path` converter is greedy and matches slashes too, so if it were registered
    first it would swallow the trailing `/raw` as part of `s3_key` and this route
    would never be reached. Route order is match order in FastAPI/Starlette.
    """
    user = await get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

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


@router.get("/file/{s3_key:path}")
async def get_attachment_url(s3_key: str, request: Request):
    """
    Returns a short-lived presigned URL for a file stored in R2.
    Requires authentication to prevent unauthorized access.
    The URL itself is time-limited (1 hour), so it's safe to expose to clients.
    """
    user = await get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    url = await generate_presigned_url(s3_key, expires_in=3600)
    if not url:
        raise HTTPException(
            status_code=404,
            detail="File not found or storage is not configured."
        )

    return {"url": url}
