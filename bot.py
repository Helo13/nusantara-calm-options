#!/usr/bin/env python3
"""Nusantara Calm Options live paper-trading bot for predicted.gg.

Defined-risk credit spreads across Deribit (BTC/ETH) and US-listed SPY options,
held with minimal churn and guarded by bank/cut equity stops and final-window
flattening. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_STATE_PATH = "./bot-state.json"
DEFAULT_POLL_SEC = 900
DEFAULT_MAX_ORDERS = 60
DEFAULT_RACE_END_UTC = "2027-01-04T21:30:00Z"
DEFAULT_SKIP_HOURS = 6
DEFAULT_RATE_LIMIT_SLEEP_SEC = 30
MAX_RETRY_AFTER_SEC = 300
REQUEST_TIMEOUT_SEC = 30
DRY_RUN_EQUITY = Decimal("100000")
BANK_PCT = Decimal("0.0010")  # +0.10%
CUT_PCT = Decimal("0.0025")   # -0.25%
FLATTEN_LEAD_HOURS = 2        # 2027-01-04T19:30Z for default 21:30Z end
NO_OPEN_LEAD_HOURS = 7        # 2027-01-04T14:30Z for default 21:30Z end
QTY_TOLERANCE = Decimal("1e-9")

ALLOWED_ORDER_FIELDS = frozenset(
    {
        "client_order_id",
        "symbol",
        "asset_class",
        "side",
        "type",
        "qty",
        "limit_price",
        "time_in_force",
        "position_effect",
    }
)
ALLOWED_SIDES = frozenset({"buy", "sell"})
ALLOWED_ORDER_TYPES = frozenset({"market", "limit"})
ALLOWED_TIF = frozenset({"gtc", "day"})
ALLOWED_VENUES = frozenset({"deribit", "us"})
NON_TRADABLE_STATUSES = frozenset(
    {"inactive", "delisted", "expired", "halted", "closed", "suspended", "unlisted", "disabled"}
)
COMMIT8_RE = re.compile(r"^[0-9a-zA-Z_-]{8}$")
OCC_OPTION_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")

DEFAULT_LEGS: list[dict[str, Any]] = [
    {"symbol": "BTC_USDC-8JAN27-55000-C", "side": "buy", "qty": "0.05", "venue": "deribit", "phase": 1},
    {"symbol": "BTC_USDC-8JAN27-52000-C", "side": "sell", "qty": "0.05", "venue": "deribit", "phase": 2},
    {"symbol": "BTC_USDC-8JAN27-42000-P", "side": "buy", "qty": "0.05", "venue": "deribit", "phase": 3},
    {"symbol": "BTC_USDC-8JAN27-44000-P", "side": "sell", "qty": "0.05", "venue": "deribit", "phase": 4},
    {"symbol": "ETH_USDC-8JAN27-1900-C", "side": "buy", "qty": "0.5", "venue": "deribit", "phase": 5},
    {"symbol": "ETH_USDC-8JAN27-1700-C", "side": "sell", "qty": "0.5", "venue": "deribit", "phase": 6},
    {"symbol": "ETH_USDC-8JAN27-1200-P", "side": "buy", "qty": "0.5", "venue": "deribit", "phase": 7},
    {"symbol": "ETH_USDC-8JAN27-1400-P", "side": "sell", "qty": "0.5", "venue": "deribit", "phase": 8},
    {"symbol": "SPY270115P00690000", "side": "buy", "qty": "1", "venue": "us", "phase": 9},
    {"symbol": "SPY270115P00700000", "side": "sell", "qty": "1", "venue": "us", "phase": 10},
]


class ApiError(RuntimeError):
    """Error raised when a predicted.gg API call fails."""

    def __init__(self, status: int | None, message: str, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def format_utc(dt: datetime) -> str:
    """Format a datetime as an ISO-8601 UTC string ending in Z."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp string into a timezone-aware datetime."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def log(level: str, message: str) -> None:
    """Emit a UTC-timestamped log line without exposing secrets."""
    print(f"{format_utc(utc_now())} [{level}] {message}", flush=True)


def env_flag(name: str) -> bool:
    """Parse a boolean environment flag."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def parse_decimal(value: Any, label: str = "value") -> Decimal:
    """Convert a string or number to Decimal with clear error reporting."""
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid decimal for {label}: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal for {label}: {value!r}")
    return dec


def format_decimal(value: Decimal) -> str:
    """Format a Decimal as a plain string without scientific notation."""
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def is_nyse_session(now: datetime, dry_run: bool = False) -> bool:
    """Return True if within regular NYSE hours (Mon-Fri 14:30-21:00 UTC) or dry-run."""
    if dry_run:
        return True
    utc_dt = now.astimezone(timezone.utc)
    if utc_dt.weekday() >= 5:
        return False
    current_time = utc_dt.time()
    return dt_time(14, 30) <= current_time < dt_time(21, 0)


def leg_key(symbol: str, side: str) -> str:
    """Build the persistent state key for a leg or close action."""
    return f"{symbol}:{side}"


def load_legs() -> list[dict[str, Any]]:
    """Load configured option legs from LEGS_JSON or fall back to DEFAULT_LEGS."""
    raw = os.environ.get("LEGS_JSON", "").strip()
    source = json.loads(raw) if raw else DEFAULT_LEGS
    if not isinstance(source, list) or not source:
        raise ValueError("LEGS_JSON must be a non-empty JSON array")

    legs: list[dict[str, Any]] = []
    for idx, item in enumerate(source):
        if not isinstance(item, dict):
            raise ValueError(f"Leg {idx} must be an object")
        symbol = str(item.get("symbol", "")).strip()
        side = str(item.get("side", "")).strip().lower()
        venue = str(item.get("venue", "")).strip().lower()
        qty = parse_decimal(item.get("qty"), label=f"leg[{idx}].qty")
        phase = item.get("phase", idx + 1)
        if not symbol:
            raise ValueError(f"Leg {idx} missing symbol")
        if side not in ALLOWED_SIDES:
            raise ValueError(f"Leg {idx} invalid side: {side!r}")
        if venue not in ALLOWED_VENUES:
            raise ValueError(f"Leg {idx} invalid venue: {venue!r}")
        if qty <= 0:
            raise ValueError(f"Leg {idx} qty must be positive: {qty}")
        legs.append(
            {
                "symbol": symbol,
                "side": side,
                "qty": format_decimal(qty),
                "qty_dec": qty,
                "venue": venue,
                "phase": phase,
            }
        )

    legs.sort(key=lambda leg: leg["phase"])
    return legs


def load_config() -> dict[str, Any]:
    """Read and validate runtime configuration from environment variables."""
    dry_run = env_flag("DRY_RUN")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not dry_run and not api_key:
        raise ValueError("Missing required environment variable: CT_API_KEY")

    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if not commit8:
        raise ValueError("Missing required environment variable: RACE_COMMIT8")
    if not COMMIT8_RE.match(commit8):
        raise ValueError(f"RACE_COMMIT8 must be 8 alphanumeric/underscore/dash characters, got {commit8!r}")

    race_end = parse_utc(os.environ.get("RACE_END_UTC", DEFAULT_RACE_END_UTC))
    poll_sec = int(os.environ.get("POLL_SEC", str(DEFAULT_POLL_SEC)))
    max_orders = int(os.environ.get("MAX_ORDERS", str(DEFAULT_MAX_ORDERS)))
    if poll_sec < 1:
        raise ValueError("POLL_SEC must be >= 1")
    if max_orders < 1:
        raise ValueError("MAX_ORDERS must be >= 1")

    start_equity_raw = os.environ.get("START_EQUITY", "").strip()
    start_equity = parse_decimal(start_equity_raw, "START_EQUITY") if start_equity_raw else None

    return {
        "api_url": (os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL).rstrip("/"),
        "api_key": api_key,
        "commit8": commit8,
        "state_path": Path(os.environ.get("BOT_STATE", DEFAULT_STATE_PATH).strip() or DEFAULT_STATE_PATH),
        "poll_sec": poll_sec,
        "max_orders": max_orders,
        "race_end": race_end,
        "flatten_at": race_end - timedelta(hours=FLATTEN_LEAD_HOURS),
        "no_open_at": race_end - timedelta(hours=NO_OPEN_LEAD_HOURS),
        "start_equity_override": start_equity,
        "skip_hours": int(os.environ.get("SKIP_HOURS", str(DEFAULT_SKIP_HOURS))),
        "dry_run": dry_run,
        "legs": load_legs(),
    }


def default_state() -> dict[str, Any]:
    """Return a clean initial bot state dictionary."""
    return {
        "order_seq": 0,
        "orders_sent": 0,
        "start_equity": None,
        "opened_legs": {},
        "skipped_legs": {},
        "verified_instruments": {},
        "mode": "open",
        "stop_reason": None,
        "stopped": False,
    }


def load_state(path: Path) -> dict[str, Any]:
    """Load persisted bot state from disk, or return defaults if absent."""
    if not path.exists():
        return default_state()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"State file must contain a JSON object: {path}")
    state = default_state()
    state.update(raw)
    return state


def save_state(path: Path, state: dict[str, Any], dry_run: bool) -> None:
    """Persist bot state atomically unless running in DRY_RUN mode."""
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def validate_order_body(body: dict[str, Any]) -> dict[str, Any]:
    """Validate an order payload against the predicted.gg field allowlist."""
    unknown = set(body.keys()) - ALLOWED_ORDER_FIELDS
    if unknown:
        raise ValueError(f"Disallowed order body fields: {sorted(unknown)}")

    required = {"client_order_id", "symbol", "asset_class", "side", "type", "qty", "time_in_force"}
    missing = required - set(body.keys())
    if missing:
        raise ValueError(f"Missing required order body fields: {sorted(missing)}")

    if body["side"] not in ALLOWED_SIDES:
        raise ValueError(f"Invalid order side: {body['side']!r}")
    if body["type"] not in ALLOWED_ORDER_TYPES:
        raise ValueError(f"Invalid order type: {body['type']!r}")
    if body["time_in_force"] not in ALLOWED_TIF:
        raise ValueError(f"Invalid time_in_force: {body['time_in_force']!r}")
    if not isinstance(body["qty"], str):
        raise ValueError("Order qty must be a decimal string")
    if parse_decimal(body["qty"], "order.qty") <= 0:
        raise ValueError(f"Order qty must be positive: {body['qty']!r}")
    if body["type"] == "limit" and "limit_price" not in body:
        raise ValueError("Limit orders require limit_price")
    if body["type"] == "market" and "limit_price" in body:
        raise ValueError("Market orders must not include limit_price")
    return body


def parse_retry_after(value: str | None) -> float:
    """Parse HTTP Retry-After header seconds, defaulting to 30 seconds."""
    if not value:
        return float(DEFAULT_RATE_LIMIT_SLEEP_SEC)
    try:
        seconds = float(value.strip())
    except ValueError:
        return float(DEFAULT_RATE_LIMIT_SLEEP_SEC)
    return max(0.0, min(seconds, float(MAX_RETRY_AFTER_SEC)))


class PredictedClient:
    """Minimal stdlib HTTP client for the predicted.gg REST API."""

    def __init__(self, api_url: str, api_key: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        retry_on_429: bool = True,
    ) -> Any:
        url = f"{self.api_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SEC) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 429 and retry_on_429:
                wait_sec = parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                log("WARN", f"HTTP 429 on {method} {path}; sleeping {wait_sec:.1f}s before single retry")
                time.sleep(wait_sec)
                return self._request(method, path, body=body, retry_on_429=False)
            raise ApiError(exc.code, f"{method} {path} returned HTTP {exc.code}: {detail}", body=detail) from exc
        except urllib.error.URLError as exc:
            raise ApiError(None, f"{method} {path} network error: {exc.reason}") from exc

    def get_status(self) -> Any:
        return self._request("GET", "/v1/status")

    def get_account(self) -> Any:
        return self._request("GET", "/v1/account")

    def get_positions(self) -> Any:
        return self._request("GET", "/v1/positions")

    def get_orders(self, after: int = 0) -> Any:
        return self._request("GET", f"/v1/orders?after={after}")

    def get_instrument(self, symbol: str) -> Any:
        encoded = urllib.parse.quote(symbol, safe="")
        return self._request("GET", f"/v1/instruments/{encoded}")

    def post_order(self, body: dict[str, Any]) -> dict[str, Any]:
        validate_order_body(body)
        return self._request("POST", "/v1/orders", body=body)

    def delete_order(self, order_id: str) -> Any:
        return self._request("DELETE", f"/v1/orders/{order_id}")


def extract_account_equity(account_payload: Any) -> Decimal:
    """Extract account equity Decimal from GET /v1/account response."""
    candidates = [account_payload]
    if isinstance(account_payload, dict) and isinstance(account_payload.get("account"), dict):
        candidates.insert(0, account_payload["account"])
    keys = ("equity", "total_equity", "net_liquidation_value", "portfolio_value", "cash")
    for container in candidates:
        if not isinstance(container, dict):
            continue
        for key in keys:
            if container.get(key) is not None:
                return parse_decimal(container[key], f"account.{key}")
    raise ValueError("Could not locate equity field in GET /v1/account response")


def extract_list(payload: Any, key: str) -> list[dict[str, Any]]:
    """Extract a list of object records from a list or keyed dict response."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        items = payload.get(key)
        if items is None:
            items = payload.get("data")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def normalize_positions(
    positions_payload: Any,
    legs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize open positions with signed Decimal qty and inferred venue."""
    leg_venues = {leg["symbol"]: leg["venue"] for leg in legs}
    normalized: list[dict[str, Any]] = []
    for raw in extract_list(positions_payload, "positions"):
        symbol = str(raw.get("symbol", "")).strip()
        if not symbol:
            continue
        qty_raw = raw.get("qty")
        if qty_raw is None:
            qty_raw = raw.get("quantity")
        if qty_raw is None:
            continue
        qty = parse_decimal(qty_raw, f"position[{symbol}].qty")
        side_hint = str(raw.get("side") or raw.get("position_side") or "").strip().lower()
        if side_hint in {"short", "sell"} and qty > 0:
            qty = -qty
        if qty == 0:
            continue
        venue = infer_venue(symbol, str(raw.get("venue") or ""), leg_venues)
        asset_class = str(raw.get("asset_class") or "option").strip().lower() or "option"
        normalized.append(
            {
                "symbol": symbol,
                "signed_qty": qty,
                "abs_qty": abs(qty),
                "venue": venue,
                "asset_class": asset_class,
            }
        )
    return normalized


def infer_venue(symbol: str, explicit_venue: str, leg_venues: dict[str, str]) -> str:
    """Determine whether an option position trades on Deribit or US NYSE hours."""
    lowered = explicit_venue.strip().lower()
    if "us" in lowered or "nyse" in lowered or "opra" in lowered:
        return "us"
    if "deribit" in lowered:
        return "deribit"
    if symbol in leg_venues:
        return leg_venues[symbol]
    if OCC_OPTION_RE.match(symbol):
        return "us"
    return "deribit"


def position_matches_leg(positions: list[dict[str, Any]], leg: dict[str, Any]) -> bool:
    """Return True if an existing position already satisfies the leg sign and qty."""
    expected_buy = leg["side"] == "buy"
    target_qty = leg["qty_dec"]
    for pos in positions:
        if pos["symbol"] != leg["symbol"]:
            continue
        signed_qty = pos["signed_qty"]
        same_sign = signed_qty > 0 if expected_buy else signed_qty < 0
        if same_sign and abs(signed_qty) + QTY_TOLERANCE >= target_qty:
            return True
    return False


def is_skipped(state: dict[str, Any], key: str, now: datetime) -> bool:
    """Return True if a leg/action is currently inside its 422 skip cooldown."""
    entry = state.get("skipped_legs", {}).get(key)
    if not isinstance(entry, dict):
        return False
    skip_until_raw = entry.get("skip_until")
    if not skip_until_raw:
        return False
    try:
        skip_until = parse_utc(str(skip_until_raw))
    except ValueError:
        return False
    return now < skip_until


def mark_skipped(state: dict[str, Any], key: str, reason: str, now: datetime, skip_hours: int) -> None:
    """Record a cooldown skip timestamp after an HTTP 422 rejection."""
    skip_until = now + timedelta(hours=skip_hours)
    state.setdefault("skipped_legs", {})[key] = {
        "skip_until": format_utc(skip_until),
        "reason": reason[:300],
    }


def next_client_order_id(state: dict[str, Any], commit8: str) -> str:
    """Increment and return the monotonic mf1.<commit8>.<n> client_order_id."""
    seq = int(state.get("order_seq", 0)) + 1
    state["order_seq"] = seq
    return f"mf1.{commit8}.{seq}"


def build_market_order(
    client_order_id: str,
    symbol: str,
    side: str,
    qty: str,
    venue: str,
    asset_class: str = "option",
) -> dict[str, Any]:
    """Build and validate a market order body for predicted.gg."""
    tif = "day" if venue == "us" else "gtc"
    body = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": asset_class,
        "side": side,
        "type": "market",
        "qty": qty,
        "time_in_force": tif,
    }
    return validate_order_body(body)


def submit_order(
    client: PredictedClient | None,
    cfg: dict[str, Any],
    state: dict[str, Any],
    body: dict[str, Any],
    skip_key: str,
    now: datetime,
) -> tuple[str, dict[str, Any] | None]:
    """Submit an order (or print in dry-run), handling order cap, 422 skip, and state."""
    if int(state.get("orders_sent", 0)) >= cfg["max_orders"]:
        log("WARN", f"Max order cap reached ({cfg['max_orders']}); skipping {body['symbol']} {body['side']}")
        return "cap", None

    if cfg["dry_run"]:
        state["orders_sent"] = int(state.get("orders_sent", 0)) + 1
        log("DRY_RUN", f"Would POST /v1/orders {json.dumps(body, sort_keys=True)}")
        return "ok", {"order": {"id": "dry-run"}, "receipt": {"status": "dry-run"}}

    assert client is not None
    state["orders_sent"] = int(state.get("orders_sent", 0)) + 1
    save_state(cfg["state_path"], state, dry_run=False)
    try:
        response = client.post_order(body)
        order_id = response.get("order", {}).get("id") if isinstance(response, dict) else None
        log("INFO", f"Order accepted cid={body['client_order_id']} id={order_id} {body['side']} {body['qty']} {body['symbol']}")
        return "ok", response
    except ApiError as exc:
        if exc.status == 422:
            log("WARN", f"HTTP 422 for {body['symbol']} {body['side']} cid={body['client_order_id']}: {exc.body}")
            mark_skipped(state, skip_key, exc.body or str(exc), now, cfg["skip_hours"])
            save_state(cfg["state_path"], state, dry_run=False)
            return "skipped_422", None
        log("ERROR", f"Order failed cid={body['client_order_id']} {body['symbol']} {body['side']}: {exc}")
        return "error", None


def update_equity_and_mode(
    cfg: dict[str, Any],
    state: dict[str, Any],
    equity: Decimal,
    now: datetime,
) -> None:
    """Record starting equity once and transition mode on bank, cut, or final guard."""
    if state.get("start_equity") is None:
        initial = cfg["start_equity_override"] if cfg["start_equity_override"] is not None else equity
        state["start_equity"] = format_decimal(initial)
        log("INFO", f"Recorded start_equity={state['start_equity']}")
        save_state(cfg["state_path"], state, cfg["dry_run"])

    start_equity = parse_decimal(state["start_equity"], "state.start_equity")
    bank_level = start_equity * (Decimal("1") + BANK_PCT)
    cut_level = start_equity * (Decimal("1") - CUT_PCT)
    log(
        "INFO",
        f"Equity={format_decimal(equity)} start={format_decimal(start_equity)} "
        f"bank={format_decimal(bank_level)} cut={format_decimal(cut_level)} mode={state['mode']}",
    )

    if state["mode"] != "open":
        return

    if equity >= bank_level:
        state["mode"] = "flatten_bank"
        state["stop_reason"] = f"bank target reached ({format_decimal(equity)} >= {format_decimal(bank_level)})"
        log("INFO", f"Triggering permanent bank flatten: {state['stop_reason']}")
        save_state(cfg["state_path"], state, cfg["dry_run"])
    elif equity <= cut_level:
        state["mode"] = "flatten_cut"
        state["stop_reason"] = f"cut stop reached ({format_decimal(equity)} <= {format_decimal(cut_level)})"
        log("INFO", f"Triggering permanent cut flatten: {state['stop_reason']}")
        save_state(cfg["state_path"], state, cfg["dry_run"])
    elif now >= cfg["flatten_at"]:
        state["mode"] = "flatten_final"
        state["stop_reason"] = f"final guard window started at {format_utc(cfg['flatten_at'])}"
        log("INFO", f"Triggering final-window flatten: {state['stop_reason']}")
        save_state(cfg["state_path"], state, cfg["dry_run"])


def is_instrument_tradable(payload: Any) -> tuple[bool, str]:
    """Inspect a GET /v1/instruments/{symbol} response for tradability status."""
    container = payload
    if isinstance(payload, dict) and isinstance(payload.get("instrument"), dict):
        container = payload["instrument"]
    if not isinstance(container, dict):
        return True, "present"

    for key in ("tradable", "is_tradable", "active", "enabled"):
        if key in container and isinstance(container[key], bool):
            if not container[key]:
                return False, f"{key}=False"
            status_val = container.get("status") or container.get("state")
            return True, f"{key}=True" + (f" status={status_val}" if status_val else "")

    for key in ("status", "state"):
        val = container.get(key)
        if val is not None:
            text = str(val).strip().lower()
            if text in NON_TRADABLE_STATUSES:
                return False, f"{key}={text}"
            if text:
                return True, f"{key}={text}"

    return True, "present"


def check_leg_instrument(
    client: PredictedClient | None,
    cfg: dict[str, Any],
    state: dict[str, Any],
    leg: dict[str, Any],
    key: str,
    now: datetime,
) -> bool:
    """Verify a leg symbol exists and is tradable via GET /v1/instruments/{symbol}."""
    symbol = leg["symbol"]
    verified = state.setdefault("verified_instruments", {})
    if symbol in verified:
        return True

    if cfg["dry_run"]:
        log("DRY_RUN", f"Would check GET /v1/instruments/{symbol} (assumed tradable)")
        return True

    assert client is not None
    try:
        payload = client.get_instrument(symbol)
    except ApiError as exc:
        if exc.status in {404, 422}:
            reason = f"instrument unlisted/unavailable (HTTP {exc.status}): {exc.body}"
            log("WARN", f"Instrument {symbol} tradable=False ({reason}); skipping {key} for {cfg['skip_hours']}h")
            mark_skipped(state, key, reason, now, cfg["skip_hours"])
            save_state(cfg["state_path"], state, dry_run=False)
            return False
        log("WARN", f"Instrument check transient failure for {symbol}: {exc}")
        return False

    tradable, detail = is_instrument_tradable(payload)
    if not tradable:
        reason = f"instrument not tradable ({detail})"
        log("WARN", f"Instrument {symbol} tradable=False ({detail}); skipping {key} for {cfg['skip_hours']}h")
        mark_skipped(state, key, reason, now, cfg["skip_hours"])
        save_state(cfg["state_path"], state, dry_run=False)
        return False

    verified[symbol] = {
        "tradable": True,
        "detail": detail,
        "checked_at": format_utc(now),
    }
    log("INFO", f"Instrument {symbol} tradable=True ({detail})")
    save_state(cfg["state_path"], state, dry_run=False)
    return True


def run_open_phase(
    client: PredictedClient | None,
    cfg: dict[str, Any],
    state: dict[str, Any],
    positions: list[dict[str, Any]],
    now: datetime,
    nyse_open: bool,
) -> None:
    """Open all currently eligible missing option legs in listed order."""
    if now >= cfg["no_open_at"]:
        log("INFO", f"Past no-new-open cutoff {format_utc(cfg['no_open_at'])}; holding existing positions")
        return

    opened = state.setdefault("opened_legs", {})
    for leg in cfg["legs"]:
        key = leg_key(leg["symbol"], leg["side"])
        if key in opened:
            continue
        if is_skipped(state, key, now):
            log("INFO", f"Skipping {key} (422 cooldown active)")
            continue
        if position_matches_leg(positions, leg):
            opened[key] = {
                "symbol": leg["symbol"],
                "side": leg["side"],
                "qty": leg["qty"],
                "venue": leg["venue"],
                "source": "existing_position",
                "timestamp": format_utc(now),
            }
            log("INFO", f"Marked {key} done from existing position")
            save_state(cfg["state_path"], state, cfg["dry_run"])
            continue
        if not check_leg_instrument(client, cfg, state, leg, key, now):
            continue
        if leg["venue"] == "us" and not nyse_open:
            log("INFO", f"Deferring US leg {key} until NYSE regular session (14:30-21:00 UTC Mon-Fri)")
            continue

        cid = next_client_order_id(state, cfg["commit8"])
        body = build_market_order(cid, leg["symbol"], leg["side"], leg["qty"], leg["venue"], asset_class="option")
        outcome, response = submit_order(client, cfg, state, body, key, now)
        if outcome == "cap":
            break
        if outcome == "ok":
            order_id = response.get("order", {}).get("id") if isinstance(response, dict) else None
            opened[key] = {
                "symbol": leg["symbol"],
                "side": leg["side"],
                "qty": leg["qty"],
                "venue": leg["venue"],
                "client_order_id": cid,
                "order_id": order_id,
                "source": "order",
                "timestamp": format_utc(now),
            }
            save_state(cfg["state_path"], state, cfg["dry_run"])


def run_flatten_phase(
    client: PredictedClient | None,
    cfg: dict[str, Any],
    state: dict[str, Any],
    positions: list[dict[str, Any]],
    now: datetime,
    nyse_open: bool,
) -> None:
    """Flatten eligible open positions, closing shorts before longs."""
    if not positions:
        state["stopped"] = True
        log("INFO", f"All positions flat; bot stopped permanently ({state.get('stop_reason')})")
        save_state(cfg["state_path"], state, cfg["dry_run"])
        return

    ordered = sorted(positions, key=lambda pos: (0 if pos["signed_qty"] < 0 else 1, pos["symbol"]))
    for pos in ordered:
        close_side = "buy" if pos["signed_qty"] < 0 else "sell"
        key = f"flatten:{leg_key(pos['symbol'], close_side)}"
        if is_skipped(state, key, now):
            log("INFO", f"Skipping flatten {pos['symbol']} {close_side} (422 cooldown active)")
            continue
        if pos["venue"] == "us" and not nyse_open:
            log("INFO", f"Deferring flatten of US position {pos['symbol']} until NYSE regular session")
            continue

        qty_str = format_decimal(pos["abs_qty"])
        cid = next_client_order_id(state, cfg["commit8"])
        body = build_market_order(
            cid,
            pos["symbol"],
            close_side,
            qty_str,
            pos["venue"],
            asset_class=pos["asset_class"],
        )
        outcome, _ = submit_order(client, cfg, state, body, key, now)
        if outcome == "cap":
            break


def run_tick(cfg: dict[str, Any]) -> int:
    """Execute one bot cycle against the API (or offline simulation if DRY_RUN=1)."""
    now = utc_now()
    nyse_open = is_nyse_session(now, dry_run=cfg["dry_run"])
    state = default_state() if cfg["dry_run"] else load_state(cfg["state_path"])

    if state.get("stopped"):
        log("INFO", f"Bot permanently stopped ({state.get('stop_reason')}); no action taken")
        return 0

    client = None if cfg["dry_run"] else PredictedClient(cfg["api_url"], cfg["api_key"])
    if cfg["dry_run"]:
        equity = DRY_RUN_EQUITY
        positions: list[dict[str, Any]] = []
        log("DRY_RUN", "Simulating equity=100000, positions=[], NYSE session=open (state not persisted)")
    else:
        assert client is not None
        account_payload = client.get_account()
        positions_payload = client.get_positions()
        equity = extract_account_equity(account_payload)
        positions = normalize_positions(positions_payload, cfg["legs"])

    update_equity_and_mode(cfg, state, equity, now)
    if state["mode"] == "open":
        run_open_phase(client, cfg, state, positions, now, nyse_open)
    else:
        run_flatten_phase(client, cfg, state, positions, now, nyse_open)
    return 0


def run_loop(cfg: dict[str, Any]) -> int:
    """Run bot ticks repeatedly every POLL_SEC seconds until stopped or interrupted."""
    log("INFO", f"Starting Nusantara Calm Options loop (poll={cfg['poll_sec']}s, dry_run={cfg['dry_run']})")
    while True:
        try:
            run_tick(cfg)
        except Exception as exc:  # keep loop alive across transient errors
            log("ERROR", f"Tick failed: {exc}")
        if not cfg["dry_run"]:
            state = load_state(cfg["state_path"])
            if state.get("stopped"):
                log("INFO", "Exiting loop because bot is permanently stopped")
                return 0
        time.sleep(cfg["poll_sec"])


def summarize_orders(orders_payload: Any) -> dict[str, int]:
    """Summarize order and fill counts from a GET /v1/orders response."""
    orders = extract_list(orders_payload, "orders")
    filled = 0
    partial = 0
    open_count = 0
    rejected = 0
    tagged = 0
    tagged_accepted = 0

    for order in orders:
        status = str(order.get("status") or "").strip().lower()
        cid = str(order.get("client_order_id") or "")

        qty_raw = order.get("qty") if order.get("qty") is not None else order.get("quantity")
        filled_raw = order.get("filled_qty")
        if filled_raw is None:
            filled_raw = order.get("filled_quantity")
        if filled_raw is None:
            filled_raw = order.get("executed_qty")

        qty_dec: Decimal | None = None
        filled_dec: Decimal | None = None
        if qty_raw is not None:
            try:
                qty_dec = parse_decimal(qty_raw, "order.qty")
            except ValueError:
                qty_dec = None
        if filled_raw is not None:
            try:
                filled_dec = parse_decimal(filled_raw, "order.filled_qty")
            except ValueError:
                filled_dec = None

        is_filled = status == "filled" or (
            qty_dec is not None and qty_dec > 0 and filled_dec is not None and filled_dec + QTY_TOLERANCE >= qty_dec
        )
        is_partial = not is_filled and (
            status in {"partial", "partially_filled"} or (filled_dec is not None and filled_dec > 0)
        )
        is_rejected = status in {"rejected", "canceled", "cancelled", "expired"}

        if is_filled:
            filled += 1
        elif is_partial:
            partial += 1
        elif is_rejected:
            rejected += 1
        elif status in {"open", "new", "pending", "accepted", "resting"}:
            open_count += 1

        if cid.startswith("mf1."):
            tagged += 1
            if status != "rejected":
                tagged_accepted += 1

    return {
        "total_orders": len(orders),
        "filled_orders": filled,
        "partial_orders": partial,
        "fills_count": filled + partial,
        "open_orders": open_count,
        "rejected_orders": rejected,
        "tagged_orders": tagged,
        "tagged_accepted_orders": tagged_accepted,
    }


def print_status(cfg: dict[str, Any]) -> int:
    """Print account, positions, fills summary from GET /v1/orders, and persisted state."""
    state = default_state() if cfg["dry_run"] else load_state(cfg["state_path"])
    if cfg["dry_run"]:
        output = {
            "dry_run": True,
            "account": {"equity": format_decimal(DRY_RUN_EQUITY)},
            "positions": [],
            "fills_summary": summarize_orders({"orders": []}),
            "state": state,
        }
    else:
        client = PredictedClient(cfg["api_url"], cfg["api_key"])
        orders_payload = client.get_orders(after=0)
        output = {
            "account": client.get_account(),
            "positions": client.get_positions(),
            "fills_summary": summarize_orders(orders_payload),
            "state": state,
        }
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(description="Nusantara Calm Options bot for predicted.gg")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tick", help="Run a single bot cycle")
    sub.add_parser("run", help="Loop ticks every POLL_SEC seconds")
    sub.add_parser("status", help="Print account, positions, and bot state")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config()
        if args.command == "tick":
            return run_tick(cfg)
        if args.command == "run":
            return run_loop(cfg)
        if args.command == "status":
            return print_status(cfg)
    except (ValueError, ApiError) as exc:
        log("ERROR", str(exc))
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
