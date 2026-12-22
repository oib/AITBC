"""Pure binding predicates for matching a sealed ESCROW_LOCK to an escrow row."""

from __future__ import annotations

from typing import Any


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _scale_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _present(value: Any) -> bool:
    return value is not None and value != ""


def _field_matches(payload: dict[str, Any], key: str, expected: Any, normalizer: Any) -> bool:
    raw = payload.get(key)
    if not _present(raw):
        return expected is None
    value = normalizer(raw)
    return value is not None and value == expected


def energy_terms_match_row(
    payload: dict[str, Any],
    *,
    protected: bool,
    energy_quote_id: str | None,
    energy_quote_digest: str | None,
    settlement_route: str | None,
    settlement_asset: str | None,
    settlement_unit_scale: int | None,
) -> bool:
    """True when the lock payload carries exactly the row's energy terms.

    Job/buyer/provider/amount identify the escrow, but they do not identify its
    economics. A protected row may bind only to the same signed quote digest
    (or, for pre-digest rows, the same quote id when no digest exists on either
    side). An unprotected row must not adopt a lock carrying energy/settlement
    terms nobody associated with it.
    """
    payload_quote_id = _text_or_none(payload.get("energy_quote_id"))
    payload_quote_digest = _text_or_none(payload.get("energy_quote_digest"))
    row_quote_id = _text_or_none(energy_quote_id)
    row_quote_digest = _text_or_none(energy_quote_digest)
    row_route = _text_or_none(settlement_route)
    row_asset = _text_or_none(settlement_asset)
    row_scale = _scale_or_none(settlement_unit_scale)

    payload_has_energy_terms = any(
        _present(payload.get(key))
        for key in (
            "energy_quote_id",
            "energy_quote_digest",
            "settlement_route",
            "settlement_asset",
            "settlement_unit_scale",
        )
    )
    if not protected:
        return not payload_has_energy_terms
    if not (_present(payload.get("energy_quote_id")) or _present(payload.get("energy_quote_digest"))):
        return False

    if row_quote_digest or _present(payload.get("energy_quote_digest")):
        if not row_quote_digest or not payload_quote_digest or payload_quote_digest != row_quote_digest:
            return False
    elif not row_quote_id or payload_quote_id != row_quote_id:
        return False

    return (
        _field_matches(payload, "settlement_route", row_route, _text_or_none)
        and _field_matches(payload, "settlement_asset", row_asset, _text_or_none)
        and _field_matches(payload, "settlement_unit_scale", row_scale, _scale_or_none)
    )
