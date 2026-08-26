import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock, AsyncMock

from app.main import app
from app.middleware import require_rate_limit
from tests.sse_helper import parse_sse

# Mock authentication dependency
def override_require_rate_limit():
    return {"id": "test_user_id"}

app.dependency_overrides[require_rate_limit] = override_require_rate_limit

client = TestClient(app)

@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.retrieve_context', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.bump_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.routes.chat.prune_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.upsert_session_chunk_memory', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_ask_advoai_search_intent(
    mock_log, mock_get_setting, mock_upsert_memory, mock_prune_memory, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_retrieve, mock_get_llm,
):
    # Setup mocks
    mock_get_session.return_value = {"id": "session_123", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = []
    mock_bump_turn.return_value = 1

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {"intent": "legal_rag", "search_query": "law search"}
    mock_llm_instance.ask.return_value = {
        "answer": "This is the RAG answer.",
        "model": "gemini-3.1",
        "context_length": 100,
        "prompt_length": 50
    }
    mock_get_llm.return_value = mock_llm_instance
    
    mock_retrieve.return_value = {
        "matched_chunks": [{"id": "chunk_1"}],
        "parent_documents": [
            {"id": "part_1", "source_doc_id": "doc_1", "title": "Doc 1", "full_markdown": "Markdown text", "source_url": "url"}
        ],
        "context_markdown": "Markdown text"
    }

    # Execute request
    response = client.post(
        "/api/chat/",
        json={"question": "What is the law?", "session_id": "session_123", "top_k": 3}
    )
    
    # Assertions
    assert response.status_code == 200
    data = parse_sse(response.text)
    assert data["answer"] == "This is the RAG answer."
    assert data["intent"] == "legal_rag"
    assert data["model_used"] == "gemini-3.1"
    assert len(data["citations"]) == 1
    assert data["citations"][0]["id"] == "doc_1"

@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.create_session', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_ask_advoai_conversational_intent(
    mock_log, mock_get_setting, mock_get_chunk_memory, mock_get_messages, mock_create_session, mock_get_llm,
):
    # Setup mocks
    mock_create_session.return_value = {"id": "session_new", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = []

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {"intent": "conversational", "search_query": ""}
    mock_llm_instance.ask.return_value = {
        "answer": "Hello! How can I help?",
        "model": "gemini-3.1",
        "context_length": 0,
        "prompt_length": 10
    }
    mock_get_llm.return_value = mock_llm_instance
    
    # Execute request
    response = client.post(
        "/api/chat/",
        json={"question": "Hi"}
    )
    
    # Assertions
    assert response.status_code == 200
    data = parse_sse(response.text)
    assert data["answer"] == "Hello! How can I help?"
    assert data["intent"] == "conversational"
    assert data["model_used"] == "gemini-3.1"
    assert len(data["citations"]) == 0


@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.retrieve_context', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.bump_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.routes.chat.prune_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.upsert_session_chunk_memory', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_sse_stream_emits_searching_corpus_status_for_legal_rag(
    mock_log, mock_get_setting, mock_upsert_memory, mock_prune_memory, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_retrieve, mock_get_llm,
):
    """A legal_rag turn is the slow path (vector search before the LLM even starts) —
    the client must get a `status: searching_corpus` event before the answer, not
    silence, per the Batch 5 status-event design (see CLAUDE.md)."""
    mock_get_session.return_value = {"id": "session_123", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = []
    mock_bump_turn.return_value = 1

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {"intent": "legal_rag", "search_query": "law search"}
    mock_llm_instance.ask.return_value = {
        "answer": "This is the RAG answer.", "model": "gemini-3.1",
        "context_length": 100, "prompt_length": 50,
    }
    mock_get_llm.return_value = mock_llm_instance
    mock_retrieve.return_value = {
        "matched_chunks": [{"id": "chunk_1"}],
        "parent_documents": [
            {"id": "part_1", "source_doc_id": "doc_1", "title": "Doc 1", "full_markdown": "Markdown text", "source_url": "url"}
        ],
        "context_markdown": "Markdown text",
    }

    response = client.post(
        "/api/chat/",
        json={"question": "What is the law?", "session_id": "session_123", "top_k": 3},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    data = parse_sse(response.text)
    assert "searching_corpus" in data["statuses"]
    assert data["answer"] == "This is the RAG answer."
    assert data["error"] is None


@patch('app.routes.chat.get_llm_client', new_callable=AsyncMock)
@patch('app.routes.chat.create_session', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.database.queries.get_setting', new_callable=AsyncMock)
@patch('app.routes.chat.log_router_analytics', new_callable=AsyncMock)
def test_llm_failure_becomes_terminal_sse_error_event_not_http_500(
    mock_log, mock_get_setting, mock_get_chunk_memory, mock_get_messages, mock_create_session, mock_get_llm,
):
    """Once the StreamingResponse's headers are sent the HTTP status is locked to
    200 — a mid-generation failure can no longer become an HTTP 503/500, so it must
    surface as a terminal `error` SSE event instead (chat.py's _generate_chat_stream
    except clauses)."""
    mock_create_session.return_value = {"id": "session_new", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = []

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {"intent": "conversational", "search_query": ""}
    mock_llm_instance.ask.side_effect = ConnectionError("DNS resolution failed")
    mock_get_llm.return_value = mock_llm_instance

    response = client.post("/api/chat/", json={"question": "Hi"})

    assert response.status_code == 200
    data = parse_sse(response.text)
    assert data["answer"] == ""
    assert "reach the AI service" in (data["error"] or "")
