import pytest
from unittest.mock import patch, AsyncMock

from app.routes.chat import _background_history_maintenance, AUTOCOMPACT_TOKEN_THRESHOLD


def _msg(id_, role, content, attachments=None):
    return {"id": id_, "role": role, "content": content, "attachments": attachments, "created_at": "2026-01-01T00:00:00"}


def test_no_delete_oldest_message_anywhere():
    """Hard requirement from the user: nothing is ever deleted. This asserts the old
    retention path (delete_oldest_message) no longer exists anywhere in the codebase,
    not just that chat.py doesn't call it — a regression here would silently reopen
    the exact bug this batch exists to close."""
    import app.database.queries as queries
    assert not hasattr(queries, "delete_oldest_message")

    import inspect
    assert "delete_oldest_message(" not in inspect.getsource(queries)
    # `delete_message` (singular, by exact id) still exists and is fine — it rolls
    # back a just-pre-saved user turn when generation fails, so a retry doesn't
    # append a duplicate. That's distinct from the removed retention-by-age deletion.
    assert hasattr(queries, "delete_message")


@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.rename_session', new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_below_threshold_does_not_compact(mock_rename, mock_get_memory):
    """Also verifies the char-length pre-gate: a short conversation must never spend
    a real count_tokens API call just to conclude "nowhere close to the threshold"."""
    mock_get_memory.return_value = []
    client = AsyncMock()
    client.estimate_tokens.return_value = 1000  # would be under threshold if called

    with patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock) as mock_get_session, \
         patch('app.routes.chat.update_session_summary', new_callable=AsyncMock) as mock_update_summary, \
         patch('app.routes.chat.update_summarized_through', new_callable=AsyncMock) as mock_update_through:
        await _background_history_maintenance(
            session_id="session_1", question="q", client=client,
            recent_messages=[_msg("m1", "user", "hi")], session_summary="",
        )

    client.estimate_tokens.assert_not_awaited()
    mock_update_summary.assert_not_awaited()
    mock_update_through.assert_not_awaited()
    mock_get_session.assert_not_called()


@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_oldest_chunk_memory_message_id', new_callable=AsyncMock)
@patch('app.routes.chat.update_session_summary', new_callable=AsyncMock)
@patch('app.routes.chat.update_summarized_through', new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_compaction_preserves_anchor_minus_buffer_verbatim(
    mock_update_through, mock_update_summary, mock_anchor, mock_get_session,
    mock_get_all_messages, mock_get_memory,
):
    """10 messages, m6 is the anchor (oldest message that fetched a chunk still in
    memory). AUTOCOMPACT_VERBATIM_BUFFER=5 means m1..m5 stay verbatim (5 messages
    before the anchor) PLUS m6..m10 (the anchor onward) — so only nothing before m1
    is foldable. With no prior summarization, messages before verbatim_start=max(0,
    anchor_idx-5)=0 means NOTHING should be folded (anchor is at index 5, 5-5=0)."""
    mock_get_memory.return_value = [{"full_markdown": "cached chunk text"}]
    all_messages = [_msg(f"m{i}", "user" if i % 2 else "assistant", f"content {i}") for i in range(1, 11)]
    mock_get_all_messages.return_value = all_messages
    mock_anchor.return_value = "m6"  # index 5
    mock_get_session.return_value = {"id": "session_1", "summarized_through_message_id": None}

    client = AsyncMock()
    client.estimate_tokens.return_value = 999_999  # forced "over threshold"
    client.summarize_archive.return_value = "new summary"

    # A tiny threshold makes the char-length pre-gate trivially pass with this
    # test's short synthetic message content, so the mocked estimate_tokens above
    # is what actually decides the outcome, as intended.
    with patch('app.routes.chat.AUTOCOMPACT_TOKEN_THRESHOLD', 10):
        await _background_history_maintenance(
            session_id="session_1", question="q", client=client,
            recent_messages=all_messages, session_summary="old summary",
        )

    # anchor_idx=5, verbatim_start = max(0, 5-5) = 0 -> nothing before index 0 to fold
    client.summarize_archive.assert_not_awaited()
    mock_update_summary.assert_not_awaited()
    mock_update_through.assert_not_awaited()


@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_oldest_chunk_memory_message_id', new_callable=AsyncMock)
@patch('app.routes.chat.update_session_summary', new_callable=AsyncMock)
@patch('app.routes.chat.update_summarized_through', new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_compaction_folds_only_the_genuinely_old_prefix(
    mock_update_through, mock_update_summary, mock_anchor, mock_get_session,
    mock_get_all_messages, mock_get_memory,
):
    """20 messages, anchor at index 12 (m13). verbatim_start = 12 - 5 = 7 (m8).
    So m1..m7 (indices 0-6) must be folded; m8 onward stays verbatim. Nothing was
    summarized before, so the whole m1..m7 prefix is new."""
    mock_get_memory.return_value = [{"full_markdown": "cached chunk text"}]
    all_messages = [_msg(f"m{i}", "user" if i % 2 else "assistant", f"content {i}") for i in range(1, 21)]
    mock_get_all_messages.return_value = all_messages
    mock_anchor.return_value = "m13"  # index 12
    mock_get_session.return_value = {"id": "session_1", "summarized_through_message_id": None}

    client = AsyncMock()
    client.estimate_tokens.return_value = 999_999
    client.summarize_archive.return_value = "new summary"

    with patch('app.routes.chat.AUTOCOMPACT_TOKEN_THRESHOLD', 10):
        await _background_history_maintenance(
            session_id="session_1", question="q", client=client,
            recent_messages=all_messages, session_summary="old summary",
        )

    client.summarize_archive.assert_awaited_once()
    _, kwargs = client.summarize_archive.call_args
    folded_text = kwargs["old_messages"]
    for i in range(1, 8):
        assert f"content {i}" in folded_text
    for i in range(8, 21):
        assert f"content {i}" not in folded_text

    mock_update_summary.assert_awaited_once_with("session_1", "new summary")
    # Last folded message is m7 (index 6).
    mock_update_through.assert_awaited_once_with("session_1", "m7")


@patch('app.routes.chat.get_session_chunk_memory', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_oldest_chunk_memory_message_id', new_callable=AsyncMock)
@patch('app.routes.chat.update_session_summary', new_callable=AsyncMock)
@patch('app.routes.chat.update_summarized_through', new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_already_summarized_prefix_is_never_refolded(
    mock_update_through, mock_update_summary, mock_anchor, mock_get_session,
    mock_get_all_messages, mock_get_memory,
):
    """Messages m1-m5 were already folded in a previous pass (summarized_through =
    m5). Anchor at index 12 (m13), verbatim_start = 7 (m8). Only m6-m7 are new to fold
    — m1-m5 must never be re-summarized."""
    mock_get_memory.return_value = [{"full_markdown": "cached chunk text"}]
    all_messages = [_msg(f"m{i}", "user" if i % 2 else "assistant", f"content {i}") for i in range(1, 21)]
    mock_get_all_messages.return_value = all_messages
    mock_anchor.return_value = "m13"
    mock_get_session.return_value = {"id": "session_1", "summarized_through_message_id": "m5"}

    client = AsyncMock()
    client.estimate_tokens.return_value = 999_999
    client.summarize_archive.return_value = "new summary"

    with patch('app.routes.chat.AUTOCOMPACT_TOKEN_THRESHOLD', 10):
        await _background_history_maintenance(
            session_id="session_1", question="q", client=client,
            recent_messages=all_messages, session_summary="old summary",
        )

    client.summarize_archive.assert_awaited_once()
    _, kwargs = client.summarize_archive.call_args
    folded_text = kwargs["old_messages"]
    assert "content 6" in folded_text
    assert "content 7" in folded_text
    for i in [1, 2, 3, 4, 5, 8, 9, 10]:
        assert f"content {i}" not in folded_text

    mock_update_through.assert_awaited_once_with("session_1", "m7")
