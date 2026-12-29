#!/usr/bin/env python3
"""Conservative BTC-USD long/flat trend bot for make.fun predicted-crypto-week-02.

Strategy (spot only, no leverage, no perpetuals):
  * Read closed 1-hour candles for BTC-USD from Kraken's public OHLC endpoint.
  * Go long (spend at most 20% of account equity) when the latest closed candle
    closes above the 24-candle simple moving average AND the 24-hour return is
    positive.
  * Close the whole position (sell the exact held quantity) when the latest
    close falls back below the 24-candle moving average.
  * Otherwise hold.

Every order carries client_order_id "mf1.<RACE_COMMIT8>.<n>" where n is a
monotonically increasing counter persisted in state.json beside this script.

Usage:
  CT_API_KEY=... RACE_COMMIT8=abcd1234 python3 live_bot.py            # loop
  CT_API_KEY=... RACE_COMMIT8=abcd1234 python3 live_bot.py --once     # one pass
  python3 live_bot.py --dry-run                                       # no trading API
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60"
DEFAULT_API_BASE = "https://api.predicted.gg"
SYMBOL = "BTC-USD"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "predicted-crypto-week-02-live-bot"
SMA_LEN = 24
RET_LEN = 24
MAX_BUY_FRAC = 0.20  # spend at most 20% of equity on one buy
MIN_ORDER_NOTIONAL = 1.0  # skip dust orders
POLL_SECONDS = 60
HTTP_TIMEOUT = 20
KRAKEN_RETRIES = 3
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)

STATE_PATH = Path(__file__).resolve().parent / "state.json"
_stop = False


def _handle_stop(signum: int, _frame: Any) -> None:
    global _stop
    _stop = True
    log(f"signal {signum} received, stopping after current pass")


def ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"[{ts()}] {msg}", flush=True)


def log_err(msg: str) -> None:
    print(f"[{ts()}] ERROR {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

def http_json(url: str, headers: dict[str, str] | None = None,
              payload: dict[str, Any] | None = None, timeout: int = HTTP_TIMEOUT) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=data, method="GET" if payload is None else "POST", headers=hdrs)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_call(api_base: str, api_key: str, path: str,
             payload: dict[str, Any] | None = None) -> Any:
    try:
        return http_json(
            f"{api_base.rstrip('/')}{path}",
            headers={"Authorization": f"Bearer {api_key}"},
            payload=payload,
        )
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} {path}: {body}") from exc


def fetch_closes() -> tuple[list[float], int]:
    """Closed 1h BTC-USD closes from Kraken (oldest first) plus the open time of
    the latest closed candle. Retries transient failures."""
    last_exc: Exception | None = None
    for attempt in range(1, KRAKEN_RETRIES + 1):
        try:
            doc = http_json(KRAKEN_OHLC_URL)
            if doc.get("error"):
                raise RuntimeError(f"Kraken error: {', '.join(doc['error'])}")
            result = doc.get("result") or {}
            rows = next((v for k, v in result.items() if k != "last" and isinstance(v, list)), None)
            if not rows or len(rows) < 2:
                raise RuntimeError("Kraken returned no OHLC rows")
            # Last row is the still-forming candle; drop it.
            closed = rows[:-1]
            good = [r for r in closed if len(r) > 4 and float(r[4]) > 0.0]
            closes = [float(r[4]) for r in good]
            if len(closes) < SMA_LEN + RET_LEN:
                raise RuntimeError(f"not enough closed candles ({len(closes)})")
            last_closed_open = int(float(good[-1][0]))
            return closes, last_closed_open
        except (HTTPError, URLError, TimeoutError, ValueError, RuntimeError, OSError) as exc:
            last_exc = exc
            log_err(f"Kraken fetch attempt {attempt}/{KRAKEN_RETRIES} failed: {exc}")
            if attempt < KRAKEN_RETRIES:
                time.sleep(2 * attempt)
    raise RuntimeError(f"could not fetch Kraken OHLC: {last_exc}")


# --------------------------------------------------------------------------
# State (order counter)
# --------------------------------------------------------------------------

def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            doc = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("order_counter"), int) and doc["order_counter"] >= 0:
                return {"order_counter": doc["order_counter"]}
        except (OSError, ValueError) as exc:
            log_err(f"state.json unreadable ({exc}); rebuilding from backup value 0")
    return {"order_counter": 0}


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def next_client_order_id(state: dict[str, Any], commit8: str) -> str:
    """Increment and persist the counter BEFORE the order is sent so a crash
    can never cause a client_order_id to be reused."""
    state["order_counter"] = int(state.get("order_counter", 0)) + 1
    save_state(state)
    return f"mf1.{commit8}.{state['order_counter']}"


# --------------------------------------------------------------------------
# Strategy
# --------------------------------------------------------------------------

def compute_signal(closes: list[float]) -> tuple[str | None, float, float, float]:
    """Return (signal, last_close, sma24, ret24).

    signal: "long" when close > sma24 and 24h return > 0, "exit" when close < sma24,
            "hold" otherwise.
    """
    sma = sum(closes[-SMA_LEN:]) / SMA_LEN
    last = closes[-1]
    prev = closes[-1 - RET_LEN]
    ret24 = (last - prev) / prev if prev > 0 else 0.0
    if last > sma and ret24 > 0.0:
        return "long", last, sma, ret24
    if last < sma:
        return "exit", last, sma, ret24
    return "hold", last, sma, ret24


def extract_account(account: dict[str, Any]) -> tuple[float, float]:
    """(equity, cash) from GET /v1/account with tolerant field names."""
    equity = 0.0
    for key in ("equity", "account_equity", "total_equity"):
        try:
            val = float(account.get(key) or 0.0)
        except (TypeError, ValueError):
            val = 0.0
        if math.isfinite(val) and val > 0.0:
            equity = val
            break
    cash = equity
    for key in ("cash", "buying_power", "available_cash", "balance"):
        try:
            val = float(account.get(key) or 0.0)
        except (TypeError, ValueError):
            val = 0.0
        if math.isfinite(val) and val > 0.0:
            cash = val
            break
    return equity, cash


def extract_position(positions_doc: dict[str, Any], symbol: str) -> tuple[float, str]:
    """(qty, qty_text) held in symbol, or (0.0, '0')."""
    items = positions_doc.get("items")
    if not isinstance(items, list):
        items = positions_doc.get("positions")
    if not isinstance(items, list):
        return 0.0, "0"
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("symbol")) == symbol:
            raw = item.get("qty")
            try:
                qty = float(raw)
            except (TypeError, ValueError):
                qty = 0.0
            if math.isfinite(qty) and qty > 0.0:
                return qty, str(raw)
    return 0.0, "0"


def run_pass(dry_run: bool, state: dict[str, Any], api_base: str,
             api_key: str, commit8: str) -> None:
    closes, last_closed_open = fetch_closes()
    age = time.time() - last_closed_open
    signal, price, sma, ret24 = compute_signal(closes)
    ctx = f"{SYMBOL} close={price:.2f} sma{SMA_LEN}={sma:.2f} ret24h={ret24 * 100:+.2f}% signal={signal}"
    # The latest closed 1h candle should be at most ~2h old (it just closed,
    # the current candle is still forming). Older means a stale feed: do not trade.
    if age > 2 * 3600 + 300:
        log_err(f"{ctx} stale feed: latest closed candle is {int(age)}s old; skipping pass")
        return

    if dry_run:
        if signal == "long":
            log(f"DRY-RUN {ctx} would BUY up to {int(MAX_BUY_FRAC * 100)}% equity")
        elif signal == "exit":
            log(f"DRY-RUN {ctx} would SELL any open position (qty held)")
        else:
            log(f"DRY-RUN {ctx} would HOLD")
        return

    account = api_call(api_base, api_key, "/v1/account")
    equity, cash = extract_account(account if isinstance(account, dict) else {})
    if equity <= 0.0:
        log_err(f"{ctx} account equity unavailable/non-positive; skipping pass")
        return
    positions = api_call(api_base, api_key, "/v1/positions")
    qty, qty_text = extract_position(positions if isinstance(positions, dict) else {}, SYMBOL)

    if signal == "long" and qty <= 0.0:
        notional = min(equity * MAX_BUY_FRAC, cash)
        if notional < MIN_ORDER_NOTIONAL:
            log(f"{ctx} BUY skipped: cash/notional {notional:.2f} below minimum; equity={equity:.2f} cash={cash:.2f}")
            return
        coid = next_client_order_id(state, commit8)
        order = {
            "client_order_id": coid,
            "symbol": SYMBOL,
            "asset_class": ASSET_CLASS,
            "side": "buy",
            "type": "market",
            "notional": f"{notional:.2f}",
            "time_in_force": TIME_IN_FORCE,
        }
        try:
            resp = api_call(api_base, api_key, "/v1/orders", payload=order)
        except Exception as exc:  # noqa: BLE001
            log_err(f"{ctx} BUY order {coid} failed: {exc}")
            return
        log(f"{ctx} BUY notional=${notional:.2f} ({int(MAX_BUY_FRAC * 100)}% of equity={equity:.2f}) id={coid} resp={short_resp(resp)}")
    elif signal == "exit" and qty > 0.0:
        coid = next_client_order_id(state, commit8)
        order = {
            "client_order_id": coid,
            "symbol": SYMBOL,
            "asset_class": ASSET_CLASS,
            "side": "sell",
            "type": "market",
            "qty": qty_text,
            "time_in_force": TIME_IN_FORCE,
        }
        try:
            resp = api_call(api_base, api_key, "/v1/orders", payload=order)
        except Exception as exc:  # noqa: BLE001
            log_err(f"{ctx} SELL order {coid} failed: {exc}")
            return
        log(f"{ctx} SELL qty={qty_text} (full close) id={coid} resp={short_resp(resp)}")
    else:
        held = f"qty={qty_text}" if qty > 0.0 else "flat"
        log(f"{ctx} HOLD ({held}, equity={equity:.2f}, cash={cash:.2f})")


def short_resp(resp: Any) -> str:
    try:
        order = resp.get("order") if isinstance(resp, dict) else None
        receipt = resp.get("receipt") if isinstance(resp, dict) else None
        status = (order or {}).get("status", "accepted") if isinstance(order, dict) else "accepted"
        oid = (receipt or {}).get("order_id") or (order or {}).get("id") or "" if isinstance(order, dict) else ""
        return f"status={status} order={oid}"
    except Exception:  # noqa: BLE001
        return "ok"


def main() -> int:
    parser = argparse.ArgumentParser(description="BTC-USD 1h SMA24 trend bot for predicted.gg")
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument("--dry-run", action="store_true", help="read prices, print intent, do not call trading API")
    args = parser.parse_args()

    api_base = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_BASE
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not args.dry_run:
        if not api_key:
            log_err("CT_API_KEY is required (use --dry-run to run without it)")
            return 2
        if not COMMIT8_RE.match(commit8):
            log_err("RACE_COMMIT8 must be 8 hex characters")
            return 2
    elif not COMMIT8_RE.match(commit8):
        commit8 = "dryrun00"

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    state = load_state()
    log(f"start bot symbol={SYMBOL} sma={SMA_LEN} max_buy_frac={MAX_BUY_FRAC} commit8={commit8} "
        f"order_counter={state['order_counter']} dry_run={args.dry_run} once={args.once}")

    while not _stop:
        try:
            run_pass(args.dry_run, state, api_base, api_key, commit8)
        except Exception as exc:  # noqa: BLE001
            log_err(f"pass failed: {exc}")
        if args.once:
            break
        for _ in range(POLL_SECONDS):
            if _stop:
                break
            time.sleep(1)
    log("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
