"""KLTB-22 part (b) B4: RISK_OFF invested-ratio trim. No network."""

from __future__ import annotations

import inspect
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from risk.risk_off_exposure import (
    exposure_limit_section,
    plan_risk_off_trims,
    regime_from_daily,
)
from risk.risk_off_exposure_runtime import (
    maybe_apply_risk_off_exposure_limit,
    reset_exposure_runtime_state,
)

ROOT = Path(__file__).resolve().parents[2]
DAY = 86400
INTERVAL = 14400
START = 1_700_000_000


def _section(**over) -> dict:
    base = {
        "enabled": True,
        "max_exposure_pct": 0.35,
        "trim_fraction": 1.0,
        "min_hold_hours": 24,
        "hysteresis_hours": 24,
        "min_sell_notional_usdt": 300,
        "max_trims_per_pass": 40,
    }
    base.update(over)
    return base


def _lot(symbol, avg, *, qty=100.0, price=100.0, entry=None, locked=False, side="long"):
    return {
        "symbol": symbol,
        "timeframe": "15m",
        "qty": qty,
        "avg": avg,
        "price": price,
        "entry_ts": START if entry is None else entry,
        "locked": locked,
        "side": side,
    }


def _off_bars(n=20):
    closes = [100.0] * (n - 1) + [50.0]
    return [(START + i * DAY, close) for i, close in enumerate(closes)]


def _boundary_at_or_after(ts: int) -> int:
    boundary = (int(ts) // INTERVAL) * INTERVAL
    if boundary < ts:
        boundary += INTERVAL
    return boundary


def _runtime_cfg(**over) -> dict:
    block = {
        "enabled": True,
        "max_exposure_pct": 0.35,
        "trim_fraction": 1.0,
        "min_hold_hours": 24,
        "hysteresis_hours": 24,
        "eval_interval_sec": INTERVAL,
        "eval_slack_sec": 600,
        "regime_symbol": "REGIME/USDT",
        "regime_timeframe": "1d",
        "regime_bar_sec": DAY,
        "sma_days": 20,
        "regime_lookback_bars": 60,
        "max_trims_per_pass": 40,
        "refuse_real_orders": True,
        "min_sell_notional_usdt": 300,
    }
    block.update(over)
    return {
        "risk": {
            "min_sell_notional_usdt": 300,
            "position_locks": {"enabled": True},
            "risk_off_exposure_limit": block,
        },
        "live": {"dry_run": True, "execution": "shadow"},
    }


class TestRegime(unittest.TestCase):
    def test_strict_under_sma_and_streak_close(self):
        bars = [
            (START, 12.0),
            (START + DAY, 12.0),
            (START + 2 * DAY, 12.0),
            (START + 3 * DAY, 10.0),
            (START + 4 * DAY, 9.0),
        ]
        now = START + 5 * DAY
        off, since = regime_from_daily(bars, 3, now, DAY)
        self.assertTrue(off)
        self.assertEqual(since, START + 4 * DAY)

    def test_equal_sma_is_not_risk_off(self):
        bars = [(START + i * DAY, 10.0) for i in range(3)]
        off, since = regime_from_daily(bars, 3, START + 3 * DAY, DAY)
        self.assertFalse(off)
        self.assertIsNone(since)

    def test_forming_bar_is_ignored(self):
        closed = [(START + i * DAY, 10.0) for i in range(3)]
        forming = (START + 3 * DAY, 1.0)
        now = START + 3 * DAY
        off, since = regime_from_daily(closed + [forming], 3, now, DAY)
        self.assertFalse(off)
        self.assertIsNone(since)

    def test_too_few_bars_fail_closed(self):
        bars = [(START, 10.0), (START + DAY, 1.0)]
        off, since = regime_from_daily(bars, 3, START + 2 * DAY, DAY)
        self.assertIsNone(off)
        self.assertIsNone(since)


class TestPlanner(unittest.TestCase):
    def setUp(self):
        self.now = START + 10 * DAY
        self.since = self.now - 48 * 3600
        self.entry = self.now - 48 * 3600

    def test_trims_weakest_full_until_cap(self):
        lots = [
            _lot("AAA/USDT", 200.0, entry=self.entry),
            _lot("BBB/USDT", 50.0, entry=self.entry),
        ]
        trims = plan_risk_off_trims(
            lots, 10_000.0, _section(), risk_off=True, now_ts=self.now, risk_off_since=self.since,
        )
        self.assertEqual([row.symbol for row in trims], ["AAA/USDT"])
        self.assertEqual(trims[0].fraction, 1.0)
        self.assertAlmostEqual(trims[0].unrealized_pct, -50.0)

    def test_keeps_going_when_one_trim_is_not_enough(self):
        lots = [
            _lot("AAA/USDT", 200.0, entry=self.entry),
            _lot("BBB/USDT", 50.0, entry=self.entry),
        ]
        trims = plan_risk_off_trims(
            lots,
            10_000.0,
            _section(max_exposure_pct=0.20),
            risk_off=True,
            now_ts=self.now,
            risk_off_since=self.since,
        )
        self.assertEqual([row.symbol for row in trims], ["AAA/USDT", "BBB/USDT"])

    def test_max_trims_stops_the_pass(self):
        lots = [
            _lot("AAA/USDT", 200.0, entry=self.entry),
            _lot("BBB/USDT", 50.0, entry=self.entry),
        ]
        trims = plan_risk_off_trims(
            lots,
            10_000.0,
            _section(max_exposure_pct=0.20, max_trims_per_pass=1),
            risk_off=True,
            now_ts=self.now,
            risk_off_since=self.since,
        )
        self.assertEqual([row.symbol for row in trims], ["AAA/USDT"])

    def test_partial_under_min_sell_is_skipped_not_upgraded(self):
        lots = [
            _lot("SMALL/USDT", 50.0, qty=4.0, entry=self.entry),
            _lot("BIG/USDT", 200.0, qty=40.0, entry=self.entry),
        ]
        trims = plan_risk_off_trims(
            lots,
            1_000.0,
            _section(max_exposure_pct=0.50, trim_fraction=0.5),
            risk_off=True,
            now_ts=self.now,
            risk_off_since=self.since,
        )
        self.assertEqual([row.symbol for row in trims], ["BIG/USDT"])
        self.assertAlmostEqual(trims[0].fraction, 0.5)

    def test_full_trim_skips_lot_under_min_sell(self):
        lots = [_lot("SMALL/USDT", 200.0, qty=1.0, entry=self.entry)]
        trims = plan_risk_off_trims(
            lots, 10.0, _section(max_exposure_pct=0.10), risk_off=True,
            now_ts=self.now, risk_off_since=self.since,
        )
        self.assertEqual(trims, [])

    def test_locked_young_short_and_missing_entry_are_skipped(self):
        lots = [
            _lot("LOCK/USDT", 200.0, entry=self.entry, locked=True),
            _lot("YOUNG/USDT", 200.0, entry=self.now - 3600),
            _lot("SHORT/USDT", 200.0, entry=self.entry, side="short"),
            _lot("NONE/USDT", 200.0, entry=None),
        ]
        lots[-1]["entry_ts"] = None
        trims = plan_risk_off_trims(
            lots, 1_000.0, _section(), risk_off=True, now_ts=self.now, risk_off_since=self.since,
        )
        self.assertEqual(trims, [])

    def test_hysteresis_and_risk_on_and_missing_numbers(self):
        lots = [_lot("AAA/USDT", 200.0, entry=self.entry)]
        self.assertEqual(
            plan_risk_off_trims(
                lots, 1_000.0, _section(), risk_off=True,
                now_ts=self.now, risk_off_since=self.now - 3600,
            ),
            [],
        )
        self.assertEqual(
            plan_risk_off_trims(
                lots, 1_000.0, _section(), risk_off=False,
                now_ts=self.now, risk_off_since=self.since,
            ),
            [],
        )
        self.assertEqual(
            plan_risk_off_trims(
                lots, 1_000.0, _section(max_trims_per_pass=None), risk_off=True,
                now_ts=self.now, risk_off_since=self.since,
            ),
            [],
        )
        self.assertIsNone(exposure_limit_section({"risk": {"risk_off_exposure_limit": {"enabled": True}}}))
        copied = exposure_limit_section({
            "risk": {
                "min_sell_notional_usdt": 300,
                "risk_off_exposure_limit": {"enabled": True},
            }
        })
        self.assertEqual(copied["min_sell_notional_usdt"], 300)
        self.assertIsNone(exposure_limit_section({"risk": {"risk_off_exposure_limit": {"enabled": False}}}))


class TestRuntime(unittest.TestCase):
    def setUp(self):
        reset_exposure_runtime_state()
        self.bars = _off_bars()
        last_close = START + 20 * DAY
        self.now = _boundary_at_or_after(last_close + 24 * 3600)
        self.entry = datetime.fromtimestamp(self.now - 48 * 3600, tz=timezone.utc).isoformat()
        self.fetched = []
        self.sold = []

    def _deps(self, lots, *, places=False, execute=None, cash=10_000.0):
        def fetch(sym, tf, limit):
            self.fetched.append((sym, tf, limit))
            return {"ts": [ts for ts, _c in self.bars], "close": [c for _ts, c in self.bars]}

        def run(trim, _cfg):
            self.sold.append(trim)
            return {"ok": True}

        return {
            "places_real_orders": lambda _cfg: places,
            "fetch_daily": fetch,
            "load_lots": lambda: lots,
            "load_cash": lambda: cash,
            "load_prices": lambda symbols: {sym: 100.0 for sym in symbols},
            "execute": execute or run,
        }

    def _lots(self):
        return [
            {
                "symbol": "AAA/USDT",
                "timeframe": "15m",
                "amount": 100.0,
                "average_entry": 200.0,
                "first_buy_at": self.entry,
                "side": "long",
            },
            {
                "symbol": "BBB/USDT",
                "timeframe": "15m",
                "amount": 100.0,
                "average_entry": 50.0,
                "first_buy_at": self.entry,
                "side": "long",
            },
        ]

    def test_trims_once_then_already(self):
        out = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots()),
        )
        self.assertEqual(out["reason"], "trimmed")
        self.assertEqual(out["trims"], 1)
        self.assertEqual(self.sold[0].symbol, "AAA/USDT")
        self.assertEqual(self.fetched, [("REGIME/USDT", "1d", 60)])
        again = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots()),
        )
        self.assertEqual(again["reason"], "already")

    def test_real_orders_refuse_even_if_flag_off(self):
        out = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(refuse_real_orders=False),
            now_ts=self.now,
            deps=self._deps(self._lots(), places=True),
        )
        self.assertEqual(out["reason"], "real_orders")
        self.assertEqual(self.fetched, [])
        self.assertEqual(self.sold, [])

    def test_cadence_and_disabled_and_missing_symbol(self):
        late = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now + 601, deps=self._deps(self._lots()),
        )
        self.assertEqual(late["reason"], "cadence")
        disabled = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(enabled=False), now_ts=self.now, deps=self._deps(self._lots()),
        )
        self.assertEqual(disabled["reason"], "disabled")
        bare = dict(_runtime_cfg())
        del bare["risk"]["risk_off_exposure_limit"]["regime_symbol"]
        missing = maybe_apply_risk_off_exposure_limit(
            bare, now_ts=self.now, deps=self._deps(self._lots()),
        )
        self.assertEqual(missing["reason"], "config")
        self.assertEqual(self.fetched, [])

    def test_failed_sell_does_not_consume_the_boundary(self):
        calls = {"n": 0}

        def execute(trim, _cfg):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": False}
            self.sold.append(trim)
            return {"ok": True}

        first = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots(), execute=execute),
        )
        self.assertEqual(first["reason"], "sell_failed")
        second = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now + 10, deps=self._deps(self._lots(), execute=execute),
        )
        self.assertEqual(second["reason"], "trimmed")
        self.assertEqual(calls["n"], 2)

    def test_lock_blocks_the_weak_lot(self):
        lots = self._lots()
        lots[0]["lock"] = {"enabled": True}
        out = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(lots),
        )
        self.assertEqual(out["reason"], "trimmed")
        self.assertEqual(self.sold[0].symbol, "BBB/USDT")

    def test_pytest_without_deps_does_not_load_the_book(self):
        import os

        previous = os.environ.get("PYTEST_CURRENT_TEST")
        os.environ["PYTEST_CURRENT_TEST"] = "test_kltb22_risk_off_exposure"
        try:
            out = maybe_apply_risk_off_exposure_limit(_runtime_cfg(), now_ts=self.now)
        finally:
            if previous is None:
                os.environ.pop("PYTEST_CURRENT_TEST", None)
            else:
                os.environ["PYTEST_CURRENT_TEST"] = previous
        self.assertEqual(out, {"applied": False, "reason": "pytest"})

    def test_cycle_hook_is_after_the_positions_guard(self):
        import aria_bot

        src = inspect.getsource(aria_bot._run_tenant_price_cycle)
        self.assertLess(src.index("is_positions_state_unknown"), src.index("maybe_apply_risk_off_exposure_limit"))
        self.assertLess(src.index("ensure_started"), src.index("maybe_apply_risk_off_exposure_limit"))

    def test_committed_config_is_b4_and_leaves_the_sensor(self):
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        block = cfg["risk"]["risk_off_exposure_limit"]
        self.assertTrue(block["enabled"])
        self.assertEqual(block["max_exposure_pct"], 0.35)
        self.assertEqual(block["trim_fraction"], 1.0)
        self.assertEqual(block["min_hold_hours"], 24)
        self.assertEqual(block["hysteresis_hours"], 24)
        self.assertEqual(block["eval_interval_sec"], 14400)
        self.assertEqual(block["sma_days"], 20)
        sensor = cfg["entry_sensor_15m"]
        self.assertEqual(sensor["vol_spike_mult"], 3.0)
        self.assertIs(sensor["require_ema_breakout"], False)
        self.assertEqual(sensor["fakeout_min_body_atr_ratio"], 0.3)
        section = exposure_limit_section(cfg)
        self.assertEqual(section["min_sell_notional_usdt"], cfg["risk"]["min_sell_notional_usdt"])
        self.assertEqual(section["max_trims_per_pass"], 40)
        self.assertEqual(section["regime_bar_sec"], 86400)
        self.assertEqual(section["regime_symbol"], "BTC/USDT")
        self.assertEqual(
            plan_risk_off_trims(
                [], 100_000.0, section, risk_off=True, now_ts=10**9, risk_off_since=None,
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
