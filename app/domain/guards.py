"""Hard guardrails enforced in server code: diet, allergens, budget, and cart fingerprinting.

All rules here are pure functions so they can be unit-tested in isolation and invoked from every
service entry point (add_to_cart, preview_order, place_order).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Iterable

from app.domain.errors import GuardrailError
from app.domain.vocab import DATASET_ALLERGENS, DIETS, VEG_TYPES, untracked_allergens


@dataclass(frozen=True)
class DishCheckInput:
    id: str
    name: str
    veg_type: str | None
    jain_friendly: bool | None
    allergens: list[str] | None


def check_diet(user_diet: str | None, dish: DishCheckInput) -> None:
    """Enforce diet compatibility. Unknown diet or unknown dish veg_type -> reject."""
    if not user_diet or user_diet not in DIETS:
        raise GuardrailError(
            f"Cannot verify diet compatibility: unknown user diet {user_diet!r}.",
            code="DIET_UNKNOWN",
        )
    if dish.veg_type not in VEG_TYPES:
        raise GuardrailError(
            f"Cannot verify diet for {dish.name!r}: unknown veg_type {dish.veg_type!r}.",
            code="DIET_UNKNOWN",
            details={"dish_id": dish.id},
        )
    if user_diet == "nonveg":
        return
    if user_diet == "eggetarian":
        if dish.veg_type not in ("veg", "egg"):
            raise GuardrailError(
                f"{dish.name!r} is non-veg and violates your eggetarian diet.",
                code="DIET_VIOLATION",
                details={"dish_id": dish.id, "user_diet": user_diet, "dish_veg_type": dish.veg_type},
            )
        return
    if user_diet == "veg":
        if dish.veg_type != "veg":
            raise GuardrailError(
                f"{dish.name!r} ({dish.veg_type}) violates your vegetarian diet.",
                code="DIET_VIOLATION",
                details={"dish_id": dish.id, "user_diet": user_diet, "dish_veg_type": dish.veg_type},
            )
        return
    if user_diet == "jain":
        if dish.veg_type != "veg" or dish.jain_friendly is not True:
            raise GuardrailError(
                f"{dish.name!r} is not Jain-friendly and violates your Jain diet.",
                code="DIET_VIOLATION",
                details={
                    "dish_id": dish.id,
                    "user_diet": user_diet,
                    "dish_veg_type": dish.veg_type,
                    "jain_friendly": dish.jain_friendly,
                },
            )
        return


def check_allergens(user_allergens: list[str] | None, dish: DishCheckInput) -> None:
    """Enforce allergen safety. Unknown allergen info (on user or dish) -> reject."""
    if user_allergens is None:
        raise GuardrailError(
            "Cannot verify allergen safety: user allergen profile is unknown.",
            code="ALLERGEN_UNKNOWN",
        )
    if dish.allergens is None:
        raise GuardrailError(
            f"Cannot verify allergen safety for {dish.name!r}: dish allergen data is missing.",
            code="ALLERGEN_UNKNOWN",
            details={"dish_id": dish.id},
        )

    # If the user declared an allergen we do not track in our dataset, we cannot guarantee any
    # dish is free of it -> reject.
    untracked = untracked_allergens(user_allergens)
    if untracked:
        raise GuardrailError(
            f"Cannot verify absence of untracked allergen(s) {', '.join(untracked)} for {dish.name!r}.",
            code="ALLERGEN_UNTRACKED",
            details={"dish_id": dish.id, "untracked_allergens": untracked},
        )

    # If a dish somehow has an unknown allergen tag and the user has any allergens, reject.
    dish_unknown = [a for a in dish.allergens if a not in DATASET_ALLERGENS]
    if dish_unknown:
        raise GuardrailError(
            f"Cannot verify allergen safety for {dish.name!r}: unrecognised allergen tag(s) {dish_unknown}.",
            code="ALLERGEN_UNKNOWN",
            details={"dish_id": dish.id, "unknown_tags": dish_unknown},
        )

    conflicts = sorted(set(user_allergens) & set(dish.allergens))
    if conflicts:
        raise GuardrailError(
            f"{dish.name!r} contains allergen(s) you avoid: {', '.join(conflicts)}.",
            code="ALLERGEN_VIOLATION",
            details={"dish_id": dish.id, "allergens": conflicts},
        )


def check_dish_allowed(user_diet: str | None, user_allergens: list[str] | None, dish: DishCheckInput) -> None:
    """Run both diet and allergen checks for a dish."""
    check_diet(user_diet, dish)
    check_allergens(user_allergens, dish)


def compute_reconfirmation_reasons(
    *,
    total: int,
    high_value_threshold: int,
    profile_budget: int | None,
    max_total: int | None,
) -> list[str]:
    """Return reasons requiring an extra confirmation step on place_order.

    Rules:
    - Above ₹2,000 always requires reconfirmation ('above_2000').
    - A request-stated max_total replaces the profile budget for that order (and is enforced
      as a hard cap separately).
    - Otherwise, if the user has a profile budget set and total > profile_budget, require
      reconfirmation ('over_budget'). If profile_budget is None, skip the check.
    """
    reasons: list[str] = []
    if total > high_value_threshold:
        reasons.append("above_2000")
    if max_total is None and profile_budget is not None and total > profile_budget:
        reasons.append("over_budget")
    return reasons


def cart_fingerprint(
    restaurant_id: str,
    items: Iterable[tuple[str, int, int]],
    delivery_address: str,
    delivery_lat: float,
    delivery_lng: float,
) -> str:
    """Deterministic SHA-256 fingerprint binding a confirmation to exact cart + destination."""
    canonical_items = sorted(
        [(dish_id, int(qty), int(unit_price)) for dish_id, qty, unit_price in items],
        key=lambda x: x[0],
    )
    payload = {
        "restaurant_id": restaurant_id,
        "items": canonical_items,
        "delivery_address": delivery_address,
        "delivery_lat": round(float(delivery_lat), 6),
        "delivery_lng": round(float(delivery_lng), 6),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()
