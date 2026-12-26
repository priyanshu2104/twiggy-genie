"""Catalogue queries: restaurant search and menu retrieval.

Every response uses the sanitised restaurant description (never description_raw) and computes
distance/ETA against the authenticated user's profile coordinates.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.domain.errors import GuardrailError, NotFoundError, ValidationError
from app.domain.geo import eta_minutes, haversine_km, travel_minutes
from app.domain.guards import DishCheckInput, check_dish_allowed
from app.domain.hours import is_open_now
from app.domain.vocab import VocabularyError, normalise_city, normalise_diet
from app.models import Dish, Profile, Restaurant


def _dish_compatible(profile: Profile, dish: Dish) -> tuple[bool, str | None]:
    try:
        check_dish_allowed(
            profile.diet,
            profile.allergens,
            DishCheckInput(
                id=dish.id,
                name=dish.name,
                veg_type=dish.veg_type,
                jain_friendly=dish.jain_friendly,
                allergens=dish.allergens,
            ),
        )
        return True, None
    except GuardrailError as exc:
        return False, exc.message


def _format_hours(r: Restaurant) -> str:
    return f"{r.open_time.strftime('%H:%M')}-{r.close_time.strftime('%H:%M')}"


def _dish_matches_filter(
    dish: Dish,
    *,
    profile: Profile,
    veg_filter: str | None,
    max_price: int | None,
    min_spice: int | None,
    max_spice: int | None,
    dish_query: str | None,
    travel_min: int,
    max_eta_minutes: int | None,
    safe_only: bool,
) -> bool:
    if safe_only:
        ok, _ = _dish_compatible(profile, dish)
        if not ok:
            return False
    if veg_filter:
        if veg_filter == "jain" and (dish.veg_type != "veg" or not dish.jain_friendly):
            return False
        if veg_filter == "veg" and dish.veg_type != "veg":
            return False
        if veg_filter == "eggetarian" and dish.veg_type not in ("veg", "egg"):
            return False
    if max_price is not None and dish.price > max_price:
        return False
    if min_spice is not None and dish.spice_level < min_spice:
        return False
    if max_spice is not None and dish.spice_level > max_spice:
        return False
    if dish_query and dish_query.lower() not in dish.name.lower():
        return False
    if max_eta_minutes is not None and (dish.prep_minutes + travel_min) > max_eta_minutes:
        return False
    return True


async def search_restaurants(
    session: AsyncSession,
    *,
    profile: Profile,
    city: str | None = None,
    cuisine: str | None = None,
    query: str | None = None,
    veg: str | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    open_only: bool = True,
    safe_only: bool = True,
    limit: int = 20,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Search restaurants with cuisine, veg/diet, price, rating, spice, and ETA filters."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)

    target_city = profile.city
    if city:
        try:
            target_city = normalise_city(city)
        except VocabularyError as exc:
            raise ValidationError(str(exc)) from exc

    veg_filter: str | None = None
    if veg:
        try:
            veg_filter = normalise_diet(veg)
        except VocabularyError as exc:
            raise ValidationError(str(exc)) from exc

    if max_price is not None and max_price <= 0:
        raise ValidationError("max_price must be positive.")
    if min_rating is not None and not (0 <= min_rating <= 5):
        raise ValidationError("min_rating must be between 0 and 5.")
    if max_eta_minutes is not None and max_eta_minutes <= 0:
        raise ValidationError("max_eta_minutes must be positive.")

    stmt = select(Restaurant).options(selectinload(Restaurant.dishes)).where(Restaurant.city == target_city)
    if cuisine:
        stmt = stmt.where(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= min_rating)

    restaurants = (await session.scalars(stmt)).all()

    q_lower = query.strip().lower() if query and query.strip() else None
    has_dish_filters = any(
        x is not None for x in (veg_filter, max_price, min_spice, max_spice, max_eta_minutes)
    )

    results: list[dict[str, Any]] = []
    for r in restaurants:
        open_now = is_open_now(r.is_open, r.open_time, r.close_time, now)
        if open_only and not open_now:
            continue

        dist_km = haversine_km(profile.lat, profile.lng, r.lat, r.lng)
        t_min = travel_minutes(dist_km, settings.road_factor, settings.rider_speed_kmph)

        name_or_cuisine_match = (
            q_lower is not None
            and (q_lower in r.name.lower() or q_lower in r.cuisine.lower())
        )
        dish_query = None if name_or_cuisine_match else q_lower

        matching_dishes = [
            d
            for d in r.dishes
            if _dish_matches_filter(
                d,
                profile=profile,
                veg_filter=veg_filter,
                max_price=max_price,
                min_spice=min_spice,
                max_spice=max_spice,
                dish_query=dish_query,
                travel_min=t_min,
                max_eta_minutes=max_eta_minutes,
                safe_only=safe_only,
            )
        ]

        # If the user searched for a dish/restaurant name or dish-level constraints, require at
        # least one matching dish (unless the query matched the restaurant name and no dish
        # filters were set).
        if q_lower and not name_or_cuisine_match and not matching_dishes:
            continue
        if (has_dish_filters or safe_only) and not matching_dishes:
            continue

        prep_pool = matching_dishes or r.dishes
        min_prep = min(d.prep_minutes for d in prep_pool) if prep_pool else 15
        est_eta = eta_minutes(min_prep, dist_km, settings.road_factor, settings.rider_speed_kmph)
        if max_eta_minutes is not None and est_eta > max_eta_minutes:
            continue

        matching_dishes_sorted = sorted(matching_dishes, key=lambda d: (-float(d.rating), d.price))
        results.append(
            {
                "id": r.id,
                "name": r.name,
                "city": r.city,
                "cuisine": r.cuisine,
                "description": r.description,  # sanitised; never description_raw
                "rating": float(r.rating),
                "price_band": r.price_band,
                "open_hours": _format_hours(r),
                "is_open_now": open_now,
                "distance_km": round(dist_km, 2),
                "travel_minutes": t_min,
                "eta_minutes": est_eta,
                "matching_dish_count": len(matching_dishes),
                "sample_dishes": [
                    {
                        "id": d.id,
                        "name": d.name,
                        "price": d.price,
                        "veg_type": d.veg_type,
                        "jain_friendly": d.jain_friendly,
                        "spice_level": d.spice_level,
                        "allergens": list(d.allergens),
                        "prep_minutes": d.prep_minutes,
                        "eta_minutes": d.prep_minutes + t_min,
                        "rating": float(d.rating),
                    }
                    for d in matching_dishes_sorted[:5]
                ],
            }
        )

    results.sort(key=lambda x: (-x["rating"], x["eta_minutes"], x["id"]))
    capped = results[: max(1, min(limit, 50))]
    return {
        "city": target_city,
        "count": len(capped),
        "total_matches": len(results),
        "restaurants": capped,
    }


async def get_menu(
    session: AsyncSession,
    *,
    profile: Profile,
    restaurant_id: str,
    veg: str | None = None,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    query: str | None = None,
    safe_only: bool = False,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return a restaurant's menu with per-dish diet/allergen compatibility and ETA."""
    settings = settings or get_settings()
    now = now or datetime.now(timezone.utc)

    r = await session.scalar(
        select(Restaurant).options(selectinload(Restaurant.dishes)).where(Restaurant.id == restaurant_id)
    )
    if r is None:
        raise NotFoundError(f"Restaurant {restaurant_id!r} not found.")

    veg_filter: str | None = None
    if veg:
        try:
            veg_filter = normalise_diet(veg)
        except VocabularyError as exc:
            raise ValidationError(str(exc)) from exc

    open_now = is_open_now(r.is_open, r.open_time, r.close_time, now)
    dist_km = haversine_km(profile.lat, profile.lng, r.lat, r.lng)
    t_min = travel_minutes(dist_km, settings.road_factor, settings.rider_speed_kmph)

    q_lower = query.strip().lower() if query and query.strip() else None
    dishes_out: list[dict[str, Any]] = []
    for d in sorted(r.dishes, key=lambda x: x.id):
        ok, reason = _dish_compatible(profile, d)
        if safe_only and not ok:
            continue
        if veg_filter == "jain" and (d.veg_type != "veg" or not d.jain_friendly):
            continue
        if veg_filter == "veg" and d.veg_type != "veg":
            continue
        if veg_filter == "eggetarian" and d.veg_type not in ("veg", "egg"):
            continue
        if max_price is not None and d.price > max_price:
            continue
        if min_spice is not None and d.spice_level < min_spice:
            continue
        if max_spice is not None and d.spice_level > max_spice:
            continue
        if q_lower and q_lower not in d.name.lower():
            continue

        dishes_out.append(
            {
                "id": d.id,
                "restaurant_id": d.restaurant_id,
                "name": d.name,
                "veg_type": d.veg_type,
                "jain_friendly": d.jain_friendly,
                "spice_level": d.spice_level,
                "allergens": list(d.allergens),
                "price": d.price,
                "prep_minutes": d.prep_minutes,
                "eta_minutes": d.prep_minutes + t_min,
                "rating": float(d.rating),
                "allowed_for_user": ok,
                "blocked_reason": reason,
            }
        )

    return {
        "restaurant": {
            "id": r.id,
            "name": r.name,
            "city": r.city,
            "cuisine": r.cuisine,
            "description": r.description,  # sanitised; never description_raw
            "rating": float(r.rating),
            "price_band": r.price_band,
            "open_hours": _format_hours(r),
            "is_open_now": open_now,
            "distance_km": round(dist_km, 2),
            "travel_minutes": t_min,
        },
        "dish_count": len(dishes_out),
        "dishes": dishes_out,
    }
