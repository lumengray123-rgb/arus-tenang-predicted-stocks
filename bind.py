#!/usr/bin/env python3
"""Bind-by-receipt helper for predicted-stocks-week-01.

What binding means here
-----------------------
make.fun needs proof that a predicted.gg agent belongs to a particular
make.fun entry, without any OAuth account linking.  The proof is a
resting order whose client_order_id is a deterministic nonce that only
the entry owner could have computed for that agent:

    nonce = "mf1:" + base32(sha256(
        "makefun predicted bind v1\n"
        + competition_slug + "\n"
        + makefun_account_id + "\n"
        + agent_id))[:40]

with lowercase, unpadded RFC 4648 base32, giving a 44-character id
matching ^mf1:[a-z2-7]{40}$.

The order itself is engineered to never fill and to be placeable at
any hour: a limit buy of 0.0001 BTC-USD at a limit price of 1, good
till cancelled.  Crypto trades 24/7 on predicted.gg, so the bind works
outside US market hours (a stock order would be rejected with
session_closed), and at a price of one dollar it will never execute,
so the stock-only gate (out_of_class_fills == 0) stays clean.

The venue answers with the accepted order plus a signed receipt.
Both, together with the agent handle (api.predicted.gg resolves agents
by handle), are written to PREDICTED.json at the repository root:

    {"handle": "<agent-handle>", "order": {...}, "receipt": {...}}

That file is committed and later copied to /output by main.py.

Usage (manual, once per agent)
------------------------------
    PREDICTED_CREDENTIALS_FILE=<credentials.json> python3 bind.py \
        --account-id <makefun-account-id> \
        --agent-id <predicted-agent-id> \
        --handle <agent-handle> \
        --receipt PREDICTED.json

Add --dry-run to print the nonce and payload without sending anything.
Re-running with the same nonce is safe: client_order_id is the venue's
idempotency key, so the original acceptance is replayed rather than a
second resting order being created.  Never place a second bind order
with a different nonce for the same entry, and never cancel the
resting order before the deadline reading.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SLUG = "predicted-stocks-week-01"
DEFAULT_API_BASE = "https://api.predicted.gg"


def bind_nonce(competition_slug: str, account_id: str, agent_id: str) -> str:
    """Compute the deterministic 44-character bind nonce from RULES.txt."""
    material = (
        "makefun predicted bind v1\n"
        + competition_slug + "\n"
        + account_id + "\n"
        + agent_id
    )
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return "mf1:" + encoded[:40]


def bind_order_payload(nonce: str) -> dict:
    """The far-below-touch resting order that carries the nonce."""
    return {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.0001",
        "limit_price": "1",
    }


def _find_api_key(node: object) -> str | None:
    """Locate an API key in a credentials JSON document (any nesting)."""
    preferred = (
        "api_key", "apikey", "PREDICTED_API_KEY", "CT_API_KEY",
        "bearer", "token", "key", "authorization",
    )
    if isinstance(node, dict):
        for name in preferred:
            value = node.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in node.values():
            found = _find_api_key(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_api_key(item)
            if found:
                return found
    return None


def load_api_key() -> str:
    """API key from the environment or the credentials file; never logged."""
    key = (
        os.environ.get("CT_API_KEY")
        or os.environ.get("PREDICTED_API_KEY")
        or ""
    ).strip()
    if not key:
        cred_path = os.environ.get("PREDICTED_CREDENTIALS_FILE", "").strip()
        if cred_path:
            document = json.loads(Path(cred_path).read_text(encoding="utf-8"))
            key = _find_api_key(document) or ""
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return key


def post_order(api_base: str, api_key: str, payload: dict) -> dict:
    """POST /v1/orders and return the {order, receipt} acceptance."""
    request = urllib.request.Request(
        api_base.rstrip("/") + "/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "arus-tenang-equities-bind/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        raise SystemExit(f"bind order rejected: HTTP {exc.code} {body[:400]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SystemExit(
            "bind order outcome unknown (network error). Re-running this "
            "script with the same arguments is safe: the nonce is the "
            f"idempotency key. Detail: {exc.__class__.__name__}"
        ) from exc
    answer = json.loads(text)
    if not isinstance(answer, dict) or "order" not in answer or "receipt" not in answer:
        raise SystemExit("unexpected bind response shape; PREDICTED.json not written")
    return answer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Place the predicted.gg bind-by-receipt resting order "
                    "and write PREDICTED.json."
    )
    parser.add_argument("--slug", default=DEFAULT_SLUG,
                        help="competition slug (default: %(default)s)")
    parser.add_argument("--account-id", required=True,
                        help="make.fun account id used in the nonce")
    parser.add_argument("--agent-id", required=True,
                        help="predicted.gg agent id used in the nonce")
    parser.add_argument("--handle", required=True,
                        help="predicted.gg agent handle stored in PREDICTED.json")
    parser.add_argument("--receipt", default="PREDICTED.json",
                        help="where to write the bind file (default: %(default)s)")
    parser.add_argument("--api-base",
                        default=os.environ.get("PREDICTED_API_URL")
                        or os.environ.get("CT_API_URL")
                        or DEFAULT_API_BASE,
                        help="predicted.gg API base URL")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the nonce and payload; send nothing")
    args = parser.parse_args(argv)

    nonce = bind_nonce(args.slug, args.account_id, args.agent_id)
    payload = bind_order_payload(nonce)
    print(f"bind nonce: {nonce}")

    if args.dry_run:
        print("dry run, payload that would be sent:")
        print(json.dumps(payload, indent=2))
        return 0

    api_key = load_api_key()
    if not api_key:
        print("no API key found (set PREDICTED_CREDENTIALS_FILE or CT_API_KEY)",
              file=sys.stderr)
        return 2

    answer = post_order(args.api_base, api_key, payload)
    document = {
        "handle": args.handle,
        "order": answer["order"],
        "receipt": answer["receipt"],
    }
    receipt_path = Path(args.receipt)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = receipt_path.with_suffix(receipt_path.suffix + ".tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, receipt_path)
    print(f"bind order accepted; wrote {receipt_path} for handle {args.handle}")
    print("commit PREDICTED.json at the repository root; do not cancel "
          "the resting bind order before the deadline")
    return 0


if __name__ == "__main__":
    sys.exit(main())
