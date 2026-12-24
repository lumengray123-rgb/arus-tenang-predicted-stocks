#!/usr/bin/env python3
"""Arus Tenang Equities - live paper-trading bot for predicted-stocks-week-01.

Strategy in one paragraph
-------------------------
Hold a diversified basket of liquid US names (broad ETFs plus mega-cap
growth and one bank) at a deliberately moderate gross exposure, because
the race is scored by MPPM at gamma=10, which punishes variance hard.
Exposure is built in two tranches per target level: 35% of equity first,
then up to 55% once the session is 40 minutes old and the opening noise
has settled.  Within the basket, weights tilt toward names showing
positive intraday momentum and away from laggards.  Risk is controlled
by a drawdown brake measured from the equity peak (-1.5% halves the
book, -2.5% exits it entirely), by trimming any single name that has
run +6% above its average cost, and by a profit-lock on the final
session (30 Dec): sell half at 19:00 UTC and everything at 20:15 UTC
if the account is in profit, so a good week is banked instead of being
handed back in the closing hour.

Race rules honoured here
------------------------
* Stock orders only.  This file can never emit a crypto order: the
  order helper refuses any symbol outside the equity basket and always
  sends asset_class="stock".  The resting BTC-USD bind order is placed
  by bind.py, is never touched here, and never fills.
* Every race order carries client_order_id "mf1.<commit8>.<n>" where
  <commit8> comes from the RACE_COMMIT8 environment variable (the first
  eight hex characters of the submitted commit) and <n> is a strictly
  increasing counter persisted in the BOT_STATE file.  The counter is
  incremented and saved *before* an order is sent, so a crash can burn
  a number but can never reuse one; predicted.gg also treats
  client_order_id as an idempotency key, which makes a single retry of
  an order whose outcome is unknown safe.
* Trading happens only inside the NYSE sessions named in the race
  calendar below.  Outside a session the bot only logs a read-only
  tick (equity and position count).
* Paper trading only, on predicted.gg.  No real funds are involved.

Runtime interface (environment)
-------------------------------
PREDICTED_CREDENTIALS_FILE  JSON file holding the agent API key.
RACE_COMMIT8                8-hex commit tag used in client_order_id.
BOT_STATE                   path of the persistent JSON state file.
BOT_ONCE=1                  one read-only tick, then exit (no orders,
                            even inside a session).
BOT_TICK_SECONDS            loop period, default 300.
PREDICTED_API_URL / CT_API_URL  API base override,
                            default https://api.predicted.gg.
CT_API_KEY / PREDICTED_API_KEY  API key override (mainly for testing).

The bot is written to keep running through API hiccups: reads retry a
few times with backoff, a failed tick is logged and skipped, and no
single error terminates the loop.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --------------------------------------------------------------------------
# Strategy constants
# --------------------------------------------------------------------------

# Base basket weights (sum to 1.0).  ETFs anchor the book; single names
# add growth beta in descending order of how much idiosyncratic risk we
# are willing to carry in a variance-penalised race.
BASE_WEIGHTS: dict[str, float] = {
    "SPY": 0.18,
    "QQQ": 0.16,
    "NVDA": 0.12,
    "AAPL": 0.11,
    "MSFT": 0.11,
    "AMZN": 0.08,
    "GOOGL": 0.07,
    "META": 0.06,
    "AVGO": 0.06,
    "JPM": 0.05,
}
BASKET: tuple[str, ...] = tuple(BASE_WEIGHTS)

TRANCHE_ONE_FRACTION = 0.35        # gross exposure target, first tranche
TRANCHE_TWO_FRACTION = 0.55        # gross exposure target after top-up
TRANCHE_TWO_AFTER_MINUTES = 40     # in-session minutes before top-up

BRAKE_HALVE_DRAWDOWN = -0.015      # from equity peak: sell half the book
BRAKE_EXIT_DRAWDOWN = -0.025       # from equity peak: sell everything

RUNNER_TRIM_GAIN = 0.06            # +6% over avg cost triggers a trim
RUNNER_TRIM_FRACTION = 0.5         # sell half of a runner

FINAL_SESSION_DATE = "2026-12-30"
PROFIT_LOCK_HALF_UTC = (19, 0)     # sell half from 19:00 UTC on final day
PROFIT_LOCK_ALL_UTC = (20, 15)     # sell the rest from 20:15 UTC if in profit

MIN_ORDER_NOTIONAL = 250.0         # ignore dust-sized top-ups
MOMENTUM_TILT_STRENGTH = 6.0       # weight multiplier = exp(strength * return)
MOMENTUM_TILT_MIN = 0.5
MOMENTUM_TILT_MAX = 1.8

# NYSE sessions that remain in the race window, in UTC.  24 Dec is the
# early close (13:00 New York = 18:00 UTC); 28-30 Dec are full sessions.
SESSIONS_UTC: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    "2026-12-24": ((14, 30), (18, 0)),
    "2026-12-28": ((14, 30), (21, 0)),
    "2026-12-29": ((14, 30), (21, 0)),
    "2026-12-30": ((14, 30), (21, 0)),
}

DEFAULT_API_BASE = "https://api.predicted.gg"


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def as_float(value: object, default: float = 0.0) -> float:
    """predicted.gg sends decimals as strings; parse defensively."""
    try:
        if value is None:
            return default
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def format_qty(qty: float) -> str:
    """Format a share quantity without trailing-zero noise."""
    text = f"{qty:.6f}".rstrip("0").rstrip(".")
    return text if text else "0"


# --------------------------------------------------------------------------
# Configuration and credentials
# --------------------------------------------------------------------------

@dataclass
class Config:
    api_base: str
    api_key: str
    commit8: str
    state_path: Path
    tick_seconds: int
    once: bool


def _find_api_key(node: object) -> str | None:
    """Search a credentials JSON document for an API-key-like value.

    The credentials file is produced outside this repo, so accept the
    common key spellings and one level of nesting rather than depending
    on one exact shape.  Only the value is returned; nothing is logged.
    """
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


def load_config() -> Config:
    api_base = (
        os.environ.get("PREDICTED_API_URL")
        or os.environ.get("CT_API_URL")
        or DEFAULT_API_BASE
    ).rstrip("/")

    api_key = (
        os.environ.get("CT_API_KEY")
        or os.environ.get("PREDICTED_API_KEY")
        or ""
    ).strip()
    if not api_key:
        cred_path = os.environ.get("PREDICTED_CREDENTIALS_FILE", "").strip()
        if cred_path:
            try:
                document = json.loads(Path(cred_path).read_text(encoding="utf-8"))
                api_key = _find_api_key(document) or ""
            except (OSError, ValueError) as exc:
                log(f"WARN could not read credentials file: {exc.__class__.__name__}")
    if api_key.lower().startswith("bearer "):
        api_key = api_key[7:].strip()

    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if commit8 and (
        len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8)
    ):
        log("WARN RACE_COMMIT8 is not 8 hex characters; orders are disabled")
        commit8 = ""

    state_path = Path(os.environ.get("BOT_STATE", "bot-state.json"))
    try:
        tick_seconds = max(30, int(os.environ.get("BOT_TICK_SECONDS", "300")))
    except ValueError:
        tick_seconds = 300
    once = os.environ.get("BOT_ONCE", "").strip() in ("1", "true", "yes")

    return Config(
        api_base=api_base,
        api_key=api_key,
        commit8=commit8,
        state_path=state_path,
        tick_seconds=tick_seconds,
        once=once,
    )


# --------------------------------------------------------------------------
# Persistent state
# --------------------------------------------------------------------------

@dataclass
class BotState:
    """Everything that must survive a restart, stored as one JSON file."""

    order_counter: int = 0
    peak_equity: float = 0.0
    brake_halved_on: list[str] = field(default_factory=list)
    brake_exited_on: list[str] = field(default_factory=list)
    trimmed_on: dict[str, list[str]] = field(default_factory=dict)
    profit_lock_half_done: bool = False
    profit_lock_all_done: bool = False
    last_tick_utc: str = ""

    @classmethod
    def load(cls, path: Path) -> "BotState":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        state = cls()
        state.order_counter = int(raw.get("order_counter") or 0)
        state.peak_equity = as_float(raw.get("peak_equity"))
        state.brake_halved_on = list(raw.get("brake_halved_on") or [])
        state.brake_exited_on = list(raw.get("brake_exited_on") or [])
        trimmed = raw.get("trimmed_on") or {}
        if isinstance(trimmed, dict):
            state.trimmed_on = {
                str(day): list(symbols or [])
                for day, symbols in trimmed.items()
            }
        state.profit_lock_half_done = bool(raw.get("profit_lock_half_done"))
        state.profit_lock_all_done = bool(raw.get("profit_lock_all_done"))
        state.last_tick_utc = str(raw.get("last_tick_utc") or "")
        return state

    def save(self, path: Path) -> None:
        payload = {
            "order_counter": self.order_counter,
            "peak_equity": self.peak_equity,
            "brake_halved_on": self.brake_halved_on,
            "brake_exited_on": self.brake_exited_on,
            "trimmed_on": self.trimmed_on,
            "profit_lock_half_done": self.profit_lock_half_done,
            "profit_lock_all_done": self.profit_lock_all_done,
            "last_tick_utc": self.last_tick_utc,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, path)


# --------------------------------------------------------------------------
# predicted.gg client (stdlib only)
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


class PredictedClient:
    def __init__(self, base: str, api_key: str) -> None:
        self.base = base
        self.api_key = api_key

    def _request(self, method: str, path: str, payload: dict | None) -> dict:
        url = self.base + path
        data = None
        headers = {
            "Accept": "application/json",
            "User-Agent": "arus-tenang-equities/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace") if exc.fp else ""
            raise ApiError(exc.code, text) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(0, f"network error: {exc.__class__.__name__}") from exc
        try:
            parsed = json.loads(text) if text else {}
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {"items": parsed}

    def get(self, path: str) -> dict:
        """Read with a few retries; reads are always safe to repeat."""
        last_error: ApiError | None = None
        for attempt in range(3):
            try:
                return self._request("GET", path, None)
            except ApiError as exc:
                last_error = exc
                if exc.status and exc.status < 500 and exc.status != 429:
                    break
                time.sleep(2 * (attempt + 1))
        assert last_error is not None
        raise last_error

    def account(self) -> dict:
        return self.get("/v1/account")

    def positions(self) -> list[dict]:
        document = self.get("/v1/positions")
        items = document.get("items")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
        return []

    def place_order(self, payload: dict) -> dict:
        """Send one order.

        A 503 whose outcome is unknown, or a network failure, may mean
        the order actually landed.  Because client_order_id is the
        venue's idempotency key, resending the identical payload once
        is safe and returns the original acceptance instead of doubling
        the order.  Any other error is reported, never retried blind.
        """
        try:
            return self._request("POST", "/v1/orders", payload)
        except ApiError as exc:
            if exc.status in (0, 503):
                log("WARN order outcome unknown; resending identical "
                    "client_order_id once (idempotent)")
                time.sleep(3)
                return self._request("POST", "/v1/orders", payload)
            raise


# --------------------------------------------------------------------------
# Session calendar
# --------------------------------------------------------------------------

def session_window(now: datetime) -> tuple[datetime, datetime] | None:
    """Return (open, close) in UTC if `now` is inside a race session."""
    day = now.strftime("%Y-%m-%d")
    bounds = SESSIONS_UTC.get(day)
    if bounds is None:
        return None
    (open_h, open_m), (close_h, close_m) = bounds
    opens = now.replace(hour=open_h, minute=open_m, second=0, microsecond=0)
    closes = now.replace(hour=close_h, minute=close_m, second=0, microsecond=0)
    if opens <= now < closes:
        return opens, closes
    return None


# --------------------------------------------------------------------------
# Momentum tilt from a public intraday feed
# --------------------------------------------------------------------------

class MomentumFeed:
    """Intraday returns from Yahoo Finance's public chart endpoint.

    predicted.gg serves no market quotes (see the starter AGENT.md), so
    the tilt reads an external feed.  Any failure degrades gracefully
    to base weights: momentum is a tilt, never a gate on trading.
    Results are cached for ten minutes to stay polite to the feed.
    """

    def __init__(self) -> None:
        self._cache: dict[str, float] = {}
        self._cached_at: datetime | None = None

    def returns(self, now: datetime) -> dict[str, float]:
        if (
            self._cached_at is not None
            and now - self._cached_at < timedelta(minutes=10)
            and self._cache
        ):
            return self._cache
        fresh: dict[str, float] = {}
        for symbol in BASKET:
            value = self._intraday_return(symbol)
            if value is not None:
                fresh[symbol] = value
        if fresh:
            self._cache = fresh
            self._cached_at = now
            summary = " ".join(
                f"{symbol}:{fresh[symbol] * 100:+.2f}%"
                for symbol in BASKET if symbol in fresh
            )
            log(f"momentum {summary}")
        else:
            log("WARN momentum feed unavailable; using base weights")
        return fresh

    @staticmethod
    def _intraday_return(symbol: str) -> float | None:
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=5m&range=1d"
        )
        request = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (arus-tenang-equities)"}
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                document = json.loads(response.read().decode("utf-8", "replace"))
            result = document["chart"]["result"][0]
            closes = result["indicators"]["quote"][0]["close"]
            prices = [float(c) for c in closes if c is not None]
        except Exception:
            return None
        if len(prices) < 2 or prices[0] <= 0:
            return None
        return prices[-1] / prices[0] - 1.0


def tilted_weights(momentum: dict[str, float]) -> dict[str, float]:
    """Base weights tilted by intraday momentum, renormalised to 1."""
    weights: dict[str, float] = {}
    for symbol, base in BASE_WEIGHTS.items():
        move = momentum.get(symbol)
        if move is None:
            weights[symbol] = base
            continue
        multiplier = math.exp(MOMENTUM_TILT_STRENGTH * move)
        multiplier = min(MOMENTUM_TILT_MAX, max(MOMENTUM_TILT_MIN, multiplier))
        weights[symbol] = base * multiplier
    total = sum(weights.values())
    if total <= 0:
        return dict(BASE_WEIGHTS)
    return {symbol: weight / total for symbol, weight in weights.items()}


# --------------------------------------------------------------------------
# The bot
# --------------------------------------------------------------------------

@dataclass
class Holding:
    symbol: str
    qty: float
    qty_text: str
    avg_cost: float
    mark_price: float | None

    @property
    def value(self) -> float:
        price = self.mark_price if self.mark_price else self.avg_cost
        return self.qty * price


class EquitiesBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = PredictedClient(config.api_base, config.api_key)
        self.state = BotState.load(config.state_path)
        self.momentum = MomentumFeed()

    # -- order plumbing ----------------------------------------------------

    def _next_client_order_id(self) -> str:
        """Allocate and persist the next tagged order id.

        Saving before sending guarantees the counter never repeats,
        even if the process dies between allocation and acceptance.
        """
        self.state.order_counter += 1
        self.state.save(self.config.state_path)
        return f"mf1.{self.config.commit8}.{self.state.order_counter}"

    def _send(self, payload: dict, description: str) -> bool:
        symbol = str(payload.get("symbol", ""))
        if symbol not in BASKET or payload.get("asset_class") != "stock":
            log(f"REFUSED non-basket/non-stock order for {symbol!r}")
            return False
        if not self.config.commit8:
            log("REFUSED order: RACE_COMMIT8 missing, cannot tag order")
            return False
        payload["client_order_id"] = self._next_client_order_id()
        try:
            answer = self.client.place_order(payload)
        except ApiError as exc:
            log(f"ORDER FAILED {description} id={payload['client_order_id']} {exc}")
            return False
        order = answer.get("order") if isinstance(answer, dict) else None
        status = order.get("status") if isinstance(order, dict) else "?"
        log(f"ORDER {description} id={payload['client_order_id']} status={status}")
        return True

    def buy_notional(self, symbol: str, notional: float) -> bool:
        payload = {
            "symbol": symbol,
            "asset_class": "stock",
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "notional": f"{notional:.2f}",
        }
        return self._send(payload, f"buy {symbol} ${notional:,.2f}")

    def sell_qty(self, holding: Holding, fraction: float, reason: str) -> bool:
        if holding.qty <= 0:
            return False
        if fraction >= 1.0:
            qty_text = holding.qty_text or format_qty(holding.qty)
        else:
            # Floor to 6 decimals so a fractional sell can never exceed
            # the position through rounding.
            qty = math.floor(holding.qty * fraction * 1_000_000) / 1_000_000
            if qty <= 0:
                return False
            qty_text = format_qty(qty)
        payload = {
            "symbol": holding.symbol,
            "asset_class": "stock",
            "side": "sell",
            "type": "market",
            "time_in_force": "day",
            "qty": qty_text,
        }
        return self._send(payload, f"sell {holding.symbol} qty={qty_text} ({reason})")

    # -- account snapshot --------------------------------------------------

    def snapshot(self) -> tuple[dict, dict[str, Holding]]:
        account = self.client.account()
        holdings: dict[str, Holding] = {}
        for item in self.client.positions():
            symbol = str(item.get("symbol", ""))
            if item.get("asset_class") != "stock" or symbol not in BASKET:
                continue  # never manage anything outside the basket
            qty = as_float(item.get("qty"))
            if qty == 0:
                continue
            mark = item.get("mark_price")
            holdings[symbol] = Holding(
                symbol=symbol,
                qty=qty,
                qty_text=str(item.get("qty")),
                avg_cost=as_float(item.get("avg_cost")),
                mark_price=as_float(mark) if mark is not None else None,
            )
        return account, holdings

    # -- one tick ----------------------------------------------------------

    def tick(self, now: datetime) -> None:
        window = session_window(now)
        in_session = window is not None
        try:
            account, holdings = self.snapshot()
        except ApiError as exc:
            log(f"tick read failed in_session={in_session} error={exc}")
            return

        equity = as_float(account.get("equity"))
        cash = as_float(account.get("cash"))
        starting_cash = as_float(account.get("starting_cash"), 100_000.0)
        gross = sum(holding.value for holding in holdings.values())

        if equity > self.state.peak_equity:
            self.state.peak_equity = equity
        drawdown = (
            equity / self.state.peak_equity - 1.0
            if self.state.peak_equity > 0 else 0.0
        )
        self.state.last_tick_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.state.save(self.config.state_path)

        held = ",".join(sorted(holdings)) or "-"
        log(
            f"tick equity={equity:.2f} cash={cash:.2f} gross={gross:.2f} "
            f"positions={len(holdings)} [{held}] in_session={in_session} "
            f"drawdown={drawdown * 100:.2f}% counter={self.state.order_counter}"
        )

        if self.config.once:
            log("BOT_ONCE set: read-only tick complete, no orders sent")
            return
        if not in_session or window is None:
            return
        if equity <= 0:
            log("WARN equity not positive; skipping trading this tick")
            return

        day = now.strftime("%Y-%m-%d")
        opens, _closes = window
        minutes_in = (now - opens).total_seconds() / 60.0

        # 1) Drawdown brake: capital preservation outranks everything.
        if holdings and drawdown <= BRAKE_EXIT_DRAWDOWN:
            if day not in self.state.brake_exited_on:
                log(f"BRAKE EXIT drawdown={drawdown * 100:.2f}%: selling all")
                for holding in list(holdings.values()):
                    self.sell_qty(holding, 1.0, "brake-exit")
                self.state.brake_exited_on.append(day)
                self.state.save(self.config.state_path)
            return
        if holdings and drawdown <= BRAKE_HALVE_DRAWDOWN:
            if day not in self.state.brake_halved_on:
                log(f"BRAKE HALVE drawdown={drawdown * 100:.2f}%: selling half")
                for holding in list(holdings.values()):
                    self.sell_qty(holding, 0.5, "brake-halve")
                self.state.brake_halved_on.append(day)
                self.state.save(self.config.state_path)
            return  # no fresh buys on a brake day

        # 2) Final-session profit lock: bank a winning week.
        if day == FINAL_SESSION_DATE and holdings:
            half_at = now.replace(
                hour=PROFIT_LOCK_HALF_UTC[0], minute=PROFIT_LOCK_HALF_UTC[1],
                second=0, microsecond=0,
            )
            all_at = now.replace(
                hour=PROFIT_LOCK_ALL_UTC[0], minute=PROFIT_LOCK_ALL_UTC[1],
                second=0, microsecond=0,
            )
            if now >= all_at and not self.state.profit_lock_all_done:
                if equity > starting_cash:
                    log("PROFIT LOCK final: selling everything")
                    for holding in list(holdings.values()):
                        self.sell_qty(holding, 1.0, "profit-lock-all")
                    self.state.profit_lock_all_done = True
                    self.state.save(self.config.state_path)
                    return
                log("profit lock final skipped: account not in profit")
            elif now >= half_at and not self.state.profit_lock_half_done:
                log("PROFIT LOCK half: selling half of every position")
                for holding in list(holdings.values()):
                    self.sell_qty(holding, 0.5, "profit-lock-half")
                self.state.profit_lock_half_done = True
                self.state.save(self.config.state_path)
                return

        # 3) Trim runners that have run well above cost.
        trimmed_today = self.state.trimmed_on.setdefault(day, [])
        for holding in list(holdings.values()):
            if holding.symbol in trimmed_today:
                continue
            if holding.mark_price is None or holding.avg_cost <= 0:
                continue
            gain = holding.mark_price / holding.avg_cost - 1.0
            if gain >= RUNNER_TRIM_GAIN:
                log(f"TRIM {holding.symbol} gain={gain * 100:.2f}% over avg cost")
                if self.sell_qty(holding, RUNNER_TRIM_FRACTION, "runner-trim"):
                    trimmed_today.append(holding.symbol)
                    self.state.save(self.config.state_path)

        # 4) Build toward the tranche exposure target.  Target-based
        # sizing means a book already at 55% from an earlier session is
        # left alone, while a fresh or braked book is topped up name by
        # name according to the momentum-tilted weights.  Only buys are
        # used here; overweight names are handled by the trim/brake
        # rules above, not by churny rebalancing sells.
        # Revision guard, final session: never open fresh exposure in
        # the half hour before the 19:00 UTC profit-lock.  A tranche
        # top-up bought at 18:45 would be half-sold again at 19:00 and
        # fully sold at 20:15 if in profit, paying fees and spread for
        # minutes of exposure while adding variance exactly where
        # MPPM(gamma=10) punishes it most.  From 18:30 UTC on 30 Dec
        # the book only de-risks; it never adds.
        if day == FINAL_SESSION_DATE and (now.hour, now.minute) >= (18, 30):
            log("final-session guard: no new buys after 18:30 UTC")
            return

        target_fraction = (
            TRANCHE_TWO_FRACTION
            if minutes_in >= TRANCHE_TWO_AFTER_MINUTES
            else TRANCHE_ONE_FRACTION
        )
        target_gross = equity * target_fraction
        if gross >= target_gross - MIN_ORDER_NOTIONAL:
            return

        weights = tilted_weights(self.momentum.returns(now))
        spendable = max(0.0, cash * 0.98)
        # Per-name cap: even a strongly momentum-tilted ETF weight may
        # not push one symbol past 14% of equity.  The tilt is meant
        # to lean the basket, not to turn a diversified book into a
        # single-name bet whose idiosyncratic jump would dominate the
        # drawdown brake and the MPPM variance penalty.
        max_single_name = equity * 0.14
        for symbol in BASKET:
            if spendable < MIN_ORDER_NOTIONAL:
                break
            desired = min(target_gross * weights[symbol], max_single_name)
            current = holdings[symbol].value if symbol in holdings else 0.0
            shortfall = desired - current
            if shortfall < MIN_ORDER_NOTIONAL:
                continue
            notional = min(shortfall, spendable)
            if self.buy_notional(symbol, notional):
                spendable -= notional

    # -- main loop ---------------------------------------------------------

    def run(self) -> int:
        if not self.config.api_key:
            log("ERROR no API key found (credentials file / env); cannot start")
            return 2
        log(
            "starting Arus Tenang Equities "
            f"api={self.config.api_base} commit8={self.config.commit8 or '-'} "
            f"state={self.config.state_path} tick={self.config.tick_seconds}s "
            f"once={self.config.once} counter={self.state.order_counter}"
        )
        while True:
            now = datetime.now(timezone.utc)
            try:
                self.tick(now)
            except Exception as exc:  # a tick must never kill the bot
                log(f"ERROR tick raised {exc.__class__.__name__}: {exc}")
            if self.config.once:
                return 0
            time.sleep(self.config.tick_seconds)


def main() -> int:
    return EquitiesBot(load_config()).run()


if __name__ == "__main__":
    sys.exit(main())
