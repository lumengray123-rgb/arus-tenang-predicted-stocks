"""Arus Tenang Equities — live paper-trading bot for predicted-stocks-week-01.

Runs on predicted.gg paper markets across the remaining NYSE sessions
(Dec 24 early close, Dec 28/29/30 2026). Strategy, tuned for
MPPM(gamma=10) over five daily splits where a missed day counts flat:

  * diversified long basket of liquid US large caps / index ETFs, spot,
    no leverage, no shorts, stock fills only;
  * deploy ~55% of equity in two tranches during the first session we
    trade, weights tilted by the day's momentum from Yahoo quotes;
  * hold through the week (daily splits reward steady exposure, and
    churn only pays fees), trimming any name that runs >6% above its
    entry-day close back toward target weight;
  * drawdown brake: halve exposure past -1.5% from peak equity, exit
    all past -2.5%;
  * profit lock on the final session: sell half after 19:00Z and the
    rest after 20:15Z when the week is in profit, so the last split
    cannot give the gains back;
  * every race order tagged client_order_id mf1.<commit8>.<n>, the
    counter persisted in the state file so restarts never reuse a tag;
  * outside NYSE hours the bot only polls and logs; it never places
    orders that could fill out of session.

Credentials come from CT_API_KEY or a JSON file named by
PREDICTED_CREDENTIALS_FILE; nothing secret is committed.
"""

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
STATE_PATH = os.environ.get(
    "BOT_STATE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot-state.json"))
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
POLL_SEC = int(os.environ.get("POLL_INTERVAL_SEC", "300"))
DEADLINE = datetime(2026, 12, 30, 22, 13, tzinfo=timezone.utc)

# (open, close) UTC for each remaining NYSE session in the window.
SESSIONS = [
    (datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc),
     datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)),   # early close
    (datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc),
     datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc)),
    (datetime(2026, 12, 29, 14, 30, tzinfo=timezone.utc),
     datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)),
    (datetime(2026, 12, 30, 14, 30, tzinfo=timezone.utc),
     datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)),
]

# symbol -> base weight inside the basket (sums to 1.0)
BASKET = {
    "SPY": 0.20,
    "QQQ": 0.16,
    "AAPL": 0.10,
    "MSFT": 0.10,
    "NVDA": 0.10,
    "AMZN": 0.08,
    "GOOGL": 0.08,
    "META": 0.06,
    "AVGO": 0.06,
    "JPM": 0.06,
}
TRANCHE1_FRAC = 0.35
TRANCHE2_FRAC = 0.20
TRANCHE2_DELAY_SEC = 40 * 60
BRAKE_HALVE = -0.015
BRAKE_EXIT = -0.025
TRIM_RUN = 0.06


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("PREDICTED_CREDENTIALS_FILE", "").strip()
    if path:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)["api_key"]
    raise RuntimeError("set CT_API_KEY or PREDICTED_CREDENTIALS_FILE")


KEY = api_key()


def api(path: str, payload=None):
    req = urllib.request.Request(
        API + path,
        data=None if payload is None else json.dumps(payload).encode(),
        method="GET" if payload is None else "POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + KEY,
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def quote(symbol: str):
    """(last, day_change_frac) from Yahoo's public chart endpoint."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?interval=5m&range=1d")
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        doc = json.loads(resp.read().decode())
    meta = doc["chart"]["result"][0]["meta"]
    last = float(meta["regularMarketPrice"])
    prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or last)
    return last, (last / prev - 1.0) if prev > 0 else 0.0


def load_state() -> dict:
    if os.path.isfile(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    return {"seq": 0, "tranche": 0, "started_at": None, "peak_equity": None,
            "start_equity": None, "brake": 0, "locked_half": False,
            "locked_all": False, "entry_prices": {}, "orders": []}


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, STATE_PATH)


def place(state: dict, side: str, symbol: str, notional=None, qty=None) -> bool:
    state["seq"] += 1
    tag = f"mf1.{COMMIT8}.{state['seq']}"
    payload = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    if notional is not None:
        payload["notional"] = f"{notional:.2f}"
    if qty is not None:
        payload["qty"] = f"{qty:.6f}"
    try:
        accepted = api("/v1/orders", payload)
    except urllib.error.HTTPError as exc:
        log(f"order rejected {tag} {side} {symbol}: HTTP {exc.code} "
            f"{exc.read().decode(errors='replace')[:200]}")
        save_state(state)
        return False
    order = accepted.get("order") or {}
    receipt = accepted.get("receipt") or {}
    state["orders"].append({"tag": tag, "side": side, "symbol": symbol,
                             "notional": notional, "qty": qty,
                             "status": order.get("status"),
                             "order_id": receipt.get("order_id")})
    save_state(state)
    log(f"{side} {symbol} notional={notional} qty={qty} tag={tag} "
        f"status={order.get('status')}")
    return True


def positions() -> dict:
    out = {}
    for item in api("/v1/positions").get("items", []):
        out[str(item["symbol"])] = float(item.get("qty") or 0.0)
    return out


def sell_fraction(state: dict, frac: float) -> None:
    for symbol, qty in positions().items():
        if qty > 0 and qty * frac > 0:
            place(state, "sell", symbol, qty=qty * frac)


def buy_tranche(state: dict, equity: float, frac: float) -> None:
    weights = {}
    for symbol, base in BASKET.items():
        try:
            last, change = quote(symbol)
            state["entry_prices"].setdefault(symbol, last)
        except Exception as exc:  # keep trading the rest of the basket
            log(f"quote failed {symbol}: {exc}")
            change = 0.0
        tilt = 1.0 + max(-0.5, min(1.0, change * 10.0))
        weights[symbol] = base * tilt
    total = sum(weights.values())
    for symbol, weight in weights.items():
        notional = equity * frac * weight / total
        if notional >= 25.0:
            place(state, "buy", symbol, notional=notional)


def in_session(now: datetime) -> bool:
    return any(start <= now < end for start, end in SESSIONS)


def tick(state: dict) -> None:
    now = datetime.now(timezone.utc)
    account = api("/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError("equity unavailable")
    if state["started_at"] is None:
        state["started_at"] = now.isoformat()
        state["peak_equity"] = equity
        state["start_equity"] = equity
    state["peak_equity"] = max(state["peak_equity"] or equity, equity)
    drawdown = equity / state["peak_equity"] - 1.0
    pos = positions()
    held = sum(1 for q in pos.values() if q > 0)
    log(f"equity={equity:.2f} peak={state['peak_equity']:.2f} "
        f"dd={drawdown*100:.2f}% positions={held} tranche={state['tranche']} "
        f"brake={state['brake']} in_session={in_session(now)}")

    if now >= DEADLINE or not in_session(now):
        return

    # Drawdown brake first: MPPM punishes a deep split hardest.
    if drawdown <= BRAKE_EXIT and state["brake"] < 2:
        log("brake: exit all")
        sell_fraction(state, 1.0)
        state["brake"] = 2
        save_state(state)
        return
    if drawdown <= BRAKE_HALVE and state["brake"] < 1:
        log("brake: halve exposure")
        sell_fraction(state, 0.5)
        state["brake"] = 1
        save_state(state)
        return

    # Final-session profit lock.
    final_day = now.date() == SESSIONS[-1][0].date()
    in_profit = equity > (state.get("start_equity") or equity)
    if final_day and in_profit and now.hour >= 20 and now.minute >= 15 \
            and not state["locked_all"]:
        log("profit lock: sell all")
        sell_fraction(state, 1.0)
        state["locked_all"] = True
        save_state(state)
        return
    if final_day and in_profit and now.hour >= 19 and not state["locked_half"]:
        log("profit lock: sell half")
        sell_fraction(state, 0.5)
        state["locked_half"] = True
        save_state(state)
        return

    # Trim names that ran far above entry back toward target.
    for symbol, qty in list(pos.items()):
        entry = state["entry_prices"].get(symbol)
        if qty <= 0 or not entry:
            continue
        try:
            last, _ = quote(symbol)
        except Exception:
            continue
        if last / entry - 1.0 >= TRIM_RUN:
            log(f"trim {symbol}: +{(last/entry-1)*100:.1f}% since entry")
            place(state, "sell", symbol, qty=qty * 0.4)
            state["entry_prices"][symbol] = last
            save_state(state)

    started = datetime.fromisoformat(state["started_at"])
    # Tranche timing counts from the first in-session tick.
    first_trade = state.get("first_trade_at")
    if state["tranche"] == 0 and state["brake"] == 0:
        log(f"tranche 1: buy {TRANCHE1_FRAC:.0%} basket")
        buy_tranche(state, equity, TRANCHE1_FRAC)
        state["tranche"] = 1
        state["first_trade_at"] = now.isoformat()
        save_state(state)
    elif state["tranche"] == 1 and state["brake"] == 0 and first_trade:
        elapsed = (now - datetime.fromisoformat(first_trade)).total_seconds()
        if elapsed >= TRANCHE2_DELAY_SEC:
            log(f"tranche 2: buy +{TRANCHE2_FRAC:.0%} basket")
            buy_tranche(state, equity, TRANCHE2_FRAC)
            state["tranche"] = 2
            save_state(state)


def main() -> int:
    if len(COMMIT8) != 8 or any(c not in "0123456789abcdef" for c in COMMIT8):
        print("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 1
    state = load_state()
    log(f"bot start commit8={COMMIT8} seq={state['seq']} tranche={state['tranche']}")
    while datetime.now(timezone.utc) < DEADLINE:
        try:
            tick(state)
        except Exception as exc:
            log(f"tick error: {exc}")
        if os.environ.get("ONCE") == "1":
            break
        time.sleep(POLL_SEC)
    log("bot done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
