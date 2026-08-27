from unittest.mock import patch, AsyncMock

from fastapi.testclient import TestClient

from app.main import app
from app.middleware import require_auth


def override_require_auth():
    return {"id": "test_user_id"}


app.dependency_overrides[require_auth] = override_require_auth
client = TestClient(app)

SESSION = {"id": "session_1", "user_id": "test_user_id", "session_summary": ""}
OTHER_SESSION = {"id": "session_1", "user_id": "someone_else"}


# ── Ownership gating ─────────────────────────────────────────────────────────

@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_activate_variant_403_for_non_owner(mock_get_session):
    mock_get_session.return_value = OTHER_SESSION
    resp = client.patch("/api/sessions/session_1/messages/msg_1/activate")
    assert resp.status_code == 403


@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_activate_variant_404_when_message_not_in_session(mock_get_session, mock_get_message):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "msg_1", "session_id": "other_session", "root_id": "msg_1"}
    resp = client.patch("/api/sessions/session_1/messages/msg_1/activate")
    assert resp.status_code == 404


@patch('app.routes.sessions.get_paired_message', new_callable=AsyncMock)
@patch('app.routes.sessions.set_active_variant', new_callable=AsyncMock)
@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_activate_variant_success(mock_get_session, mock_get_message, mock_set_active, mock_get_paired):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {
        "id": "msg_2", "session_id": "session_1", "root_id": "msg_1",
        "role": "assistant", "created_at": "2024-01-01T00:00:01+00:00",
    }
    mock_get_paired.return_value = None
    resp = client.patch("/api/sessions/session_1/messages/msg_2/activate")
    assert resp.status_code == 200
    mock_set_active.assert_awaited_once_with("msg_1", "msg_2")


@patch('app.routes.sessions.get_paired_message', new_callable=AsyncMock)
@patch('app.routes.sessions.set_active_variant', new_callable=AsyncMock)
@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_activate_variant_cascades_to_paired_message(mock_get_session, mock_get_message, mock_set_active, mock_get_paired):
    # Switching an assistant reply back to an older variant used to leave whichever
    # user text was most recently active rendered above it — including a stale
    # edited prompt no longer paired with the reply now on screen.
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {
        "id": "msg_2", "session_id": "session_1", "root_id": "msg_1",
        "role": "assistant", "created_at": "2024-01-01T00:00:01+00:00",
    }
    mock_get_paired.return_value = {"id": "user_msg_orig", "root_id": "user_msg_root"}
    resp = client.patch("/api/sessions/session_1/messages/msg_2/activate")
    assert resp.status_code == 200
    mock_get_paired.assert_awaited_once_with("session_1", "2024-01-01T00:00:01+00:00", "user")
    assert mock_set_active.await_args_list[-1].args == ("user_msg_root", "user_msg_orig")


# ── Regenerate ───────────────────────────────────────────────────────────────

@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_regenerate_rejects_user_role_message(mock_get_session, mock_get_message):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "msg_1", "session_id": "session_1", "role": "user", "root_id": "msg_1", "is_active": True}
    resp = client.post("/api/sessions/session_1/messages/msg_1/regenerate")
    assert resp.status_code == 400


@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_regenerate_rejects_inactive_variant(mock_get_session, mock_get_message):
    # A caller must activate an old variant before redoing it — redoing something
    # that isn't the currently-visible answer would be silently confusing.
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "msg_1", "session_id": "session_1", "role": "assistant", "root_id": "msg_1", "is_active": False}
    resp = client.post("/api/sessions/session_1/messages/msg_1/regenerate")
    assert resp.status_code == 409


@patch('app.routes.sessions.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_regenerate_requires_preceding_user_turn(mock_get_session, mock_get_message, mock_get_messages):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "a1", "session_id": "session_1", "role": "assistant", "root_id": "a1", "is_active": True}
    # No preceding user message at index 0 — malformed/edge-case history.
    mock_get_messages.return_value = [{"id": "a1", "role": "assistant", "content": "hi"}]
    resp = client.post("/api/sessions/session_1/messages/a1/regenerate")
    assert resp.status_code == 400


@patch('app.routes.sessions._generate_chat_stream')
@patch('app.routes.sessions.get_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.routes.sessions.documents_not_owned_by', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_regenerate_reuses_existing_user_turn_and_does_not_bump_chunk_memory(
    mock_get_session, mock_get_message, mock_get_messages, mock_not_owned, mock_get_turn, mock_stream,
):
    """The core Batch B guarantee: /regenerate must feed the pipeline the EXISTING
    user turn (not insert a new one) and must reuse the current chunk-memory turn
    (not bump it again) — see CLAUDE.md governing constraints."""
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "a1", "session_id": "session_1", "role": "assistant", "root_id": "a1", "is_active": True}
    mock_get_messages.return_value = [
        {"id": "u1", "role": "user", "content": "What is Article 5?", "attachments": None},
        {"id": "a1", "role": "assistant", "content": "Old answer"},
    ]
    mock_not_owned.return_value = []
    mock_get_turn.return_value = 3

    async def fake_stream(*args, **kwargs):
        yield b"event: done\ndata: {}\n\n"

    mock_stream.return_value = fake_stream()

    resp = client.post("/api/sessions/session_1/messages/a1/regenerate")
    assert resp.status_code == 200

    _, kwargs = mock_stream.call_args
    assert kwargs["existing_user_message_id"] == "u1"
    assert kwargs["assistant_root_id"] == "a1"
    assert kwargs["fixed_chunk_turn"] == 3
    # recent_messages passed positionally must exclude both the redone turn's own
    # user question and its old answer — they're being replaced, not replayed as history.
    args = mock_stream.call_args[0]
    recent_messages = args[6]
    assert recent_messages == []


# ── Edit ────────────────────────────────────────────────────────────────────

@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_edit_rejects_assistant_role_message(mock_get_session, mock_get_message):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "a1", "session_id": "session_1", "role": "assistant", "root_id": "a1"}
    resp = client.post("/api/sessions/session_1/messages/a1/edit", json={"text": "edited"})
    assert resp.status_code == 400


@patch('app.routes.sessions.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_edit_rejects_non_latest_user_message(mock_get_session, mock_get_message, mock_get_messages):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "u1", "session_id": "session_1", "role": "user", "root_id": "u1", "attachments": None}
    mock_get_messages.return_value = [
        {"id": "u1", "role": "user", "content": "first"},
        {"id": "a1", "role": "assistant", "content": "reply"},
        {"id": "u2", "role": "user", "content": "second"},
        {"id": "a2", "role": "assistant", "content": "reply 2"},
    ]
    resp = client.post("/api/sessions/session_1/messages/u1/edit", json={"text": "edited"})
    assert resp.status_code == 400


@patch('app.routes.sessions._generate_chat_stream')
@patch('app.routes.sessions.get_chunk_memory_turn', new_callable=AsyncMock)
@patch('app.routes.sessions.remap_chunk_memory_message', new_callable=AsyncMock)
@patch('app.routes.sessions.insert_message_variant', new_callable=AsyncMock)
@patch('app.routes.sessions.documents_not_owned_by', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_messages', new_callable=AsyncMock)
@patch('app.routes.sessions.get_message_by_id', new_callable=AsyncMock)
@patch('app.routes.sessions.get_session_by_id', new_callable=AsyncMock)
def test_edit_inserts_variant_and_cascades_to_regenerate(
    mock_get_session, mock_get_message, mock_get_messages, mock_not_owned,
    mock_insert_variant, mock_remap, mock_get_turn, mock_stream,
):
    mock_get_session.return_value = SESSION
    mock_get_message.return_value = {"id": "u1", "session_id": "session_1", "role": "user", "root_id": "u1", "attachments": None}
    mock_get_messages.return_value = [
        {"id": "u1", "role": "user", "content": "original question", "attachments": None, "root_id": "u1"},
        {"id": "a1", "role": "assistant", "content": "original answer", "root_id": "a1"},
    ]
    mock_not_owned.return_value = []
    mock_insert_variant.return_value = "u1_v2"
    mock_get_turn.return_value = 2

    async def fake_stream(*args, **kwargs):
        yield b"event: done\ndata: {}\n\n"

    mock_stream.return_value = fake_stream()

    resp = client.post("/api/sessions/session_1/messages/u1/edit", json={"text": "edited question"})
    assert resp.status_code == 200

    mock_insert_variant.assert_awaited_once()
    _, insert_kwargs = mock_insert_variant.call_args
    assert insert_kwargs["root_id"] == "u1"
    assert insert_kwargs["role"] == "user"
    assert insert_kwargs["content"] == "edited question"

    mock_remap.assert_awaited_once_with("session_1", "u1", "u1_v2")

    _, stream_kwargs = mock_stream.call_args
    assert stream_kwargs["existing_user_message_id"] == "u1_v2"
    assert stream_kwargs["assistant_root_id"] == "a1"


# ── Report ───────────────────────────────────────────────────────────────────

@patch('app.routes.chat.insert_message_report', new_callable=AsyncMock)
@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_message_by_id', new_callable=AsyncMock)
def test_report_message_persists_row(mock_get_message, mock_get_session, mock_insert_report):
    mock_get_message.return_value = {"id": "a1", "session_id": "session_1"}
    mock_get_session.return_value = SESSION
    mock_insert_report.return_value = "report_1"

    resp = client.post("/api/chat/a1/report", json={"reason": "Cites the wrong article"})
    assert resp.status_code == 200
    assert resp.json()["id"] == "report_1"
    mock_insert_report.assert_awaited_once_with("a1", "session_1", "test_user_id", "Cites the wrong article")


@patch('app.routes.chat.get_message_by_id', new_callable=AsyncMock)
def test_report_message_404_for_unknown_message(mock_get_message):
    mock_get_message.return_value = None
    resp = client.post("/api/chat/does-not-exist/report", json={})
    assert resp.status_code == 404


@patch('app.routes.chat.get_session_by_id', new_callable=AsyncMock)
@patch('app.routes.chat.get_message_by_id', new_callable=AsyncMock)
def test_report_message_403_for_non_owner(mock_get_message, mock_get_session):
    mock_get_message.return_value = {"id": "a1", "session_id": "session_1"}
    mock_get_session.return_value = OTHER_SESSION
    resp = client.post("/api/chat/a1/report", json={})
    assert resp.status_code == 403
