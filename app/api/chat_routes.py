"""Streaming chat (SSE), non-streaming chat, and live order tracking SSE endpoints."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import run_genie_turn
from app.api.deps import get_current_user, get_now
from app.db import get_session
from app.services import orders as order_svc
from app.services.auth import AuthenticatedUser

chat_router = APIRouter(prefix="/api")


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)
    thread_id: str = Field(default="default", min_length=1, max_length=100)


class ResetChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(default="default", min_length=1, max_length=100)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@chat_router.post("/chat")
async def chat_sync_route(
    body: ChatRequest,
    request: Request,
    current: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    store = request.app.state.session_store
    session_state = store.get(str(current.user.id), body.thread_id)
    result = await run_genie_turn(
        fastapi_app=request.app,
        profile=current.profile,
        user_token=current.raw_token,
        user_text=body.message,
        session_state=session_state,
        settings=request.app.state.settings,
        llm_override=getattr(request.app.state, "llm_override", None),
    )
    return {
        "reply": result.reply,
        "tool_calls": result.tool_calls,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "latency_ms": result.latency_ms,
        "error": result.error,
        "thread_id": body.thread_id,
    }


@chat_router.post("/chat/stream")
async def chat_stream_route(
    body: ChatRequest,
    request: Request,
    current: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    store = request.app.state.session_store
    session_state = store.get(str(current.user.id), body.thread_id)
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def _worker() -> None:
        try:
            result = await run_genie_turn(
                fastapi_app=request.app,
                profile=current.profile,
                user_token=current.raw_token,
                user_text=body.message,
                session_state=session_state,
                settings=request.app.state.settings,
                llm_override=getattr(request.app.state, "llm_override", None),
                event_queue=queue,
            )
            await queue.put(
                {
                    "type": "done",
                    "reply": result.reply,
                    "tool_calls": result.tool_calls,
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                    "latency_ms": result.latency_ms,
                    "error": result.error,
                    "thread_id": body.thread_id,
                }
            )
        finally:
            await queue.put(None)

    task = asyncio.create_task(_worker())

    async def _gen() -> AsyncIterator[str]:
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                ev_type = item.pop("type", "message")
                yield _sse(ev_type, item)
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@chat_router.post("/chat/reset")
async def chat_reset_route(
    body: ResetChatRequest | None = None,
    request: Request = None,  # type: ignore[assignment]
    current: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, str]:
    tid = body.thread_id if body else "default"
    request.app.state.session_store.reset(str(current.user.id), tid)
    return {"status": "reset", "thread_id": tid}


@chat_router.get("/orders/{order_id}/stream")
async def track_order_stream_route(
    order_id: str,
    request: Request,
    current: AuthenticatedUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> StreamingResponse:
    """SSE stream pushing live order status updates into the chat until DELIVERED/CANCELLED."""
    # Verify ownership & existence upfront so 404 is returned cleanly before streaming.
    first = await order_svc.track_order(session, profile=current.profile, order_id=order_id, now=now)
    sf_provider = request.app.state.session_factory_provider
    clock_provider = request.app.state.clock_provider

    async def _gen() -> AsyncIterator[str]:
        last_status = first["status"]
        yield _sse("status", first)
        if last_status in ("DELIVERED", "CANCELLED"):
            return
        for _ in range(180):
            if await request.is_disconnected():
                break
            await asyncio.sleep(2.0)
            async with sf_provider()() as s:
                snap = await order_svc.track_order(s, profile=current.profile, order_id=order_id, now=clock_provider())
            if snap["status"] != last_status:
                last_status = snap["status"]
                yield _sse("status", snap)
            if last_status in ("DELIVERED", "CANCELLED"):
                break

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
