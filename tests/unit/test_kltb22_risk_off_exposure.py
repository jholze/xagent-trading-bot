"""KLTB-22 part (b) B4: RISK_OFF invested-ratio trim. No network."""

from __future__ import annotations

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
        "mode": "shadow",
        "tenants": ["tenant_a"],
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

    def test_short_notional_is_outside_the_long_ratio(self):
        lots = [
            _lot("AAA/USDT", 200.0, qty=10.0, entry=self.entry),
            _lot("BBB/USDT", 50.0, qty=200.0, entry=self.entry, side="short"),
        ]
        trims = plan_risk_off_trims(
            lots, 10_000.0, _section(), risk_off=True, now_ts=self.now, risk_off_since=self.since,
        )
        self.assertEqual(trims, [])

    def test_over_cap_long_is_trimmed_and_the_short_is_kept(self):
        lots = [
            _lot("AAA/USDT", 200.0, qty=100.0, entry=self.entry),
            _lot("BBB/USDT", 50.0, qty=100.0, entry=self.entry, side="short"),
        ]
        trims = plan_risk_off_trims(
            lots, 1_000.0, _section(), risk_off=True, now_ts=self.now, risk_off_since=self.since,
        )
        self.assertEqual([row.symbol for row in trims], ["AAA/USDT"])

    def test_exposure_limit_section_copies_the_sell_floor(self):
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
            "tenant_id": lambda: "tenant_a",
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

    def test_shadow_logs_once_then_already_and_does_not_sell(self):
        from unittest.mock import patch

        lines = []

        def _capture(message, level="INFO"):
            lines.append(str(message))

        with patch("logger.log", side_effect=_capture):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots()),
            )
        self.assertEqual(out["reason"], "shadow")
        self.assertFalse(out["applied"])
        self.assertEqual(out["trims"], 1)
        self.assertEqual(self.sold, [])
        self.assertTrue(any("would_trim" in line and "AAA/USDT" in line for line in lines))
        self.assertEqual(self.fetched, [("REGIME/USDT", "1d", 60)])
        again = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots()),
        )
        self.assertEqual(again["reason"], "already")
        self.assertEqual(self.sold, [])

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

    def test_injected_execute_is_not_called(self):
        calls = {"n": 0}

        def execute(trim, _cfg):
            calls["n"] += 1
            self.sold.append(trim)
            return {"ok": True}

        out = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots(), execute=execute),
        )
        self.assertEqual(out["reason"], "shadow")
        self.assertEqual(calls["n"], 0)
        self.assertEqual(self.sold, [])

    def test_apply_mode_places_no_sell(self):
        out = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(mode="apply"), now_ts=self.now, deps=self._deps(self._lots()),
        )
        self.assertEqual(out["reason"], "mode")
        self.assertEqual(self.sold, [])
        self.assertEqual(self.fetched, [])

    def test_lock_blocks_the_weak_lot(self):
        from unittest.mock import patch

        lots = self._lots()
        lots[0]["lock"] = {"enabled": True}
        lines = []
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(lots),
            )
        self.assertEqual(out["reason"], "shadow")
        self.assertEqual(self.sold, [])
        self.assertTrue(any("BBB/USDT" in line for line in lines))
        self.assertFalse(any("would_trim" in line and "AAA/USDT" in line for line in lines))

    def test_lock_check_error_does_not_select_the_lot(self):
        from unittest.mock import patch

        def boom(lot, *_args, **_kwargs):
            if str(lot.get("symbol") or "") == "AAA/USDT":
                raise RuntimeError("lock check failed")
            return False, ""

        lines = []
        with patch("strategies.position_lock.auto_sell_blocked", side_effect=boom), \
             patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(self._lots()),
            )
        self.assertEqual(out["reason"], "shadow")
        self.assertFalse(any("would_trim" in line and "AAA/USDT" in line for line in lines))
        self.assertTrue(any("would_trim" in line and "BBB/USDT" in line for line in lines))

    def test_summary_line_once_per_boundary_including_empty_and_risk_on(self):
        from unittest.mock import patch

        lines = []

        def _capture(message, level="INFO"):
            lines.append(str(message))

        small = [{
            "symbol": "AAA/USDT",
            "timeframe": "15m",
            "amount": 1.0,
            "average_entry": 100.0,
            "first_buy_at": self.entry,
            "side": "long",
        }]
        with patch("logger.log", side_effect=_capture):
            empty = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(small, cash=100_000.0),
            )
            again = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(small, cash=100_000.0),
            )
        self.assertEqual(empty["reason"], "none")
        self.assertEqual(empty["trims"], 0)
        self.assertEqual(again["reason"], "already")
        summaries = [line for line in lines if "risk_off_exposure summary" in line]
        self.assertEqual(len(summaries), 1)
        self.assertIn("reason=none", summaries[0])
        self.assertIn("would_trim=0", summaries[0])
        self.assertIn("cash=100000.00", summaries[0])
        self.assertIn("unpriced=0", summaries[0])
        self.assertIn("invested_ratio=", summaries[0])
        self.assertNotIn("invested_ratio=na", summaries[0])

        reset_exposure_runtime_state()
        lines.clear()
        on_bars = [(START + i * DAY, 100.0) for i in range(20)]

        def fetch(_sym, _tf, _limit):
            return {"ts": [ts for ts, _c in on_bars], "close": [c for _ts, c in on_bars]}

        deps = self._deps(self._lots())
        deps["fetch_daily"] = fetch
        with patch("logger.log", side_effect=_capture):
            risk_on = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
            repeat = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(risk_on["reason"], "risk_on")
        self.assertEqual(repeat["reason"], "already")
        on_lines = [line for line in lines if "reason=risk_on" in line and "summary" in line]
        self.assertEqual(on_lines, [
            (
                "risk_off_exposure summary tenant=tenant_a reason=risk_on "
                "invested_ratio=na cash=na would_trim=0 unpriced=na"
            ),
        ])

        reset_exposure_runtime_state()
        lines.clear()
        with patch("logger.log", side_effect=_capture):
            late = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now + 601, deps=self._deps(self._lots()),
            )
            off = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(enabled=False), now_ts=self.now, deps=self._deps(self._lots()),
            )
        self.assertEqual(late["reason"], "cadence")
        self.assertEqual(off["reason"], "disabled")
        self.assertEqual(lines, [])

    def test_missing_candles_log_regime_unknown_and_retry(self):
        from unittest.mock import patch

        lines = []

        def fetch(_sym, _tf, _limit):
            return None

        deps = self._deps(self._lots())
        deps["fetch_daily"] = fetch
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            first = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
            second = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(first["reason"], "regime_unknown")
        self.assertIsNone(first["risk_off"])
        self.assertEqual(second["reason"], "regime_unknown")
        summaries = [line for line in lines if "risk_off_exposure summary" in line]
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all("reason=regime_unknown" in line for line in summaries))
        self.assertTrue(all("unpriced=na" in line for line in summaries))
        self.assertFalse(any("reason=risk_on" in line for line in summaries))

    def test_regime_fetch_error_retries_inside_the_slack_window(self):
        from unittest.mock import patch

        lines = []

        def fetch(_sym, _tf, _limit):
            raise RuntimeError("candles down")

        deps = self._deps(self._lots())
        deps["fetch_daily"] = fetch
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            first = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
            second = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now + 60, deps=deps,
            )
        self.assertEqual(first["reason"], "regime")
        self.assertEqual(second["reason"], "regime")
        summaries = [line for line in lines if "risk_off_exposure summary" in line]
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all("reason=regime " in line for line in summaries))
        self.assertFalse(any("reason=regime_unknown" in line for line in summaries))

    def test_logged_ratio_excludes_the_short(self):
        from unittest.mock import patch

        lots = [
            {
                "symbol": "AAA/USDT",
                "timeframe": "15m",
                "amount": 10.0,
                "average_entry": 100.0,
                "first_buy_at": self.entry,
                "side": "long",
            },
            {
                "symbol": "BBB/USDT",
                "timeframe": "15m",
                "amount": 1000.0,
                "average_entry": 100.0,
                "first_buy_at": self.entry,
                "side": "short",
            },
        ]
        lines = []
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(lots, cash=100_000.0),
            )
        self.assertEqual(out["reason"], "none")
        self.assertEqual(out["trims"], 0)
        summaries = [line for line in lines if "risk_off_exposure summary" in line]
        self.assertEqual(summaries, [
            (
                "risk_off_exposure summary tenant=tenant_a reason=none "
                "invested_ratio=0.0099 cash=100000.00 would_trim=0 unpriced=0"
            ),
        ])
        self.assertFalse(any("would_trim" in line and "BBB/USDT" in line for line in lines))

    def test_log_write_failure_is_swallowed(self):
        from unittest.mock import patch

        small = [{
            "symbol": "AAA/USDT",
            "timeframe": "15m",
            "amount": 1.0,
            "average_entry": 100.0,
            "first_buy_at": self.entry,
            "side": "long",
        }]
        with patch("logger.log", side_effect=RuntimeError("log down")):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=self._deps(small, cash=100_000.0),
            )
        self.assertEqual(out["reason"], "none")
        again = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=self._deps(small, cash=100_000.0),
        )
        self.assertEqual(again["reason"], "already")

    def test_book_loader_failure_is_logged(self):
        from unittest.mock import patch

        deps = self._deps(self._lots())

        def boom():
            raise RuntimeError("book down")

        deps["load_lots"] = boom
        lines = []
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(out["reason"], "book")
        self.assertEqual(lines, [
            (
                "risk_off_exposure summary tenant=tenant_a reason=book "
                "invested_ratio=na cash=na would_trim=0 unpriced=na"
            ),
        ])

    def test_unpriced_long_is_not_reported_as_ratio_zero(self):
        from unittest.mock import patch

        lots = [{
            "symbol": "AAA/USDT",
            "timeframe": "15m",
            "amount": 10.0,
            "average_entry": 100.0,
            "first_buy_at": self.entry,
            "side": "long",
        }]
        deps = self._deps(lots, cash=100_000.0)
        deps["load_prices"] = lambda _symbols: {}
        lines = []
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(out["reason"], "unpriced")
        self.assertEqual(out["trims"], 0)
        self.assertEqual(lines, [
            (
                "risk_off_exposure summary tenant=tenant_a reason=unpriced "
                "invested_ratio=na cash=100000.00 would_trim=0 unpriced=1"
            ),
        ])
        self.assertNotIn("invested_ratio=0.0000", lines[0])
        self.assertNotIn("reason=none", lines[0])

    def test_unpriced_lot_keeps_a_priced_trim_as_shadow(self):
        from unittest.mock import patch

        lots = [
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
                "amount": 10.0,
                "average_entry": 50.0,
                "first_buy_at": self.entry,
                "side": "long",
            },
        ]
        deps = self._deps(lots, cash=1_000.0)
        deps["load_prices"] = lambda _symbols: {"AAA/USDT": 100.0}
        lines = []
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(out["reason"], "shadow")
        self.assertGreaterEqual(out["trims"], 1)
        summaries = [line for line in lines if "risk_off_exposure summary" in line]
        self.assertEqual(len(summaries), 1)
        self.assertIn("reason=shadow", summaries[0])
        self.assertIn("invested_ratio=na", summaries[0])
        self.assertIn("unpriced=1", summaries[0])
        self.assertTrue(any("would_trim" in line and "AAA/USDT" in line for line in lines))
        self.assertFalse(any("would_trim" in line and "BBB/USDT" in line for line in lines))

    def test_unlisted_tenant_is_never_trimmed(self):
        from core.tenant_context import tenant_context

        deps = self._deps(self._lots())
        deps.pop("tenant_id")
        with tenant_context("tenant_b"):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(out["reason"], "tenant")
        self.assertEqual(self.sold, [])
        self.assertEqual(self.fetched, [])

    def test_missing_or_empty_tenants_are_off(self):
        for raw_tenants in ([], None):
            reset_exposure_runtime_state()
            cfg = _runtime_cfg()
            if raw_tenants is None:
                del cfg["risk"]["risk_off_exposure_limit"]["tenants"]
            else:
                cfg["risk"]["risk_off_exposure_limit"]["tenants"] = raw_tenants
            out = maybe_apply_risk_off_exposure_limit(
                cfg, now_ts=self.now, deps=self._deps(self._lots()),
            )
            self.assertEqual(out["reason"], "tenant")
        self.assertEqual(self.sold, [])
        self.assertEqual(self.fetched, [])

    def test_millisecond_candles_still_shadow(self):
        deps = self._deps(self._lots())

        def fetch(sym, tf, limit):
            self.fetched.append((sym, tf, limit))
            return {
                "ts": [ts * 1000 for ts, _c in self.bars],
                "close": [c for _ts, c in self.bars],
            }

        deps["fetch_daily"] = fetch
        out = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=deps,
        )
        self.assertEqual(out["reason"], "shadow")
        self.assertEqual(out["trims"], 1)

    def test_default_places_real_orders_check(self):
        deps = self._deps(self._lots())
        deps.pop("places_real_orders")
        paper = maybe_apply_risk_off_exposure_limit(
            _runtime_cfg(), now_ts=self.now, deps=deps,
        )
        self.assertEqual(paper["reason"], "shadow")
        reset_exposure_runtime_state()
        self.fetched.clear()
        live = _runtime_cfg()
        live["trading_mode"] = "live"
        live["live_confirmed"] = False
        live["live"] = {"execution": "real", "dry_run": False}
        deps_live = self._deps(self._lots())
        deps_live.pop("places_real_orders")
        refused = maybe_apply_risk_off_exposure_limit(
            live, now_ts=self.now, deps=deps_live,
        )
        self.assertEqual(refused["reason"], "real_orders")
        self.assertEqual(self.sold, [])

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

    def test_cycle_calls_the_hook_after_positions_are_known(self):
        import aria_bot
        from unittest.mock import patch

        raw = _runtime_cfg()
        seen = []

        class _Stop(Exception):
            pass

        class _Bot:
            terminal_dashboard_enabled = False
            raw = None

            def refresh(self):
                return None

        bot = _Bot()
        bot.raw = raw

        def _hook(cfg):
            seen.append(cfg)

        with patch("strategies.positions.is_positions_state_unknown", return_value=True), \
             patch("core.operator_notify.notify_operator", lambda *_a, **_k: None), \
             patch.object(aria_bot, "get_bot_config", return_value=bot), \
             patch.object(aria_bot, "log", lambda *_a, **_k: None), \
             patch("risk.risk_off_exposure_runtime.maybe_apply_risk_off_exposure_limit", side_effect=_hook):
            aria_bot._run_tenant_price_cycle(
                0.0, False, analyzer=None, orchestrator=None,
                social_pipeline=None, sandbox=None, trend_engine=None,
            )
        self.assertEqual(seen, [])
        with patch("strategies.positions.is_positions_state_unknown", return_value=False), \
             patch("services.architecture_runtime.ensure_started", lambda *_a, **_k: None), \
             patch.object(aria_bot, "get_bot_config", return_value=bot), \
             patch.object(aria_bot, "get_config", side_effect=_Stop), \
             patch.object(aria_bot, "log", lambda *_a, **_k: None), \
             patch("risk.risk_off_exposure_runtime.maybe_apply_risk_off_exposure_limit", side_effect=_hook):
            with self.assertRaises(_Stop):
                aria_bot._run_tenant_price_cycle(
                    0.0, False, analyzer=None, orchestrator=None,
                    social_pipeline=None, sandbox=None, trend_engine=None,
                )
        self.assertEqual(seen, [raw])

    def test_committed_config_is_b4_and_leaves_the_sensor(self):
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        block = cfg["risk"]["risk_off_exposure_limit"]
        self.assertIs(block["enabled"], True)
        self.assertEqual(block["mode"], "shadow")
        self.assertEqual(block["tenants"], ["default"])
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

    def test_shipped_config_shadows_default_and_henry_does_not_plan(self):
        """KLTB-26: shipped config.json logs would_trim for default and places no order.

        The assertion that ``enabled`` is true and ``tenants`` is ``["default"]``
        replaces the #855 assertion that the block was off. Thresholds stay the
        B4 numbers in the file. Henry is not listed, so the pass returns before
        candles, the book, and any order.
        """
        from datetime import timedelta
        from unittest.mock import patch

        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        block = cfg["risk"]["risk_off_exposure_limit"]
        bar_sec = int(block["regime_bar_sec"])
        sma = int(block["sma_days"])
        hyst_s = float(block["hysteresis_hours"]) * 3600.0
        interval = int(block["eval_interval_sec"])
        hold_s = float(block["min_hold_hours"]) * 3600.0
        cap = float(block["max_exposure_pct"])
        floor = float(cfg["risk"]["min_sell_notional_usdt"])
        start = 1_700_000_000
        closes = [100.0] * (sma - 1) + [50.0]
        bars = [(start + i * bar_sec, close) for i, close in enumerate(closes)]
        last_close = bars[-1][0] + bar_sec
        earliest = int(last_close + hyst_s)
        boundary = (earliest // interval) * interval
        if boundary < earliest:
            boundary += interval
        now = boundary
        cash = floor
        gross = max(cash * cap / (1.0 - cap), floor) * 2.0
        price = 10.0
        entry = (datetime.fromtimestamp(now, tz=timezone.utc) - timedelta(seconds=hold_s + 3600)).isoformat()
        symbol = "AAA/USDT"
        lots = [{
            "symbol": symbol,
            "timeframe": "15m",
            "amount": gross / price,
            "average_entry": price * 2.0,
            "first_buy_at": entry,
            "side": "long",
        }]
        fetched = []
        book_reads = []
        orders = []

        def fetch(sym, tf, limit):
            fetched.append((sym, tf, limit))
            return {"ts": [ts for ts, _c in bars], "close": [c for _ts, c in bars]}

        def load_lots():
            book_reads.append("lots")
            return lots

        def execute_order(*_args, **_kwargs):
            orders.append("order")
            raise AssertionError("order")

        lines = []
        deps = {
            "fetch_daily": fetch,
            "load_lots": load_lots,
            "load_cash": lambda: cash,
            "load_prices": lambda symbols: {name: price for name in symbols},
            "tenant_id": lambda: "default",
        }
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))), \
             patch("services.trading_service.TradingService.execute_order", side_effect=execute_order):
            out = maybe_apply_risk_off_exposure_limit(cfg, now_ts=now, deps=deps)
        self.assertEqual(out["reason"], "shadow")
        self.assertFalse(out["applied"])
        self.assertGreaterEqual(out["trims"], 1)
        self.assertEqual(orders, [])
        self.assertEqual(fetched, [(block["regime_symbol"], block["regime_timeframe"], int(block["regime_lookback_bars"]))])
        trims = [line for line in lines if line.startswith("risk_off_exposure would_trim ")]
        self.assertEqual(len(trims), out["trims"])
        self.assertTrue(all(f"tenant=default symbol={symbol} " in line for line in trims))
        self.assertTrue(all(f"price={price:.8f}" in line for line in trims))
        summaries = [line for line in lines if line.startswith("risk_off_exposure summary ")]
        self.assertEqual(len(summaries), 1)
        self.assertIn("tenant=default", summaries[0])
        self.assertIn("reason=shadow", summaries[0])
        ratio = float(summaries[0].split("invested_ratio=")[1].split()[0])
        self.assertGreater(ratio, cap)

        reset_exposure_runtime_state()
        fetched.clear()
        book_reads.clear()
        lines.clear()
        deps["tenant_id"] = lambda: "henry"
        with patch("logger.log", side_effect=lambda message, level="INFO": lines.append(str(message))), \
             patch("services.trading_service.TradingService.execute_order", side_effect=execute_order):
            skipped = maybe_apply_risk_off_exposure_limit(cfg, now_ts=now, deps=deps)
        self.assertEqual(skipped["reason"], "tenant")
        self.assertEqual(skipped["trims"], 0)
        self.assertEqual(fetched, [])
        self.assertEqual(book_reads, [])
        self.assertEqual(orders, [])
        self.assertFalse(any(line.startswith("risk_off_exposure would_trim ") for line in lines))
        self.assertTrue(any("reason=tenant" in line for line in lines))


class TestPaperLedger(unittest.TestCase):
    """Real isolated paper ledger. The shadow pass reads it and places no sell."""

    def setUp(self):
        import os

        from strategies.positions import reset_all_position_stores_for_tests

        reset_exposure_runtime_state()
        reset_all_position_stores_for_tests()
        self.bars = _off_bars()
        last_close = START + 20 * DAY
        self.now = _boundary_at_or_after(last_close + 24 * 3600)
        # A sell import setdefaults DEMO_LEDGER_BACKEND to mongo. Pin local so
        # the seed and TradingService share the isolated JSON ledger.
        self._prev_backend = os.environ.get("DEMO_LEDGER_BACKEND")
        os.environ["DEMO_LEDGER_BACKEND"] = "local"

    def tearDown(self):
        import os

        from strategies.positions import reset_all_position_stores_for_tests

        reset_all_position_stores_for_tests()
        if self._prev_backend is None:
            os.environ.pop("DEMO_LEDGER_BACKEND", None)
        else:
            os.environ["DEMO_LEDGER_BACKEND"] = self._prev_backend

    def _seed_buy(self, symbol: str, *, amount: float, usdt: float, stamp: str, ram: bool = True) -> None:
        from data_manager import load_orders, resolve_ledger_scope, save_orders
        from services import order_service
        from strategies.positions import update_position

        scope = resolve_ledger_scope()
        doc = load_orders(scope) or {"ledger_scope": scope, "orders": []}
        doc.setdefault("orders", []).append(
            {
                "id": f"k22-{symbol.replace('/', '-')}",
                "status": "filled",
                "side": "buy",
                "symbol": symbol,
                "timeframe": "15m",
                "source": "auto",
                "signal": "BUY",
                "execution": {"price": 10.0, "amount": amount, "usdt": usdt},
                "timestamps": {"filled": stamp, "created": stamp},
            }
        )
        save_orders(doc, scope)
        order_service._ORDERS_READ_CACHE.clear()
        if ram:
            update_position(symbol, "15m", "BUY", 10.0, amount_traded=amount)

    def _filled(self, symbol: str) -> list[dict]:
        from data_manager import load_orders, resolve_ledger_scope
        from services import order_service

        order_service._ORDERS_READ_CACHE.clear()
        doc = load_orders(resolve_ledger_scope()) or {}
        return [
            row
            for row in (doc.get("orders") or [])
            if row.get("symbol") == symbol and str(row.get("status") or "") == "filled"
        ]

    def test_loaders_read_the_filled_buy(self):
        from risk.risk_off_exposure_runtime import _default_book_loaders

        symbol = "AAA/USDT"
        _lots, load_cash, load_prices = _default_book_loaders()
        self.assertEqual(load_prices([]), {})
        baseline = float(load_cash())
        self._seed_buy(symbol, amount=10.0, usdt=100.0, stamp="2023-01-01T00:00:00")
        load_lots, load_cash, load_prices = _default_book_loaders()
        lots = [lot for lot in load_lots() if lot.get("symbol") == symbol]
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0]["side"], "long")
        self.assertAlmostEqual(lots[0]["amount"], 10.0)
        self.assertAlmostEqual(baseline - float(load_cash()), 100.0)
        sells = [row for row in self._filled(symbol) if str(row.get("side") or "").lower() == "sell"]
        self.assertEqual(sells, [])

    def test_shadow_pass_reads_the_ledger_and_places_no_sell(self):
        from unittest.mock import patch

        symbol = "AAA/USDT"
        self._seed_buy(
            symbol, amount=8000.0, usdt=80000.0, stamp="2023-01-01T00:00:00", ram=False,
        )
        before = len(self._filled(symbol))

        def fetch(_sym, _tf, _limit):
            return {"ts": [ts for ts, _c in self.bars], "close": [c for _ts, c in self.bars]}

        lines = []
        deps = {
            "places_real_orders": lambda _cfg: False,
            "fetch_daily": fetch,
            "tenant_id": lambda: "tenant_a",
        }
        with patch(
            "services.trading_service.TradingService.execute_order",
            side_effect=AssertionError("sell"),
        ), patch("price_fetcher.get_prices_batch", return_value={symbol: 10.0}), patch(
            "logger.log", side_effect=lambda message, level="INFO": lines.append(str(message)),
        ):
            out = maybe_apply_risk_off_exposure_limit(
                _runtime_cfg(), now_ts=self.now, deps=deps,
            )
        self.assertEqual(out["reason"], "shadow")
        self.assertFalse(out["applied"])
        self.assertGreaterEqual(out["trims"], 1)
        self.assertTrue(any("would_trim" in line and symbol in line for line in lines))
        self.assertTrue(any("risk_off_exposure summary" in line and "reason=shadow" in line for line in lines))
        sells = [row for row in self._filled(symbol) if str(row.get("side") or "").lower() == "sell"]
        self.assertEqual(sells, [])
        self.assertEqual(len(self._filled(symbol)), before)

    def test_entry_and_replay_clocks_use_ledger_datetime_utc(self):
        import importlib.util
        import os
        import sys
        import time

        from core.time_utils import ledger_datetime_utc
        from risk.risk_off_exposure_runtime import _parse_entry_ts

        naive = "2026-12-22T12:26:16.696334"
        aware = "2026-12-22T12:26:16.696334Z"
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            parsed = ledger_datetime_utc(naive)
            parsed_aware = ledger_datetime_utc(aware)
            self.assertIsNotNone(parsed)
            self.assertIsNotNone(parsed_aware)
            self.assertEqual(_parse_entry_ts(naive), int(parsed.timestamp()))
            self.assertEqual(_parse_entry_ts(aware), int(parsed_aware.timestamp()))
            self.assertEqual(int(parsed_aware.timestamp()) - int(parsed.timestamp()), 3600)
            path = ROOT / "auswertungen" / "default_bt_2026-12-22" / "run_walkforward.py"
            spec = importlib.util.spec_from_file_location("kltb22_walkforward_clock", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            self.assertEqual(module.parse_utc(naive), int(parsed.timestamp()))
            self.assertEqual(module.parse_utc(aware), int(parsed_aware.timestamp()))
            self.assertEqual(module.parse_utc(aware) - module.parse_utc(naive), 3600)
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()


if __name__ == "__main__":
    unittest.main()

