"""Recognising one transaction brought in by two import methods (csv and simplefin)."""

import re
from datetime import date, datetime
from typing import Any, Dict, Mapping, Sequence

DATE_WINDOW_DAYS = 3
MIN_CONTAINED = 4

_DIGITS_AND_PUNCTUATION = re.compile(r"[\d\W_]+", re.UNICODE)


def normalize(text: str) -> str:
    """Upper case, digits and punctuation removed, whitespace collapsed."""
    words = (_DIGITS_AND_PUNCTUATION.sub("", word) for word in str(text or "").upper().split())
    return " ".join(word for word in words if word)


def texts_match(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Merchants equal, or one row's merchant or description (at least 4
    characters) inside the other's description, all normalized. Descriptions
    count because each source names merchants its own way, while a bank's
    export usually only adds to the description its feed sends."""
    merchant_a, merchant_b = normalize(a.get("merchant")), normalize(b.get("merchant"))
    if merchant_a and merchant_a == merchant_b:
        return True
    description_a, description_b = normalize(a.get("description")), normalize(b.get("description"))
    for text, other in ((merchant_a, description_b), (merchant_b, description_a),
                        (description_a, description_b), (description_b, description_a)):
        if len(text) >= MIN_CONTAINED and text in other:
            return True
    return False


def _as_date(value: Any) -> date:
    return value.date() if isinstance(value, datetime) else value


def _cents(amount: Any) -> int:
    return round(float(amount) * 100)


def pair_rows(incoming: Sequence[Mapping[str, Any]], existing: Sequence[Mapping[str, Any]]) -> Dict[int, int]:
    """Index in `incoming` -> id of the `existing` row it is a copy of. Same signed
    amount to the cent, dates within 3 days, matching text; closest date first,
    then lower id; each existing row pairs at most once."""
    pairs: Dict[int, int] = {}
    used: set = set()
    for index, row in enumerate(incoming):
        when, cents = _as_date(row["tx_date"]), _cents(row["amount"])
        best = None
        for candidate in existing:
            candidate_id = int(candidate["id"])
            if candidate_id in used or _cents(candidate["amount"]) != cents:
                continue
            gap = abs((_as_date(candidate["tx_date"]) - when).days)
            if gap > DATE_WINDOW_DAYS or not texts_match(row, candidate):
                continue
            if best is None or (gap, candidate_id) < best:
                best = (gap, candidate_id)
        if best is not None:
            pairs[index] = best[1]
            used.add(best[1])
    return pairs
