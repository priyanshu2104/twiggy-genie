"""Bridge from the LangGraph Genie agent to our /mcp Streamable HTTP endpoint.

Every tool call executes over real MCP Streamable HTTP (/mcp) using the signed-in user's
bearer token, wrapped with server-side confirmation & max_total gates.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from langchain_core.tools import StructuredTool
from mcp.client.session import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from pydantic import BaseModel, Field

from app.agent.gates import (
    GenieSessionState,
    check_place_order_gate,
    effective_max_total,
)


# ---------------------------------------------------------------------------------------------
# Pydantic argument schemas for LangChain tools (matching our 8 MCP tools)
# ---------------------------------------------------------------------------------------------
class SearchRestaurantsArgs(BaseModel):
    city: str | None = Field(default=None, description="City name (defaults to user's profile city).")
    cuisine: str | None = Field(default=None, description="Cuisine filter, e.g. 'South Indian', 'Biryani', 'Chinese'.")
    query: str | None = Field(default=None, description="Restaurant or dish name search text.")
    veg: str | None = Field(default=None, description="Diet filter: 'veg', 'jain', 'eggetarian', or 'nonveg'.")
    max_price: int | None = Field(default=None, ge=1, description="Maximum dish price in rupees.")
    min_rating: float | None = Field(default=None, ge=0, le=5, description="Minimum restaurant rating (0-5).")
    max_eta_minutes: int | None = Field(default=None, ge=1, description="Maximum delivery ETA in minutes.")
    min_spice: int | None = Field(default=None, ge=0, le=5, description="Minimum spice level (0-5).")
    max_spice: int | None = Field(default=None, ge=0, le=5, description="Maximum spice level (0-5).")
    open_only: bool = Field(default=True, description="Only return currently open restaurants.")
    safe_only: bool = Field(default=True, description="Only include dishes compatible with user's diet & allergens.")
    limit: int = Field(default=10, ge=1, le=50, description="Max restaurants to return.")


class GetMenuArgs(BaseModel):
    restaurant_id: str = Field(description="Restaurant ID, e.g. 'R001'.")
    veg: str | None = Field(default=None, description="Optional diet filter.")
    max_price: int | None = Field(default=None, ge=1, description="Maximum dish price in rupees.")
    min_spice: int | None = Field(default=None, ge=0, le=5, description="Minimum spice level (0-5).")
    max_spice: int | None = Field(default=None, ge=0, le=5, description="Maximum spice level (0-5).")
    query: str | None = Field(default=None, description="Optional dish name filter.")
    safe_only: bool = Field(default=False, description="Only return dishes allowed for user's profile.")


class AddToCartArgs(BaseModel):
    dish_id: str = Field(description="Dish ID, e.g. 'D0001'.")
    quantity: int = Field(default=1, ge=1, le=50, description="Quantity to add (1-50).")
    replace_cart: bool = Field(
        default=False,
        description="If true, clear all existing cart items first (ONLY use when switching restaurants).",
    )
    remove_dish_id: str | None = Field(
        default=None,
        description="Optional dish_id already in the cart to swap out while preserving all other cart items and quantities.",
    )


class ViewCartArgs(BaseModel):
    pass


class PreviewOrderArgs(BaseModel):
    max_total: int | None = Field(default=None, ge=1, description="Optional hard price cap in rupees.")


class PlaceOrderArgs(BaseModel):
    confirmation_id: str = Field(description="Single-use confirmation_id from preview_order or needs_reconfirmation.")


class TrackOrderArgs(BaseModel):
    order_id: str = Field(description="Order ID to track.")


class CancelOrderArgs(BaseModel):
    order_id: str = Field(description="Order ID to cancel.")
    reason: str = Field(default="", description="Optional cancellation reason.")


def _parse_mcp_result(result: Any) -> tuple[bool, dict[str, Any]]:
    """Convert an MCP CallToolResult into (is_error, json_dict)."""
    if result.is_error:
        raw = result.content[0].text if result.content else "Tool error"
        idx = raw.find("{")
        if idx != -1:
            try:
                return True, json.loads(raw[idx:])
            except json.JSONDecodeError:
                pass
        return True, {"error": {"code": "TOOL_ERROR", "message": raw}}
    if result.structured_content is not None:
        return False, result.structured_content
    raw = result.content[0].text if result.content else "{}"
    return False, json.loads(raw)


@asynccontextmanager
async def open_mcp_tools(
    *,
    fastapi_app: Any,
    user_token: str,
    session_state: GenieSessionState,
    current_user_text: str,
    event_queue: asyncio.Queue[dict[str, Any]] | None = None,
    mcp_internal_url: str | None = None,
) -> AsyncIterator[list[StructuredTool]]:
    """Open a real MCP Streamable HTTP session to /mcp and yield the 8 gated LangChain tools."""
    headers = {"Authorization": f"Bearer {user_token}"}
    if mcp_internal_url:
        http_client = create_mcp_http_client(headers=headers)
        url = mcp_internal_url
    else:
        http_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fastapi_app),
            base_url="http://localhost",
            headers=headers,
            timeout=30.0,
        )
        url = "http://localhost/mcp"

    async def _emit(event: dict[str, Any]) -> None:
        if event_queue is not None:
            await event_queue.put(event)

    async with http_client:
        async with streamable_http_client(url, http_client=http_client) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as mcp_sess:
                await mcp_sess.initialize()
                seen_queries: set[str] = set()
                empty_search_count = 0

                async def _call_mcp(name: str, args: dict[str, Any]) -> str:
                    nonlocal empty_search_count
                    clean_args = {k: v for k, v in args.items() if v is not None}
                    t0 = time.perf_counter()
                    await _emit({"type": "tool_start", "tool": name, "args": clean_args})

                    # Server-side loop guard: block repeated identical searches/menu calls in the same turn,
                    # and stop search loops once multiple searches returned 0 matches.
                    if name in ("search_restaurants", "get_menu"):
                        sig = json.dumps({"tool": name, "args": clean_args}, sort_keys=True)
                        if sig in seen_queries:
                            payload = {
                                "error": {
                                    "code": "DUPLICATE_SEARCH",
                                    "message": (
                                        "You already ran this exact search in this turn. "
                                        "Stop repeating searches — use the results you have or tell the user nothing matched."
                                    ),
                                }
                            }
                            await _emit(
                                {
                                    "type": "tool_end",
                                    "tool": name,
                                    "is_error": True,
                                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                                    "result": payload,
                                }
                            )
                            return json.dumps(payload)
                        if name == "search_restaurants" and empty_search_count >= 2:
                            payload = {
                                "error": {
                                    "code": "NO_MATCHES_STOP",
                                    "message": (
                                        "Multiple searches returned 0 matches in this city. Stop searching now, "
                                        "explain clearly that the requested item is unavailable in their city, and "
                                        "do not guess or substitute silently."
                                    ),
                                }
                            }
                            await _emit(
                                {
                                    "type": "tool_end",
                                    "tool": name,
                                    "is_error": True,
                                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                                    "result": payload,
                                }
                            )
                            return json.dumps(payload)
                        seen_queries.add(sig)

                    # Server-side gate: enforce user's stated max_total on preview_order.
                    if name == "preview_order":
                        eff = effective_max_total(session_state, clean_args.get("max_total"))
                        if eff is not None:
                            clean_args["max_total"] = eff

                    # Server-side gate: place_order requires fresh pure 'yes' after preview / reconfirmation.
                    if name == "place_order":
                        refusal = check_place_order_gate(
                            session_state,
                            current_user_text,
                            str(clean_args.get("confirmation_id", "")),
                        )
                        if refusal is not None:
                            payload = {"error": {"code": "CONFIRMATION_REQUIRED", "message": refusal}}
                            await _emit(
                                {
                                    "type": "tool_end",
                                    "tool": name,
                                    "is_error": True,
                                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                                    "result": payload,
                                }
                            )
                            return json.dumps(payload)

                    res = await mcp_sess.call_tool(name, clean_args)
                    is_err, payload = _parse_mcp_result(res)
                    if not is_err and name == "search_restaurants" and payload.get("count", 0) == 0:
                        empty_search_count += 1

                    # Update server-side confirmation state machine from MCP outcomes.
                    if not is_err:
                        if name == "add_to_cart":
                            session_state.on_cart_mutated()
                        elif name == "preview_order" and "confirmation_id" in payload:
                            session_state.on_preview_created(payload["confirmation_id"])
                        elif name == "place_order":
                            if payload.get("status") == "needs_reconfirmation" and payload.get("confirmation_id"):
                                session_state.on_needs_reconfirmation(payload["confirmation_id"])
                            elif payload.get("status") == "placed":
                                session_state.on_order_placed()

                    await _emit(
                        {
                            "type": "tool_end",
                            "tool": name,
                            "is_error": is_err,
                            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                            "result": payload,
                        }
                    )
                    return json.dumps(payload)

                def _make_tool(name: str, description: str, schema: type[BaseModel]) -> StructuredTool:
                    async def _fn(**kwargs: Any) -> str:
                        return await _call_mcp(name, kwargs)

                    return StructuredTool.from_function(
                        coroutine=_fn,
                        name=name,
                        description=description,
                        args_schema=schema,
                    )

                tools = [
                    _make_tool(
                        "search_restaurants",
                        "Search open restaurants in the user's city with optional cuisine, query, veg/diet, "
                        "max_price, min_rating, max_eta_minutes, min_spice, max_spice filters.",
                        SearchRestaurantsArgs,
                    ),
                    _make_tool(
                        "get_menu",
                        "Get a restaurant's menu by restaurant_id (e.g. 'R001') with prices, spice levels, "
                        "allergens, ETA, and per-user allowed_for_user flags.",
                        GetMenuArgs,
                    ),
                    _make_tool(
                        "add_to_cart",
                        "Add `quantity` MORE of a dish to the cart (ADDITIVE: if 1 is already in cart and user says "
                        "'make it two', pass quantity=1 — NOT 2 — or pass remove_dish_id=<same_dish_id>, quantity=2). "
                        "To swap one dish while keeping other cart items intact, pass remove_dish_id=<old_dish_id>.",
                        AddToCartArgs,
                    ),
                    _make_tool("view_cart", "View the user's current cart, items, total, and ETA.", ViewCartArgs),
                    _make_tool(
                        "preview_order",
                        "Validate the cart and generate a confirmation_id and full order preview. "
                        "Always show this preview to the user and ask for 'yes' before calling place_order.",
                        PreviewOrderArgs,
                    ),
                    _make_tool(
                        "place_order",
                        "Place the order using the confirmation_id from preview_order (ONLY after user says 'yes'). "
                        "If it returns status='needs_reconfirmation', ask the user to confirm again before calling "
                        "place_order with the new confirmation_id.",
                        PlaceOrderArgs,
                    ),
                    _make_tool("track_order", "Track an order's live status and ETA by order_id.", TrackOrderArgs),
                    _make_tool("cancel_order", "Cancel an order before OUT_FOR_DELIVERY by order_id.", CancelOrderArgs),
                ]
                yield tools
