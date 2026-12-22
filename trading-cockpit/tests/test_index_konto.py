"""Tests für das Index-Konto (ohne Internet)."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent import index_konto as ik  # noqa: E402
from agent import vault  # noqa: E402
from agent.data import DataError  # noqa: E402
from agent.index_konto import Bar, IndexKonto, Series, done_ts, open_ts  # noqa: E402


def weekdays(n, end="2026-12-18"):
    out, d = [], date.fromisoformat(end)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


class Base(unittest.TestCase):
    """Aufwärtstrend, dann zwei schwache Tage (Kaufsignal am Tag D), danach Erholung."""

    def setUp(self):
        self.days = weekdays(260)
        self.d = 240
        px = [100 + 0.1 * i for i in range(self.d - 1)]
        px += [px[-1] - 1, px[-1] - 3]                      # Rücksetzer, Signal an days[240]
        px += [px[-1] + 0.1, px[-1] + 6] + [px[-1] + 6 + i for i in range(1, 30)]
        self.s = Series([Bar(day, p - 0.05, p, p) for day, p in zip(self.days, px)])

    def view(self, now):
        """Was Yahoo zum Zeitpunkt `now` liefern würde: nur schon eröffnete Handelstage."""
        return Series([b for b in self.s.bars if open_ts(b.day) <= now], self.s.dividends, self.s.splits)

    def konto(self, **kw):
        self.now = 0
        return IndexKonto(fetcher=lambda sym: self.view(self.now), symbols=["SPY"], persist=False, **kw)

    def go(self, k, now, stop=False):
        self.now = now
        k.run(now, stop)

    def evening(self, i):
        return done_ts(self.days[i]) + 3600

    def bought(self, k):
        self.go(k, self.evening(self.d - 1))
        self.go(k, self.evening(self.d))
        self.go(k, self.evening(self.d + 1))
        return k.st["positions"]["SPY"]


class TestIndexKonto(Base):
    def test_buys_next_open_and_sells_after_recovery(self):
        k = self.konto()
        self.go(k, self.evening(self.d - 1))
        self.assertEqual((k.st["orders"], k.st["positions"]), ({}, {}))
        self.go(k, self.evening(self.d))
        self.assertEqual(k.st["orders"]["SPY"]["side"], "buy")
        self.assertEqual(k.st["positions"], {})                # noch nicht ausgeführt
        self.go(k, self.evening(self.d + 1))
        p = k.st["positions"]["SPY"]
        self.assertEqual(p["day"], self.days[self.d + 1])
        self.assertAlmostEqual(p["entry"], self.s.bars[self.d + 1].open * 1.0005)
        self.go(k, self.evening(self.d + 2))                    # Schluss über SMA5
        self.assertEqual(k.st["orders"]["SPY"]["side"], "sell")
        self.go(k, open_ts(self.days[self.d + 3]) + 600)
        t = k.st["trades"][0]
        self.assertEqual(t["closed"], self.days[self.d + 3])
        self.assertAlmostEqual(k.st["cash"], ik.START_CASH + t["pnl"], places=3)

    def test_uses_one_eighth_of_account(self):
        k = IndexKonto(fetcher=lambda s: self.view(self.now), persist=False)
        for i in (-1, 0, 1):
            self.go(k, self.evening(self.d + i))
        self.assertEqual(len(k.st["positions"]), 8)
        for p in k.st["positions"].values():
            self.assertAlmostEqual(p["cost"] / ik.START_CASH, 1 / 8, places=3)
        self.assertGreaterEqual(k.st["cash"], -1e-6)

    def test_late_run_skips_buy_and_counts_it(self):
        k = self.konto()
        self.go(k, self.evening(self.d - 1))
        self.go(k, open_ts(self.days[self.d + 1]) + 3600)       # erst nach der Eröffnung
        self.assertEqual((k.st["orders"], k.st["positions"], k.st["late_skipped"]), ({}, {}, 1))

    def test_missed_runs_still_sell(self):
        k = self.konto()
        self.bought(k)
        self.go(k, open_ts(self.days[self.d + 5]) + 3600)       # Tage verpasst
        self.assertEqual(k.st["orders"]["SPY"]["side"], "sell")
        self.go(k, open_ts(self.days[self.d + 6]) + 3600)
        self.assertEqual(k.st["trades"][0]["closed"], self.days[self.d + 6])

    def test_waits_when_todays_candle_is_missing(self):
        k = self.konto()
        self.go(k, self.evening(self.d - 1))
        today = self.days[self.d + 1]
        self.now = open_ts(today) - 60                           # Quelle kennt den heutigen Tag noch nicht
        k.run(open_ts(today) + 300)
        self.assertEqual((k.st["orders"], k.st["late_skipped"]), ({}, 0))
        self.assertEqual(k.st["last_day"]["SPY"], self.days[self.d - 1])

    def test_max_hold(self):
        for i in range(self.d + 1, len(self.s.bars)):            # fällt langsam weiter, nie über SMA5
            self.s.bars[i] = Bar(self.days[i], 119 - (i - self.d) * 0.2, 119 - (i - self.d) * 0.2, 119 - (i - self.d) * 0.2)
        k = self.konto()
        for i in range(-1, 13):
            self.go(k, self.evening(self.d + i))
        t = k.st["trades"][0]
        self.assertEqual(t["reason"], "10 Handelstage gehalten")
        self.assertEqual(self.days.index(t["closed"]) - self.days.index(t["opened"]), 11)

    def test_dividend_and_split(self):
        k = self.konto()
        units = self.bought(k)["units"]
        ex = self.days[self.d + 2]
        self.s.dividends = {ex: 0.5}
        cash = k.st["cash"]
        self.go(k, self.evening(self.d + 2))
        self.go(k, self.evening(self.d + 2) + 3600)              # zweiter Lauf: nicht doppelt
        self.assertAlmostEqual(k.st["cash"], cash + 0.5 * units)
        k = self.konto()
        entry = self.bought(k)["entry"]
        self.s.dividends, self.s.splits = {}, {ex: 2.0}
        self.go(k, self.evening(self.d + 2))
        p = k.st["positions"]["SPY"]
        self.assertAlmostEqual(p["entry"], entry / 2)

    def test_emergency_stop(self):
        k = self.konto()
        self.bought(k)
        self.go(k, self.evening(self.d + 1) + 3600, stop=True)
        self.assertEqual(k.st["orders"]["SPY"]["reason"], "Not-Aus")
        self.go(k, self.evening(self.d + 2), stop=True)
        self.assertEqual((k.st["positions"], k.st["orders"], len(k.st["trades"])), ({}, {}, 1))

    def test_halts_after_100_bad_trades(self):
        k = self.konto()
        self.go(k, self.evening(self.d - 1))
        k.st["trades"] = [{"pnl": 1.0}] * 49 + [{"pnl": -1.0}] * 51
        self.go(k, self.evening(self.d - 1) + 3600)
        self.assertTrue(k.st["halted"])
        self.go(k, self.evening(self.d))
        self.assertEqual(k.st["orders"], {})

    def test_source_error_keeps_account(self):
        k = self.konto()
        self.bought(k)
        k.fetcher = mock.Mock(side_effect=DataError("weg"))
        eq = k.equity()
        k.run(self.evening(self.d + 2))
        self.assertAlmostEqual(k.equity(), eq)
        self.assertEqual(k.summary()["errors"], ["SPY"])

    def test_persists_throttles_and_encrypts(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "index.json")
            mk = lambda: IndexKonto(path, fetcher=lambda s: self.view(self.now), symbols=["SPY"])  # noqa: E731
            self.now = self.evening(self.d - 1)
            self.assertTrue(mk().run(self.now))
            self.assertFalse(mk().run(self.now + 60))            # zu frisch
            with mock.patch.dict(os.environ, {vault.ENV: "testpasswort-123"}):
                self.now = self.evening(self.d)
                k = mk()
                k.run(self.now)
                self.assertFalse(os.path.exists(path))
                self.assertEqual(mk().st["orders"]["SPY"]["side"], "buy")
                json.dumps(k.summary())

    def test_parse_yahoo(self):
        s = ik.parse_yahoo({"chart": {"result": [{
            "timestamp": [open_ts("2026-12-17"), open_ts("2026-12-18"), open_ts("2026-12-21")],
            "indicators": {"quote": [{"open": [10, None, 12], "close": [10.5, None, 12.5]}],
                           "adjclose": [{"adjclose": [10.4, None, 12.5]}]},
            "events": {"dividends": {"1": {"date": open_ts("2026-12-21"), "amount": 0.1}},
                       "splits": {"2": {"date": open_ts("2026-12-17"), "numerator": 2, "denominator": 1}}}}]}})
        self.assertEqual([b.day for b in s.bars], ["2026-12-17", "2026-12-21"])
        self.assertEqual((s.dividends, s.splits), ({"2026-12-21": 0.1}, {"2026-12-17": 2.0}))


if __name__ == "__main__":
    unittest.main()
