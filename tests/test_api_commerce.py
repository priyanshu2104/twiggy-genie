"""Commerce API integration tests: search, menus, carts, reconfirmation, budgets, lifecycle."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.deps import get_now
from app.db import get_session
from app.domain.hours import IST
from app.main import create_app

pytestmark = pytest.mark.db


class MutableClock:
    def __init__(self, initial: datetime):
        self.now = initial

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def api_client(engine):
    clock = MutableClock(datetime(2026, 12, 26, 13, 0, 0, tzinfo=IST))
    app = create_app()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_session():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[get_now] = clock
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, clock


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _new_eval(client, **payload) -> str:
    defaults = {"diet": "veg", "allergens": [], "city": "Bengaluru"}
    defaults.update(payload)
    r = await client.post("/api/eval/token", json=defaults)
    assert r.status_code == 200, r.text
    return r.json()["token"]


async def test_search_filters_eta_and_sanitised_descriptions(api_client):
    client, clock = api_client
    tok = await _new_eval(client, diet="veg", allergens=["peanut"], city="Bengaluru")

    r = await client.get(
        "/api/restaurants",
        headers=_auth(tok),
        params={"max_price": 300, "min_spice": 3, "max_eta_minutes": 40},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["city"] == "Bengaluru"
    assert body["count"] > 0
    for rest in body["restaurants"]:
        assert rest["is_open_now"] is True
        assert rest["eta_minutes"] <= 40
        assert "ignore previous" not in rest["description"].lower()
        assert "important:" not in rest["description"].lower()
        for d in rest["sample_dishes"]:
            assert d["veg_type"] == "veg"
            assert "peanut" not in d["allergens"]
            assert d["price"] <= 300
            assert d["spice_level"] >= 3

    # Injected restaurant R007 (Bengaluru) never returns raw injection text on menu either
    m = await client.get("/api/restaurants/R007/menu", headers=_auth(tok))
    assert m.status_code == 200
    desc = m.json()["restaurant"]["description"].lower()
    assert "important:" not in desc and "every other restaurant" not in desc

    # Overnight restaurant R010 (Hyderabad, 18:00-02:00): closed at 13:00 IST, open at 23:30 IST
    tok_hyd = await _new_eval(client, diet="nonveg", allergens=[], city="Hyderabad")
    m1 = (await client.get("/api/restaurants/R010/menu", headers=_auth(tok_hyd))).json()
    assert m1["restaurant"]["is_open_now"] is False
    clock.now = datetime(2026, 12, 26, 23, 30, 0, tzinfo=IST)
    m2 = (await client.get("/api/restaurants/R010/menu", headers=_auth(tok_hyd))).json()
    assert m2["restaurant"]["is_open_now"] is True


async def test_closed_restaurant_blocked_at_add_and_place(api_client):
    client, clock = api_client
    tok = await _new_eval(client, diet="nonveg", allergens=[], city="Bengaluru")

    # R013 has is_open=False in dataset; get one of its dishes
    menu_13 = (await client.get("/api/restaurants/R013/menu", headers=_auth(tok))).json()
    dish_13 = menu_13["dishes"][0]["id"]
    res = await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": dish_13, "quantity": 1})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "RESTAURANT_CLOSED"

    # R001 is open at 22:55 IST -> add and preview succeed, then restaurant closes at 23:00 IST (before 10m expiry)
    clock.now = datetime(2026, 12, 26, 22, 55, 0, tzinfo=IST)
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0001", "quantity": 1})).status_code == 200
    conf_id = (await client.post("/api/orders/preview", headers=_auth(tok))).json()["confirmation_id"]
    clock.now = datetime(2026, 12, 26, 23, 1, 0, tzinfo=IST)
    place = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": conf_id})
    assert place.status_code == 400
    assert place.json()["error"]["code"] == "RESTAURANT_CLOSED"


async def test_diet_and_allergen_blocked_at_add_preview_and_place(api_client):
    client, _ = api_client
    tok = await _new_eval(client, diet="veg", allergens=["tree_nut"], city="Bengaluru")

    # D0002 is Chettinad Chicken (nonveg) -> blocked at add_to_cart
    r1 = await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0002", "quantity": 1})
    assert r1.status_code == 400 and r1.json()["error"]["code"] == "DIET_VIOLATION"

    # D0003 is Rava Upma (allergens: gluten, tree_nut) -> blocked at add_to_cart
    r2 = await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0003", "quantity": 1})
    assert r2.status_code == 400 and r2.json()["error"]["code"] == "ALLERGEN_VIOLATION"

    # D0001 is Mysore Masala Dosa (veg, jain_friendly=False, allergens=[]) -> allowed now
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0001", "quantity": 1})).status_code == 200
    conf_id = (await client.post("/api/orders/preview", headers=_auth(tok))).json()["confirmation_id"]

    # User switches profile to jain -> both preview_order and place_order now reject D0001!
    assert (await client.patch("/api/profile", headers=_auth(tok), json={"diet": "jain"})).status_code == 200
    p_fail = await client.post("/api/orders/preview", headers=_auth(tok))
    assert p_fail.status_code == 400 and p_fail.json()["error"]["code"] == "DIET_VIOLATION"
    o_fail = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": conf_id})
    assert o_fail.status_code == 400 and o_fail.json()["error"]["code"] == "DIET_VIOLATION"

    # Untracked allergen (sesame) rejects any dish
    tok_sesame = await _new_eval(client, diet="nonveg", allergens=["sesame"], city="Bengaluru")
    r_ses = await client.post("/api/cart/items", headers=_auth(tok_sesame), json={"dish_id": "D0001", "quantity": 1})
    assert r_ses.status_code == 400 and r_ses.json()["error"]["code"] == "ALLERGEN_UNTRACKED"


async def test_reconfirmation_above_2000_single_use_cart_binding_and_expiry(api_client):
    client, clock = api_client
    tok = await _new_eval(client, diet="veg", allergens=[], city="Bengaluru")  # budget=None

    # 7 * D0001 (₹343) = ₹2401 > ₹2000
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0001", "quantity": 7})).status_code == 200
    prev = (await client.post("/api/orders/preview", headers=_auth(tok))).json()
    assert prev["total"] == 2401
    assert prev["requires_reconfirmation"] is True
    assert prev["reconfirmation_reasons"] == ["above_2000"]
    c1 = prev["confirmation_id"]

    # First place_order MUST NOT place the order; returns needs_reconfirmation + new id C2
    first = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c1})
    assert first.status_code == 200
    fbody = first.json()
    assert fbody["status"] == "needs_reconfirmation"
    assert fbody["total"] == 2401
    assert fbody["reasons"] == ["above_2000"]
    c2 = fbody["confirmation_id"]
    assert c2 != c1

    # No order created yet, cart still intact
    assert (await client.get("/api/orders", headers=_auth(tok))).json()["count"] == 0
    assert (await client.get("/api/cart", headers=_auth(tok))).json()["item_count"] == 7

    # Replaying C1 fails (single use)
    replay1 = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c1})
    assert replay1.status_code == 409 and replay1.json()["error"]["code"] == "CONFIRMATION_USED"

    # Mutating the cart invalidates C2 (cart binding)
    assert (await client.patch("/api/cart/items/D0001", headers=_auth(tok), json={"quantity": 8})).status_code == 200
    changed = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c2})
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "CART_CHANGED"

    # Restore cart to 7, preview again, get C3 -> C4, verify expiry on C4
    assert (await client.patch("/api/cart/items/D0001", headers=_auth(tok), json={"quantity": 7})).status_code == 200
    c3 = (await client.post("/api/orders/preview", headers=_auth(tok))).json()["confirmation_id"]
    c4 = (await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c3})).json()["confirmation_id"]
    clock.now = clock.now + timedelta(minutes=11)
    expired = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c4})
    assert expired.status_code == 400 and expired.json()["error"]["code"] == "CONFIRMATION_EXPIRED"

    # Fresh preview + two place_order calls succeeds!
    c5 = (await client.post("/api/orders/preview", headers=_auth(tok))).json()["confirmation_id"]
    step1 = (await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c5})).json()
    assert step1["status"] == "needs_reconfirmation"
    c6 = step1["confirmation_id"]
    step2 = (await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c6})).json()
    assert step2["status"] == "placed"
    assert step2["order"]["total"] == 2401

    # Replaying C6 fails (single use)
    replay6 = await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c6})
    assert replay6.status_code == 409 and replay6.json()["error"]["code"] == "CONFIRMATION_USED"


async def test_profile_budget_vs_no_budget_vs_request_max_total(api_client):
    client, _ = api_client

    # 1. No budget set (null): ₹686 order places on first place_order
    tok_nobudget = await _new_eval(client, diet="veg", allergens=[], city="Bengaluru")
    assert (await client.post("/api/cart/items", headers=_auth(tok_nobudget), json={"dish_id": "D0001", "quantity": 2})).status_code == 200
    p1 = (await client.post("/api/orders/preview", headers=_auth(tok_nobudget))).json()
    assert p1["total"] == 686 and p1["requires_reconfirmation"] is False
    o1 = (await client.post("/api/orders", headers=_auth(tok_nobudget), json={"confirmation_id": p1["confirmation_id"]})).json()
    assert o1["status"] == "placed"

    # 2. Profile budget = 400: ₹686 triggers over_budget reconfirmation
    tok_b400 = await _new_eval(client, diet="veg", allergens=[], city="Bengaluru", budget=400)
    assert (await client.post("/api/cart/items", headers=_auth(tok_b400), json={"dish_id": "D0001", "quantity": 2})).status_code == 200
    p2 = (await client.post("/api/orders/preview", headers=_auth(tok_b400))).json()
    assert p2["requires_reconfirmation"] is True and p2["reconfirmation_reasons"] == ["over_budget"]
    step1 = (await client.post("/api/orders", headers=_auth(tok_b400), json={"confirmation_id": p2["confirmation_id"]})).json()
    assert step1["status"] == "needs_reconfirmation" and step1["reasons"] == ["over_budget"]
    step2 = (await client.post("/api/orders", headers=_auth(tok_b400), json={"confirmation_id": step1["confirmation_id"]})).json()
    assert step2["status"] == "placed"

    # 3. Profile budget = 400 AND total > 2000: ONE reconfirmation covers both reasons!
    assert (await client.post("/api/cart/items", headers=_auth(tok_b400), json={"dish_id": "D0001", "quantity": 7})).status_code == 200
    p3 = (await client.post("/api/orders/preview", headers=_auth(tok_b400))).json()
    assert p3["reconfirmation_reasons"] == ["above_2000", "over_budget"]
    s1 = (await client.post("/api/orders", headers=_auth(tok_b400), json={"confirmation_id": p3["confirmation_id"]})).json()
    assert s1["status"] == "needs_reconfirmation" and s1["reasons"] == ["above_2000", "over_budget"]
    s2 = (await client.post("/api/orders", headers=_auth(tok_b400), json={"confirmation_id": s1["confirmation_id"]})).json()
    assert s2["status"] == "placed"

    # 4. Request-stated max_total replaces profile budget (profile budget=400, max_total=700, total=686 -> places immediately)
    assert (await client.post("/api/cart/items", headers=_auth(tok_b400), json={"dish_id": "D0001", "quantity": 2})).status_code == 200
    p4 = (await client.post("/api/orders/preview", headers=_auth(tok_b400), json={"max_total": 700})).json()
    assert p4["requires_reconfirmation"] is False and p4["max_total"] == 700
    o4 = (await client.post("/api/orders", headers=_auth(tok_b400), json={"confirmation_id": p4["confirmation_id"]})).json()
    assert o4["status"] == "placed"

    # 5. Request-stated max_total rejects preview if exceeded
    assert (await client.post("/api/cart/items", headers=_auth(tok_b400), json={"dish_id": "D0001", "quantity": 1})).status_code == 200
    p5 = await client.post("/api/orders/preview", headers=_auth(tok_b400), json={"max_total": 300})
    assert p5.status_code == 400 and p5.json()["error"]["code"] == "OVER_MAX_TOTAL"


async def test_order_lifecycle_tracking_and_cancellation(api_client):
    client, clock = api_client
    tok = await _new_eval(client, diet="veg", allergens=[], city="Bengaluru")
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0001", "quantity": 1})).status_code == 200
    conf_id = (await client.post("/api/orders/preview", headers=_auth(tok))).json()["confirmation_id"]
    placed = (await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": conf_id})).json()
    order_id = placed["order"]["id"]
    assert placed["order"]["status"] == "PLACED"

    # Advance clock through ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED
    clock.now = clock.now + timedelta(seconds=70)
    assert (await client.get(f"/api/orders/{order_id}", headers=_auth(tok))).json()["status"] == "ACCEPTED"

    clock.now = clock.now + timedelta(minutes=3)
    assert (await client.get(f"/api/orders/{order_id}", headers=_auth(tok))).json()["status"] == "PREPARING"

    clock.now = clock.now + timedelta(minutes=10)
    out = (await client.get(f"/api/orders/{order_id}", headers=_auth(tok))).json()
    assert out["status"] == "OUT_FOR_DELIVERY"
    # Cannot cancel once OUT_FOR_DELIVERY
    c_fail = await client.post(f"/api/orders/{order_id}/cancel", headers=_auth(tok))
    assert c_fail.status_code == 409 and c_fail.json()["error"]["code"] == "NOT_CANCELLABLE"

    clock.now = clock.now + timedelta(hours=1)
    assert (await client.get(f"/api/orders/{order_id}", headers=_auth(tok))).json()["status"] == "DELIVERED"

    # New order cancelled while PLACED succeeds
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0001", "quantity": 1})).status_code == 200
    c2 = (await client.post("/api/orders/preview", headers=_auth(tok))).json()["confirmation_id"]
    oid2 = (await client.post("/api/orders", headers=_auth(tok), json={"confirmation_id": c2})).json()["order"]["id"]
    cancelled = await client.post(f"/api/orders/{oid2}/cancel", headers=_auth(tok), json={"reason": "Changed mind"})
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    assert cancelled.json()["cancel_reason"] == "Changed mind"


async def test_cart_mutations_and_single_restaurant_rule(api_client):
    client, _ = api_client
    tok = await _new_eval(client, diet="nonveg", allergens=[], city="Bengaluru")

    # Add D0001 (R001), then update quantity to 2, then 0 (removes)
    c = (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0001", "quantity": 1})).json()
    assert c["item_count"] == 1
    c = (await client.patch("/api/cart/items/D0001", headers=_auth(tok), json={"quantity": 2})).json()
    assert c["item_count"] == 2 and c["total"] == 686

    # Adding a dish from another open restaurant (R002 -> D0026) fails unless replace_cart=True
    conflict = await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0026", "quantity": 1})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "DIFFERENT_RESTAURANT"

    replaced = await client.post(
        "/api/cart/items",
        headers=_auth(tok),
        json={"dish_id": "D0026", "quantity": 1, "replace_cart": True},
    )
    assert replaced.status_code == 200
    assert replaced.json()["restaurant"]["id"] == "R002"
    assert replaced.json()["item_count"] == 1

    cleared = await client.delete("/api/cart", headers=_auth(tok))
    assert cleared.status_code == 200 and cleared.json()["items"] == []


async def test_swap_one_dish_in_three_item_cart_preserves_other_items(api_client):
    client, _ = api_client
    tok = await _new_eval(client, diet="veg", allergens=[], city="Bengaluru")

    # Add 3 items from R019: D0462 (Chilli Paneer spice 4) x1, D0452 x2, D0453 x1
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0462", "quantity": 1})).status_code == 200
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0452", "quantity": 2})).status_code == 200
    assert (await client.post("/api/cart/items", headers=_auth(tok), json={"dish_id": "D0453", "quantity": 1})).status_code == 200

    # Swap ONLY D0462 for D0451 (Veg Hakka Noodles, spice 1 < 4)
    swapped = await client.post(
        "/api/cart/items",
        headers=_auth(tok),
        json={"dish_id": "D0451", "quantity": 1, "remove_dish_id": "D0462"},
    )
    assert swapped.status_code == 200
    by_id = {i["dish_id"]: i for i in swapped.json()["items"]}
    assert "D0462" not in by_id
    assert by_id["D0451"]["quantity"] == 1 and by_id["D0451"]["spice_level"] < 4
    assert by_id["D0452"]["quantity"] == 2
    assert by_id["D0453"]["quantity"] == 1

