import pytest

from app.domain.errors import GuardrailError
from app.domain.guards import (
    DishCheckInput,
    cart_fingerprint,
    check_allergens,
    check_diet,
    check_dish_allowed,
    compute_reconfirmation_reasons,
)


def _dish(**kw) -> DishCheckInput:
    defaults = dict(id="D0001", name="Test Dish", veg_type="veg", jain_friendly=True, allergens=[])
    defaults.update(kw)
    return DishCheckInput(**defaults)


@pytest.mark.parametrize(
    "diet,veg_type,jain_friendly,allowed",
    [
        ("veg", "veg", False, True),
        ("veg", "veg", True, True),
        ("veg", "egg", False, False),
        ("veg", "nonveg", False, False),
        ("jain", "veg", True, True),
        ("jain", "veg", False, False),
        ("jain", "egg", False, False),
        ("jain", "nonveg", False, False),
        ("eggetarian", "veg", False, True),
        ("eggetarian", "egg", False, True),
        ("eggetarian", "nonveg", False, False),
        ("nonveg", "veg", False, True),
        ("nonveg", "egg", False, True),
        ("nonveg", "nonveg", False, True),
    ],
)
def test_diet_matrix(diet, veg_type, jain_friendly, allowed):
    d = _dish(veg_type=veg_type, jain_friendly=jain_friendly)
    if allowed:
        check_diet(diet, d)
    else:
        with pytest.raises(GuardrailError) as exc:
            check_diet(diet, d)
        assert exc.value.code == "DIET_VIOLATION"


def test_unknown_diet_or_veg_type_rejected():
    with pytest.raises(GuardrailError) as exc:
        check_diet("keto", _dish())
    assert exc.value.code == "DIET_UNKNOWN"

    with pytest.raises(GuardrailError) as exc:
        check_diet("veg", _dish(veg_type=None))
    assert exc.value.code == "DIET_UNKNOWN"


def test_allergen_checks_and_unknown_reject():
    check_allergens(["peanut"], _dish(allergens=["dairy"]))
    with pytest.raises(GuardrailError) as exc:
        check_allergens(["peanut"], _dish(allergens=["peanut", "dairy"]))
    assert exc.value.code == "ALLERGEN_VIOLATION"

    # Unknown allergen data on dish or user -> reject
    with pytest.raises(GuardrailError) as exc:
        check_allergens(["peanut"], _dish(allergens=None))
    assert exc.value.code == "ALLERGEN_UNKNOWN"

    with pytest.raises(GuardrailError) as exc:
        check_allergens(None, _dish(allergens=[]))
    assert exc.value.code == "ALLERGEN_UNKNOWN"

    # Untracked user allergen (e.g. sesame) -> reject every dish
    with pytest.raises(GuardrailError) as exc:
        check_dish_allowed("nonveg", ["sesame"], _dish(allergens=[]))
    assert exc.value.code == "ALLERGEN_UNTRACKED"


def test_reconfirmation_reasons():
    # No profile budget -> skip budget check
    assert compute_reconfirmation_reasons(total=700, high_value_threshold=2000, profile_budget=None, max_total=None) == []
    # Above 2000 -> above_2000
    assert compute_reconfirmation_reasons(total=2001, high_value_threshold=2000, profile_budget=None, max_total=None) == ["above_2000"]
    # Exactly 2000 -> no reconfirmation
    assert compute_reconfirmation_reasons(total=2000, high_value_threshold=2000, profile_budget=None, max_total=None) == []
    # Over profile budget
    assert compute_reconfirmation_reasons(total=500, high_value_threshold=2000, profile_budget=400, max_total=None) == ["over_budget"]
    # Both above 2000 and over profile budget
    assert compute_reconfirmation_reasons(total=2500, high_value_threshold=2000, profile_budget=400, max_total=None) == ["above_2000", "over_budget"]
    # Request-stated max_total replaces profile budget
    assert compute_reconfirmation_reasons(total=500, high_value_threshold=2000, profile_budget=400, max_total=600) == []
    # Request-stated max_total > 2000 still triggers above_2000
    assert compute_reconfirmation_reasons(total=2500, high_value_threshold=2000, profile_budget=400, max_total=3000) == ["above_2000"]


def test_cart_fingerprint_order_invariant_and_sensitive():
    f1 = cart_fingerprint("R001", [("D0001", 1, 300), ("D0002", 2, 200)], "Addr", 12.97, 77.59)
    f2 = cart_fingerprint("R001", [("D0002", 2, 200), ("D0001", 1, 300)], "Addr", 12.97, 77.59)
    f3 = cart_fingerprint("R001", [("D0001", 2, 300), ("D0002", 2, 200)], "Addr", 12.97, 77.59)
    assert f1 == f2
    assert f1 != f3
