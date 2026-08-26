-- ============================================================
-- AdvoAI — Comprehensive Database Schema
-- PostgreSQL + pgvector (Neon)
-- Safe to run multiple times (idempotent).
-- ============================================================

-- 1. Create the vector extension BEFORE the transaction block
CREATE EXTENSION IF NOT EXISTS vector;

BEGIN;

-- ──────────────────────────────────────────────────────────────
-- V1: Documents, Parts, & Vector Chunks (Hierarchy)
-- ──────────────────────────────────────────────────────────────

-- Root documents table (Metadata only)
CREATE TABLE IF NOT EXISTS public.documents
(
    id              uuid NOT NULL,
    source_doc_id   character varying(64) NOT NULL UNIQUE,   -- From URL (e.g. '111189'), for dedup
    title           text DEFAULT 'Unknown',
    act_type        character varying(50) DEFAULT 'Unknown',
    doc_date        date DEFAULT NULL,
    source_url      text NOT NULL,
    category        varchar(50) DEFAULT 'General',
    is_active       boolean DEFAULT TRUE,
    created_at      timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
);

-- Mega-chunks / Child Parents table (Passed to LLM)
CREATE TABLE IF NOT EXISTS public.document_parts
(
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id     uuid NOT NULL REFERENCES public.documents(id) ON DELETE CASCADE,
    part_title      text NOT NULL,
    text            text NOT NULL,
    part_index      integer NOT NULL DEFAULT 0,
    created_at      timestamp without time zone DEFAULT CURRENT_TIMESTAMP
);

-- Search chunks table (vector index)
CREATE TABLE IF NOT EXISTS public.chunks
(
    id                uuid NOT NULL,
    document_part_id  uuid NOT NULL REFERENCES public.document_parts(id) ON DELETE CASCADE,
    text              text NOT NULL,
    embedding         vector(1536),
    chunk_metadata    jsonb,
    created_at        timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS idx_document_parts_doc_id 
    ON public.document_parts(document_id);

CREATE INDEX IF NOT EXISTS idx_chunks_embedding 
    ON public.chunks USING hnsw (embedding vector_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_chunks_part_id 
    ON public.chunks(document_part_id);


-- ──────────────────────────────────────────────────────────────
-- V2: Users, Sessions, Chat History, and Usage Logs
-- ──────────────────────────────────────────────────────────────

-- Users table
CREATE TABLE IF NOT EXISTS public.users (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email           varchar(255) UNIQUE NOT NULL,
    password_hash   text,
    full_name       varchar(255),
    role            varchar(20) NOT NULL DEFAULT 'free'
                    CHECK (role IN ('guest', 'free', 'admin')),
    auth_provider   varchar(20) NOT NULL DEFAULT 'email'
                    CHECK (auth_provider IN ('email', 'google')),
    google_id       varchar(255) UNIQUE,
    email_verified  boolean DEFAULT FALSE,
    is_active       boolean DEFAULT TRUE,
    admin_password_hash varchar(255),
    created_at      timestamptz DEFAULT NOW(),
    last_login_at   timestamptz
);

-- OTP / Verification Codes table
CREATE TABLE IF NOT EXISTS public.verification_codes (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         uuid REFERENCES public.users(id) ON DELETE CASCADE, -- NULL if pre-registration
    email           varchar(255) NOT NULL,
    code            varchar(10) NOT NULL,
    type            varchar(20) NOT NULL CHECK (type IN ('registration', 'password_reset', 'email_change')),
    expires_at      timestamptz NOT NULL,
    created_at      timestamptz DEFAULT NOW()
);

-- Chat sessions table (contains Archive Summary)
CREATE TABLE IF NOT EXISTS public.chat_sessions (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    title           varchar(255) DEFAULT 'New Chat',
    session_summary text DEFAULT '',
    is_pinned       boolean DEFAULT FALSE,
    created_at      timestamptz DEFAULT NOW(),
    updated_at      timestamptz DEFAULT NOW()
);

-- Chat messages table (for Sliding Window)
CREATE TABLE IF NOT EXISTS public.chat_messages (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id      uuid NOT NULL REFERENCES public.chat_sessions(id) ON DELETE CASCADE,
    role            varchar(20) NOT NULL CHECK (role IN ('user', 'assistant')),
    content         text NOT NULL,
    created_at      timestamptz DEFAULT NOW()
);

-- Ingestion Jobs table (for background batch ingestion)
CREATE TABLE IF NOT EXISTS public.ingestion_jobs (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    url           text NOT NULL,
    status        varchar(20) NOT NULL DEFAULT 'pending', -- pending, processing, completed, failed
    error_message text,
    created_at    timestamptz DEFAULT NOW(),
    updated_at    timestamptz DEFAULT NOW()
);

-- Usage tracking
CREATE TABLE IF NOT EXISTS public.usage_logs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    usage_date      date NOT NULL DEFAULT CURRENT_DATE,
    message_count   integer NOT NULL DEFAULT 0,
    doc_upload_count integer NOT NULL DEFAULT 0,
    image_upload_count integer NOT NULL DEFAULT 0,
    UNIQUE (user_id, usage_date)
);

-- Guest usage tracking
CREATE TABLE IF NOT EXISTS public.guest_usage (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    fingerprint     varchar(64) NOT NULL UNIQUE,
    message_count   integer NOT NULL DEFAULT 0,
    doc_upload_count integer NOT NULL DEFAULT 0,
    image_upload_count integer NOT NULL DEFAULT 0,
    first_seen_at   timestamptz DEFAULT NOW(),
    last_seen_at    timestamptz DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON public.chat_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON public.chat_sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_session_id ON public.chat_messages(session_id);
CREATE INDEX IF NOT EXISTS idx_usage_logs_user_date ON public.usage_logs(user_id, usage_date);
CREATE INDEX IF NOT EXISTS idx_users_email ON public.users(email);
CREATE INDEX IF NOT EXISTS idx_users_google_id ON public.users(google_id);

-- ──────────────────────────────────────────────────────────────
-- V3: Admin Settings and Modifications
-- ──────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.system_settings (
    key    VARCHAR(64) PRIMARY KEY,
    value  TEXT NOT NULL
);

INSERT INTO system_settings (key, value) VALUES
    ('current_llm_model', 'gemini-3.1-flash-lite'),
    ('guest_message_limit', '3'),
    ('free_daily_limit', '20'),
    ('free_daily_doc_limit', '10'),
    ('free_daily_image_limit', '10'),
    ('guest_doc_limit', '2'),
    ('guest_image_limit', '2'),
    ('ui_welcome_title', 'Welcome to AdvoAI'),
    ('ui_welcome_message', 'How can I assist you with Uzbekistan law today?'),
    ('ui_support_email', 'support@advoai.uz'),
    ('ui_footer_text', 'AdvoAI provides AI-generated guidance. Please consult a human lawyer for official advice.')
ON CONFLICT (key) DO NOTHING;

-- Safely add is_banned column to users (idempotent)
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN DEFAULT FALSE;

-- ──────────────────────────────────────────────────────────────
-- V4: Analytics & Logging
-- ──────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.router_analytics (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id      uuid REFERENCES public.chat_sessions(id) ON DELETE CASCADE,
    raw_query       text NOT NULL,
    intent          varchar(50) NOT NULL,
    optimized_query text,
    ideal_top_k     integer,
    created_at      timestamptz DEFAULT NOW()
);

-- V5: Missing columns and Performance Tracking (safe) -- User Settings & Privacy
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS allow_data_collection BOOLEAN DEFAULT TRUE;
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ;
ALTER TABLE public.chat_messages ADD COLUMN IF NOT EXISTS sources JSONB DEFAULT '[]'::jsonb;
ALTER TABLE public.chat_messages ADD COLUMN IF NOT EXISTS attachments JSONB DEFAULT NULL;
ALTER TABLE public.router_analytics ADD COLUMN IF NOT EXISTS router_time_ms INTEGER;
ALTER TABLE public.router_analytics ADD COLUMN IF NOT EXISTS llm_time_ms INTEGER;

-- V6: Durable document store for chat attachments.
--
-- Previously an attachment existed only as (a) a Gemini Files handle, which is scoped to
-- the API key that uploaded it and expires after 48h, and (b) an opaque blob in R2.
-- Nothing held the document's TEXT, so conversation history could never be rebuilt and
-- the model asked users to re-upload files that were plainly visible in the chat.
--
-- kind='text'  -> converted to Markdown at upload; `extracted_text` is the source of
--                 truth and is inlined into the prompt. Never touches the Files API,
--                 so it cannot expire or be locked to the wrong API key.
-- kind='media' -> PDFs and images, which Gemini must read natively. The Files handle is
--                 cached with its real expiry and re-minted from R2 on demand.
CREATE TABLE IF NOT EXISTS public.uploaded_documents (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           uuid REFERENCES public.users(id) ON DELETE SET NULL,
    display_name      text NOT NULL,
    original_mime     text NOT NULL,
    kind              text NOT NULL CHECK (kind IN ('text', 'media')),
    extracted_text    text,
    s3_key            text,
    gemini_uri        text,
    gemini_name       text,
    gemini_mime       text,
    gemini_expires_at timestamptz,
    created_at        timestamptz DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_uploaded_documents_user
    ON public.uploaded_documents (user_id, created_at DESC);

-- V7: Session chunk memory — a rolling-window cache of the actual TEXT of retrieved
-- legal parts, keyed per session, so a follow-up turn can answer from chunks already
-- surfaced this conversation without re-querying the vector DB, and without ever
-- re-injecting a part that's already sitting in context. Storing `text` (not just an
-- id) is the whole point: an id-only cache can only ever be used to SKIP re-injecting
-- a part, which is unsafe unless the model still has that part's actual content in
-- front of it — see CLAUDE.md "Findings" for why an id-only design was rejected.
--
-- `chunk_memory_turn` on chat_sessions is a per-session counter, incremented once per
-- fresh-retrieval (non-conversational) turn — NOT wall-clock time, and NOT the same
-- thing as chat_messages count. It's the clock the rolling window
-- (CHUNK_MEMORY_WINDOW in queries.py, currently 3 turns) is measured against: a
-- memory row's `last_used_turn` is refreshed whenever a later search re-matches
-- that part (LRU), and a row is pruned once the session's counter has advanced
-- past the window with no re-match.
ALTER TABLE public.chat_sessions ADD COLUMN IF NOT EXISTS chunk_memory_turn integer NOT NULL DEFAULT 0;

-- Column set mirrors what `fetch_document_parts`/`_to_parent_documents` already
-- produce for a `parent_documents` entry, so a memory row can be dropped straight
-- into the same context-render and `_build_citations` code paths a freshly
-- retrieved part goes through — no separate rendering logic for "from memory" vs
-- "just retrieved".
CREATE TABLE IF NOT EXISTS public.session_chunk_memory (
    session_id      uuid NOT NULL REFERENCES public.chat_sessions(id) ON DELETE CASCADE,
    -- Deliberately NOT a foreign key to document_parts: this is a cache, not a source
    -- of truth (see CLAUDE.md rules). A stale row left behind by a document re-ingest
    -- or delete is harmless — it just ages out of the window normally — and
    -- `delete_document` additionally sweeps orphaned rows immediately (see queries.py).
    part_id         uuid NOT NULL,
    source_doc_id   text,
    root_title      text,
    part_title      text,
    part_index      integer,
    source_url      text,
    kind            text NOT NULL DEFAULT 'corpus',
    text            text NOT NULL,
    last_used_turn  integer NOT NULL,
    last_used_at    timestamptz NOT NULL DEFAULT NOW(),
    -- The chat_messages row for the turn that (re)matched this part. Batch 3b's
    -- autocompaction anchors its verbatim boundary on the OLDEST still-resident
    -- row's message_id, so it never summarizes away a message the model can still
    -- ground an answer in via this cache. No FK: message rows are never deleted
    -- (see CLAUDE.md rules), so referential integrity isn't load-bearing here.
    message_id      uuid,
    PRIMARY KEY (session_id, part_id)
);

CREATE INDEX IF NOT EXISTS idx_session_chunk_memory_session
    ON public.session_chunk_memory (session_id);

-- V8: message_id added after V7 first shipped (CREATE TABLE IF NOT EXISTS above is a
-- no-op against an already-created table, so this needed its own ALTER — same
-- lesson as V5's ADD COLUMN pattern below).
ALTER TABLE public.session_chunk_memory ADD COLUMN IF NOT EXISTS message_id uuid;

-- V9: Autocompaction (Batch 3b). Every chat_messages row is kept forever — the old
-- delete_oldest_message/MAX_WINDOW_MESSAGES retention path is removed entirely.
-- `summarized_through_message_id` tracks the newest message already folded into
-- `session_summary`, so the background compaction pass knows which messages are
-- "new" to summarize without ever deleting the ones it already folded in. A FK is
-- safe here (unlike session_chunk_memory) because messages are never deleted.
ALTER TABLE public.chat_sessions
    ADD COLUMN IF NOT EXISTS summarized_through_message_id uuid REFERENCES public.chat_messages(id);

-- V10: Router-decided web search (Batch 4). The router (route_query) now decides
-- per-question whether live web search would help; this column is the user's
-- account-level VETO over that decision (forces off, never forces on), replacing
-- the old localStorage-only toggle so the preference follows the user across
-- devices.
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS web_search_enabled boolean NOT NULL DEFAULT true;

-- V11: Message variant chains (Redo / Edit-message). `regenerated_from_id` always
-- points at the ROOT message of a variant chain (never chained to an intermediate
-- variant), so "get all variants" is one WHERE id = :root OR regenerated_from_id =
-- :root query, never a recursive walk. Nothing is ever deleted: a redo/edit inserts
-- a new row and flips `is_active` on the siblings instead of overwriting anything.
ALTER TABLE public.chat_messages ADD COLUMN IF NOT EXISTS regenerated_from_id uuid REFERENCES public.chat_messages(id);
ALTER TABLE public.chat_messages ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT true;
CREATE INDEX IF NOT EXISTS idx_chat_messages_regenerated_from_id ON public.chat_messages(regenerated_from_id) WHERE regenerated_from_id IS NOT NULL;

-- V12: Report legal issue. Authenticated-only (see CLAUDE.md guest-gating decision),
-- so user_id is NOT NULL — no reason to tolerate an unowned report the way
-- uploaded_documents tolerates guest uploads.
CREATE TABLE IF NOT EXISTS public.message_reports (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id  uuid NOT NULL REFERENCES public.chat_messages(id) ON DELETE CASCADE,
    session_id  uuid NOT NULL REFERENCES public.chat_sessions(id) ON DELETE CASCADE,
    user_id     uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    reason      text,
    created_at  timestamptz DEFAULT NOW()
);

-- V13: Real "Share chat". `share_token` is a fresh random token, deliberately NOT
-- the session's own id — revoking a share can never affect the owner's own access.
-- `shared_through_message_id` bounds EXTENT (how many turns are visible), not
-- content: the public view always renders whichever variant is currently active.
ALTER TABLE public.chat_sessions ADD COLUMN IF NOT EXISTS share_token text UNIQUE;
ALTER TABLE public.chat_sessions ADD COLUMN IF NOT EXISTS shared_through_message_id uuid REFERENCES public.chat_messages(id);

COMMIT;
