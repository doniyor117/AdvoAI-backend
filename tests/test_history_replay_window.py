import pytest
from unittest.mock import patch, AsyncMock, MagicMock

from app.services.llm_client import GeminiClient


def _fake_response(text="An answer."):
    resp = MagicMock()
    resp.text = text
    resp.candidates = []  # makes _extract_function_call's candidates[0] raise -> caught -> None
    return resp


def _hist_msg(i, with_attachment=True):
    return {
        "id": f"m{i}",
        "role": "user",
        "content": f"question {i}",
        "attachments": [{"document_id": f"doc{i}"}] if with_attachment else None,
    }


@patch('app.services.attachments.build_parts', new_callable=AsyncMock)
@patch('app.services.attachments.doc_ids_from_message')
@pytest.mark.asyncio
async def test_attachment_rehydration_is_windowed_independently_of_text_replay(mock_doc_ids, mock_build_parts):
    """Regression test: since Batch 3b, structured_history (text replay) is
    everything not yet summarized — potentially far more than
    ATTACHMENT_REHYDRATION_WINDOW turns. Only the most recent
    ATTACHMENT_REHYDRATION_WINDOW user turns may trigger build_parts (an R2 fetch +
    Gemini file-handle mint / full-text inline per call) — older turns must still
    replay as plain text, never rehydrate their attachments."""
    client = GeminiClient.__new__(GeminiClient)  # skip __init__, we only need ask()
    client.main_model = "gemini-test"
    client.router_model = "router-test"
    client.custom_main_prompt = None
    client.custom_router_prompt = None

    window = client.ATTACHMENT_REHYDRATION_WINDOW
    total_turns = window + 10  # far more turns than the rehydration window
    history = [_hist_msg(i) for i in range(total_turns)]

    mock_doc_ids.side_effect = lambda msg: [a["document_id"] for a in (msg.get("attachments") or [])]
    mock_build_parts.return_value = []

    with patch.object(GeminiClient, '_generate_with_retry', new_callable=AsyncMock) as mock_generate:
        mock_generate.return_value = _fake_response()
        await client.ask(
            question="latest question",
            structured_history=history,
            context_markdown="",
            session_summary="",
            is_conversational=False,
        )

    # build_parts is called once per current-turn document_ids (none here) plus once
    # per history turn within the rehydration window.
    rehydrated_indices = sorted(
        int(call.args[1][0][3:]) for call in mock_build_parts.call_args_list
    )
    assert len(rehydrated_indices) == window
    # Only the LAST `window` turns (highest indices) were rehydrated.
    assert rehydrated_indices == list(range(total_turns - window, total_turns))
