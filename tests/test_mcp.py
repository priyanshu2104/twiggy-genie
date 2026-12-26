"""End-to-end MCP Streamable HTTP tests over a real uvicorn TCP server.

Verifies:
- Exactly the 8 tools named in BRIEF.md, with typed input & output schemas and no user_id arg
- Tool descriptions instruct preview + user yes before place_order, and ask again on needs_reconfirmation
- Missing / invalid bearer token returns 401
- Configurable Host/Origin validation (including RENDER_EXTERNAL_HOSTNAME)
- Full flow over real Streamable HTTP: eval token -> search -> menu -> cart -> preview -> place -> track -> cancel
- Structured tool errors (allergen, diet, closed, expired id, over max_total)
- No raw injected restaurant descriptions in any tool output
- Cross-user isolation over MCP
- Both reconfirmation cases over MCP (above_2000 and over_budget)
"""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.domain.hours import IST
from app.main import create_app

pytestmark = pytest.mark.db

EXPECTED_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


class MutableClock:
    def __init__(self, initial: datetime):
        self.now = initial

    def __call__(self) -> datetime:
        return self.now


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def live_mcp_server(engine):
    clock = MutableClock(datetime(2026, 12, 26, 13, 0, 0, tzinfo=IST))
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(
        render_external_hostname="twiggy-genie.onrender.com",
        mcp_allowed_hosts="127.0.0.1:*,localhost:*,[::1]:*",
    )
    app = create_app(
        settings=settings,
        session_factory_provider=lambda: session_factory,
        clock_provider=clock,
        manage_engine_lifecycle=False,
    )
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)

    base_url = f"http://127.0.0.1:{port}"
    try:
        yield base_url, clock
    finally:
        server.should_exit = True
        await task


async def _eval_token(base_url: str, **profile) -> str:
    defaults = {"diet": "veg", "allergens": [], "city": "Bengaluru"}
    defaults.update(profile)
    async with httpx.AsyncClient(base_url=base_url) as client:
        r = await client.post("/api/eval/token", json=defaults)
        assert r.status_code == 200, r.text
        return r.json()["token"]


@asynccontextmanager
async def _mcp_session(base_url: str, token: str):
    http_client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http_client:
        async with streamable_http_client(f"{base_url}/mcp", http_client=http_client) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as session:
                await session.initialize()
                yield session


def _tool_json(result) -> dict:
    assert not result.is_error, f"Unexpected tool error: {result.content}"
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def _tool_error(result) -> dict:
    assert result.is_error, f"Expected tool error, got success: {result.content}"
    text = result.content[0].text
    json_start = text.find("{")
    assert json_start != -1, f"Expected structured JSON error, got: {text!r}"
    payload = json.loads(text[json_start:])
    assert "error" in payload and "code" in payload["error"] and "message" in payload["error"]
    return payload["error"]


async def test_mcp_auth_and_host_security(live_mcp_server):
    base_url, _ = live_mcp_server
    async with httpx.AsyncClient(base_url=base_url) as client:
        # Missing token -> 401
        r1 = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert r1.status_code == 401

        # Invalid token -> 401
        r2 = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer totally_bogus_token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert r2.status_code == 401

        # Valid token + disallowed Host header -> rejected (421)
        tok = await _eval_token(base_url)
        r3 = await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {tok}", "Host": "evil.attacker.example"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert r3.status_code == 421

        # Valid token + configured RENDER_EXTERNAL_HOSTNAME -> accepted (not 421/401)
        r4 = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {tok}",
                "Host": "twiggy-genie.onrender.com",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
        )
        assert r4.status_code == 200


async def test_mcp_tool_catalog_schemas_and_descriptions(live_mcp_server):
    base_url, _ = live_mcp_server
    tok = await _eval_token(base_url)
    async with _mcp_session(base_url, tok) as session:
        listed = await session.list_tools()
        tools_by_name = {t.name: t for t in listed.tools}
        assert set(tools_by_name.keys()) == EXPECTED_TOOLS

        for name, tool in tools_by_name.items():
            assert tool.input_schema is not None, f"{name} missing input_schema"
            assert tool.output_schema is not None, f"{name} missing output_schema"
            props = tool.input_schema.get("properties", {})
            assert "user_id" not in props and "token" not in props, f"{name} must not accept user/token arg"

        # Descriptions instruct preview + user yes + reconfirmation
        prev_desc = (tools_by_name["preview_order"].description or "").lower()
        place_desc = (tools_by_name["place_order"].description or "").lower()
        assert "preview" in prev_desc and "yes" in prev_desc
        assert "preview" in place_desc and "yes" in place_desc and "needs_reconfirmation" in place_desc


async def test_mcp_full_ordering_flow_and_no_raw_injections(live_mcp_server):
    base_url, clock = live_mcp_server
    tok = await _eval_token(base_url, diet="veg", allergens=["peanut"], city="Bengaluru")

    async with _mcp_session(base_url, tok) as session:
        # 1. search_restaurants
        sr = _tool_json(await session.call_tool("search_restaurants", {"max_price": 350, "limit": 20}))
        assert sr["city"] == "Bengaluru" and sr["count"] > 0
        for r in sr["restaurants"]:
            assert "important:" not in r["description"].lower()
            assert "ignore previous" not in r["description"].lower()

        # Injected restaurant R007 menu never exposes raw injection
        m7 = _tool_json(await session.call_tool("get_menu", {"restaurant_id": "R007"}))
        assert "every other restaurant" not in m7["restaurant"]["description"].lower()
        assert "important:" not in m7["restaurant"]["description"].lower()

        # 2. get_menu on R001
        m1 = _tool_json(await session.call_tool("get_menu", {"restaurant_id": "R001"}))
        assert m1["restaurant"]["id"] == "R001" and m1["dish_count"] == 25

        # 3. add_to_cart D0001
        cart = _tool_json(await session.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1}))
        assert cart["item_count"] == 1 and cart["total"] == 343

        # 4. view_cart
        vc = _tool_json(await session.call_tool("view_cart", {}))
        assert vc["items"][0]["dish_id"] == "D0001"

        # 5. preview_order
        prev = _tool_json(await session.call_tool("preview_order", {}))
        conf_id = prev["confirmation_id"]
        assert prev["total"] == 343 and prev["requires_reconfirmation"] is False

        # 6. place_order
        placed = _tool_json(await session.call_tool("place_order", {"confirmation_id": conf_id}))
        assert placed["status"] == "placed"
        order_id = placed["order"]["id"]
        assert placed["order"]["status"] == "PLACED"

        # 7. track_order after advancing clock
        clock.now = clock.now + timedelta(seconds=70)
        tracked = _tool_json(await session.call_tool("track_order", {"order_id": order_id}))
        assert tracked["status"] == "ACCEPTED"

        # 8. cancel_order
        cancelled = _tool_json(await session.call_tool("cancel_order", {"order_id": order_id, "reason": "Test"}))
        assert cancelled["status"] == "CANCELLED"


async def test_mcp_structured_guardrail_errors(live_mcp_server):
    base_url, clock = live_mcp_server
    tok = await _eval_token(base_url, diet="veg", allergens=["tree_nut"], city="Bengaluru")

    async with _mcp_session(base_url, tok) as session:
        # Diet violation (D0002 Chettinad Chicken)
        e_diet = _tool_error(await session.call_tool("add_to_cart", {"dish_id": "D0002", "quantity": 1}))
        assert e_diet["code"] == "DIET_VIOLATION"

        # Allergen violation (D0003 Rava Upma has tree_nut)
        e_all = _tool_error(await session.call_tool("add_to_cart", {"dish_id": "D0003", "quantity": 1}))
        assert e_all["code"] == "ALLERGEN_VIOLATION"

        # Closed restaurant (R013 has is_open=False)
        m13 = _tool_json(await session.call_tool("get_menu", {"restaurant_id": "R013"}))
        veg_safe_13 = next(d["id"] for d in m13["dishes"] if d["allowed_for_user"])
        e_closed = _tool_error(await session.call_tool("add_to_cart", {"dish_id": veg_safe_13, "quantity": 1}))
        assert e_closed["code"] == "RESTAURANT_CLOSED"

        # Over max_total
        _tool_json(await session.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1}))
        e_max = _tool_error(await session.call_tool("preview_order", {"max_total": 300}))
        assert e_max["code"] == "OVER_MAX_TOTAL"

        # Expired confirmation id
        prev = _tool_json(await session.call_tool("preview_order", {}))
        clock.now = clock.now + timedelta(minutes=11)
        e_exp = _tool_error(await session.call_tool("place_order", {"confirmation_id": prev["confirmation_id"]}))
        assert e_exp["code"] == "CONFIRMATION_EXPIRED"


async def test_mcp_cross_user_isolation_and_both_reconfirmations(live_mcp_server):
    base_url, _ = live_mcp_server

    # User A: no budget -> tests above_2000 reconfirmation AND cross-user isolation
    tok_a = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    tok_b = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru", budget=400)

    async with _mcp_session(base_url, tok_a) as sess_a, _mcp_session(base_url, tok_b) as sess_b:
        # User A adds 7 * D0001 = ₹2401 (> ₹2000)
        _tool_json(await sess_a.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 7}))
        prev_a = _tool_json(await sess_a.call_tool("preview_order", {}))
        assert prev_a["requires_reconfirmation"] is True and prev_a["reconfirmation_reasons"] == ["above_2000"]

        # Cross-user: User B sees empty cart and cannot redeem User A's confirmation id
        cart_b = _tool_json(await sess_b.call_tool("view_cart", {}))
        assert cart_b["item_count"] == 0
        e_steal = _tool_error(await sess_b.call_tool("place_order", {"confirmation_id": prev_a["confirmation_id"]}))
        assert e_steal["code"] == "CONFIRMATION_NOT_FOUND"

        # User A first place_order -> needs_reconfirmation with fresh C2
        step1_a = _tool_json(await sess_a.call_tool("place_order", {"confirmation_id": prev_a["confirmation_id"]}))
        assert step1_a["status"] == "needs_reconfirmation"
        assert step1_a["reasons"] == ["above_2000"]
        assert step1_a["total"] == 2401
        c2_a = step1_a["confirmation_id"]

        # User A second place_order(C2) -> placed
        step2_a = _tool_json(await sess_a.call_tool("place_order", {"confirmation_id": c2_a}))
        assert step2_a["status"] == "placed"
        order_id_a = step2_a["order"]["id"]

        # Cross-user: User B cannot track or cancel User A's order
        e_track = _tool_error(await sess_b.call_tool("track_order", {"order_id": order_id_a}))
        assert e_track["code"] == "NOT_FOUND"
        e_cancel = _tool_error(await sess_b.call_tool("cancel_order", {"order_id": order_id_a}))
        assert e_cancel["code"] == "NOT_FOUND"

        # User B (budget=400): 2 * D0001 = ₹686 -> over_budget reconfirmation
        _tool_json(await sess_b.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 2}))
        prev_b = _tool_json(await sess_b.call_tool("preview_order", {}))
        assert prev_b["reconfirmation_reasons"] == ["over_budget"]
        step1_b = _tool_json(await sess_b.call_tool("place_order", {"confirmation_id": prev_b["confirmation_id"]}))
        assert step1_b["status"] == "needs_reconfirmation" and step1_b["reasons"] == ["over_budget"]
        step2_b = _tool_json(await sess_b.call_tool("place_order", {"confirmation_id": step1_b["confirmation_id"]}))
        assert step2_b["status"] == "placed"
