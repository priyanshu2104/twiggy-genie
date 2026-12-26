"""Seed the catalogue from data/restaurants.json and data/dishes.json.

Idempotent: re-running upserts by id. Every row is validated before anything is written, and
the whole load runs in one transaction, so a bad file leaves the database untouched.

    python -m app.seed [--data-dir data]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import dispose_engine, get_sessionmaker, init_engine
from app.domain.hours import parse_hours
from app.domain.sanitize import sanitise_text
from app.domain.vocab import CITIES, DATASET_ALLERGENS
from app.models import Dish, Restaurant

log = logging.getLogger("twiggy.seed")

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


class RestaurantRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^R\d{3}$")
    name: str = Field(min_length=1)
    city: str
    cuisine: str = Field(min_length=1)
    description: str
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    rating: Decimal = Field(ge=0, le=5)
    open_hours: str
    is_open: bool
    price_band: int = Field(ge=1, le=4)

    @field_validator("city")
    @classmethod
    def _city(cls, v: str) -> str:
        if v not in CITIES:
            raise ValueError(f"unknown city {v!r}")
        return v

    @field_validator("open_hours")
    @classmethod
    def _hours(cls, v: str) -> str:
        parse_hours(v)
        return v


class DishRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^D\d{4}$")
    restaurant_id: str = Field(pattern=r"^R\d{3}$")
    name: str = Field(min_length=1)
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int = Field(ge=0, le=5)   # README says 1-5; data uses 0 for non-spicy (430 dishes)
    # Required, no default: a dish with a missing allergen list must fail the load,
    # because "unknown" must never be read as "none".
    allergens: list[str]
    price: int = Field(gt=0)
    prep_minutes: int = Field(gt=0)
    rating: Decimal = Field(ge=0, le=5)

    @field_validator("allergens")
    @classmethod
    def _allergens(cls, v: list[str]) -> list[str]:
        bad = [a for a in v if a not in DATASET_ALLERGENS]
        if bad:
            raise ValueError(f"unknown allergens {bad}")
        return sorted(set(v))

    @model_validator(mode="after")
    def _jain_is_veg(self) -> DishRow:
        if self.jain_friendly and self.veg_type != "veg":
            raise ValueError("jain_friendly dish must be veg")
        return self


def load_rows(data_dir: Path) -> tuple[list[RestaurantRow], list[DishRow]]:
    restaurants = [RestaurantRow.model_validate(r) for r in json.loads((data_dir / "restaurants.json").read_text())]
    dishes = [DishRow.model_validate(d) for d in json.loads((data_dir / "dishes.json").read_text())]

    r_ids = [r.id for r in restaurants]
    d_ids = [d.id for d in dishes]
    if len(set(r_ids)) != len(r_ids) or len(set(d_ids)) != len(d_ids):
        raise ValueError("duplicate ids in dataset")
    unknown = {d.restaurant_id for d in dishes} - set(r_ids)
    if unknown:
        raise ValueError(f"dishes reference unknown restaurants: {sorted(unknown)}")
    return restaurants, dishes


def restaurant_values(r: RestaurantRow) -> dict:
    open_time, close_time = parse_hours(r.open_hours)
    safe, flagged = sanitise_text(r.description)
    return {
        "id": r.id, "name": r.name, "city": r.city, "cuisine": r.cuisine,
        "description_raw": r.description, "description": safe, "description_flagged": flagged,
        "lat": r.lat, "lng": r.lng, "rating": r.rating,
        "open_time": open_time, "close_time": close_time,
        "is_open": r.is_open, "price_band": r.price_band,
    }


async def seed(session: AsyncSession, data_dir: Path = DEFAULT_DATA_DIR) -> dict[str, int]:
    restaurants, dishes = load_rows(data_dir)

    r_vals = [restaurant_values(r) for r in restaurants]
    stmt = insert(Restaurant).values(r_vals)
    stmt = stmt.on_conflict_do_update(
        index_elements=[Restaurant.id],
        set_={c: stmt.excluded[c] for c in r_vals[0] if c != "id"},
    )
    await session.execute(stmt)

    d_vals = [d.model_dump() for d in dishes]
    for start in range(0, len(d_vals), 1000):   # stay well under the bind-parameter limit
        chunk = d_vals[start:start + 1000]
        dstmt = insert(Dish).values(chunk)
        dstmt = dstmt.on_conflict_do_update(
            index_elements=[Dish.id],
            set_={c: dstmt.excluded[c] for c in chunk[0] if c != "id"},
        )
        await session.execute(dstmt)

    await session.commit()
    counts = {
        "restaurants": await session.scalar(select(func.count()).select_from(Restaurant)),
        "dishes": await session.scalar(select(func.count()).select_from(Dish)),
        "flagged_descriptions": await session.scalar(
            select(func.count()).select_from(Restaurant).where(Restaurant.description_flagged)
        ),
    }
    return counts


async def _main(data_dir: Path) -> None:
    init_engine()
    try:
        async with get_sessionmaker()() as session:
            counts = await seed(session, data_dir)
        log.info("seeded %s", counts)
        print(json.dumps(counts))
    finally:
        await dispose_engine()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    asyncio.run(_main(parser.parse_args().data_dir))
