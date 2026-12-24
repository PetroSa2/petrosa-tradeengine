"""A position write never replaces a known strategy or decision with "not known" (#961, #969)."""

from collections.abc import Mapping
from typing import Any

_IDENTITY_FIELDS = ("strategy_id", "decision_id", "closed_by_strategy_id")
_NOT_KNOWN = (None, "", "unknown")


def known_strategy(value: Any) -> str | None:
    """*value* when it names a strategy, else None."""
    return value if isinstance(value, str) and value not in _NOT_KNOWN else None


def unknown_identity_fields(fields: Mapping[str, Any]) -> list[str]:
    """Identity fields present in a write whose value only says "not known"."""
    return [
        key for key in _IDENTITY_FIELDS if key in fields and fields[key] in _NOT_KNOWN
    ]


def without_identity_downgrade(
    fields: Mapping[str, Any], stored: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """*fields* without the unknown identity values that would replace a real one in *stored*.

    With no stored row to compare, every unknown identity value is left out.
    """
    drop = {
        key
        for key in unknown_identity_fields(fields)
        if stored is None or stored.get(key) not in _NOT_KNOWN
    }
    return {key: value for key, value in fields.items() if key not in drop}
