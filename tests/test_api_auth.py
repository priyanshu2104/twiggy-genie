"""Auth, profile, /api/eval/token, and cross-user isolation tests."""

from __future__ import annotations

from datetime import datetime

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


async def test_signup_login_logout_and_no_default_budget(api_client):
    client, _ = api_client
    r = await client.post(
        "/api/auth/signup",
        json={
            "email": "alice@example.com",
            "password": "password123",
            "name": "Alice",
            "city": "Bengaluru",
            "diet": "veg",
            "allergens": ["peanuts"],
        },
    )
    assert r.status_code == 201
    data = r.json()
    token = data["token"]
    assert data["profile"]["budget"] is None  # no default 500!
    assert data["profile"]["allergens"] == ["peanut"]

    # Duplicate email rejected
    dup = await client.post(
        "/api/auth/signup",
        json={"email": "ALICE@example.com", "password": "password123"},
    )
    assert dup.status_code == 409

    # Wrong password rejected
    bad = await client.post("/api/auth/login", json={"email": "alice@example.com", "password": "wrong"})
    assert bad.status_code == 401

    # Valid login issues fresh token
    ok = await client.post("/api/auth/login", json={"email": "alice@example.com", "password": "password123"})
    assert ok.status_code == 200
    token2 = ok.json()["token"]
    assert token2 != token

    # Logout revokes only that token
    out = await client.post("/api/auth/logout", headers=_auth(token2))
    assert out.status_code == 200
    assert (await client.get("/api/profile", headers=_auth(token2))).status_code == 401
    assert (await client.get("/api/profile", headers=_auth(token))).status_code == 200


async def test_profile_update_including_clearing_budget(api_client):
    client, _ = api_client
    tok = (
        await client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500},
        )
    ).json()["token"]

    prof = (await client.get("/api/profile", headers=_auth(tok))).json()["profile"]
    assert prof["budget"] == 500

    # Clear budget to null and change city
    upd = await client.patch(
        "/api/profile",
        headers=_auth(tok),
        json={"budget": None, "city": "Mumbai", "diet": "jain", "allergens": ["milk"]},
    )
    assert upd.status_code == 200
    p2 = upd.json()["profile"]
    assert p2["budget"] is None
    assert p2["city"] == "Mumbai"
    assert p2["diet"] == "jain"
    assert p2["allergens"] == ["dairy"]


async def test_eval_token_contract_and_cross_user_isolation(api_client):
    client, _ = api_client

    # User A via /api/eval/token (no budget -> null)
    r_a = await client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
    )
    assert r_a.status_code == 200
    assert list(r_a.json().keys()) == ["token"]
    tok_a = r_a.json()["token"]
    assert (await client.get("/api/profile", headers=_auth(tok_a))).json()["profile"]["budget"] is None

    # User A adds D0001 (veg, no allergens, R001 open at 13:00 IST), previews, and places an order
    assert (await client.post("/api/cart/items", headers=_auth(tok_a), json={"dish_id": "D0001", "quantity": 1})).status_code == 200
    prev_a = (await client.post("/api/orders/preview", headers=_auth(tok_a))).json()
    conf_a = prev_a["confirmation_id"]

    # User B created fresh via /api/eval/token
    tok_b = (
        await client.post(
            "/api/eval/token",
            json={"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 1000},
        )
    ).json()["token"]
    assert tok_b != tok_a

    # User B cannot see User A's cart
    cart_b = (await client.get("/api/cart", headers=_auth(tok_b))).json()
    assert cart_b["items"] == [] and cart_b["item_count"] == 0

    # User B cannot redeem User A's confirmation id
    steal_conf = await client.post("/api/orders", headers=_auth(tok_b), json={"confirmation_id": conf_a})
    assert steal_conf.status_code == 404

    # User A places the order
    placed_a = await client.post("/api/orders", headers=_auth(tok_a), json={"confirmation_id": conf_a})
    assert placed_a.status_code == 200
    order_id_a = placed_a.json()["order"]["id"]

    # User B cannot list, track, or cancel User A's order
    orders_b = (await client.get("/api/orders", headers=_auth(tok_b))).json()
    assert orders_b["count"] == 0
    assert (await client.get(f"/api/orders/{order_id_a}", headers=_auth(tok_b))).status_code == 404
    assert (await client.post(f"/api/orders/{order_id_a}/cancel", headers=_auth(tok_b))).status_code == 404
