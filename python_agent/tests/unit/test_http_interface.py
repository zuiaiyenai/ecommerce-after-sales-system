from __future__ import annotations

import unittest
from unittest.mock import patch

from after_sales_agent.interface import http_server
from fastapi.testclient import TestClient
from after_sales_agent.application.streaming_chat_service import (
    StreamingChatRequest,
    StreamingChatService,
)


def test_chunked_body_reaches_agent_and_respects_request_limit(monkeypatch):
    monkeypatch.setattr(http_server, "AGENT_INTERNAL_TOKEN", "test-token")
    monkeypatch.setattr(http_server, "AGENT_MAX_REQUEST_BYTES", 20)
    headers = {"X-Agent-Internal-Token": "test-token"}
    with patch.object(http_server.KNOWLEDGE_ADMIN_SERVICE, "generate_embeddings", return_value={}) as embed:
        client = TestClient(http_server.app)
        response = client.post("/api/embeddings", content=iter([b'{"chunks":', b'["text"]}']), headers=headers)
        assert response.status_code == 200
        embed.assert_called_once_with(["text"])
        response = client.post("/api/embeddings", content=iter([b" " * 11, b" " * 10]), headers=headers)
        assert response.status_code == 413
        assert response.json() == {"error": "request_too_large", "max_bytes": 20}
        assert embed.call_count == 1


def test_health_is_public_and_agent_endpoints_require_token(monkeypatch):
    monkeypatch.setattr(http_server, "AGENT_INTERNAL_TOKEN", "test-token")
    client = TestClient(http_server.app)
    assert client.get("/api/health").json() == {"ok": True}
    assert client.post("/api/chat", json={"message": "test"}).status_code == 401
    assert client.get("/api/metrics", headers={"Authorization": "Bearer test-token"}).status_code == 200


def test_chat_stream_preserves_sse_frames_and_trace_id(monkeypatch):
    monkeypatch.setattr(http_server, "AGENT_INTERNAL_TOKEN", "test-token")
    monkeypatch.setattr(http_server, "STREAMING_CHAT_SERVICE", StreamingChatService(FakeChatService()))
    trace_id = "2" * 32
    response = TestClient(http_server.app).post(
        "/api/chat/stream",
        json={"message": "hello", "request_id": "r1"},
        headers={"X-Agent-Internal-Token": "test-token", "X-Trace-Id": trace_id},
    )
    assert response.status_code == 200
    assert response.headers["x-trace-id"] == trace_id
    assert response.headers["content-type"].startswith("text/event-stream")
    assert [line for line in response.text.splitlines() if line.startswith("event:")] == [
        "event: start", "event: token", "event: finish", "event: done",
    ]
    assert "你好" in response.text


class ApplicationShutdownTest(unittest.TestCase):
    def test_application_shutdown_explicitly_closes_shared_clients_once(self) -> None:
        with patch.object(http_server.LLM_CLIENTS, "close") as close_llm, patch.object(
            http_server.RERANKER_CLIENTS, "close"
        ) as close_reranker:
            http_server.close_application_resources()

        close_llm.assert_called_once_with()
        close_reranker.assert_called_once_with()


class FakeChatService:
    def __init__(self) -> None:
        self.payloads = []

    def handle(self, payload, trace_recorder=None):
        self.payloads.append(payload)
        return {
            "assistant_reply": "你好",
            "need_human": False,
            "session_mode": "AI",
            "raw": {"runtime": "agentic_rag_chat"},
        }


def test_streaming_endpoint_uses_agentic_rag_chat_service():
    chat = FakeChatService()
    events = list(
        StreamingChatService(chat).stream(
            StreamingChatRequest(
                message="hello",
                request_id="r1",
                payload={"user_id": "7", "message": "hello"},
            )
        )
    )

    assert chat.payloads[0]["user_id"] == "7"
    assert chat.payloads[0]["message"] == "hello"
    assert [item["event"] for item in events] == ["start", "token", "finish", "done"]
    assert "data:" not in str(events)
    assert "".join(item.get("text", "") for item in events) == "你好"
    assert events[-1]["result"]["raw"]["runtime"] == "agentic_rag_chat"


if __name__ == "__main__":
    unittest.main()
