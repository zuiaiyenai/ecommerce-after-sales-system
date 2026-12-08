from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
import hmac
import json
import logging
import os
import threading
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Receive, Scope, Send
import uvicorn

from after_sales_agent.config.environment import load_agent_env

# Load local secrets before importing modules that may construct global model
# clients. Local development defaults to .env overriding stale shell variables;
# set AGENT_ENV_OVERRIDE=false in deployment if injected env must win.
LOADED_ENV_PATH = load_agent_env()

from after_sales_agent.agent import AfterSalesAgent
from after_sales_agent.interface.http_adapter import AfterSalesHttpAdapter
from after_sales_agent.application.chat import (
    analyze_chat_emotion,
    build_attachments,
    build_recent_history_messages,
)
from after_sales_agent.application.knowledge_admin_service import KnowledgeAdminService
from after_sales_agent.application.knowledge_ingestion import KnowledgeParseError
from after_sales_agent.application.request_payload_adapter import (
    build_chat_entry_payload,
    build_recent_history_payload,
)
from after_sales_agent.application.streaming_chat_service import StreamingChatRequest, StreamingChatService
from after_sales_agent.config.runtime_settings import resolve_agent_internal_token
from after_sales_agent.domain.models import ImageReviewResult
from after_sales_agent.infrastructure import AGENT_RUNTIME_METRICS, TRACE_HISTORY, record_trace_event
from after_sales_agent.infrastructure.request_tracing import (
    TraceRecorder,
    bind_trace_id,
    install_trace_logging_filter,
    normalize_trace_id,
)
from after_sales_agent.providers.llm_client import LLM_CLIENTS
from after_sales_agent.providers.model_prewarm_service import LocalModelPrewarmService
from after_sales_agent.providers.reranker_client import RERANKER_CLIENTS
from after_sales_agent.providers.vision_review_service import VisionReviewService
from after_sales_agent.utils.vision_serialization import serialize_image_review

# 配置日志 — 开发阶段输出所有 DEBUG 级别日志
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] trace=%(trace_id)s %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
install_trace_logging_filter()


AFTER_SALES_AGENT = AfterSalesAgent()
HTTP_ADAPTER = AfterSalesHttpAdapter(AFTER_SALES_AGENT)
VISION_SERVICE = VisionReviewService()
STREAMING_CHAT_SERVICE = StreamingChatService(
    chat_service=AFTER_SALES_AGENT,
)
KNOWLEDGE_ADMIN_SERVICE = KnowledgeAdminService()
MODEL_PREWARM_SERVICE = LocalModelPrewarmService()
AGENT_INTERNAL_TOKEN = resolve_agent_internal_token()
AGENT_MAX_REQUEST_BYTES = max(1024, int(os.getenv("AGENT_MAX_REQUEST_BYTES", str(2 * 1024 * 1024))))
KNOWLEDGE_PARSE_JSON_ENVELOPE_BYTES = 1024 * 1024
DEFAULT_KNOWLEDGE_PARSE_MAX_REQUEST_BYTES = (
    4 * (((10 * 1024 * 1024) + 2) // 3) + KNOWLEDGE_PARSE_JSON_ENVELOPE_BYTES
)
KNOWLEDGE_PARSE_MAX_REQUEST_BYTES = max(
    1024,
    int(os.getenv("KNOWLEDGE_PARSE_MAX_REQUEST_BYTES", str(DEFAULT_KNOWLEDGE_PARSE_MAX_REQUEST_BYTES))),
)
AGENT_CORS_ALLOW_ORIGIN = os.getenv("AGENT_CORS_ALLOW_ORIGIN", "").strip()


def json_response(payload: dict[str, Any], *, status: int = 200) -> Response:
    return Response(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        status_code=status,
        media_type="application/json; charset=utf-8",
    )


class AgentRequestMiddleware:
    """Authenticate internal calls and hold a permit until the response ends."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        capacity = max(1, int(os.getenv("AGENT_MAX_CONCURRENT_REQUESTS", "2")))
        self.request_gate = threading.BoundedSemaphore(capacity)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        trace_id = normalize_trace_id(headers.get("X-Trace-Id"))
        scope.setdefault("state", {})["trace_id"] = trace_id

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["X-Trace-Id"] = trace_id
                if AGENT_CORS_ALLOW_ORIGIN:
                    response_headers["Access-Control-Allow-Origin"] = AGENT_CORS_ALLOW_ORIGIN
                    response_headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
                    response_headers["Access-Control-Allow-Headers"] = (
                        "Content-Type, X-Agent-Internal-Token, Authorization"
                    )
            await send(message)

        if not self.request_gate.acquire(blocking=False):
            response = json_response(
                {"error": "agent_overloaded", "message": "Agent service is busy; retry shortly."},
                status=429,
            )
            response.headers["Retry-After"] = "1"
            await response(scope, receive, send_with_headers)
            return

        try:
            with bind_trace_id(trace_id):
                if scope["method"] == "OPTIONS":
                    await Response(status_code=204)(scope, receive, send_with_headers)
                    return
                if (scope["method"], scope["path"]) != ("GET", "/api/health"):
                    if not AGENT_INTERNAL_TOKEN:
                        response = json_response(
                            {"error": "agent_auth_not_configured",
                             "message": "Agent internal authentication is not configured."},
                            status=503,
                        )
                        await response(scope, receive, send_with_headers)
                        return
                    if not is_valid_internal_token(resolve_internal_request_token(headers)):
                        await json_response({"error": "unauthorized"}, status=401)(
                            scope, receive, send_with_headers
                        )
                        return
                await self.app(scope, receive, send_with_headers)
        finally:
            self.request_gate.release()


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_valid_internal_token(provided: str | None, expected: str | None = None) -> bool:
    """Validate the Java-to-Agent shared secret without timing-sensitive comparison."""
    configured = (expected if expected is not None else AGENT_INTERNAL_TOKEN or "").strip()
    candidate = (provided or "").strip()
    return bool(configured and candidate and hmac.compare_digest(candidate, configured))


def resolve_internal_request_token(headers: Any) -> str | None:
    """Accept the project header and Prometheus-compatible Bearer authentication."""
    internal_token = str(headers.get("X-Agent-Internal-Token") or "").strip()
    if internal_token:
        return internal_token
    authorization = str(headers.get("Authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def fallback_image_review(exc: Exception) -> ImageReviewResult:
    return ImageReviewResult(
        success=False,
        items=(),
        all_clear=False,
        has_damage_area=False,
        has_outer_package=False,
        has_logistics_label=False,
        logistics_matches_order=False,
        courier_company="",
        tracking_number="",
        sender_name="",
        receiver_name="",
        missing_visual_evidence=("图片分析结果待补充",),
        summary="图片分析暂时异常，我会先根据您的描述继续处理，稍后补充图片分析结果。",
        raw={
            "mode": "review_images_exception",
            "error": exc.__class__.__name__,
            "message": str(exc),
        },
    )


class AgentApiRequest:
    def __init__(self, trace_id: str, body: bytes) -> None:
        self.trace_id = trace_id
        self.body = body

    def _read_json_body(self) -> dict[str, Any]:
        return json.loads(self.body.decode("utf-8") or "{}")

    def chat_stream(self) -> Response:
        trace = TraceRecorder(request_type="chat_stream", trace_id=self.trace_id)
        with trace.step("read_request_body"):
            data = self._read_json_body()
        message = str(data.get("message") or "").strip()
        if not message:
            trace.set_meta(error="message_required")
            record_trace_event(trace, path="/api/chat/stream")
            return json_response({"error": "message_required"}, status=400)
        request = StreamingChatRequest(
            message=message,
            recent_history=tuple(build_recent_history_payload(data.get("recent_history"))),
            request_id=str(data.get("request_id") or ""),
            session_id=str(data.get("session_id") or "") or None,
            user_id=str(data.get("user_id") or "") or None,
            payload=build_chat_entry_payload(data),
        )
        return StreamingResponse(
            self._stream_events(request, trace, order_id=str(data.get("order_id") or "")),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    async def _stream_events(
        self, request: StreamingChatRequest, trace: TraceRecorder, *, order_id: str
    ) -> AsyncIterator[bytes]:
        try:
            with trace.step("agentic_rag_chat"), closing(
                STREAMING_CHAT_SERVICE.stream(request, trace_recorder=trace)
            ) as events:
                while (event := await run_in_threadpool(next, events, None)) is not None:
                    yield encode_sse(event)
        except (asyncio.CancelledError, GeneratorExit):
            trace.set_meta(outcome="client_disconnected")
            raise
        except Exception as exc:
            trace.set_meta(outcome="error", error=exc.__class__.__name__)
            logging.getLogger("api_server.stream").exception("stream_failed request_id=%s", request.request_id)
            yield encode_sse({
                "event": "error", "requestId": request.request_id, "error": exc.__class__.__name__,
                "message": "模型流式响应暂时不可用",
            })
        finally:
            if "outcome" not in trace.meta:
                trace.set_meta(outcome="completed")
            record_trace_event(trace, path="/api/chat/stream", order_id=order_id)

    def chat(self) -> Response:
        trace = TraceRecorder(request_type="chat", trace_id=self.trace_id)
        with trace.step("read_request_body"):
            data = self._read_json_body()

        logger = logging.getLogger("api_server")
        msg_preview = str(data.get("message") or "")[:150]
        logger.info("📨 收到 chat 请求 message=%s attachments=%d order_id=%s",
                    msg_preview,
                    len(data.get("attachments") or []),
                    data.get("order_id") or "")

        with trace.step("emotion_analyze"):
            emotion_context = analyze_chat_emotion(data)
        if emotion_context is not None:
            trace.set_meta(
                emotion_label=emotion_context.get("label"),
                emotion_score=emotion_context.get("score"),
                emotion_need_human_priority=emotion_context.get("need_human_priority"),
            )
            logger.info("😊 情绪分析: label=%s score=%s",
                        emotion_context.get("label"), emotion_context.get("score"))

        try:
            with trace.step("agentic_rag_chat"):
                result = HTTP_ADAPTER.handle_chat(
                    build_chat_entry_payload(data, emotion_context),
                    trace_recorder=trace,
                )
        except Exception as exc:
            logging.getLogger("api_server").exception("❌ agentic RAG chat 执行异常: %s", exc)
            trace.set_meta(
                error=exc.__class__.__name__,
                error_message=str(exc),
            )
            response = json_response(
                {
                    "error": "agent_runtime_error",
                    "message": str(exc),
                    "runtime": "agentic_rag_chat",
                    "trace": trace.to_dict(),
                },
                status=503,
            )
            record_trace_event(
                trace,
                path="/api/chat",
                order_id=str(data.get("order_id") or ""),
                reply_preview=str(exc),
            )
            return response

        payload = {
            "assistant_reply": result.get("assistant_reply") or "",
            "intent": "agent_managed",
            "suggested_action": "agentic_rag_chat",
            "evidence_needed": result.get("evidence_needed") or [],
            "need_human": bool(result.get("need_human")),
            "session_mode": result.get("session_mode") or "AI",
            "ticket": result.get("ticket"),
            "handoff_summary": None,
            "emotion": emotion_context,
            "image_review": None,
            "persistence": result.get("persistence"),
            "tool_trace": result.get("tool_trace") or [],
            "raw": {
                **(result.get("raw") or {}),
                "emotion_integrated": bool(emotion_context),
                "emotion_need_human_priority": (
                    emotion_context.get("need_human_priority") if emotion_context is not None else None
                ),
            },
            "trace": trace.to_dict(),
        }
        reply_logger = logging.getLogger("api_server")
        reply_logger.info("📤 响应: need_human=%s session_mode=%s reply=%s evidence_needed=%s",
                         payload["need_human"],
                         payload["session_mode"],
                         payload["assistant_reply"][:150],
                         payload["evidence_needed"])
        record_trace_event(
            trace,
            path="/api/chat",
            order_id=str(data.get("order_id") or ""),
            session_id=_safe_int((result.get("persistence") or {}).get("session_id")),
            reply_preview=payload["assistant_reply"],
        )
        return json_response(payload)

    def review_images(self) -> Response:
        trace = TraceRecorder(request_type="review_images", trace_id=self.trace_id)
        with trace.step("read_request_body"):
            data = self._read_json_body()

        attachments = build_attachments(data.get("attachments"))
        order_hint = str(data.get("order_hint") or "").strip() or None
        trace.set_meta(
            attachment_count=len(attachments),
            attachment_kinds=[attachment.kind for attachment in attachments],
            vision_model=VISION_SERVICE.client.config.model,
        )
        try:
            VISION_SERVICE.bind_trace(trace)
            with trace.step("review_images", order_hint=bool(order_hint)):
                image_review = VISION_SERVICE.review_attachments(attachments, order_hint=order_hint)
        except Exception as exc:
            image_review = fallback_image_review(exc)
        finally:
            VISION_SERVICE.bind_trace(None)

        response = json_response(
            {
                "image_review": serialize_image_review(image_review),
                "trace": trace.to_dict(),
            }
        )
        record_trace_event(
            trace,
            path="/api/review-images",
            reply_preview=image_review.summary if image_review else "",
        )
        return response

    def analyze_emotion(self) -> Response:
        trace = TraceRecorder(request_type="analyze_emotion", trace_id=self.trace_id)
        with trace.step("read_request_body"):
            data = self._read_json_body()

        emotion_context = analyze_chat_emotion(data)
        payload = {
            "emotion_label": emotion_context.get("label") if emotion_context else None,
            "emotion_score": emotion_context.get("score") if emotion_context else None,
            "emotion_confidence": emotion_context.get("confidence") if emotion_context else None,
            "need_human_priority": emotion_context.get("need_human_priority") if emotion_context else None,
            "triggers": emotion_context.get("triggers") if emotion_context else None,
            "reply_tone": emotion_context.get("reply_tone") if emotion_context else None,
            "trace": trace.to_dict(),
        }
        record_trace_event(
            trace,
            path="/api/analyze/emotion",
            order_id=str(data.get("order_id") or ""),
            session_id=_safe_int(data.get("session_id")),
            reply_preview=str(payload["emotion_label"] or ""),
        )

        return json_response(payload)

    def knowledge_retrieve(self) -> Response:
        data = self._read_json_body()
        return json_response(KNOWLEDGE_ADMIN_SERVICE.retrieve(data))

    def knowledge_parse(self) -> Response:
        try:
            return json_response(KNOWLEDGE_ADMIN_SERVICE.parse_document(self._read_json_body()))
        except KnowledgeParseError as exc:
            error = str(exc)
            statuses = {
                "UNSUPPORTED_FILE_TYPE": 415,
                "PDF_ENCRYPTED": 422,
                "PDF_TEXT_LAYER_MISSING": 422,
                "FILE_DECODE_FAILED": 422,
                "DOCUMENT_CONTENT_EMPTY": 422,
                "DOCUMENT_CHUNKING_FAILED": 422,
            }
            return json_response({"error": error if error in statuses else "FILE_DECODE_FAILED"}, status=statuses.get(error, 422))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return json_response({"error": "FILE_DECODE_FAILED"}, status=422)
        except Exception:
            logging.getLogger("api_server.knowledge_parse").exception("knowledge parse failed")
            return json_response({"error": "knowledge_parse_failed"}, status=500)

    def knowledge_reindex(self) -> Response:
        try:
            return json_response(KNOWLEDGE_ADMIN_SERVICE.reindex())
        except Exception as exc:
            return json_response(
                {"ok": False, "error": exc.__class__.__name__, "message": str(exc)},
                status=503,
            )

    def generate_embeddings(self) -> Response:
        """生成文本embeddings"""
        try:
            data = self._read_json_body()
            chunks = data.get("chunks", [])
            return json_response(KNOWLEDGE_ADMIN_SERVICE.generate_embeddings(chunks))
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return json_response(
                {"ok": False, "error": exc.__class__.__name__, "message": str(exc)},
                status=500,
            )

def encode_sse(event: dict[str, Any]) -> bytes:
    event_name = str(event.get("event") or "message")
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event_name}\ndata: {data}\n\n".encode("utf-8")


def close_application_resources() -> None:
    LLM_CLIENTS.close()
    RERANKER_CLIENTS.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    threading.Thread(target=MODEL_PREWARM_SERVICE.prewarm, name="agent-model-prewarm", daemon=True).start()
    try:
        yield
    finally:
        close_application_resources()


app = FastAPI(
    lifespan=lifespan, redirect_slashes=False, docs_url=None, redoc_url=None, openapi_url=None,
)
app.add_middleware(AgentRequestMiddleware)


@app.exception_handler(404)
async def not_found(_request: Request, _exception: Exception) -> Response:
    return json_response({"error": "not_found"}, status=404)


@app.get("/api/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/api/traces")
def traces() -> Response:
    return json_response({"items": list(TRACE_HISTORY)})


@app.get("/api/metrics")
def metrics() -> Response:
    return json_response(AGENT_RUNTIME_METRICS.snapshot())


@app.get("/api/metrics/prometheus")
def prometheus_metrics() -> Response:
    content, content_type = AGENT_RUNTIME_METRICS.prometheus_payload()
    return Response(content, headers={"Content-Type": content_type})


@app.get("/api/knowledge/documents")
def knowledge_documents(limit: int = 50) -> Response:
    limit = max(1, min(limit, 200))
    try:
        return json_response(KNOWLEDGE_ADMIN_SERVICE.list_documents(limit=limit))
    except RuntimeError as exc:
        message = str(exc)
        error = "pgvector_error"
        if message.startswith("pg_dependency_missing:"):
            error = "pg_dependency_missing"
            message = message.removeprefix("pg_dependency_missing:").strip()
        elif message.startswith("pgvector_error:"):
            message = message.removeprefix("pgvector_error:").strip()
        return json_response({"error": error, "message": message}, status=503)


def post_endpoint(handler: Callable[[AgentApiRequest], Response], *, knowledge_parse: bool):
    async def endpoint(request: Request) -> Response:
        max_bytes = KNOWLEDGE_PARSE_MAX_REQUEST_BYTES if knowledge_parse else AGENT_MAX_REQUEST_BYTES
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > max_bytes:
                    error = "FILE_TOO_LARGE" if knowledge_parse else "request_too_large"
                    return json_response({"error": error, "max_bytes": max_bytes}, status=413)
                body.extend(chunk)
        except ClientDisconnect:
            return json_response({"error": "incomplete_request_body"}, status=400)

        try:
            return await run_in_threadpool(handler, AgentApiRequest(request.state.trace_id, bytes(body)))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return json_response({"error": "invalid_json"}, status=400)

    return endpoint


for path, handler in (
    ("/api/chat", AgentApiRequest.chat),
    ("/api/chat/stream", AgentApiRequest.chat_stream),
    ("/api/analyze/emotion", AgentApiRequest.analyze_emotion),
    ("/api/review-images", AgentApiRequest.review_images),
    ("/api/knowledge/retrieve", AgentApiRequest.knowledge_retrieve),
    ("/api/knowledge/parse", AgentApiRequest.knowledge_parse),
    ("/api/knowledge/reindex", AgentApiRequest.knowledge_reindex),
    ("/api/embeddings", AgentApiRequest.generate_embeddings),
):
    app.add_api_route(
        path, post_endpoint(handler, knowledge_parse=path == "/api/knowledge/parse"),
        methods=["POST"], name=handler.__name__,
    )


def main() -> None:
    host = os.getenv("AGENT_HOST", "127.0.0.1")
    port = int(os.getenv("AGENT_PORT", "8000"))
    uvicorn.run(app, host=host, port=port, workers=1, server_header=False)


if __name__ == "__main__":
    main()
