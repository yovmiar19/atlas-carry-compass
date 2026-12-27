"""Bind the fresh predicted.gg agent to this make.fun entry.

Places exactly one far-below-touch resting limit buy on BTC-USD
(qty 0.0001 at $1, good-til-cancelled) whose client_order_id is the
deterministic bind nonce for this competition, account and agent. The
order never fills, so it adds no out-of-class fill; the signed receipt
it returns is written, with the agent handle, to PREDICTED.json at the
repository root.

Environment (never commit any of these values):
  CT_API_KEY              predicted.gg agent API key
  MAKEFUN_ACCOUNT_ID      make.fun account id
  PREDICTED_AGENT_ID      predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE  predicted.gg agent handle
Optional: COMPETITION_SLUG, PREDICTED_API_URL, PREDICTED_OUT
"""

import base64
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

SLUG_DEFAULT = "predicted-forex-week-01"
API_DEFAULT = "https://api.predicted.gg"


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = (
        f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    ).encode()
    encoded = base64.b32encode(
        hashlib.sha256(preimage).digest()).decode().rstrip("=").lower()
    return "mf1:" + encoded[:40]


def need(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing environment variable {name}")
    return value


def main() -> int:
    slug = os.environ.get("COMPETITION_SLUG", SLUG_DEFAULT).strip() \
        or SLUG_DEFAULT
    api = (os.environ.get("PREDICTED_API_URL", "").strip()
           or API_DEFAULT).rstrip("/")
    handle = need("PREDICTED_AGENT_HANDLE")
    nonce = bind_nonce(slug, need("MAKEFUN_ACCOUNT_ID"),
                       need("PREDICTED_AGENT_ID"))
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    request = urllib.request.Request(
        api + "/v1/orders",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + need("CT_API_KEY"),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "atlas-carry-compass-bind",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        accepted = json.loads(response.read().decode())
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("unexpected order response: no order/receipt pair")
    out = Path(os.environ.get(
        "PREDICTED_OUT",
        Path(__file__).resolve().parent.parent / "PREDICTED.json"))
    out.write_text(json.dumps(
        {"handle": handle, "order": order, "receipt": receipt},
        indent=2) + "\n")
    print(f"bind order resting for @{handle}: {nonce} -> {out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - report and exit nonzero
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
