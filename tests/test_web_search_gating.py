from unittest.mock import patch, AsyncMock

from fastapi.testclient import TestClient

from app.main import app
from app.middleware import require_rate_limit
from app.services.llm_client import GeminiClient

client = TestClient(app)


def test_custom_router_prompt_still_requests_needs_web():
    """An admin-supplied custom_router_prompt (override_prompts_enabled) replaces
    ROUTER_SYSTEM_PROMPT wholesale — without this, needs_web silently disappears
    from routing forever with no error, since _parse_routing defaults it to False
    when the field is simply absent from the model's JSON output."""
    gc = GeminiClient(custom_router_prompt="You are a custom router. Return {\"intent\": \"legal_rag\"}.")
    assert "needs_web" in gc.custom_router_prompt

    gc_default = GeminiClient()
    assert gc_default.custom_router_prompt is None


def _base_mocks(mock_get_session, mock_get_messages, mock_get_chunk_memory, mock_bump_turn,
                 mock_retrieve, mock_get_llm, needs_web: bool):
    mock_get_session.return_value = {"id": "session_123", "user_id": "test_user_id"}
    mock_get_messages.return_value = []
    mock_get_chunk_memory.return_value = []
    mock_bump_turn.return_value = 1

    mock_llm_instance = AsyncMock()
    mock_llm_instance.route_query.return_value = {
        "intent": "legal_rag", "search_query": "law search", "needs_web": needs_web,
    }
    mock_llm_instance.ask.return_value = {
        "answer": "Answer.", "model": "gemini-3.1", "context_length": 0, "prompt_length": 0,
    }
    mock_get_llm.return_value = mock_llm_instance
    mock_retrieve.return_value = {"matched_chunks": [], "parent_documents": [], "context_markdown": ""}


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
def test_needs_web_true_and_account_enabled_runs_search(
    mock_log, mock_get_setting, mock_upsert, mock_prune, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_web_search,
    mock_retrieve, mock_get_llm,
):
    app.dependency_overrides[require_rate_limit] = lambda: {"id": "test_user_id", "web_search_enabled": True}
    try:
        _base_mocks(mock_get_session, mock_get_messages, mock_get_chunk_memory, mock_bump_turn,
                    mock_retrieve, mock_get_llm, needs_web=True)
        mock_web_search.return_value = []

        response = client.post(
            "/api/chat/",
            json={"question": "What's the current VAT rate?", "session_id": "session_123"},
        )
        assert response.status_code == 200
        mock_web_search.assert_awaited_once()
    finally:
        app.dependency_overrides[require_rate_limit] = lambda: {"id": "test_user_id"}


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
def test_account_veto_blocks_search_even_when_router_says_needed(
    mock_log, mock_get_setting, mock_upsert, mock_prune, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_web_search,
    mock_retrieve, mock_get_llm,
):
    """The account-level toggle is a VETO: even though the router flagged needs_web,
    a user who turned web search off in their account settings must never get it."""
    app.dependency_overrides[require_rate_limit] = lambda: {"id": "test_user_id", "web_search_enabled": False}
    try:
        _base_mocks(mock_get_session, mock_get_messages, mock_get_chunk_memory, mock_bump_turn,
                    mock_retrieve, mock_get_llm, needs_web=True)

        response = client.post(
            "/api/chat/",
            json={"question": "What's the current VAT rate?", "session_id": "session_123"},
        )
        assert response.status_code == 200
        mock_web_search.assert_not_awaited()
    finally:
        app.dependency_overrides[require_rate_limit] = lambda: {"id": "test_user_id"}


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
def test_needs_web_false_never_searches_regardless_of_request_flag(
    mock_log, mock_get_setting, mock_upsert, mock_prune, mock_bump_turn,
    mock_get_chunk_memory, mock_get_messages, mock_get_session, mock_web_search,
    mock_retrieve, mock_get_llm,
):
    """`request.use_web_search=True` is deprecated/ignored — only the router's
    needs_web decides, so a settled-law question must never trigger a search just
    because an old client still sends the legacy flag."""
    app.dependency_overrides[require_rate_limit] = lambda: {"id": "test_user_id", "web_search_enabled": True}
    try:
        _base_mocks(mock_get_session, mock_get_messages, mock_get_chunk_memory, mock_bump_turn,
                    mock_retrieve, mock_get_llm, needs_web=False)

        response = client.post(
            "/api/chat/",
            json={"question": "What does Article 5 say?", "session_id": "session_123", "use_web_search": True},
        )
        assert response.status_code == 200
        mock_web_search.assert_not_awaited()
    finally:
        app.dependency_overrides[require_rate_limit] = lambda: {"id": "test_user_id"}
