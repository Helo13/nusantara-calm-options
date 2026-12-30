#!/usr/bin/env python3
"""Bind this repository to a predicted.gg agent via an idempotent resting order."""

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_SLUG = "predicted-options-all-week-01"
BIND_SYMBOL = "BTC-USD"
BIND_ASSET_CLASS = "crypto"
BIND_QTY = "0.0001"
BIND_LIMIT_PRICE = "1"
BIND_TIME_IN_FORCE = "gtc"
REQUEST_TIMEOUT_SEC = 30


def require_env(name: str) -> str:
    """Return a required non-empty environment variable or exit with an error."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the deterministic mf1: bind client_order_id nonce."""
    payload = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def post_bind_order(
    api_url: str,
    api_key: str,
    client_order_id: str,
) -> dict[str, Any]:
    """POST the resting BTC-USD limit buy bind order and return the JSON response."""
    url = f"{api_url.rstrip('/')}/v1/orders"
    body = {
        "client_order_id": client_order_id,
        "symbol": BIND_SYMBOL,
        "asset_class": BIND_ASSET_CLASS,
        "side": "buy",
        "type": "limit",
        "qty": BIND_QTY,
        "limit_price": BIND_LIMIT_PRICE,
        "time_in_force": BIND_TIME_IN_FORCE,
    }
    encoded_body = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=encoded_body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SEC) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"POST /v1/orders failed with HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"POST /v1/orders network error: {exc.reason}") from exc

    data = json.loads(raw)
    if not isinstance(data, dict) or "order" not in data or "receipt" not in data:
        raise RuntimeError("Unexpected response from POST /v1/orders: missing order or receipt")
    return data


def write_predicted_json(path: Path, handle: str, response: dict[str, Any]) -> None:
    """Write PREDICTED.json atomically with handle, order, and receipt."""
    payload = {
        "handle": handle,
        "order": response["order"],
        "receipt": response["receipt"],
    }
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def main() -> int:
    """Execute bind-by-receipt and write PREDICTED.json at the repository root."""
    try:
        api_key = require_env("CT_API_KEY")
        makefun_account_id = require_env("MAKEFUN_ACCOUNT_ID")
        agent_id = require_env("PREDICTED_AGENT_ID")
        handle = require_env("PREDICTED_AGENT_HANDLE")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    slug = os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
    api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL

    client_order_id = compute_bind_nonce(slug, makefun_account_id, agent_id)
    print(f"Submitting bind order client_order_id={client_order_id} to {api_url.rstrip('/')}/v1/orders")

    try:
        response = post_bind_order(api_url, api_key, client_order_id)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    out_path = Path(__file__).resolve().parent / "PREDICTED.json"
    write_predicted_json(out_path, handle, response)
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
