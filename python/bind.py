#!/usr/bin/env python3
"""Bind a fresh predicted.gg agent to this make.fun entry by receipt.

Computes the deterministic bind nonce

    mf1: + first 40 chars of lowercase unpadded RFC 4648
          base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                        + makefun_account_id + "\\n" + agent_id))

places one far-below-touch resting limit buy on BTC-USD (qty 0.0001,
limit price 1, gtc) carrying that nonce as client_order_id -- an order
that works around the clock and never fills, so it opens no position and
adds no fill -- and writes PREDICTED.json ({handle, order, receipt}) at
the repository root for the sandbox entrypoint to copy to /output.

Environment (never commit keys):
  CT_API_KEY              API key of the fresh predicted.gg agent
  MAKEFUN_ACCOUNT_ID      make.fun account id this entry belongs to
  PREDICTED_AGENT_ID      predicted.gg agent_id being bound
  PREDICTED_AGENT_HANDLE  predicted.gg handle of that agent
  PREDICTED_API_URL       API base URL (default https://api.predicted.gg)
  COMPETITION_SLUG        Optional override (default predicted-perps-week-01)
  PREDICTED_JSON_PATH     Optional output path (default repo-root PREDICTED.json)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

USER_AGENT = "selat-arus-perps-bind/1.0"


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is required")
    return value


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    material = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return "mf1:" + encoded[:40]


def main() -> int:
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "").strip() \
        or "predicted-perps-week-01"
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or "https://api.predicted.gg").rstrip("/")

    nonce = bind_nonce(slug, account_id, agent_id)
    order_request = {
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
        f"{base_url}/v1/orders",
        data=json.dumps(order_request).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            accepted = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"bind order refused: HTTP {exc.code}: {body[:400]}",
              file=sys.stderr)
        return 1

    order = accepted.get("order") if isinstance(accepted, dict) else None
    receipt = accepted.get("receipt") if isinstance(accepted, dict) else None
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print(f"unexpected bind response shape: {str(accepted)[:400]}",
              file=sys.stderr)
        return 1

    here = os.path.dirname(os.path.abspath(__file__))
    out_path = os.environ.get("PREDICTED_JSON_PATH", "").strip() or os.path.join(
        os.path.dirname(here), "PREDICTED.json")
    document = {"handle": handle, "order": order, "receipt": receipt}
    with open(out_path, "w", encoding="utf-8") as handle_file:
        json.dump(document, handle_file, indent=2)
        handle_file.write("\n")

    print(json.dumps({
        "handle": handle,
        "nonce": nonce,
        "symbol": order.get("symbol"),
        "status": order.get("status"),
        "has_receipt": bool(receipt.get("signature") or receipt),
        "path": out_path,
        "bytes": os.path.getsize(out_path),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
