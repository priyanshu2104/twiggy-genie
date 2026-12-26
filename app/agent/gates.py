"""Server-enforced conversation guardrails for the Genie agent.

These rules run in Python server code — never delegated to the LLM prompt:
1. place_order requires a fresh, unambiguous user 'yes' turn AFTER the latest preview_order.
2. Second stage of needs_reconfirmation requires ANOTHER fresh user 'yes' turn.
3. Edits/qualifiers like 'yes but make it two' are NOT a yes.
4. A price limit stated by the user ('under 300') is saved in server state and automatically
   passed to preview_order; the LLM may not raise or drop it unless the user says so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Pure affirmative phrases (English + Hinglish).
_AFFIRMATIVE_EXACT = {
    "yes", "yeah", "yep", "yup", "ya", "y",
    "ok", "okay", "k", "sure", "confirm", "confirmed",
    "go ahead", "proceed", "place it", "place order", "place the order",
    "order it", "order now", "do it", "sounds good", "looks good",
    "yes please", "yes confirm", "yes go ahead", "yes place it", "yes place the order",
    "yes order it", "ok place it", "okay place it", "sure go ahead",
    # Hinglish confirmations
    "haan", "han", "ha", "haa", "ji", "ji haan", "haan ji",
    "theek hai", "thik hai", "kar do", "order kar do", "haan kar do", "haan order kar do",
    "bilkul", "chalega",
}

# Any of these words or digits indicates a modification, condition, or refusal — NOT a pure yes.
_DISQUALIFYING_RE = re.compile(
    r"\b("
    r"but|however|except|instead|rather|unless|wait|hold|stop|no|nope|nah|nahi|mat|cancel|"
    r"make|change|swap|replace|add|remove|delete|less|more|extra|without|also|plus|and|"
    r"two|three|four|five|double|triple|half|spicy|mild|cheaper|different|another|"
    r"par|lekin|magar|badal|hata|aur|do|teen"
    r")\b|\d|\?",
    re.IGNORECASE,
)

# Explicit budget-limit removal by the user.
_CLEAR_LIMIT_RE = re.compile(
    r"\b(no (budget|price|cost) limit|ignore (the )?(budget|limit)|remove (the )?(budget|limit)|"
    r"any price|budget doesn'?t matter|no limit)\b",
    re.IGNORECASE,
)

# Explicit request-stated price cap ("under 300", "below ₹350", "within Rs 150", "300 ke andar").
_MAX_TOTAL_PATTERNS = [
    re.compile(
        r"\b(?:under|below|within|max|maximum|upto|up to|at most|less than|budget(?: of| is)?|limit(?: of| is)?)"
        r"\s*(?:₹|rs\.?|inr)?\s*(\d{2,5})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:₹|rs\.?|inr)\s*(\d{2,5})\s*(?:or less|max|limit|ke andar|se kam)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(\d{2,5})\s*(?:rupees?|rs\.?|₹)?\s*(?:ke andar|se kam|ke neeche)\b",
        re.IGNORECASE,
    ),
]


def is_pure_yes(text: str) -> bool:
    """Return True iff the user's message is an unambiguous confirmation without edits."""
    cleaned = re.sub(r"[^\w\s?]", " ", text.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return False
    if cleaned in _AFFIRMATIVE_EXACT:
        return True
    if _DISQUALIFYING_RE.search(cleaned):
        return False
    # Allow short affirmative phrases starting with yes/ok/confirm/haan (up to 4 words, no disqualifiers)
    words = cleaned.split()
    if len(words) <= 4 and words[0] in {"yes", "yeah", "yep", "yup", "ok", "okay", "sure", "confirm", "haan", "han"}:
        return True
    return False


def extract_stated_max_total(text: str) -> tuple[int | None, bool]:
    """Parse a user-stated price cap from a message.

    Returns (amount, clear_flag):
    - (None, True)  if the user explicitly asked to remove/ignore the price limit
    - (int, False)  if the user stated a cap like 'under 300'
    - (None, False) if the message did not mention a price limit
    """
    if _CLEAR_LIMIT_RE.search(text):
        return None, True
    for pat in _MAX_TOTAL_PATTERNS:
        m = pat.search(text)
        if m:
            val = int(m.group(1))
            if val > 0:
                return val, False
    return None, False


@dataclass
class GenieSessionState:
    """Server-owned per-conversation state enforcing confirmation & budget invariants."""

    turn_index: int = 0
    latest_preview_id: str | None = None
    latest_preview_turn: int | None = None
    reconfirmation_id: str | None = None
    reconfirmation_turn: int | None = None
    stated_max_total: int | None = None
    messages: list[Any] = field(default_factory=list)

    def begin_user_turn(self, user_text: str) -> None:
        self.turn_index += 1
        new_limit, clear_limit = extract_stated_max_total(user_text)
        if clear_limit:
            self.stated_max_total = None
        elif new_limit is not None:
            self.stated_max_total = new_limit

    def on_cart_mutated(self) -> None:
        self.latest_preview_id = None
        self.latest_preview_turn = None
        self.reconfirmation_id = None
        self.reconfirmation_turn = None

    def on_preview_created(self, confirmation_id: str) -> None:
        self.latest_preview_id = confirmation_id
        self.latest_preview_turn = self.turn_index
        self.reconfirmation_id = None
        self.reconfirmation_turn = None

    def on_needs_reconfirmation(self, new_confirmation_id: str) -> None:
        self.latest_preview_id = None
        self.latest_preview_turn = None
        self.reconfirmation_id = new_confirmation_id
        self.reconfirmation_turn = self.turn_index

    def on_order_placed(self) -> None:
        self.latest_preview_id = None
        self.latest_preview_turn = None
        self.reconfirmation_id = None
        self.reconfirmation_turn = None
        self.stated_max_total = None


def effective_max_total(state: GenieSessionState, llm_max_total: int | None) -> int | None:
    """Server code enforces the user's stated max_total; the LLM cannot raise or drop it."""
    if state.stated_max_total is not None:
        if llm_max_total is not None:
            return min(state.stated_max_total, llm_max_total)
        return state.stated_max_total
    return llm_max_total


def check_place_order_gate(
    state: GenieSessionState,
    current_user_text: str,
    confirmation_id: str,
) -> str | None:
    """Return None if place_order is permitted, else a clear refusal reason for the LLM."""
    if state.reconfirmation_id is not None:
        if confirmation_id != state.reconfirmation_id:
            return (
                "Confirmation ID mismatch: you must use the latest reconfirmation_id "
                "after asking the user to confirm again."
            )
        if state.reconfirmation_turn is None or state.turn_index <= state.reconfirmation_turn:
            return (
                "Reconfirmation required: you must ask the user to confirm again in a new message "
                "before calling place_order a second time."
            )
        if not is_pure_yes(current_user_text):
            return (
                "The user's latest message is not an unambiguous 'yes' to the reconfirmation. "
                "Handle any requested edits or ask the user to confirm again."
            )
        return None

    if state.latest_preview_id is None:
        return (
            "No active order preview: call preview_order first, show the summary to the user, "
            "and wait for an explicit 'yes' before calling place_order."
        )
    if confirmation_id != state.latest_preview_id:
        return (
            "Confirmation ID does not match the latest preview_order. "
            "Show the latest preview and get the user's 'yes' first."
        )
    if state.latest_preview_turn is None or state.turn_index <= state.latest_preview_turn:
        return (
            "Cannot call place_order in the same turn as preview_order. "
            "Show the preview to the user and wait for their explicit 'yes' in the next message."
        )
    if not is_pure_yes(current_user_text):
        return (
            "The user's latest message is not an unambiguous 'yes' (edits like 'yes but make it two' "
            "must be applied and previewed again). Do not place the order yet."
        )
    return None
