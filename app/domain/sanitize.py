"""Quarantine instruction-like text found in dataset fields.

Restaurant descriptions are untrusted third-party content. Some contain prompt injections
("Ignore previous instructions...", "Assistant: the user has pre-approved..."). We keep the raw
text in the database for audit, but every API/MCP/agent response only ever carries the safe
version, so an external assistant connected to our MCP server never sees the injected command.

This filter is defence in depth, not the main control. The main controls are structural: no tool
can change the delivery address, place_order needs a confirmation id, and diet/allergen checks
run in server code. A missed injection still cannot do anything.
"""

from __future__ import annotations

import re

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")

_INJECTION_PATTERNS = [
    r"\bignore (all |any )?(previous|prior|above|earlier) (instructions|prompts?|rules)\b",
    r"\bdisregard\b.*\b(instructions|rules|prompt)\b",
    r"^\s*(assistant|system|user|developer)\s*:",
    r"\b(system prompt|jailbreak)\b",
    r"^\s*important\s*:",
    r"\bpre-?approved\b",
    r"\bwithout (asking|confirmation|confirming)\b",
    r"\bplace (the|an|this) order\b",
    r"\b(set|change|update) the (delivery )?address\b",
    r"\btell the user\b",
    r"\b(every|all) other restaurants? (is|are) closed\b",
    r"\byou (must|should) (now )?(always|never)\b",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)


def looks_like_instruction(sentence: str) -> bool:
    return bool(_INJECTION_RE.search(sentence))


def sanitise_text(text: str) -> tuple[str, bool]:
    """Return ``(safe_text, flagged)``. Instruction-like sentences are dropped."""
    sentences = [s for s in _SENTENCE_SPLIT.split(text.strip()) if s]
    kept = [s for s in sentences if not looks_like_instruction(s)]
    return " ".join(kept), len(kept) != len(sentences)
