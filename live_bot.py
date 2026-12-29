#!/usr/bin/env python3
"""Three-symbol spot long/flat trend bot for make.fun predicted-crypto-week-02.

Symbols (all crypto spot, no leverage, no perpetuals):
  * BTC-USD  (Kraken pair XBTUSD)
  * ETH-USD  (Kraken pair ETHUSD)
  * SOL-USD  (Kraken pair SOLUSD)

Strategy, same rule evaluated independently for each symbol every pass:
  * Read closed 1-hour candles for the symbol from Kraken's public OHLC endpoint.
  * Go long when the latest closed candle closes above its 24-candle simple
    moving average AND its 24-hour return is positive. Buy size is 25% of
    account equity (the platform cap per opening order):
    qty = 0.25 * equity / last close, rounded down to the symbol's accepted
    quantity precision (start at 6 decimals; if an order is refused for
    precision, retry with fewer decimals).
  * Close that symbol's position (sell the exact quantity held for that symbol)
    when its latest close falls back below its 24-candle moving average.
  * Otherwise hold. A position in one symbol never blocks or triggers trades in
    another symbol.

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
from decimal import Decimal, InvalidOperation, ROUND_DOWN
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

KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60"
DEFAULT_API_BASE = "https://api.predicted.gg"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "predicted-crypto-week-02-live-bot"
SMA_LEN = 24
RET_LEN = 24
MAX_BUY_FRAC = 0.25  # spend at most 25% of equity on one buy (platform cap)
MIN_ORDER_NOTIONAL = 1.0  # skip dust orders
POLL_SECONDS = 60
HTTP_TIMEOUT = 20
KRAKEN_RETRIES = 3
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)

# (platform symbol, Kraken pair)
SYMBOLS: tuple[tuple[str, str], ...] = (
    ("BTC-USD", "XBTUSD"),
    ("ETH-USD", "ETHUSD"),
    ("SOL-USD", "SOLUSD"),
)
QTY_DECIMALS = 6  # first precision attempt; fewer decimals on precision refusal
PRECISION_ATTEMPTS = tuple(range(QTY_DECIMALS, -1, -1))
PRECISION_ERROR_HINTS = (
    "precision", "decimal", "lot", "step", "increment", "too many", "scale",
)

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


def fetch_closes(pair: str) -> tuple[list[float], int]:
    """Closed 1h closes for a Kraken pair (oldest first) plus the open time of
    the latest closed candle. Retries transient failures."""
    url = KRAKEN_OHLC_URL.format(pair=pair)
    last_exc: Exception | None = None
    for attempt in range(1, KRAKEN_RETRIES + 1):
        try:
            doc = http_json(url)
            if doc.get("error"):
                raise RuntimeError(f"Kraken error: {', '.join(doc['error'])}")
            result = doc.get("result") or {}
            rows = next((v for k, v in result.items() if k != "last" and isinstance(v, list)), None)
            if not rows or len(rows) < 2:
                raise RuntimeError(f"Kraken returned no OHLC rows for {pair}")
            # Last row is the still-forming candle; drop it.
            closed = rows[:-1]
            good = [r for r in closed if len(r) > 4 and float(r[4]) > 0.0]
            closes = [float(r[4]) for r in good]
            if len(closes) < SMA_LEN + RET_LEN:
                raise RuntimeError(f"not enough closed candles ({len(closes)}) for {pair}")
            last_closed_open = int(float(good[-1][0]))
            return closes, last_closed_open
        except (HTTPError, URLError, TimeoutError, ValueError, RuntimeError, OSError) as exc:
            last_exc = exc
            log_err(f"Kraken fetch {pair} attempt {attempt}/{KRAKEN_RETRIES} failed: {exc}")
            if attempt < KRAKEN_RETRIES:
                time.sleep(2 * attempt)
    raise RuntimeError(f"could not fetch Kraken OHLC for {pair}: {last_exc}")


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


def _decimal_text(value: Any) -> str | None:
    """Plain fixed-point decimal string for a quantity, or None if invalid.
    Avoids scientific notation (e.g. 5e-05) that venues reject."""
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return f"{dec:f}"


def extract_position(positions_doc: dict[str, Any], symbol: str) -> tuple[float, str]:
    """(qty, qty_text) held in symbol, or (0.0, '0').

    Tolerant of the positions payload shapes: a list under "items" or
    "positions", or a dict keyed by symbol. Entries with qty null, 0 or
    unparseable are treated as flat and never block another symbol.
    """
    items = positions_doc.get("items")
    if not isinstance(items, list) and not isinstance(items, dict):
        items = positions_doc.get("positions")
    if isinstance(items, dict):
        # Symbol-keyed map: {"BTC-USD": {"qty": "0.1"}} or {"BTC-USD": "0.1"}
        entry = items.get(symbol)
        if isinstance(entry, dict):
            entry = entry.get("qty")
        text = _decimal_text(entry)
        return (float(text), text) if text else (0.0, "0")
    if not isinstance(items, list):
        return 0.0, "0"
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("symbol")) == symbol:
            text = _decimal_text(item.get("qty"))
            if text:
                return float(text), text
    return 0.0, "0"


def buy_qty_text(budget: float, price: float, decimals: int) -> str | None:
    """qty = budget / price rounded DOWN to `decimals` decimals, as a plain
    decimal string, or None if the result is zero or unparseable."""
    try:
        price_d = Decimal(str(price))
        if price_d <= 0:
            return None
        raw = Decimal(str(budget)) / price_d
        qty = raw.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError):
        return None
    if qty <= 0:
        return None
    return f"{qty:f}"


def is_precision_error(msg: str) -> bool:
    low = msg.lower()
    return any(hint in low for hint in PRECISION_ERROR_HINTS)


def place_buy(api_base: str, api_key: str, commit8: str, state: dict[str, Any],
              symbol: str, ctx: str, price: float, budget: float) -> float:
    """Send a market buy for `budget` USD of symbol, retrying with fewer
    quantity decimals if the venue refuses the quantity for precision.
    Returns the USD notional actually spent (0.0 on failure/none)."""
    for decimals in PRECISION_ATTEMPTS:
        qty_text = buy_qty_text(budget, price, decimals)
        if qty_text is None:
            log(f"{ctx} BUY skipped: qty rounds to zero at {decimals} decimals (budget=${budget:.2f} price={price})")
            return 0.0
        notional = float(qty_text) * price
        if notional < MIN_ORDER_NOTIONAL:
            log(f"{ctx} BUY skipped: notional ${notional:.2f} below minimum (qty={qty_text})")
            return 0.0
        coid = next_client_order_id(state, commit8)
        order = {
            "client_order_id": coid,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": "buy",
            "type": "market",
            "qty": qty_text,
            "time_in_force": TIME_IN_FORCE,
        }
        try:
            resp = api_call(api_base, api_key, "/v1/orders", payload=order)
        except Exception as exc:  # noqa: BLE001
            if decimals > 0 and is_precision_error(str(exc)):
                log_err(f"{ctx} BUY {coid} refused at {decimals} decimals (qty={qty_text}); retrying with fewer decimals: {exc}")
                continue
            log_err(f"{ctx} BUY order {coid} failed: {exc}")
            return 0.0
        log(f"{ctx} BUY qty={qty_text} (~${notional:.2f}, {int(MAX_BUY_FRAC * 100)}% of equity, {decimals}dp) id={coid} resp={short_resp(resp)}")
        return notional
    log_err(f"{ctx} BUY failed: all quantity precisions refused")
    return 0.0


def place_sell(api_base: str, api_key: str, commit8: str, state: dict[str, Any],
               symbol: str, ctx: str, qty_text: str) -> bool:
    coid = next_client_order_id(state, commit8)
    order = {
        "client_order_id": coid,
        "symbol": symbol,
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
        return False
    log(f"{ctx} SELL qty={qty_text} (full close) id={coid} resp={short_resp(resp)}")
    return True


def run_pass(dry_run: bool, state: dict[str, Any], api_base: str,
             api_key: str, commit8: str) -> None:
    # Gather market data for every symbol first; a stale or failed feed only
    # skips that symbol, never the others.
    market: list[tuple[str, list[float], int]] = []
    for symbol, pair in SYMBOLS:
        try:
            closes, last_closed_open = fetch_closes(pair)
        except Exception as exc:  # noqa: BLE001
            log_err(f"{symbol} skipped this pass: {exc}")
            continue
        market.append((symbol, closes, last_closed_open))

    if dry_run:
        for symbol, closes, last_closed_open in market:
            age = time.time() - last_closed_open
            signal, price, sma, ret24 = compute_signal(closes)
            ctx = f"{symbol} close={price:.2f} sma{SMA_LEN}={sma:.2f} ret24h={ret24 * 100:+.2f}% signal={signal}"
            if age > 2 * 3600 + 300:
                log_err(f"{ctx} stale feed: latest closed candle is {int(age)}s old; skipping")
                continue
            if signal == "long":
                log(f"DRY-RUN {ctx} would BUY {int(MAX_BUY_FRAC * 100)}% of equity as qty={buy_qty_text(MAX_BUY_FRAC, price, QTY_DECIMALS)} per $1 of equity")
            elif signal == "exit":
                log(f"DRY-RUN {ctx} would SELL any open position (qty held)")
            else:
                log(f"DRY-RUN {ctx} would HOLD")
        return

    account = api_call(api_base, api_key, "/v1/account")
    equity, cash = extract_account(account if isinstance(account, dict) else {})
    if equity <= 0.0:
        log_err("account equity unavailable/non-positive; skipping pass")
        return
    positions = api_call(api_base, api_key, "/v1/positions")
    positions_doc = positions if isinstance(positions, dict) else {}

    cash_left = cash
    for symbol, closes, last_closed_open in market:
        age = time.time() - last_closed_open
        signal, price, sma, ret24 = compute_signal(closes)
        ctx = f"{symbol} close={price:.4f} sma{SMA_LEN}={sma:.4f} ret24h={ret24 * 100:+.2f}% signal={signal}"
        # The latest closed 1h candle should be at most ~2h old (it just closed,
        # the current candle is still forming). Older means a stale feed: do not trade.
        if age > 2 * 3600 + 300:
            log_err(f"{ctx} stale feed: latest closed candle is {int(age)}s old; skipping symbol")
            continue
        qty, qty_text = extract_position(positions_doc, symbol)
        if signal == "long" and qty <= 0.0:
            # Cap by equity fraction AND by cash still unspent in this pass, so
            # multiple symbols signalling long cannot over-commit the balance.
            budget = min(equity * MAX_BUY_FRAC, cash_left)
            if budget < MIN_ORDER_NOTIONAL:
                log(f"{ctx} BUY skipped: cash/notional {budget:.2f} below minimum; equity={equity:.2f} cash_left={cash_left:.2f}")
                continue
            spent = place_buy(api_base, api_key, commit8, state, symbol, ctx, price, budget)
            if spent > 0.0:
                cash_left = max(0.0, cash_left - spent)
        elif signal == "exit" and qty > 0.0:
            place_sell(api_base, api_key, commit8, state, symbol, ctx, qty_text)
        else:
            held = f"qty={qty_text}" if qty > 0.0 else "flat"
            log(f"{ctx} HOLD ({held}, equity={equity:.2f}, cash_left={cash_left:.2f})")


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
    parser = argparse.ArgumentParser(description="BTC/ETH/SOL-USD 1h SMA24 trend bot for predicted.gg")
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
    syms = ",".join(s for s, _ in SYMBOLS)
    log(f"start bot symbols={syms} sma={SMA_LEN} max_buy_frac={MAX_BUY_FRAC} commit8={commit8} "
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
