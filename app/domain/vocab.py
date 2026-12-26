"""Closed vocabularies (diets, allergens, cities) and normalisation of user-supplied values.

These are the only values the rest of the system ever sees. Anything a user sends goes through
``normalise_*`` first, so a check can never be skipped because of a spelling variant.
"""

from __future__ import annotations

import re

# --- Dish side (from the dataset) ----------------------------------------------------------
VEG_TYPES = ("veg", "egg", "nonveg")
DATASET_ALLERGENS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")

# --- User side ---------------------------------------------------------------------------------
DIETS = ("veg", "jain", "eggetarian", "nonveg")

_DIET_SYNONYMS = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg", "pureveg": "veg",
    "jain": "jain",
    "eggetarian": "eggetarian", "egg": "eggetarian", "ovo vegetarian": "eggetarian",
    "ovo-vegetarian": "eggetarian", "veg+egg": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non veg": "nonveg", "non_veg": "nonveg",
    "non-vegetarian": "nonveg", "nonvegetarian": "nonveg", "omnivore": "nonveg",
}

# A user allergen maps to one or more dataset allergens. "nuts" is deliberately broad.
_ALLERGEN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "dairy": ("dairy",), "milk": ("dairy",), "lactose": ("dairy",), "paneer": ("dairy",),
    "egg": ("egg",), "eggs": ("egg",),
    "gluten": ("gluten",), "wheat": ("gluten",), "maida": ("gluten",),
    "peanut": ("peanut",), "peanuts": ("peanut",), "groundnut": ("peanut",), "groundnuts": ("peanut",),
    "shellfish": ("shellfish",), "prawn": ("shellfish",), "prawns": ("shellfish",),
    "shrimp": ("shellfish",), "crab": ("shellfish",), "lobster": ("shellfish",),
    "soy": ("soy",), "soya": ("soy",), "soybean": ("soy",), "soybeans": ("soy",),
    "tree_nut": ("tree_nut",), "tree nut": ("tree_nut",), "tree nuts": ("tree_nut",),
    "tree_nuts": ("tree_nut",), "treenut": ("tree_nut",), "cashew": ("tree_nut",),
    "almond": ("tree_nut",), "walnut": ("tree_nut",), "pistachio": ("tree_nut",),
    "nut": ("peanut", "tree_nut"), "nuts": ("peanut", "tree_nut"),
}

CITIES = ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune")
_CITY_SYNONYMS = {
    "bengaluru": "Bengaluru", "bangalore": "Bengaluru", "blr": "Bengaluru",
    "mumbai": "Mumbai", "bombay": "Mumbai",
    "delhi": "Delhi", "new delhi": "Delhi",
    "hyderabad": "Hyderabad",
    "chennai": "Chennai", "madras": "Chennai",
    "pune": "Pune", "poona": "Pune",
}

# Default delivery point per city: the mean of that city's restaurant coordinates in the dataset.
CITY_CENTRES: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.968, 77.5871),
    "Chennai": (13.0689, 80.2747),
    "Delhi": (28.6225, 77.2146),
    "Hyderabad": (17.3892, 78.4804),
    "Mumbai": (19.059, 72.8782),
    "Pune": (18.5116, 73.8745),
}


class VocabularyError(ValueError):
    pass


def _key(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def normalise_diet(value: str) -> str:
    diet = _DIET_SYNONYMS.get(_key(value))
    if diet is None:
        raise VocabularyError(f"Unknown diet {value!r}. Use one of: {', '.join(DIETS)}.")
    return diet


def normalise_city(value: str) -> str:
    city = _CITY_SYNONYMS.get(_key(value))
    if city is None:
        raise VocabularyError(f"Twiggy does not deliver to {value!r}. Cities: {', '.join(CITIES)}.")
    return city


def normalise_allergens(values: list[str]) -> list[str]:
    """Map user allergens to the dataset vocabulary.

    Allergens we do not track are kept verbatim (lower-cased). The guard treats them as
    "cannot verify", which means every dish is rejected for that user: unknown means reject.
    """
    out: set[str] = set()
    for raw in values:
        key = _key(raw)
        if not key:
            continue
        mapped = _ALLERGEN_SYNONYMS.get(key) or _ALLERGEN_SYNONYMS.get(key.replace("-", " "))
        if mapped:
            out.update(mapped)
        else:
            out.add(key)
    return sorted(out)


def untracked_allergens(allergens: list[str]) -> list[str]:
    return [a for a in allergens if a not in DATASET_ALLERGENS]
