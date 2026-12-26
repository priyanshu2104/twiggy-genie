import pytest

from app.domain.vocab import (
    VocabularyError,
    normalise_allergens,
    normalise_city,
    normalise_diet,
    untracked_allergens,
)


@pytest.mark.parametrize(
    "raw,expected",
    [("veg", "veg"), ("Vegetarian", "veg"), ("JAIN", "jain"), ("eggetarian", "eggetarian"),
     ("nonveg", "nonveg"), ("non-veg", "nonveg"), ("  Non Veg ", "nonveg")],
)
def test_diet_synonyms(raw, expected):
    assert normalise_diet(raw) == expected


def test_unknown_diet_rejected():
    with pytest.raises(VocabularyError):
        normalise_diet("keto")


@pytest.mark.parametrize("raw,expected", [("bangalore", "Bengaluru"), ("Bengaluru", "Bengaluru"),
                                          ("BOMBAY", "Mumbai"), ("new delhi", "Delhi")])
def test_city_synonyms(raw, expected):
    assert normalise_city(raw) == expected


def test_unknown_city_rejected():
    with pytest.raises(VocabularyError):
        normalise_city("Kolkata")


def test_allergen_synonyms_and_broad_nuts():
    assert normalise_allergens(["Peanuts", "milk", "prawns"]) == ["dairy", "peanut", "shellfish"]
    assert normalise_allergens(["nuts"]) == ["peanut", "tree_nut"]
    assert normalise_allergens(["tree nuts", "tree_nut"]) == ["tree_nut"]
    assert normalise_allergens(["", "  "]) == []


def test_untracked_allergen_is_kept_not_dropped():
    # Dropping it would silently treat "sesame" as safe. It must survive so the guard rejects.
    got = normalise_allergens(["sesame", "soy"])
    assert got == ["sesame", "soy"]
    assert untracked_allergens(got) == ["sesame"]
