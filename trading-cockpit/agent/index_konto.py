"""Index-Konto: zweites, getrenntes Spielgeld-Konto für acht Index-ETFs (seit 22.12.2026).

Regel (fest, wird nicht nachträglich angepasst):
  Kauf     Schlusskurs über dem 200-Tage-Schnitt und RSI2 unter 10 -> Kauf zur nächsten Eröffnung
  Verkauf  Schlusskurs über dem 5-Tage-Schnitt oder 10 Handelstage gehalten -> Verkauf zur nächsten Eröffnung
  Größe    höchstens ein Achtel des Kontos je ETF, ohne Hebel, nur Käufe
  Kosten   0,05 % je Seite
  Abbruch  nach 100 Trades mit Profit-Faktor unter 1,0 keine neuen Käufe mehr

Ehrlichkeit bei unpünktlichen Läufen: Ein Auftrag zählt nur, wenn ein Lauf ihn VOR der Eröffnung
angelegt hat. Ausgeführt wird er zur ersten Eröffnung danach. Kommt der Lauf erst, wenn die Börse schon
wieder offen ist, verfällt ein Kauf (wird gezählt); ein Verkauf wird zur nächsten Eröffnung nachgeholt.

Kein echtes Geld, keine Order an einen Broker. Kurse: Yahoo, Tageskerzen.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

from . import vault
from .data import HEADERS, DataError
from .indicators import rsi

log = logging.getLogger("agent.index")

NY = ZoneInfo("America/New_York")
FILE = "data/index_konto.json"
ETFS = {"SPY": "USA, S&P 500", "QQQ": "USA, Nasdaq 100", "IWM": "USA, kleine Firmen",
        "EFA": "Industrieländer ohne USA", "EEM": "Schwellenländer", "EWG": "Deutschland",
        "EWJ": "Japan", "EWU": "Großbritannien"}
START_CASH = 10_000.0
COST = 0.0005            # je Seite: Gebühr, halber Spread und Abweichung zusammen
RSI_MAX, TREND, EXIT_SMA, MAX_HOLD = 10.0, 200, 5, 10
STOP_AFTER, STOP_PF = 100, 1.0
FETCH_EVERY_S = 30 * 60  # Der Zeitplan läuft alle 5 Minuten, Tageskurse brauchen das nicht


@dataclass
class Bar:
    day: str             # Handelstag JJJJ-MM-TT (New York)
    open: float
    close: float
    adj: float = 0.0     # Schlusskurs mit eingerechneten Ausschüttungen (nur für die Signale)


@dataclass
class Series:
    bars: List[Bar]
    dividends: Dict[str, float] = field(default_factory=dict)   # Ex-Tag -> Betrag je Anteil
    splits: Dict[str, float] = field(default_factory=dict)      # Tag -> Faktor


def ny_ts(day: str, t: time) -> int:
    return int(datetime.combine(date.fromisoformat(day), t, NY).timestamp())


def open_ts(day: str) -> int:
    return ny_ts(day, time(9, 30))


def done_ts(day: str) -> int:
    """Ab hier gilt die Tageskerze als fertig (15 Minuten nach Börsenschluss)."""
    return ny_ts(day, time(16, 15))


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, NY).date().isoformat()


def parse_yahoo(payload: Dict) -> Series:
    res = payload["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    adj = res["indicators"]["adjclose"][0]["adjclose"]
    bars: Dict[str, Bar] = {}
    for i, ts in enumerate(res["timestamp"]):
        o, c, a = q["open"][i], q["close"][i], adj[i]
        if None in (o, c, a) or min(o, c, a) <= 0:
            continue
        bars[_day(ts)] = Bar(_day(ts), float(o), float(c), float(a))
    ev = res.get("events", {})
    return Series([bars[d] for d in sorted(bars)],
                  {_day(int(e["date"])): float(e["amount"]) for e in ev.get("dividends", {}).values()},
                  {_day(int(e["date"])): float(e["numerator"]) / float(e["denominator"])
                   for e in ev.get("splits", {}).values()})


def _from_yfinance(symbol: str) -> Series:
    import yfinance as yf      # nur als Ausweichweg, darum erst hier laden
    df = yf.Ticker(symbol).history(period="2y", interval="1d", auto_adjust=False, actions=True)
    out = Series([])
    for idx, row in df.iterrows():
        d = idx.date().isoformat()
        o, c, a = float(row["Open"]), float(row["Close"]), float(row["Adj Close"])
        if not (o > 0 and c > 0 and a > 0):      # auch NaN fällt hier heraus
            continue
        out.bars.append(Bar(d, o, c, a))
        if row.get("Dividends", 0) > 0:
            out.dividends[d] = float(row["Dividends"])
        if row.get("Stock Splits", 0) > 0:
            out.splits[d] = float(row["Stock Splits"])
    return out


def fetch(symbol: str) -> Series:
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                         params={"interval": "1d", "range": "2y", "events": "div,split"},
                         headers=HEADERS, timeout=15)
        r.raise_for_status()
        s = parse_yahoo(r.json())
    except Exception as e:  # Netz, Format, Rate-Limit
        log.warning("%s: direkter Abruf fehlgeschlagen (%s), versuche yfinance", symbol, e)
        s = _from_yfinance(symbol)
    if len(s.bars) < TREND + 2:
        raise DataError(f"{symbol}: nur {len(s.bars)} Tageskurse")
    return s


def new_state(now: int) -> Dict:
    return {"start_ts": now, "cash": START_CASH, "positions": {}, "orders": {}, "trades": [], "last_day": {},
            "last_price": {}, "equity_history": [], "events": [], "late_skipped": 0, "halted": False,
            "last_fetch": 0, "errors": {}}


def profit_factor(trades: List[Dict]) -> Optional[float]:
    win = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    loss = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
    return win / loss if loss > 0 else None


class IndexKonto:
    def __init__(self, path: str = FILE, fetcher: Callable[[str], Series] = fetch,
                 symbols: Optional[List[str]] = None, persist: bool = True):
        self.path, self.fetcher, self.persist = path, fetcher, persist
        self.symbols = symbols or list(ETFS)
        text = vault.read_text(path) if persist else None
        self.st: Optional[Dict] = json.loads(text) if text else None

    # ---------------- Konto ----------------
    def equity(self) -> float:
        st = self.st
        return st["cash"] + sum(p["units"] * st["last_price"].get(s, p["entry"]) for s, p in st["positions"].items())

    def _event(self, ts: int, kind: str, text: str) -> None:
        self.st["events"] = (self.st["events"] + [{"ts": int(ts), "kind": kind, "text": text}])[-200:]
        if not vault.active():       # im Tresor-Modus nichts in die öffentlichen Logs
            log.info(text)

    def _corporate_actions(self, sym: str, s: Series, upto: str) -> None:
        """Ausschüttungen gutschreiben und Aktiensplits nachziehen (je Tag genau einmal)."""
        p = self.st["positions"].get(sym)
        if not p:
            return
        for d in sorted(set(s.dividends) | set(s.splits)):
            if not p["actions_until"] < d <= upto:
                continue
            f = s.splits.get(d)
            if f:
                p["units"] *= f
                p["entry"] /= f
            amount = s.dividends.get(d, 0.0) * p["units"]
            p["dividends"] += amount
            self.st["cash"] += amount
        p["actions_until"] = max(p["actions_until"], upto)

    def _fill(self, sym: str, s: Series) -> None:
        o = self.st["orders"].get(sym)
        bar = next((b for b in s.bars if o and open_ts(b.day) > o["ts"]), None)
        if not bar:
            return
        del self.st["orders"][sym]
        ts = open_ts(bar.day)
        if o["side"] == "buy":
            budget = min(self.equity() / len(self.symbols), self.st["cash"])
            price = bar.open * (1 + COST)
            if budget <= 0:
                return
            self.st["cash"] -= budget
            self.st["positions"][sym] = {"units": budget / price, "entry": price, "day": bar.day, "cost": budget,
                                         "dividends": 0.0, "actions_until": bar.day, "reason": o["reason"]}
            self.st["last_price"][sym] = bar.open
            self._event(ts, "open", f"{sym} gekauft @ {price:.2f} für {budget:.2f} $ ({o['reason']})")
            return
        self._corporate_actions(sym, s, bar.day)      # Ex-Tag am Verkaufstag: Ausschüttung gehört noch uns
        p = self.st["positions"].pop(sym)
        price = bar.open * (1 - COST)
        value = p["units"] * price
        self.st["cash"] += value
        pnl = value + p["dividends"] - p["cost"]
        self.st["trades"].append({"symbol": sym, "opened": p["day"], "closed": bar.day, "entry": round(p["entry"], 4),
                                  "exit": round(price, 4), "pnl": round(pnl, 4),
                                  "pnl_pct": round(pnl / p["cost"] * 100, 4), "reason": o["reason"]})
        self._event(ts, "close", f"{sym} verkauft @ {price:.2f} ({o['reason']}): {pnl:+.2f} $")

    # ---------------- Regel ----------------
    def _exit_reason(self, sym: str, bars: List[Bar], since: str) -> str:
        """Erster Verkaufsgrund auf den seit `since` neuen, fertigen Kerzen (holt verpasste Läufe nach)."""
        p = self.st["positions"][sym]
        first = next(i for i, b in enumerate(bars) if b.day >= p["day"])
        for i in range(first, len(bars)):
            if bars[i].day <= since:
                continue
            if bars[i].adj > sum(b.adj for b in bars[i - EXIT_SMA + 1:i + 1]) / EXIT_SMA:
                return "über dem 5-Tage-Schnitt"
            if i - first >= MAX_HOLD:
                return "10 Handelstage gehalten"
        return ""

    def _signals(self, sym: str, s: Series, now: int, stop: bool) -> None:
        st = self.st
        bars = [b for b in s.bars if done_ts(b.day) <= now]
        if not bars:
            return
        last = bars[-1].day
        st["last_price"][sym] = bars[-1].close
        seen = st["last_day"].get(sym)
        if seen is None:                   # erster Lauf: nur ab hier handeln, keine alten Signale
            st["last_day"][sym] = last
            return
        if stop:
            st["last_day"][sym] = max(seen, last)
            if st["orders"].get(sym, {}).get("side") == "buy":
                del st["orders"][sym]
            if sym in st["positions"] and sym not in st["orders"]:
                st["orders"][sym] = {"side": "sell", "ts": now, "reason": "Not-Aus"}
            return
        if last <= seen:
            return
        local = datetime.fromtimestamp(now, NY)
        today = local.date().isoformat()
        in_session = local.weekday() < 5 and last < today and open_ts(today) <= now < done_ts(today)
        opened = any(b.day > last for b in s.bars)
        if in_session and not opened:
            return                         # Feiertag oder heutige Kerze noch nicht da: beim nächsten Lauf prüfen
        if sym in st["positions"]:
            if sym not in st["orders"]:
                why = self._exit_reason(sym, bars, seen)
                if why:
                    st["orders"][sym] = {"side": "sell", "ts": now, "reason": why}
        elif sym not in st["orders"] and not st["halted"]:
            adj = [b.adj for b in bars]
            r = rsi(adj, 2)[-1]
            if len(adj) >= TREND and r is not None and r < RSI_MAX and adj[-1] > sum(adj[-TREND:]) / TREND:
                if opened:
                    st["late_skipped"] += 1
                    self._event(now, "warn", f"{sym}: Kaufsignal vom {last} verfallen, Lauf kam erst nach der Eröffnung")
                else:
                    st["orders"][sym] = {"side": "buy", "ts": now, "reason": f"RSI2 {r:.0f} im Aufwärtstrend"}
        st["last_day"][sym] = last

    # ---------------- Durchlauf ----------------
    def run(self, now: int, stop: bool = False) -> bool:
        """Ein Durchlauf. Gibt False zurück, wenn der letzte Abruf noch frisch genug ist."""
        if self.st is None:
            self.st = new_state(now)
            self._event(now, "info", f"Index-Konto gestartet mit {START_CASH:,.0f} $ Spielgeld")
        st = self.st
        if now - st["last_fetch"] < FETCH_EVERY_S:
            return False
        st["last_fetch"] = now
        series: Dict[str, Series] = {}
        for sym in self.symbols:
            try:
                series[sym] = self.fetcher(sym)
                st["errors"].pop(sym, None)
            except Exception as e:  # eine Quelle weg: die anderen laufen weiter
                log.warning("%s: keine Kurse (%s)", sym, e)
                if sym not in st["errors"]:
                    self._event(now, "warn", f"{sym}: Kursdaten nicht verfügbar")
                st["errors"][sym] = now
        # Erst alle Verkäufe, dann alle Käufe: so ist das Geld aus Verkäufen derselben Eröffnung frei
        for side in ("sell", "buy"):
            for sym, s in series.items():
                if st["orders"].get(sym, {}).get("side") == side:
                    self._fill(sym, s)
        for sym, s in series.items():
            started = [b.day for b in s.bars if open_ts(b.day) <= now]
            if started:
                self._corporate_actions(sym, s, started[-1])
            self._signals(sym, s, now, stop)
        pf = profit_factor(st["trades"])
        if not st["halted"] and len(st["trades"]) >= STOP_AFTER and pf is not None and pf < STOP_PF:
            st["halted"] = True
            st["orders"] = {k: o for k, o in st["orders"].items() if o["side"] == "sell"}
            self._event(now, "warn", f"Abbruch-Regel: Profit-Faktor {pf:.2f} nach {len(st['trades'])} Trades, "
                                     "keine neuen Käufe mehr")
        h = st["equity_history"]
        point = [now, round(self.equity(), 2)]
        if h and _day(h[-1][0]) == _day(now):
            h[-1] = point                   # ein Punkt je Tag genügt
        else:
            h.append(point)
        if self.persist:
            vault.write_text(self.path, json.dumps(st, separators=(",", ":"), ensure_ascii=False))
        return True

    def summary(self) -> Optional[Dict]:
        """Kurzfassung fürs Cockpit."""
        st = self.st
        if st is None:
            return None
        eq, tr = self.equity(), st["trades"]
        peak = dd = 0.0
        for _, e in st["equity_history"]:
            peak = max(peak, e)
            dd = max(dd, (peak - e) / peak * 100)
        pf = profit_factor(tr)
        return {
            "start": START_CASH, "equity": round(eq, 2), "pnl": round(eq - START_CASH, 2),
            "pnl_pct": round((eq / START_CASH - 1) * 100, 3), "started": st["start_ts"], "updated": st["last_fetch"],
            "trades": len(tr), "win_rate": round(sum(t["pnl"] > 0 for t in tr) / len(tr) * 100, 1) if tr else None,
            "profit_factor": round(pf, 2) if pf is not None else None, "max_drawdown_pct": round(dd, 2),
            "late_skipped": st["late_skipped"], "halted": st["halted"], "errors": sorted(st["errors"]),
            "names": {s: ETFS.get(s, s) for s in self.symbols},
            "positions": [{"symbol": s, "day": p["day"], "entry": round(p["entry"], 2),
                           "price": round(st["last_price"].get(s, p["entry"]), 2),
                           "unrealized": round(p["units"] * st["last_price"].get(s, p["entry"]) + p["dividends"]
                                               - p["cost"], 2)} for s, p in sorted(st["positions"].items())],
            "orders": [{"symbol": s, "side": o["side"], "reason": o["reason"]} for s, o in sorted(st["orders"].items())],
            "last_trades": tr[-20:][::-1], "events": st["events"][-20:][::-1],
        }
