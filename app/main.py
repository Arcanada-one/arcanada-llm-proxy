"""FastAPI entry — OpenAI-compat /v1/chat/completions over Model Connector.

Architecture:
  client (Graphiti / ARCA / Cognee) --OpenAI--> proxy --MC HTTP--> model-connector :3900

Fallback: codex 429 / auth_error → openrouter retry, surface fallback_reason in
response.x_arcanada extension.
"""

import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from .auth import require_bearer, set_shared_secret
from .mc_client import MCClient
from .network import allowed_networks_from_env, client_allowed
from .observability import init_tracing, install_log_redaction, request_span
from .router import route
from .schemas import (
    ChatCompletionChoice,
    ChatCompletionMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionUsage,
    FallbackReason,
    MCExecuteRequest,
    MCResponse,
    RouteTaken,
    XArcanada,
)
from .vault import load_shared_secret

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("proxy")

VERSION = "0.1.0"


def _read_release_sha() -> str | None:
    try:
        value = Path(__file__).with_name("source-revision").read_text(encoding="ascii").removesuffix("\n")
    except (OSError, UnicodeError):
        return None
    return value if re.fullmatch(r"[0-9a-f]{40}", value) else None


RELEASE_SHA = _read_release_sha()
_digest = os.environ.get("LLM_PROXY_IMAGE_DIGEST", "")
IMAGE_DIGEST = _digest if re.fullmatch(r"sha256:[0-9a-f]{64}", _digest) else None

mc_client = MCClient()

# Parsed at import so a malformed LLM_PROXY_ALLOWED_NETWORKS stops the process
# before it binds, rather than serving with an unintended allowlist.
ALLOWED_NETWORKS = allowed_networks_from_env()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    secret = load_shared_secret()
    set_shared_secret(secret)
    install_log_redaction(extra_secrets=[secret, mc_client.api_key])
    init_tracing()
    log.info("arcanada-llm-proxy %s ready", VERSION)
    try:
        yield
    finally:
        await mc_client.aclose()


# Interactive docs and the OpenAPI schema were served without authentication.
# The contract lives in docs/reference/api.md; nothing consumes these routes.
app = FastAPI(
    title="arcanada-llm-proxy",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def restrict_v1_networks(request: Request, call_next):
    path = request.url.path
    if path == "/v1" or path.startswith("/v1/"):
        host = request.client.host if request.client else None
        if not client_allowed(host, ALLOWED_NETWORKS):
            log.warning("refused /v1 request from a non-allowlisted network")
            return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "forbidden"})
    return await call_next(request)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "version": VERSION, "release_sha": RELEASE_SHA, "image_digest": IMAGE_DIGEST}


@app.post("/v1/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    body: ChatCompletionRequest,
    _auth: None = Depends(require_bearer),
) -> ChatCompletionResponse:
    try:
        connector, mc_payload = route(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    response, route_taken, fallback_reason = await _execute_with_fallback(
        connector, mc_payload, allow_paid_fallback=body.allow_paid_fallback
    )

    with request_span(
        {
            "route_taken": route_taken,
            "fallback_reason": fallback_reason,
            "input_tokens": response.usage.inputTokens,
            "cached_input_tokens": response.usage.cachedInputTokens,
            "output_tokens": response.usage.outputTokens,
            "reasoning_output_tokens": response.usage.reasoningOutputTokens,
            "upstream_latency_ms": response.latencyMs,
        }
    ):
        pass

    if response.status == "error":
        err = response.error
        msg = err.message if err else "upstream failure"
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY if not (err and err.retryable) else 503,
            detail=msg,
        )

    return _to_openai_response(body.model, response, route_taken, fallback_reason)


async def _execute_with_fallback(
    connector: RouteTaken, payload: MCExecuteRequest, *, allow_paid_fallback: bool = True
) -> tuple[MCResponse, RouteTaken, FallbackReason]:
    response = await mc_client.execute(connector, payload)

    fallback_reason: FallbackReason = "none"
    if response.status == "error" and connector == "codex" and allow_paid_fallback:
        err_type = response.error.type if response.error else ""
        if err_type in ("rate_limited", "auth_error", "execution_error", "circuit_open", "queue_timeout", "upstream_5xx"):
            log.warning("codex %s — falling back to openrouter", err_type)
            # On fallback we drop the strict-mode json_schema contract: OpenRouter
            # without a schema-aware system prompt cannot guarantee a JSON object,
            # and MC's json_object validator rejects free-text. Forcing text mode
            # keeps the request alive at the cost of losing structured-output
            # guarantees. Schema-on-fallback enhancement is a backlog item.
            payload = payload.model_copy(update={"jsonSchema": None, "model": None, "responseFormat": None})
            response = await mc_client.execute("openrouter", payload)
            fallback_reason = "429" if err_type == "rate_limited" else "auth_error"
            # circuit_open / queue_timeout fold into "auth_error" surfacing — the
            # client only needs to know "structured-output guarantee was not met".
            # Future enrichment: add explicit fallback_reason values per err_type.
            connector = "openrouter"

    return response, connector, fallback_reason


def _to_openai_response(
    requested_model: str,
    mc: MCResponse,
    route_taken: RouteTaken,
    fallback_reason: FallbackReason,
) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        id=f"chatcmpl-{uuid.uuid4().hex[:24]}",
        created=int(time.time()),
        model=mc.model or requested_model,
        choices=[
            ChatCompletionChoice(
                index=0,
                message=ChatCompletionMessage(role="assistant", content=mc.result),
                finish_reason="stop",
            )
        ],
        usage=ChatCompletionUsage(
            prompt_tokens=mc.usage.inputTokens,
            completion_tokens=mc.usage.outputTokens,
            total_tokens=mc.usage.totalTokens,
        ),
        x_arcanada=XArcanada(
            route_taken=route_taken,
            fallback_reason=fallback_reason,
            upstream_latency_ms=mc.latencyMs,
            upstream_request_id=mc.id if mc.id != "synthetic" else None,
        ),
    )
