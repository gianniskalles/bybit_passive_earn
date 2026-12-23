"""carry/keycheck.py — is the carry's own API key fit for real money?

GET /v5/user/query-api describes the key that signs the call. A key without a
bound IP expires after 90 days (and works from anywhere); so does a bound one
after the account's password was changed. One that can withdraw or transfer
could move the funds. `/live enable` and the CLI refuse such a key; the daily
summary and `preflight carry-key` report it.

The shape is Bybit's documentation, not yet a recorded answer: whatever
cannot be read is a problem, never "fine".
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Optional, Tuple

EXPIRY_WARN_DAYS = 14
MOVES_FUNDS = ("Withdraw", "AccountTransfer", "SubMemberTransfer")
# Bybit's answers that mean the key itself is refused (the v5 error page).
_KEY_CODES = re.compile(r"retCode=(10003|10004|10005|10010|33004)\b")


def key_refused(error: str) -> bool:
    return bool(_KEY_CODES.search(error)) or "credentials not set" in error


def fetch(client) -> Dict:
    return client.get_api_key_info()


def inspect(info: Mapping, now_ms: int) -> Tuple[List[str], str]:
    """(problems, one line describing the key; never the key itself)."""
    p: List[str] = []
    ips = info.get("ips")
    bound = isinstance(ips, list) and bool(ips) and "*" not in ips
    perms = info.get("permissions")
    if not isinstance(perms, Mapping):
        p.append("API key permissions unreadable")
        perms = {}
    wallet = perms.get("Wallet") or []
    moves = [x for x in MOVES_FUNDS if x in wallet]
    if moves:
        p.append(f"API key can move funds ({', '.join(moves)}): the carry never needs it")
    if info.get("readOnly") != 0:
        p.append(f"API key is not Read-Write (readOnly={info.get('readOnly')!r})")
    if info.get("isMaster") is not False:
        p.append("API key is not a subaccount's (isMaster is not false)")
    line = f"IP bound to {len(ips)} address(es)" if bound else "NO IP bound"
    if not bound:
        p.append("API key has no bound IP: it works from anywhere and expires after 90 days")
    end = _expiry(info)
    if end is not None:
        days = int((end.timestamp() * 1000 - now_ms) // 86_400_000)
        line += f", expires {end:%Y-%m-%d} ({days} days)"
        if days <= EXPIRY_WARN_DAYS:
            p.append(f"API key expires in {days} days ({end:%Y-%m-%d})")
    elif not bound:                         # it does expire: when is unknown
        line += ", expiry unreadable"
        p.append("API key expiry unreadable")
    return p, line


def _expiry(info: Mapping) -> Optional[datetime]:
    """None = no date given. Bybit answers 1970-01-01 (and deadlineDay -2) for
    a key that never expires."""
    try:
        end = datetime.fromisoformat(str(info["expiredAt"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return end if end.year > 1970 else None


def check(client, now_ms: int) -> Tuple[List[str], str]:
    try:
        return inspect(fetch(client), now_ms)
    except Exception as e:                                          # noqa: BLE001
        return [f"API key could not be checked: {type(e).__name__}: {e}"], "unreadable"
