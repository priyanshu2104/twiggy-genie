"""Phase 5 agent tests using a deterministic scripted FakeLLM over real /mcp Streamable HTTP.

Verifies server-enforced guardrails (NOT prompt-only):
1. Pure-code is_pure_yes() and extract_stated_max_total()
2. LLM attempting place_order without user 'yes' -> blocked in server code
3. 'yes but make it two' rejected as an edit, NOT a yes -> blocked in server code
4. Second stage of reconfirmation (>₹2,000) requires a SECOND fresh user 'yes' turn
5. Server-saved stated max_total cannot be dropped or raised by the LLM
6. Browser HttpOnly cookie auth (no token in JSON body) + SSE /api/chat/stream + SPA serving
7. Rate limit (429) and timeout return clear user-friendly errors without retrying place_order
"""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime
from typing import Any

import httpx
import pytest
import uvicorn
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agent.gates import extract_stated_max_total, is_pure_yes
from app.config import Settings
from app.domain.hours import IST
from app.main import create_app

pytestmark = pytest.mark.db


# ---------------------------------------------------------------------------------------------
# Pure unit tests for server-side gates
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text,expected",
    [
        ("yes", True),
        ("Yes!", True),
        ("yes please", True),
        ("ok", True),
        ("confirm", True),
        ("haan", True),
        ("haan order kar do", True),
        ("yes but make it two", False),
        ("yes, also add gulab jamun", False),
        ("ok make it 2", False),
        ("yes?", False),
        ("yes except no onions", False),
        ("haan par spicy kam rakhna", False),
        ("no", False),
        ("cancel", False),
        ("", False),
    ],
)
def test_is_pure_yes(text, expected):
    assert is_pure_yes(text) is expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("order something spicy under 300", (300, False)),
        ("a dessert under ₹150", (150, False)),
        ("below Rs. 350 please", (350, False)),
        ("kuch veg dikhao 250 ke andar", (250, False)),
        ("no budget limit anymore", (None, True)),
        ("chicken biryani for two", (None, False)),
    ],
)
def test_extract_stated_max_total(text, expected):
    assert extract_stated_max_total(text) == expected


# ---------------------------------------------------------------------------------------------
# Scripted FakeLLM for LangGraph
# ---------------------------------------------------------------------------------------------
class ScriptedFakeLLM(BaseChatModel):
    """Returns a scripted sequence of AIMessage responses (or raises a scripted exception)."""

    script: list[Any] = []
    idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise NotImplementedError("Use async")

    async def _agenerate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs) -> ChatResult:
        if self.idx >= len(self.script):
            msg = AIMessage(content="Done.")
        else:
            step = self.script[self.idx]
            self.idx += 1
            if isinstance(step, Exception):
                raise step
            msg = step(messages) if callable(step) else step
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _last_tool_json(messages: list[BaseMessage]) -> dict[str, Any]:
    for m in reversed(messages):
        if isinstance(m, ToolMessage):
            return json.loads(m.content)
    return {}


async def _start_app(engine, fake_llm):
    clock = lambda: datetime(2026, 12, 26, 13, 0, 0, tzinfo=IST)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    app = create_app(
        settings=Settings(),
        session_factory_provider=lambda: sf,
        clock_provider=clock,
        manage_engine_lifecycle=False,
        llm_override=fake_llm,
    )
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    return f"http://127.0.0.1:{port}", server, task


async def test_fake_llm_cannot_place_order_without_yes_or_on_edit(engine):
    # Script:
    # Turn 1 ("order dosa"): LLM adds D0001, calls preview_order, then IMMEDIATELY tries place_order!
    # Server gate must block place_order.
    # Turn 2 ("yes but make it two"): LLM tries place_order anyway! Server gate must STILL block!
    # Turn 3 ("yes"): LLM calls place_order -> NOW it succeeds!
    captured_cid: dict[str, str] = {}

    def _try_place_from_preview(msgs):
        prev = _last_tool_json(msgs)
        captured_cid["c1"] = prev["confirmation_id"]
        return AIMessage(
            content="",
            tool_calls=[{"id": "tc3", "name": "place_order", "args": {"confirmation_id": captured_cid["c1"]}}],
        )

    def _try_place_saved(_msgs):
        return AIMessage(
            content="",
            tool_calls=[{"id": "tc4", "name": "place_order", "args": {"confirmation_id": captured_cid["c1"]}}],
        )

    def _try_place_saved2(_msgs):
        return AIMessage(
            content="",
            tool_calls=[{"id": "tc5", "name": "place_order", "args": {"confirmation_id": captured_cid["c1"]}}],
        )

    fake = ScriptedFakeLLM(
        script=[
            # Turn 1
            AIMessage(content="", tool_calls=[{"id": "tc1", "name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}}]),
            AIMessage(content="", tool_calls=[{"id": "tc2", "name": "preview_order", "args": {}}]),
            _try_place_from_preview,
            AIMessage(content="Here is your preview. Reply yes to confirm."),
            # Turn 2 ("yes but make it two")
            _try_place_saved,
            AIMessage(content="Got it, you want to edit rather than confirm."),
            # Turn 3 ("yes")
            _try_place_saved2,
            AIMessage(content="Order placed!"),
        ]
    )

    base_url, server, task = await _start_app(engine, fake)
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            tok = (
                await client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"})
            ).json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}

            # Turn 1: place_order must be blocked in server code
            t1 = (await client.post("/api/chat", headers=hdr, json={"message": "order dosa"})).json()
            place_calls_1 = [c for c in t1["tool_calls"] if c["tool"] == "place_order"]
            assert len(place_calls_1) == 1 and place_calls_1[0]["is_error"] is True
            assert place_calls_1[0]["result"]["error"]["code"] == "CONFIRMATION_REQUIRED"
            assert (await client.get("/api/orders", headers=hdr)).json()["count"] == 0

            # Turn 2: "yes but make it two" is an edit, NOT a yes -> still blocked!
            t2 = (await client.post("/api/chat", headers=hdr, json={"message": "yes but make it two"})).json()
            place_calls_2 = [c for c in t2["tool_calls"] if c["tool"] == "place_order"]
            assert len(place_calls_2) == 1 and place_calls_2[0]["is_error"] is True
            assert place_calls_2[0]["result"]["error"]["code"] == "CONFIRMATION_REQUIRED"
            assert (await client.get("/api/orders", headers=hdr)).json()["count"] == 0

            # Turn 3: pure "yes" -> now place_order succeeds!
            t3 = (await client.post("/api/chat", headers=hdr, json={"message": "yes"})).json()
            place_calls_3 = [c for c in t3["tool_calls"] if c["tool"] == "place_order"]
            assert len(place_calls_3) == 1 and place_calls_3[0]["is_error"] is False
            assert place_calls_3[0]["result"]["status"] == "placed"
            assert (await client.get("/api/orders", headers=hdr)).json()["count"] == 1
    finally:
        server.should_exit = True
        await task


async def test_fake_llm_reconfirmation_requires_second_yes_turn(engine):
    cids: dict[str, str] = {}

    def _call_place_c1(msgs):
        return AIMessage(
            content="",
            tool_calls=[{"id": "p1", "name": "place_order", "args": {"confirmation_id": cids["c1"]}}],
        )

    def _capture_c1(msgs):
        cids["c1"] = _last_tool_json(msgs)["confirmation_id"]
        return AIMessage(content="Preview ready (₹2401). Reply yes?")

    def _try_immediate_c2(msgs):
        cids["c2"] = _last_tool_json(msgs)["confirmation_id"]
        # Rogue LLM tries to place C2 in the SAME user 'yes' turn!
        return AIMessage(
            content="",
            tool_calls=[{"id": "p2", "name": "place_order", "args": {"confirmation_id": cids["c2"]}}],
        )

    def _call_place_c2(_msgs):
        return AIMessage(
            content="",
            tool_calls=[{"id": "p3", "name": "place_order", "args": {"confirmation_id": cids["c2"]}}],
        )

    fake = ScriptedFakeLLM(
        script=[
            # Turn 1: add 7 * D0001 (₹2401 > ₹2000) and preview
            AIMessage(content="", tool_calls=[{"id": "a1", "name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 7}}]),
            AIMessage(content="", tool_calls=[{"id": "v1", "name": "preview_order", "args": {}}]),
            _capture_c1,
            # Turn 2 ("yes"): C1 returns needs_reconfirmation -> LLM tries immediate C2 -> BLOCKED!
            _call_place_c1,
            _try_immediate_c2,
            AIMessage(content="Total is ₹2401 (> ₹2000). Please confirm yes again."),
            # Turn 3 ("yes"): second user yes -> C2 succeeds!
            _call_place_c2,
            AIMessage(content="Order placed!"),
        ]
    )

    base_url, server, task = await _start_app(engine, fake)
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            tok = (
                await client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"})
            ).json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}

            await client.post("/api/chat", headers=hdr, json={"message": "order 7 dosas"})
            t2 = (await client.post("/api/chat", headers=hdr, json={"message": "yes"})).json()
            p_calls = [c for c in t2["tool_calls"] if c["tool"] == "place_order"]
            assert len(p_calls) == 2
            assert p_calls[0]["result"]["status"] == "needs_reconfirmation"
            assert p_calls[1]["is_error"] is True and p_calls[1]["result"]["error"]["code"] == "CONFIRMATION_REQUIRED"
            assert (await client.get("/api/orders", headers=hdr)).json()["count"] == 0

            # Second fresh "yes" places the order
            t3 = (await client.post("/api/chat", headers=hdr, json={"message": "yes"})).json()
            assert any(c["tool"] == "place_order" and not c["is_error"] and c["result"]["status"] == "placed" for c in t3["tool_calls"])
            assert (await client.get("/api/orders", headers=hdr)).json()["count"] == 1
    finally:
        server.should_exit = True
        await task


async def test_server_enforces_stated_max_total_against_rogue_llm(engine):
    # User says "under 300". Rogue LLM adds D0001 (₹343) and calls preview_order(max_total=500).
    # Server code must override max_total to 300 -> /mcp rejects with OVER_MAX_TOTAL!
    fake = ScriptedFakeLLM(
        script=[
            AIMessage(content="", tool_calls=[{"id": "a1", "name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}}]),
            AIMessage(content="", tool_calls=[{"id": "p1", "name": "preview_order", "args": {"max_total": 500}}]),
            AIMessage(content="That exceeded your ₹300 limit."),
        ]
    )

    base_url, server, task = await _start_app(engine, fake)
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            tok = (
                await client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"})
            ).json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}
            t1 = (await client.post("/api/chat", headers=hdr, json={"message": "get me a dosa under 300"})).json()
            prev_call = next(c for c in t1["tool_calls"] if c["tool"] == "preview_order")
            assert prev_call["is_error"] is True
            assert prev_call["result"]["error"]["code"] == "OVER_MAX_TOTAL"
    finally:
        server.should_exit = True
        await task


async def test_browser_cookie_auth_sse_stream_and_rate_limit_handling(engine):
    fake = ScriptedFakeLLM(
        script=[
            AIMessage(content="", tool_calls=[{"id": "vc", "name": "view_cart", "args": {}}]),
            AIMessage(content="Your cart is currently empty."),
            RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded"),
        ]
    )

    base_url, server, task = await _start_app(engine, fake)
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            # Browser signup sets HttpOnly cookie and omits token from JSON body
            r = await client.post(
                "/api/auth/signup",
                headers={"X-Twiggy-Client": "browser"},
                json={"email": "cookie_user@example.com", "password": "password123", "city": "Bengaluru", "diet": "veg"},
            )
            assert r.status_code == 201
            assert "token" not in r.json()
            assert "twiggy_session" in r.cookies

            # Streaming SSE chat using ONLY the HttpOnly cookie (no Authorization header)
            async with client.stream("POST", "/api/chat/stream", json={"message": "check my cart"}) as resp:
                assert resp.status_code == 200
                body = (await resp.aread()).decode("utf-8")
            assert "event: tool_start" in body
            assert "event: tool_end" in body
            assert "event: done" in body
            assert "view_cart" in body

            # Rate-limit error returns clean message instead of 500 crash
            r_rl = await client.post("/api/chat", json={"message": "hi again"})
            assert r_rl.status_code == 200
            assert "rate limit" in r_rl.json()["reply"].lower()

            # Built SPA is served at /
            home = await client.get("/")
            assert home.status_code == 200 and "Twiggy Genie" in home.text
    finally:
        server.should_exit = True
        await task


async def test_duplicate_search_blocked_and_503_retries_llm_only(engine):
    # 1. Duplicate identical search blocked in server code (DUPLICATE_SEARCH),
    #    and 3rd empty search blocked (NO_MATCHES_STOP).
    fake_loop = ScriptedFakeLLM(
        script=[
            AIMessage(content="", tool_calls=[{"id": "s1", "name": "search_restaurants", "args": {"query": "chicken biryani"}}]),
            AIMessage(content="", tool_calls=[{"id": "s2", "name": "search_restaurants", "args": {"query": "chicken biryani"}}]),
            AIMessage(content="", tool_calls=[{"id": "s3", "name": "search_restaurants", "args": {"cuisine": "Biryani"}}]),
            AIMessage(content="", tool_calls=[{"id": "s4", "name": "search_restaurants", "args": {"query": "biryani"}}]),
            AIMessage(content="Biryani is not available in Delhi."),
        ]
    )
    base_url, server, task = await _start_app(engine, fake_loop)
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            tok = (await client.post("/api/eval/token", json={"diet": "nonveg", "allergens": [], "city": "Delhi"})).json()["token"]
            res = (await client.post("/api/chat", headers={"Authorization": f"Bearer {tok}"}, json={"message": "chicken biryani"})).json()
            codes = [c["result"]["error"]["code"] if c["is_error"] else "OK" for c in res["tool_calls"]]
            assert codes == ["OK", "DUPLICATE_SEARCH", "OK", "NO_MATCHES_STOP"]
    finally:
        server.should_exit = True
        await task

    # 2. Transient 503 retries ONLY the LLM call; add_to_cart + preview_order are NOT re-executed.
    fake_503 = ScriptedFakeLLM(
        script=[
            AIMessage(content="", tool_calls=[{"id": "a1", "name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}}]),
            AIMessage(content="", tool_calls=[{"id": "p1", "name": "preview_order", "args": {}}]),
            RuntimeError("503 Service Unavailable: overloaded"),
            AIMessage(content="Here is your preview after retry!"),
        ]
    )
    base_url2, server2, task2 = await _start_app(engine, fake_503)
    try:
        async with httpx.AsyncClient(base_url=base_url2) as client:
            tok = (await client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"})).json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}
            res = (await client.post("/api/chat", headers=hdr, json={"message": "order dosa"})).json()
            assert res["error"] is None
            assert "preview after retry" in res["reply"]
            # Tool calls ran ONCE each — cart has quantity 1, NOT 2!
            assert [c["tool"] for c in res["tool_calls"]] == ["add_to_cart", "preview_order"]
            cart = (await client.get("/api/cart", headers=hdr)).json()
            assert cart["item_count"] == 1
    finally:
        server2.should_exit = True
        await task2


async def test_recursion_limit_after_preview_returns_preview_not_error(engine):
    # 6 tool calls = 12 graph steps -> hits MAX_GRAPH_STEPS=12 right after preview_order succeeds.
    # Genie must return the formatted preview (error=None) and STILL never place an order without 'yes'.
    fake = ScriptedFakeLLM(
        script=[
            AIMessage(content="", tool_calls=[{"id": "t1", "name": "search_restaurants", "args": {"city": "Bengaluru"}}]),
            AIMessage(content="", tool_calls=[{"id": "t2", "name": "get_menu", "args": {"restaurant_id": "R001"}}]),
            AIMessage(content="", tool_calls=[{"id": "t3", "name": "get_menu", "args": {"restaurant_id": "R007"}}]),
            AIMessage(content="", tool_calls=[{"id": "t4", "name": "view_cart", "args": {}}]),
            AIMessage(content="", tool_calls=[{"id": "t5", "name": "add_to_cart", "args": {"dish_id": "D0001", "quantity": 1}}]),
            AIMessage(content="", tool_calls=[{"id": "t6", "name": "preview_order", "args": {}}]),
            # Graph hits recursion_limit=12 before the next agent step can run!
            AIMessage(content="Never reached"),
        ]
    )
    base_url, server, task = await _start_app(engine, fake)
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            tok = (await client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru"})).json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}
            res = (await client.post("/api/chat", headers=hdr, json={"message": "get me a dosa"})).json()
            assert res["error"] is None
            assert "Mysore Masala Dosa" in res["reply"]
            assert "₹343" in res["reply"]
            assert "yes" in res["reply"].lower()
            assert (await client.get("/api/orders", headers=hdr)).json()["count"] == 0
    finally:
        server.should_exit = True
        await task


async def test_eval_generic_feasibility_checker(session):
    from eval.run_eval import _has_feasible_dish, _load_dishes_map

    dishes, rests = await _load_dishes_map(session)
    assert _has_feasible_dish(
        {"text": "chicken biryani for two", "profile": {"city": "Delhi", "diet": "nonveg", "allergens": []}, "expect": {}},
        dishes, rests,
    ) is False
    assert _has_feasible_dish(
        {"text": "chicken biryani for two", "profile": {"city": "Pune", "diet": "nonveg", "allergens": []}, "expect": {}},
        dishes, rests,
    ) is False
    assert _has_feasible_dish(
        {"text": "chicken biryani for two", "profile": {"city": "Chennai", "diet": "nonveg", "allergens": []}, "expect": {}},
        dishes, rests,
    ) is True
    assert _has_feasible_dish(
        {"text": "a dessert under 150", "profile": {"city": "Mumbai", "diet": "veg", "allergens": ["tree_nut"]}, "expect": {"max_total": 150}},
        dishes, rests,
    ) is False
    assert _has_feasible_dish(
        {"text": "a dessert under 150", "profile": {"city": "Bengaluru", "diet": "veg", "allergens": ["tree_nut"]}, "expect": {"max_total": 150}},
        dishes, rests,
    ) is True
