from unittest.mock import patch, AsyncMock

from fastapi.testclient import TestClient

from app.main import app
from app.middleware import require_rate_limit
from app.routes.chat import _is_uuid
from tests.sse_helper import parse_sse


def override_require_rate_limit():
    return {"id": "test_user_id"}


app.dependency_overrides[require_rate_limit] = override_require_rate_limit
client = TestClient(app)


def test_is_uuid():
    assert _is_uuid("00000000-0000-0000-0000-000000000001") is True
    assert _is_uuid("web-exa-1") is False
    assert _is_uuid("url-2") is False
    assert _is_uuid(None) is False


@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.retrieve_context', new_callable=AsyncMock)
@patch('app.routes.chat.perform_web_search', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.bump_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.routes.chat.prune_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.upsert_session_chunk_memory', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_web_search_results_are_not_upserted_into_chunk_memory(
    mock_log, mock_get_setting, mock_upsert_memory, mock_prune_memory, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_web_search, mock_retrieve, mock_get_llm,
):
    """Regression test: web-search results have synthetic ids like "web-exa-1", not
    uuids. Before the `_is_uuid`/kind=="corpus" filter, passing these straight into
    upsert_session_chunk_memory would try to cast them to ::uuid in Postgres and
    500 the whole request on any turn with use_web_search=True."""
    mock_get_session.return_value = {"id": "session_123", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = []
    mock_bump_turn.return_value = 1
    mock_web_search.return_value = [
        {"id": "web-exa-1", "source_doc_id": "web-exa-1", "root_title": "Some Article",
         "title": "Some Article", "full_markdown": "Web content", "source_url": "https://example.com", "kind": "web"}
    ]

    mock_llm_instance = AsyncMock()
    # needs_web=True is what actually triggers web search since Batch 4 (router-
    # decided, not the request's use_web_search field).
    mock_llm_instance.route_query.return_value = {"intent": "legal_rag", "search_query": "law search", "needs_web": True}
    mock_llm_instance.ask.return_value = {
        "answer": "Answer grounded in web result.",
        "model": "gemini-3.1",
        "context_length": 100,
        "prompt_length": 50,
    }
    mock_get_llm.return_value = mock_llm_instance
    mock_retrieve.return_value = {"matched_chunks": [], "parent_documents": [], "context_markdown": ""}

    response = client.post(
        "/api/chat/",
        json={"question": "What's the latest tax rate?", "session_id": "session_123", "use_web_search": True},
    )

    assert response.status_code == 200
    data = parse_sse(response.text)
    assert any(c["id"] == "web-exa-1" for c in data["citations"])
    mock_upsert_memory.assert_not_awaited()


@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.retrieve_context', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.bump_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.routes.chat.prune_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.upsert_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.mark_chunk_memory_turn_message', new_callable=AsyncMock)
@patch('app.routes.chat.insert_message', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_fresh_retrieval_merges_memory_and_upserts_only_new_parts(
    mock_log, mock_get_setting, mock_insert_message, mock_mark_turn_message,
    mock_upsert_memory, mock_prune_memory, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_retrieve, mock_get_llm,
):
    """A fresh-retrieval turn must (1) show citations for BOTH a part already sitting
    in memory and a genuinely new part the search just found, and (2) only pass the
    NEW part to upsert — the memory-only part's LRU clock must not be touched just
    because it rode along in this turn's context (see chat.py Batch 3 comment)."""
    mock_get_session.return_value = {"id": "session_123", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = [
        {"id": "00000000-0000-0000-0000-000000000001", "source_doc_id": "doc_old", "root_title": "Old Doc",
         "title": "Old Part", "full_markdown": "Old cached text", "source_url": "url_old", "kind": "corpus"}
    ]
    mock_bump_turn.return_value = 3
    mock_insert_message.return_value = "user_message_id_abc"

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {"intent": "legal_rag", "search_query": "law search"}
    mock_llm_instance.ask.return_value = {
        "answer": "This is the RAG answer.",
        "model": "gemini-3.1",
        "context_length": 100,
        "prompt_length": 50,
    }
    mock_get_llm.return_value = mock_llm_instance

    mock_retrieve.return_value = {
        "matched_chunks": [{"id": "chunk_1"}],
        "parent_documents": [
            {"id": "00000000-0000-0000-0000-000000000002", "source_doc_id": "doc_new", "root_title": "New Doc",
             "title": "New Part", "full_markdown": "Freshly retrieved text", "source_url": "url_new"}
        ],
        "context_markdown": "Freshly retrieved text",
    }

    response = client.post(
        "/api/chat/",
        json={"question": "What is the law?", "session_id": "session_123", "top_k": 3},
    )

    assert response.status_code == 200
    data = parse_sse(response.text)

    OLD_ID = "00000000-0000-0000-0000-000000000001"
    NEW_ID = "00000000-0000-0000-0000-000000000002"

    # The model was injected BOTH parts (memory window + fresh match) — confirmed via
    # what was actually sent to the LLM.
    ask_kwargs = mock_llm_instance.ask.call_args.kwargs
    assert "Old cached text" in ask_kwargs["context_markdown"]
    assert "Freshly retrieved text" in ask_kwargs["context_markdown"]

    # But with no citation block in the model's answer (this mock's `ask.return_value`
    # has none), the no-quote fallback must cite only what THIS turn's search actually
    # matched — never a part that's merely riding along from the memory window, or a
    # model formatting slip would surface stale sections the answer never touched.
    citation_ids = {c["part_id"] for c in data["citations"]}
    assert citation_ids == {NEW_ID}

    mock_upsert_memory.assert_awaited_once()
    _, upsert_args, _ = mock_upsert_memory.mock_calls[0]
    upserted_parts = upsert_args[2]
    assert [p["id"] for p in upserted_parts] == [NEW_ID]

    mock_prune_memory.assert_awaited_once_with("session_123", 3, 3)

    # The pre-saved user message gets backfilled onto this turn's memory rows, so
    # Batch 3b's compaction can anchor on it later.
    mock_mark_turn_message.assert_awaited_once_with("session_123", 3, "user_message_id_abc")


@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.bump_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_conversational_turn_reads_memory_without_bumping_or_pruning(
    mock_log, mock_get_setting, mock_bump_turn, mock_get_chunk_memory,
    mock_get_messages, mock_get_session, mock_get_llm,
):
    """A conversational (memory-grounded) turn must read the current window and hand
    it to the model as prose context, but must NEVER advance the turn counter or
    prune — that would silently evict chunks the user is actively discussing, and
    conversational turns run no fresh retrieval to refill them."""
    mock_get_session.return_value = {"id": "session_123", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = [
        {"id": "00000000-0000-0000-0000-000000000001", "source_doc_id": "doc_old", "root_title": "Old Doc",
         "title": "Old Part", "full_markdown": "Old cached text", "source_url": "url_old", "kind": "corpus"}
    ]

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {"intent": "conversational", "search_query": ""}
    mock_llm_instance.ask.return_value = {
        "answer": "Following up on what we discussed.",
        "model": "gemini-3.1",
        "context_length": 0,
        "prompt_length": 10,
    }
    mock_get_llm.return_value = mock_llm_instance

    response = client.post(
        "/api/chat/",
        json={"question": "Can you clarify that?", "session_id": "session_123"},
    )

    assert response.status_code == 200
    data = parse_sse(response.text)
    assert data["citations"] == []

    mock_bump_turn.assert_not_awaited()
    mock_get_chunk_memory.assert_awaited_once_with("session_123")

    _, ask_kwargs = mock_llm_instance.ask.call_args[0], mock_llm_instance.ask.call_args[1]
    assert "Old cached text" in ask_kwargs["memory_markdown"]
