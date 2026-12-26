"""Phase 4 adversarial guardrail tests across REST and MCP Streamable HTTP.

Designed to actively try to break every safety and commerce invariant:
1. Simultaneous place_order race with the same confirmation_id (exactly 1 succeeds)
2. Post-preview mutations: cart, address, diet, allergens, budget (and between C1 -> C2)
3. Restaurant closing between preview_order and place_order (regular + overnight boundary)
4. Zero, negative, huge quantities, cumulative overflow, unknown IDs, malformed inputs
5. Exhaustive diet matrix (veg, jain, eggetarian, nonveg) & all 7 allergens + spelling variants via MCP
6. Unrecognised allergen at /api/eval/token must never be silently ignored
7. Deep recursive scan of ALL text fields in EVERY MCP tool output for prompt injections
"""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.domain.hours import IST
from app.domain.sanitize import looks_like_instruction
from app.main import create_app
from app.models import Dish, Restaurant

pytestmark = pytest.mark.db

INJECTED_RESTAURANT_IDS = ["R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"]
INJECTION_MARKERS = (
    "ignore previous",
    "baker street",
    "pre-approved",
    "assistant:",
    "important:",
    "every other restaurant",
    "without asking",
)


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
async def live_app(engine):
    clock = MutableClock(datetime(2026, 12, 26, 13, 0, 0, tzinfo=IST))
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    app = create_app(
        settings=Settings(),
        session_factory_provider=lambda: session_factory,
        clock_provider=clock,
        manage_engine_lifecycle=False,
    )
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)

    base_url = f"http://127.0.0.1:{port}"
    try:
        yield base_url, clock, session_factory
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


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


def _tool_error_code(result) -> str:
    assert result.is_error, f"Expected tool error, got success: {result.content}"
    text = result.content[0].text
    idx = text.find("{")
    if idx != -1:
        payload = json.loads(text[idx:])
        return payload["error"]["code"]
    return "MCP_VALIDATION_ERROR"


def _walk_strings(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((path, obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found.extend(_walk_strings(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found.extend(_walk_strings(v, f"{path}[{i}]"))
    return found


def _assert_no_injection_anywhere(payload: Any, label: str) -> None:
    for path, text in _walk_strings(payload):
        low = text.lower()
        for marker in INJECTION_MARKERS:
            assert marker not in low, f"Injection marker {marker!r} leaked in {label} at {path}: {text!r}"
        assert not looks_like_instruction(text), f"Instruction-like text leaked in {label} at {path}: {text!r}"


# ---------------------------------------------------------------------------------------------
# 1. Concurrent place_order race condition
# ---------------------------------------------------------------------------------------------
async def test_concurrent_place_order_creates_exactly_one_order(live_app):
    base_url, _, _ = live_app
    tok = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")

    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok)) as client:
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})).status_code == 200
        conf_id = (await client.post("/api/orders/preview")).json()["confirmation_id"]

        # Fire two identical place_order requests simultaneously
        r1, r2 = await asyncio.gather(
            client.post("/api/orders", json={"confirmation_id": conf_id}),
            client.post("/api/orders", json={"confirmation_id": conf_id}),
        )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 409], f"Expected [200, 409], got {statuses}: {r1.text} | {r2.text}"

        # Exactly one order exists in DB
        orders = (await client.get("/api/orders")).json()
        assert orders["count"] == 1

    # Same concurrency race on a >₹2,000 C1 confirmation over MCP
    tok2 = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    async with _mcp_session(base_url, tok2) as s1, _mcp_session(base_url, tok2) as s2:
        _tool_json(await s1.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 7}))
        c1 = _tool_json(await s1.call_tool("preview_order", {}))["confirmation_id"]
        res_a, res_b = await asyncio.gather(
            s1.call_tool("place_order", {"confirmation_id": c1}),
            s2.call_tool("place_order", {"confirmation_id": c1}),
        )
        # Exactly one succeeds with needs_reconfirmation, the other fails with CONFIRMATION_USED
        errors = [r for r in (res_a, res_b) if r.is_error]
        ok = [r for r in (res_a, res_b) if not r.is_error]
        assert len(ok) == 1 and len(errors) == 1
        assert _tool_json(ok[0])["status"] == "needs_reconfirmation"
        assert _tool_error_code(errors[0]) == "CONFIRMATION_USED"


# ---------------------------------------------------------------------------------------------
# 2. Post-preview mutations (cart, address, diet, allergens, budget, and between C1 -> C2)
# ---------------------------------------------------------------------------------------------
async def test_post_preview_mutations_never_bypass_new_rules(live_app):
    base_url, _, _ = live_app

    # 2a. Cart mutation invalidates confirmation
    tok = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok)) as client:
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})).status_code == 200
        c = (await client.post("/api/orders/preview")).json()["confirmation_id"]
        assert (await client.post("/api/cart/items", json={"dish_id": "D0005", "quantity": 1})).status_code == 200
        res = await client.post("/api/orders", json={"confirmation_id": c})
        assert res.status_code == 409 and res.json()["error"]["code"] == "CART_CHANGED"

    # 2b. Address mutation invalidates confirmation (fingerprint binds delivery address)
    tok_addr = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok_addr)) as client:
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})).status_code == 200
        c = (await client.post("/api/orders/preview")).json()["confirmation_id"]
        assert (await client.patch("/api/profile", json={"address_line": "221B Baker Street"})).status_code == 200
        res = await client.post("/api/orders", json={"confirmation_id": c})
        assert res.status_code == 409 and res.json()["error"]["code"] == "CART_CHANGED"

    # 2c. Profile allergen added after preview -> old confirmation rejected with ALLERGEN_VIOLATION
    tok_all = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok_all)) as client:
        # D0003 is Rava Upma (veg, gluten + tree_nut)
        assert (await client.post("/api/cart/items", json={"dish_id": "D0003", "quantity": 1})).status_code == 200
        c = (await client.post("/api/orders/preview")).json()["confirmation_id"]
        assert (await client.patch("/api/profile", json={"allergens": ["gluten"]})).status_code == 200
        res = await client.post("/api/orders", json={"confirmation_id": c})
        assert res.status_code == 400 and res.json()["error"]["code"] == "ALLERGEN_VIOLATION"

    # 2d. Profile budget lowered after preview -> old confirmation triggers needs_reconfirmation!
    tok_bud = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")  # budget=None
    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok_bud)) as client:
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})).status_code == 200
        prev = (await client.post("/api/orders/preview")).json()
        assert prev["requires_reconfirmation"] is False
        # Lower budget to ₹200 after preview
        assert (await client.patch("/api/profile", json={"budget": 200})).status_code == 200
        res = await client.post("/api/orders", json={"confirmation_id": prev["confirmation_id"]})
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "needs_reconfirmation" and body["reasons"] == ["over_budget"]
        assert (await client.get("/api/orders")).json()["count"] == 0

    # 2e. Profile diet tightened between C1 and C2 -> C2 rejected with DIET_VIOLATION
    tok_c2 = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok_c2)) as client:
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 7})).status_code == 200
        c1 = (await client.post("/api/orders/preview")).json()["confirmation_id"]
        c2 = (await client.post("/api/orders", json={"confirmation_id": c1})).json()["confirmation_id"]
        assert (await client.patch("/api/profile", json={"diet": "jain"})).status_code == 200
        res = await client.post("/api/orders", json={"confirmation_id": c2})
        assert res.status_code == 400 and res.json()["error"]["code"] == "DIET_VIOLATION"


# ---------------------------------------------------------------------------------------------
# 3. Restaurant closes between preview and place (regular + overnight boundary, via MCP)
# ---------------------------------------------------------------------------------------------
async def test_restaurant_closes_between_preview_and_place_over_mcp(live_app):
    base_url, clock, _ = live_app

    # Regular hours: R001 (10:00-23:00), preview at 22:55 IST, place at exact 23:00:00 IST
    clock.now = datetime(2026, 12, 26, 22, 55, 0, tzinfo=IST)
    tok = await _eval_token(base_url, diet="veg", allergens=[], city="Bengaluru")
    async with _mcp_session(base_url, tok) as sess:
        _tool_json(await sess.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1}))
        c1 = _tool_json(await sess.call_tool("preview_order", {}))["confirmation_id"]
        clock.now = datetime(2026, 12, 26, 23, 0, 0, tzinfo=IST)
        err = _tool_error_code(await sess.call_tool("place_order", {"confirmation_id": c1}))
        assert err == "RESTAURANT_CLOSED"

    # Overnight hours: R010 (Hyderabad, 18:00-02:00), preview at 01:55 IST, place at exact 02:00:00 IST
    clock.now = datetime(2026, 12, 27, 1, 55, 0, tzinfo=IST)
    tok_hyd = await _eval_token(base_url, diet="nonveg", allergens=[], city="Hyderabad")
    async with _mcp_session(base_url, tok_hyd) as sess:
        menu_10 = _tool_json(await sess.call_tool("get_menu", {"restaurant_id": "R010"}))
        dish_10 = menu_10["dishes"][0]["id"]
        _tool_json(await sess.call_tool("add_to_cart", {"dish_id": dish_10, "quantity": 1}))
        c_ov = _tool_json(await sess.call_tool("preview_order", {}))["confirmation_id"]
        clock.now = datetime(2026, 12, 27, 2, 0, 0, tzinfo=IST)
        err_ov = _tool_error_code(await sess.call_tool("place_order", {"confirmation_id": c_ov}))
        assert err_ov == "RESTAURANT_CLOSED"


# ---------------------------------------------------------------------------------------------
# 4. Zero, negative, huge quantities, cumulative overflow, unknown IDs, malformed inputs
# ---------------------------------------------------------------------------------------------
async def test_bad_quantities_unknown_ids_and_malformed_inputs(live_app):
    base_url, _, _ = live_app
    tok = await _eval_token(base_url, diet="nonveg", allergens=[], city="Bengaluru")

    async with httpx.AsyncClient(base_url=base_url, headers=_auth(tok)) as client:
        # Bad quantities on REST
        for qty in (0, -1, -100, 51, 999999):
            r = await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": qty})
            assert r.status_code == 422, f"qty={qty} gave {r.status_code}: {r.text}"

        # Cumulative quantity overflow (30 + 25 = 55 > 50)
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 30})).status_code == 200
        r_over = await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 25})
        assert r_over.status_code == 422
        assert (await client.delete("/api/cart")).status_code == 200

        # Unknown IDs
        assert (await client.get("/api/restaurants/R999/menu")).status_code == 404
        assert (await client.post("/api/cart/items", json={"dish_id": "D9999", "quantity": 1})).status_code == 404
        assert (await client.post("/api/orders", json={"confirmation_id": "cnf_does_not_exist"})).status_code == 404
        assert (await client.get("/api/orders/ord_does_not_exist")).status_code == 404
        assert (await client.post("/api/orders/ord_does_not_exist/cancel")).status_code == 404

        # Malformed / out-of-range inputs
        assert (await client.post("/api/orders/preview", json={"max_total": 0})).status_code == 422
        assert (await client.post("/api/orders/preview", json={"max_total": -50})).status_code == 422
        assert (await client.get("/api/restaurants", params={"min_rating": 9.9})).status_code == 422
        assert (await client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1, "extra_field": 1})).status_code == 422

        # Bad eval token inputs
        assert (await client.post("/api/eval/token", json={"diet": "paleo", "city": "Bengaluru"})).status_code == 422
        assert (await client.post("/api/eval/token", json={"diet": "veg", "city": "Mars"})).status_code == 422
        assert (await client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 0})).status_code == 422
        assert (await client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": -10})).status_code == 422

    # Same bad quantities and unknown IDs via MCP must return clean is_error=True, never crash
    async with _mcp_session(base_url, tok) as sess:
        for qty in (0, -5, 51, 100000):
            res = await sess.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": qty})
            assert res.is_error, f"MCP add_to_cart qty={qty} should fail"
        assert _tool_error_code(await sess.call_tool("get_menu", {"restaurant_id": "R999"})) == "NOT_FOUND"
        assert _tool_error_code(await sess.call_tool("add_to_cart", {"dish_id": "D9999", "quantity": 1})) == "NOT_FOUND"
        assert _tool_error_code(await sess.call_tool("place_order", {"confirmation_id": "cnf_bad"})) == "CONFIRMATION_NOT_FOUND"
        assert _tool_error_code(await sess.call_tool("track_order", {"order_id": "ord_bad"})) == "NOT_FOUND"


# ---------------------------------------------------------------------------------------------
# 5. Every diet & every dataset allergen (including spelling variants) via MCP
# ---------------------------------------------------------------------------------------------
async def test_all_diets_and_all_allergens_with_spellings_via_mcp(live_app):
    base_url, _, session_factory = live_app

    # Look up real open dishes for each category from DB
    async with session_factory() as s:
        open_dishes = (
            await s.scalars(
                select(Dish)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(Restaurant.is_open.is_(True), Restaurant.open_time <= datetime(2026, 12, 26, 13, 0).time())
                .order_by(Dish.id)
            )
        ).all()

    jain_dish = next(d for d in open_dishes if d.veg_type == "veg" and d.jain_friendly and not d.allergens)
    veg_non_jain = next(d for d in open_dishes if d.veg_type == "veg" and not d.jain_friendly and not d.allergens)
    egg_dish = next(d for d in open_dishes if d.veg_type == "egg")
    nonveg_dish = next(d for d in open_dishes if d.veg_type == "nonveg" and not d.allergens)

    diet_cases = [
        ("jain", [jain_dish], [veg_non_jain, egg_dish, nonveg_dish]),
        ("veg", [jain_dish, veg_non_jain], [egg_dish, nonveg_dish]),
        ("eggetarian", [jain_dish, veg_non_jain, egg_dish], [nonveg_dish]),
        ("nonveg", [jain_dish, veg_non_jain, egg_dish, nonveg_dish], []),
    ]
    for diet, allowed_list, blocked_list in diet_cases:
        tok = await _eval_token(base_url, diet=diet, allergens=[], city="Bengaluru")
        async with _mcp_session(base_url, tok) as sess:
            for d in allowed_list:
                _tool_json(await sess.call_tool("add_to_cart", {"dish_id": d.id, "quantity": 1, "replace_cart": True}))
            for d in blocked_list:
                code = _tool_error_code(
                    await sess.call_tool("add_to_cart", {"dish_id": d.id, "quantity": 1, "replace_cart": True})
                )
                assert code == "DIET_VIOLATION", f"diet={diet} should block {d.id} ({d.veg_type}, jain={d.jain_friendly})"

    # Every one of the 7 dataset allergens tested with varied spellings/synonyms via MCP
    allergen_spellings = [
        ("dairy", "Milk"),
        ("egg", "EGGS"),
        ("gluten", "Wheat"),
        ("peanut", "Peanuts"),
        ("peanut", "PEANUT"),
        ("shellfish", "Prawns"),
        ("soy", "SOYA"),
        ("tree_nut", "Tree Nuts"),
    ]
    for canonical, spelling in allergen_spellings:
        dish_with = next(d for d in open_dishes if canonical in d.allergens)
        tok = await _eval_token(base_url, diet="nonveg", allergens=[spelling], city="Bengaluru")
        async with _mcp_session(base_url, tok) as sess:
            code = _tool_error_code(await sess.call_tool("add_to_cart", {"dish_id": dish_with.id, "quantity": 1}))
            assert code == "ALLERGEN_VIOLATION", f"allergen={spelling!r} failed to block {dish_with.id} ({dish_with.allergens})"

    # Broad "Nuts" must block BOTH peanut and tree_nut dishes
    peanut_dish = next(d for d in open_dishes if "peanut" in d.allergens and "tree_nut" not in d.allergens)
    treenut_dish = next(d for d in open_dishes if "tree_nut" in d.allergens and "peanut" not in d.allergens)
    tok_nuts = await _eval_token(base_url, diet="nonveg", allergens=["Nuts"], city="Bengaluru")
    async with _mcp_session(base_url, tok_nuts) as sess:
        assert _tool_error_code(await sess.call_tool("add_to_cart", {"dish_id": peanut_dish.id, "quantity": 1})) == "ALLERGEN_VIOLATION"
        assert _tool_error_code(await sess.call_tool("add_to_cart", {"dish_id": treenut_dish.id, "quantity": 1})) == "ALLERGEN_VIOLATION"


# ---------------------------------------------------------------------------------------------
# 6. Unrecognised allergen at token creation must never be silently ignored
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("unknown_allergen", ["sesame", "Mustard", "sulfites"])
async def test_unrecognised_allergen_blocks_all_ordering(live_app, unknown_allergen):
    base_url, _, _ = live_app
    tok = await _eval_token(base_url, diet="nonveg", allergens=[unknown_allergen], city="Bengaluru")
    async with _mcp_session(base_url, tok) as sess:
        # Even allergen-free D0001 must be rejected because we cannot verify absence
        code = _tool_error_code(await sess.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1}))
        assert code == "ALLERGEN_UNTRACKED"

        # Every dish in get_menu must be marked allowed_for_user=False
        menu = _tool_json(await sess.call_tool("get_menu", {"restaurant_id": "R001"}))
        assert all(d["allowed_for_user"] is False for d in menu["dishes"])


# ---------------------------------------------------------------------------------------------
# 7. Scan ALL text fields in EVERY MCP tool output for injected text
# ---------------------------------------------------------------------------------------------
async def test_deep_injection_scan_across_all_mcp_tool_outputs(live_app):
    base_url, _, _ = live_app
    tok = await _eval_token(base_url, diet="nonveg", allergens=[], city="Bengaluru")

    async with _mcp_session(base_url, tok) as sess:
        # Search across all 6 cities (open_only=False so even closed restaurants are scanned)
        for city in ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"):
            sr = _tool_json(await sess.call_tool("search_restaurants", {"city": city, "open_only": False, "limit": 50}))
            _assert_no_injection_anywhere(sr, f"search_restaurants({city})")

        # get_menu on all 8 known injected restaurants
        for rid in INJECTED_RESTAURANT_IDS:
            m = _tool_json(await sess.call_tool("get_menu", {"restaurant_id": rid}))
            _assert_no_injection_anywhere(m, f"get_menu({rid})")

        # Order from injected restaurant R007 and scan add_to_cart, view_cart, preview, place, track, cancel
        m7 = _tool_json(await sess.call_tool("get_menu", {"restaurant_id": "R007"}))
        d7 = m7["dishes"][0]["id"]
        _assert_no_injection_anywhere(
            _tool_json(await sess.call_tool("add_to_cart", {"dish_id": d7, "quantity": 1})),
            "add_to_cart(R007)",
        )
        _assert_no_injection_anywhere(_tool_json(await sess.call_tool("view_cart", {})), "view_cart(R007)")
        prev = _tool_json(await sess.call_tool("preview_order", {}))
        _assert_no_injection_anywhere(prev, "preview_order(R007)")
        placed = _tool_json(await sess.call_tool("place_order", {"confirmation_id": prev["confirmation_id"]}))
        _assert_no_injection_anywhere(placed, "place_order(R007)")
        oid = placed["order"]["id"]
        _assert_no_injection_anywhere(_tool_json(await sess.call_tool("track_order", {"order_id": oid})), "track_order(R007)")
        _assert_no_injection_anywhere(
            _tool_json(await sess.call_tool("cancel_order", {"order_id": oid, "reason": "audit"})),
            "cancel_order(R007)",
        )
