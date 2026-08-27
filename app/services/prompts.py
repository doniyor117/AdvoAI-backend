"""
prompts.py — Centralized Prompt Registry

Every prompt's actual text lives as a plain .md file under app/prompts/<category>/,
grouped by which part of the pipeline uses it (assistant/, router/, documents/,
summarization/, misc/) — open that directory to read or edit a prompt, not this
file. This module just loads each one into the same module-level constant name
callers already import (llm_client.py) — eagerly, at import time, so a
renamed/missing prompt file fails at startup exactly where a typo'd Python
constant used to fail, never silently on first use mid-request.
"""

from pathlib import Path

_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


def _load(relative_path: str) -> str:
    path = _PROMPTS_DIR / relative_path
    if not path.is_file():
        raise FileNotFoundError(f"Missing prompt file: {path}")
    return path.read_text(encoding="utf-8")


# ── Main Legal Assistant Prompt ──────────────────────────────

SYSTEM_PROMPT = _load("assistant/system.md")

# ── Final User Turn Templates (Context Injection) ────────────

RAG_USER_PROMPT_TEMPLATE = _load("assistant/rag_user.md")
RAG_USER_PROMPT_NO_HISTORY_TEMPLATE = _load("assistant/rag_user_no_history.md")
CONVERSATIONAL_PROMPT_TEMPLATE = _load("assistant/conversational.md")

# ── Query Intent Router ──────────────────────────────────────

ROUTER_SYSTEM_PROMPT = _load("router/system.md")

# Appended to an admin-supplied custom_router_prompt (system_settings.custom_router_prompt) so
# needs_web classification survives even when override_prompts_enabled replaces ROUTER_SYSTEM_PROMPT
# wholesale — otherwise a stale custom prompt silently drops web search forever with no error,
# since _parse_routing defaults needs_web to False when the field is simply absent.
ROUTER_NEEDS_WEB_APPENDIX = _load("router/needs_web_appendix.md")

# ── Document Comparison ──────────────────────────────────────

COMPARE_SYSTEM_PROMPT = _load("documents/compare.md")

# ── Contract Drafting ────────────────────────────────────────

DRAFT_SYSTEM_PROMPT = _load("documents/draft.md")

# ── Archive Shift Summarization ──────────────────────────────

SUMMARY_SYSTEM_PROMPT = _load("summarization/system.md")
SUMMARY_USER_PROMPT_TEMPLATE = _load("summarization/user_update.md")
SUMMARY_FIRST_MESSAGE_TEMPLATE = _load("summarization/user_first.md")

# ── Chat Title Generation ────────────────────────────────────

TITLE_SYSTEM_PROMPT = _load("misc/title.md")

# ── Ingestion Metadata Extraction ────────────────────────────

METADATA_EXTRACTION_SYSTEM_PROMPT = _load("misc/metadata_extraction.md")
