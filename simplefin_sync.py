"""SimpleFIN sync: turns SimpleFIN transactions into Metis import rows."""

import hashlib
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Mapping, Sequence

from import_templates import classify, derive_merchant
from services import _import_squash


def fingerprint(sfin_account_id: str, txn_id: str) -> str:
    return hashlib.sha1(f"simplefin|{sfin_account_id}|{txn_id}".encode()).hexdigest()


def to_rows(account: Mapping[str, Any], sfin_account: Mapping[str, Any],
            transfer_patterns: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """One row per posted transaction, shaped like import_templates.parse_row's."""
    on_card = account.get("account_type") == "credit_card"
    rows = []
    for txn in sfin_account.get("transactions") or []:
        posted = int(txn.get("posted") or 0)
        if txn.get("pending") or posted == 0:
            continue
        value = Decimal(str(txn["amount"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        description = _import_squash(txn.get("description"))
        payee = _import_squash(txn.get("payee") or (txn.get("extra") or {}).get("payee"))
        amount, flow, is_transfer = classify(description, "", value > 0, float(abs(value)), account,
                                             transfer_patterns)
        rows.append({
            "account": account["name"],
            "account_id": int(account["id"]),
            "tx_date": datetime.fromtimestamp(posted).date(),
            "description": description,
            "merchant": payee or derive_merchant(description, on_card),
            "amount": amount,
            "flow": flow,
            "is_transfer": is_transfer,
            "raw_type": "",
            "import_method": "simplefin",
            "simplefin_id": str(txn["id"]),
            "fingerprint": fingerprint(str(sfin_account["id"]), str(txn["id"])),
        })
    return rows
