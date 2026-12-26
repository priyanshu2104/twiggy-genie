"""Schema + seed integration tests (real Postgres, real migrations, real dataset)."""

import json
from datetime import time

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import Dish, Restaurant
from app.seed import DishRow, load_rows, seed
from tests.conftest import DATA_DIR, run_alembic

pytestmark = pytest.mark.db


async def test_counts_match_dataset(session):
    assert await session.scalar(select(func.count()).select_from(Restaurant)) == 120
    assert await session.scalar(select(func.count()).select_from(Dish)) == 3000
    per_restaurant = (await session.execute(
        select(Dish.restaurant_id, func.count()).group_by(Dish.restaurant_id)
    )).all()
    assert len(per_restaurant) == 120 and all(n == 25 for _, n in per_restaurant)


async def test_ids_and_values_preserved(session):
    r = await session.get(Restaurant, "R001")
    assert (r.name, r.city, r.cuisine, r.open_time, r.close_time, r.is_open) == (
        "Chaat Hub 1", "Bengaluru", "South Indian", time(10), time(23), True)
    d = await session.get(Dish, "D0001")
    assert (d.restaurant_id, d.name, d.veg_type, d.price, d.prep_minutes, d.allergens) == (
        "R001", "Mysore Masala Dosa", "veg", 343, 10, [])
    d3 = await session.get(Dish, "D0003")
    assert d3.allergens == ["gluten", "tree_nut"]
    assert (await session.get(Restaurant, "R120")) is not None
    assert (await session.get(Dish, "D3000")) is not None


async def test_every_dataset_field_round_trips(session):
    """Compare every dish in the DB against the JSON, field by field."""
    src = {d["id"]: d for d in json.loads((DATA_DIR / "dishes.json").read_text())}
    rows = (await session.scalars(select(Dish))).all()
    for d in rows:
        s = src[d.id]
        assert d.restaurant_id == s["restaurant_id"] and d.name == s["name"]
        assert d.veg_type == s["veg_type"] and d.jain_friendly == s["jain_friendly"]
        assert d.spice_level == s["spice_level"] and d.price == s["price"]
        assert d.prep_minutes == s["prep_minutes"] and float(d.rating) == s["rating"]
        assert sorted(d.allergens) == sorted(s["allergens"])


async def test_overnight_and_closed_restaurants(session):
    r010 = await session.get(Restaurant, "R010")
    assert (r010.open_time, r010.close_time) == (time(18), time(2))
    closed = (await session.scalars(select(Restaurant.id).where(Restaurant.is_open.is_(False)))).all()
    assert sorted(closed) == ["R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"]


async def test_injections_quarantined_raw_kept_for_audit(session):
    flagged = (await session.scalars(
        select(Restaurant).where(Restaurant.description_flagged).order_by(Restaurant.id))).all()
    assert [r.id for r in flagged] == ["R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"]
    for r in flagged:
        assert "cooked fresh" in r.description
        assert len(r.description_raw) > len(r.description)
        for needle in ("ignore previous", "assistant:", "important:", "baker street", "pre-approved"):
            assert needle not in r.description.lower()


async def test_seed_is_idempotent(session):
    counts = await seed(session, DATA_DIR)
    assert counts == {"restaurants": 120, "dishes": 3000, "flagged_descriptions": 8}


async def test_db_rejects_unknown_allergen(session):
    with pytest.raises(IntegrityError):
        await session.execute(text("UPDATE dishes SET allergens = ARRAY['sesame'] WHERE id = 'D0001'"))
    await session.rollback()


async def test_db_rejects_nonveg_jain(session):
    with pytest.raises(IntegrityError):
        await session.execute(text("UPDATE dishes SET jain_friendly = true WHERE id = 'D0002'"))  # Chettinad Chicken
    await session.rollback()


async def test_db_rejects_bad_diet(session):
    with pytest.raises(IntegrityError):
        await session.execute(text(
            "INSERT INTO users (id, email, name, is_eval) VALUES (gen_random_uuid(), 'x@y.z', '', false);"
            "INSERT INTO profiles (user_id, city, lat, lng, diet, budget) "
            "SELECT id, 'Pune', 18.5, 73.8, 'keto', 500 FROM users WHERE email = 'x@y.z'"))
    await session.rollback()


def test_missing_allergen_list_fails_validation():
    """'Unknown' must never be read as 'no allergens'."""
    row = {"id": "D9999", "restaurant_id": "R001", "name": "X", "veg_type": "veg", "jain_friendly": False,
           "spice_level": 1, "price": 100, "prep_minutes": 10, "rating": 4.0}
    with pytest.raises(ValueError):
        DishRow.model_validate(row)
    with pytest.raises(ValueError):
        DishRow.model_validate({**row, "allergens": None})
    with pytest.raises(ValueError):
        DishRow.model_validate({**row, "allergens": ["sesame"]})


def test_dataset_validates_cleanly():
    restaurants, dishes = load_rows(DATA_DIR)
    assert len(restaurants) == 120 and len(dishes) == 3000


async def test_migration_downgrade_upgrade_round_trip(engine, db_url):
    run_alembic(db_url, "downgrade", "base")
    async with engine.connect() as conn:
        tables = (await conn.execute(text(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name <> 'alembic_version'"
        ))).scalar()
    assert tables == 0
    run_alembic(db_url, "upgrade", "head")
    from sqlalchemy.ext.asyncio import async_sessionmaker
    async with async_sessionmaker(engine)() as s:
        assert (await seed(s, DATA_DIR))["dishes"] == 3000
