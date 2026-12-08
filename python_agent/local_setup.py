"""Run local HTTP setup tasks for the Python Agent."""
from __future__ import annotations

import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


AGENT_DIR = Path(__file__).resolve().parent


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_local_environment() -> None:
    # Match the launch scripts: Agent settings override the repository settings.
    for path in (AGENT_DIR.parent / ".env", AGENT_DIR / ".env"):
        if not path.is_file():
            raise RuntimeError(f"Environment file not found: {path}")
        for line_number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            name = name.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise RuntimeError(f"Invalid environment variable name in {path}:{line_number}")
            os.environ[name] = value.strip().strip('"').strip("'")


def request_json(
    url: str,
    *,
    timeout: int | None,
    payload: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, object]:
    request_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if payload is not None:
        request_headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(payload).encode("utf-8")
    request = Request(url, data=data, headers=request_headers)
    with build_opener(NoRedirects).open(request, timeout=timeout) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise RuntimeError("Expected a JSON object from the service.")
    return result


def ensure_ollama_models(timeout_seconds: int) -> None:
    base_url = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise RuntimeError("OLLAMA_BASE_URL is required when OLLAMA_AUTO_PULL_MODELS=true.")
    configured = (os.getenv(name, "").strip() for name in ("OLLAMA_MODEL", "EMBEDDING_MODEL", "VISION_MODEL"))
    for model in dict.fromkeys(name for name in configured if name):
        try:
            request_json(f"{base_url}/api/show", payload={"name": model}, timeout=30)
        except HTTPError as error:
            if error.code != 404:
                raise
        else:
            print(f"Ollama model is available: {model}", flush=True)
            continue

        print(f"Ollama model is missing; pulling {model}.", flush=True)
        result = request_json(
            f"{base_url}/api/pull",
            payload={"name": model, "stream": False},
            timeout=timeout_seconds or None,
        )
        if result.get("status") != "success":
            raise RuntimeError(f"Ollama did not report a successful pull for {model}.")
        print(f"Ollama model pull completed: {model}", flush=True)


def setup_knowledge_base(agent_base_url: str) -> None:
    token = os.getenv("AGENT_INTERNAL_TOKEN", "")
    if not token.strip():
        raise RuntimeError("AGENT_INTERNAL_TOKEN is required in the project or Python Agent .env file.")

    base_url = agent_base_url.rstrip("/")
    print("Checking Python Agent health...", flush=True)
    if request_json(f"{base_url}/health", timeout=10).get("ok") is not True:
        raise RuntimeError("Python Agent health check did not return ok=true.")

    print("Building embeddings before replacing published chunks...", flush=True)
    result = request_json(
        f"{base_url}/knowledge/reindex",
        payload={},
        headers={"X-Agent-Internal-Token": token},
        timeout=900,
    )
    if result.get("ok") is not True:
        raise RuntimeError("Knowledge reindex did not return ok=true.")
    print(f"Knowledge index is ready: {result.get('documents')} documents, {result.get('chunks')} chunks.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ollama = commands.add_parser("ensure-ollama-models", help="Check Ollama models and pull missing ones.")
    ollama.add_argument("--timeout-seconds", type=int, default=3600)
    knowledge = commands.add_parser("setup-knowledge-base", help="Rebuild the published knowledge index.")
    knowledge.add_argument("--agent-base-url", default="http://127.0.0.1:8000/api")
    args = parser.parse_args()

    if args.command == "ensure-ollama-models" and args.timeout_seconds < 0:
        ollama.error("--timeout-seconds must be non-negative")
    try:
        load_local_environment()
        if args.command == "ensure-ollama-models":
            ensure_ollama_models(args.timeout_seconds)
        else:
            setup_knowledge_base(args.agent_base_url)
    except HTTPError as error:
        print(f"{args.command}: HTTP {error.code} from the service.", file=sys.stderr)
    except (OSError, HTTPException) as error:
        print(f"{args.command}: {type(error).__name__} while reading settings or contacting the service.", file=sys.stderr)
    except ValueError:
        print(f"{args.command}: Invalid local settings, URL, or JSON response.", file=sys.stderr)
    except RuntimeError as error:
        print(f"{args.command}: {error}", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
