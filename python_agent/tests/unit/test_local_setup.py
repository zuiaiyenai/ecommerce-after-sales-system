from __future__ import annotations

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread

import pytest


@pytest.fixture
def mock_service():
    calls = []
    replies = deque()

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((
                self.command, self.path, json.loads(data) if data else None,
                self.headers.get("X-Agent-Internal-Token"),
            ))
            status, body, *redirect = replies.popleft() if replies else (500, {})
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if redirect:
                self.send_header("Location", redirect[0])
            self.end_headers()
            self.wfile.write(json.dumps(body).encode("utf-8"))

        do_GET = do_POST = handle_request

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls, replies
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def run_cli(tmp_path, mock_service):
    base_url, _, _ = mock_service
    agent_dir = tmp_path / "python_agent"
    agent_dir.mkdir()
    script = agent_dir / "local_setup.py"
    shutil.copyfile(Path(__file__).resolve().parents[2] / script.name, script)
    (tmp_path / ".env").write_text(
        f"NO_PROXY=127.0.0.1\nOLLAMA_BASE_URL={base_url}/\nOLLAMA_MODEL=root-model\n"
        "EMBEDDING_MODEL=cached\nVISION_MODEL=cached\nAGENT_INTERNAL_TOKEN=root-token\n",
        encoding="utf-8-sig",
    )
    (agent_dir / ".env").write_text(
        'OLLAMA_MODEL="cached"\nVISION_MODEL=missing\nAGENT_INTERNAL_TOKEN=agent-test-token\n',
        encoding="utf-8",
    )

    def run(*args):
        return subprocess.run(
            [sys.executable, str(script), *args], cwd=tmp_path.parent,
            capture_output=True, text=True, timeout=10,
        )

    return run


def test_ollama_deduplicates_models_and_only_pulls_a_missing_model(mock_service, run_cli):
    _, calls, replies = mock_service
    replies.extend([(200, {}), (404, {"error": "missing"}), (200, {"status": "success"})])

    result = run_cli("ensure-ollama-models", "--timeout-seconds", "2")

    assert result.returncode == 0, result.stderr
    assert calls == [
        ("POST", "/api/show", {"name": "cached"}, None),
        ("POST", "/api/show", {"name": "missing"}, None),
        ("POST", "/api/pull", {"name": "missing", "stream": False}, None),
    ]


@pytest.mark.parametrize("status", [401, 500])
def test_ollama_does_not_pull_after_other_http_errors(mock_service, run_cli, status):
    _, calls, replies = mock_service
    replies.append((status, {}))

    result = run_cli("ensure-ollama-models")

    assert result.returncode == 1
    assert f"HTTP {status}" in result.stderr
    assert [call[1] for call in calls] == ["/api/show"]


def test_ollama_requires_completed_pull(mock_service, run_cli):
    _, _, replies = mock_service
    replies.extend([(404, {}), (200, {"error": "mock pull failed"})])

    result = run_cli("ensure-ollama-models")

    assert result.returncode == 1
    assert "did not report a successful pull" in result.stderr


def test_knowledge_reindex_checks_health_and_authenticates_only_the_post(mock_service, run_cli):
    base_url, calls, replies = mock_service
    replies.extend([(200, {"ok": True}), (200, {"ok": True, "documents": 1, "chunks": 2})])

    result = run_cli("setup-knowledge-base", "--agent-base-url", f"{base_url}/api/")

    assert result.returncode == 0, result.stderr
    assert "1 documents, 2 chunks" in result.stdout
    assert calls == [
        ("GET", "/api/health", None, None),
        ("POST", "/api/knowledge/reindex", {}, "agent-test-token"),
    ]


def test_knowledge_reindex_stops_when_health_is_false(mock_service, run_cli):
    base_url, calls, replies = mock_service
    replies.append((200, {"ok": False}))

    result = run_cli("setup-knowledge-base", "--agent-base-url", f"{base_url}/api")

    assert result.returncode == 1
    assert [call[1] for call in calls] == ["/api/health"]


def test_knowledge_reindex_does_not_forward_token_on_redirect(mock_service, run_cli):
    base_url, calls, replies = mock_service
    replies.extend([(200, {"ok": True}), (307, {}, f"{base_url}/redirected")])

    result = run_cli("setup-knowledge-base", "--agent-base-url", f"{base_url}/api")

    assert result.returncode == 1
    assert "HTTP 307" in result.stderr
    assert [call[1] for call in calls] == ["/api/health", "/api/knowledge/reindex"]
