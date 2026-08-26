"""Parses the SSE stream `/api/chat/` now returns back into the flat dict shape
tests wrote against before Batch 5 — new tests should assert on individual SSE
events directly, but this keeps the many existing "one JSON response" assertions
working without rewriting all of them event-by-event.
"""
import json
from typing import Any, Dict


def parse_sse(body: str) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "answer": "",
        "citations": [],
        "session_id": None,
        "model_used": None,
        "intent": None,
        "metadata": {},
        "attachments": [],
        "statuses": [],
        "error": None,
    }
    for frame in body.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        event = "message"
        data_line = None
        for line in frame.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_line = line[len("data:"):].strip()
        if data_line is None:
            continue
        data = json.loads(data_line)

        if event == "status":
            result["statuses"].append(data.get("stage"))
        elif event == "delta":
            result["answer"] += data.get("text", "")
        elif event == "citations":
            result["citations"] = data.get("citations", [])
        elif event == "done":
            result["session_id"] = data.get("session_id")
            result["model_used"] = data.get("model_used")
            result["intent"] = data.get("intent")
            result["metadata"] = data.get("metadata", {})
            result["attachments"] = data.get("attachments", [])
        elif event == "error":
            result["error"] = data.get("detail")

    return result
