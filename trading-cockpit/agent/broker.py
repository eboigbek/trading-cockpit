"""Paper-Broker: simuliertes Konto mit Gebühren, Spread/Slippage, Stop-Loss und
Take-Profit. Es wird KEIN echtes Geld bewegt und keine echte Order gesendet.

Kontomodell (wie ein Margin-/CFD-Konto): Positionen binden kein Bargeld, aber
Gewinne/Verluste und Gebühren werden in Kontowährung verbucht. Die Positions-
größe wird vom Risikomanager begrenzt.
"""
from __future__ import annotations

import csv
import io
import json
import os
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from . import vault
from .config import Config, SymbolConfig


@dataclass
class Position:
    symbol: str
    side: str
    units: float          # Einheiten der Basiswährung (z.B. BTC oder EUR)
    entry: float
    stop: float
    take_profit: float
    opened_ts: int
    bars_held: int = 0
    reason: str = ""
    ai_note: str = ""
    mc: Dict = field(default_factory=dict)     # Time-Machine-Ergebnis beim Einstieg
    risk: float = 0.0     # riskierter Betrag bis zum Stop beim Einstieg, in Kontowährung (= 1 R)
    entry_rate: float = 0.0   # Umrechnungskurs beim Einstieg (nur Paare ohne Kontowährung, z.B. GBP/JPY)


@dataclass
class Trade:
    symbol: str
    side: str
    units: float
    entry: float
    exit: float
    opened_ts: int
    closed_ts: int
    pnl: float            # netto, nach Gebühren, in Kontowährung
    fees: float
    exit_reason: str
    entry_reason: str = ""
    ai_note: str = ""
    gross_pnl: float = 0.0   # vor Gebühren, in Kontowährung
    turnover: float = 0.0    # gehandelter Nominalwert Ein- + Ausstieg, in Kontowährung (Basis der Gebühren)
    mc_p_tp: float = -1.0    # von der Time Machine vorhergesagte Ziel-Wahrscheinlichkeit (-1 = keine)
    mc_ev_r: float = 0.0
    r: float = 0.0           # Ergebnis nach Gebühren in R (Vielfache des riskierten Betrags)


@dataclass
class AccountState:
    cash: float
    positions: Dict[str, Position] = field(default_factory=dict)
    trades: List[Trade] = field(default_factory=list)
    day: str = ""
    day_start_equity: float = 0.0
    last_bar_ts: Dict[str, int] = field(default_factory=dict)
    last_prices: Dict[str, float] = field(default_factory=dict)
    paper_start_ts: int = 0
    equity_history: List[List[float]] = field(default_factory=list)   # [ts, equity]
    events: List[Dict] = field(default_factory=list)                  # {ts, kind, text}
    flags: Dict[str, str] = field(default_factory=dict)               # z.B. zuletzt gemeldeter Modus-Status
    mc_skipped: int = 0                                               # von der Time Machine aussortierte Signale
    last_mc: Dict = field(default_factory=dict)                       # letzte Simulation (fürs Cockpit)
    peak_equity: float = 0.0                                          # Höchststand des Kontos (für die Kontobremse)
    late_skipped: int = 0                                             # Signale, für die der Lauf zu spät kam
    fx_rates: Dict[str, float] = field(default_factory=dict)          # Kurswährung je Einheit Kontowährung, z.B. JPY: 161.7


def needs_rate(sym: SymbolConfig, account_ccy: str) -> bool:
    """Weder Basis- noch Kurswährung ist die Kontowährung (z.B. GBP/JPY im Dollar-Konto)."""
    return account_ccy not in (sym.base, sym.quote)


def to_account(amount_quote: float, price: float, sym: SymbolConfig, account_ccy: str,
               rate: float = 0.0) -> float:
    """Betrag in Kurswährung -> Kontowährung: XXX/USD, USD/XXX oder über `rate`
    (Kurswährung je Einheit Kontowährung, z.B. USD/JPY bei GBP/JPY)."""
    if sym.quote == account_ccy:
        return amount_quote
    if sym.base == account_ccy:
        return amount_quote / price
    if rate > 0:
        return amount_quote / rate
    raise ValueError(f"{sym.name}: Umrechnungskurs nach {account_ccy} fehlt")


def utc_day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


class PaperBroker:
    def __init__(self, cfg: Config, persist: bool = True):
        self.cfg = cfg
        self.persist = persist
        self.state = self._load() if persist else AccountState(cash=cfg.risk.starting_cash)

    # ---------------- Persistenz ----------------
    def _load(self) -> AccountState:
        text = vault.read_text(self.cfg.state_file)
        if text is None:
            return AccountState(cash=self.cfg.risk.starting_cash)
        raw = json.loads(text)
        return AccountState(
            cash=raw["cash"],
            positions={k: Position(**v) for k, v in raw.get("positions", {}).items()},
            trades=[Trade(**t) for t in raw.get("trades", [])],
            day=raw.get("day", ""),
            day_start_equity=raw.get("day_start_equity", 0.0),
            last_bar_ts=raw.get("last_bar_ts", {}),
            last_prices=raw.get("last_prices", {}),
            paper_start_ts=raw.get("paper_start_ts", 0),
            equity_history=raw.get("equity_history", []),
            events=raw.get("events", []),
            flags=raw.get("flags", {}),
            mc_skipped=raw.get("mc_skipped", 0),
            last_mc=raw.get("last_mc", {}),
            peak_equity=raw.get("peak_equity", 0.0),
            late_skipped=raw.get("late_skipped", 0),
            fx_rates=raw.get("fx_rates", {}),
        )

    def save(self) -> None:
        if not self.persist:
            return
        vault.write_text(self.cfg.state_file, json.dumps(asdict(self.state), indent=1))

    def _append_trade_csv(self, t: Trade) -> None:
        """Schreibt die komplette Trade-Liste neu (klein, und robust bei neuen Spalten)."""
        if not self.persist:
            return
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(asdict(t).keys()), lineterminator="\n")
        w.writeheader()
        for tr in self.state.trades:
            w.writerow(asdict(tr))
        vault.write_text(self.cfg.trades_file, buf.getvalue())

    # ---------------- Protokoll & Verlauf ----------------
    MAX_EVENTS = 300
    MAX_HISTORY = 6000

    def event(self, ts: int, kind: str, text: str) -> None:
        self.state.events.append({"ts": int(ts), "kind": kind, "text": text})
        if len(self.state.events) > self.MAX_EVENTS:
            del self.state.events[: len(self.state.events) - self.MAX_EVENTS]

    def snapshot(self, ts: int, min_gap_s: int = 900) -> None:
        """Equity-Punkt für die Kurve speichern (höchstens alle 15 Minuten)."""
        h = self.state.equity_history
        if h and ts - h[-1][0] < min_gap_s:
            h[-1] = [int(ts), round(self.equity(), 4)]
            return
        h.append([int(ts), round(self.equity(), 4)])
        if len(h) > self.MAX_HISTORY:
            # ältere Hälfte ausdünnen statt abschneiden
            old, new = h[: len(h) // 2], h[len(h) // 2:]
            self.state.equity_history = old[::2] + new

    # ---------------- Bewertung ----------------
    def conv(self, amount_quote: float, price: float, sym: SymbolConfig, rate: float = 0.0) -> float:
        """Betrag in Kontowährung, ohne `rate` zum letzten bekannten Umrechnungskurs."""
        return to_account(amount_quote, price, sym, self.cfg.risk.account_currency,
                          rate or self.state.fx_rates.get(sym.quote, 0.0))

    def unrealized(self, sym: SymbolConfig, price: float) -> float:
        pos = self.state.positions.get(sym.name)
        if not pos:
            return 0.0
        direction = 1 if pos.side == "long" else -1
        return self.conv((price - pos.entry) * pos.units * direction, price, sym)

    def equity(self) -> float:
        eq = self.state.cash
        for name, pos in self.state.positions.items():
            price = self.state.last_prices.get(name, pos.entry)
            eq += self.unrealized(self.cfg.symbol(name), price)
        return eq

    def mark(self, sym: SymbolConfig, price: float) -> None:
        self.state.last_prices[sym.name] = price

    # ---------------- Ausführung ----------------
    def _fee(self, sym: SymbolConfig, units: float, price: float, rate: float = 0.0) -> float:
        notional_quote = units * price
        return self.conv(notional_quote * sym.fee_pct / 100.0, price, sym, rate)

    def _slip(self, price: float, side: str, opening: bool) -> float:
        s = self.cfg.risk.slippage_pct / 100.0
        buying = (side == "long") == opening
        return price * (1 + s) if buying else price * (1 - s)

    def open(self, sym: SymbolConfig, side: str, units: float, price: float, stop: float,
             take_profit: float, ts: int, reason: str = "", ai_note: str = "",
             mc: Optional[Dict] = None) -> Position:
        if sym.name in self.state.positions:
            raise RuntimeError(f"{sym.name}: Position bereits offen")
        fill = self._slip(price, side, opening=True)
        self.state.cash -= self._fee(sym, units, fill)
        risk = self.conv(abs(fill - stop) * units, stop, sym)
        rate = self.state.fx_rates.get(sym.quote, 0.0) if needs_rate(sym, self.cfg.risk.account_currency) else 0.0
        pos = Position(sym.name, side, units, fill, stop, take_profit, ts, 0, reason, ai_note, dict(mc or {}),
                       round(risk, 6), rate)
        self.state.positions[sym.name] = pos
        self.mark(sym, price)
        return pos

    def close(self, sym: SymbolConfig, price: float, ts: int, exit_reason: str,
              already_slipped: bool = False) -> Trade:
        pos = self.state.positions.pop(sym.name)
        fill = price if already_slipped else self._slip(price, pos.side, opening=False)
        direction = 1 if pos.side == "long" else -1
        gross = self.conv((fill - pos.entry) * pos.units * direction, fill, sym)
        entry_fee = self._fee(sym, pos.units, pos.entry, pos.entry_rate)
        exit_fee = self._fee(sym, pos.units, fill)
        self.state.cash += gross - exit_fee
        turnover = (self.conv(pos.units * pos.entry, pos.entry, sym, pos.entry_rate)
                    + self.conv(pos.units * fill, fill, sym))
        t = Trade(sym.name, pos.side, pos.units, pos.entry, fill, pos.opened_ts, ts,
                  round(gross - exit_fee - entry_fee, 6), round(entry_fee + exit_fee, 6),
                  exit_reason, pos.reason, pos.ai_note, round(gross, 6), round(turnover, 4),
                  pos.mc.get("p_tp", -1.0), pos.mc.get("ev_r", 0.0),
                  round((gross - exit_fee - entry_fee) / pos.risk, 4) if pos.risk > 0 else 0.0)
        self.state.trades.append(t)
        self.mark(sym, price)
        self._append_trade_csv(t)
        return t

    def check_stops(self, sym: SymbolConfig, high: float, low: float, ts: int,
                    open_: Optional[float] = None) -> Optional[Trade]:
        """Prüft, ob die Kerze Stop-Loss oder Take-Profit erreicht hat.
        Werden beide in derselben Kerze berührt, wird konservativ der Stop angenommen.
        Eröffnet die Kerze schon jenseits des Stops (Kurslücke), gilt der schlechtere Eröffnungskurs."""
        pos = self.state.positions.get(sym.name)
        if not pos:
            return None
        if pos.side == "long":
            hit_sl, hit_tp = low <= pos.stop, high >= pos.take_profit
            fill = min(pos.stop, open_) if open_ is not None else pos.stop
        else:
            hit_sl, hit_tp = high >= pos.stop, low <= pos.take_profit
            fill = max(pos.stop, open_) if open_ is not None else pos.stop
        if hit_sl:
            return self.close(sym, fill, ts, "stop_loss")
        if hit_tp:
            return self.close(sym, pos.take_profit, ts, "take_profit")
        return None
