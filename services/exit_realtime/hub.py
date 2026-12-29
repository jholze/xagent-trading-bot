"""Gate public WS hub: trail eval → live SELL via TradingService (staging-first)."""

from __future__ import annotations

import copy
import json
import queue
import ssl
import threading
import time
from collections import deque
from contextlib import nullcontext
from typing import Any, Callable

from logger import log

from services.exit_realtime.config import (
    exit_realtime_config,
    exit_realtime_enabled,
    exit_realtime_mode,
    exit_realtime_sources,
)
from services.exit_realtime.execute import (
    restoring_tenant_cycle_context,
    try_execute_trail_exit,
)
from services.exit_realtime.shadow_eval import (
    evaluate_would_sells,
    from_gate_pair,
    to_gate_pair,
)

WS_URL = "wss://api.gateio.ws/ws/v4/"
CHANNEL = "spot.tickers"
PING_CHANNEL = "spot.ping"

# #710 robustness defaults (exit_realtime config keys of the same name win).
DEFAULT_MAX_TICK_AGE_SEC = 30.0  # stale-price guard: no exit eval on an older tick
DEFAULT_WATCHDOG_INTERVAL_SEC = 5.0
DEFAULT_APP_PING_SEC = 15.0  # Gate app-level spot.ping, on top of the WS ping frame
DEFAULT_SILENT_RECONNECT_SEC = 90.0  # connected but no tick on any pair -> force reconnect
DEFAULT_STALE_RESUBSCRIBE_SEC = 300.0  # open-lot pair without a tick -> resubscribe it
DEFAULT_FORCED_RECONNECT_MIN_GAP_SEC = 300.0  # no reconnect storm on a genuinely quiet stream
DEFAULT_STABLE_CONNECTION_SEC = 60.0  # a connection this long resets the reconnect backoff
DEFAULT_ATR_TTL_SEC = 900.0
DEFAULT_ATR_FETCH_MAX_PER_REFRESH = 10
# Fixed total wall clock for every ATR REST call in one refresh (#797).
ATR_FETCH_WALL_SEC = 3.0


def _cfg_float(cfg: dict, key: str, default: float) -> float:
    try:
        val = float(cfg.get(key, default))
    except (TypeError, ValueError):
        return default
    return val if val == val else default


def book_key(tenant_id: str | None, symbol: str) -> tuple[str, str]:
    """Hub book and per-lot guards are keyed by (tenant, symbol) (#657 R10)."""
    return (str(tenant_id or "").strip(), str(symbol or ""))


def tick_age_seconds(time_ms: Any, now: float | None = None) -> float | None:
    """Age of a Gate ``time_ms`` in seconds. Missing or non-numeric → None.

    Values above 1e10 are unix milliseconds (spot.tickers ``time_ms``).
    """
    if time_ms is None or time_ms == "":
        return None
    try:
        raw = float(time_ms)
    except (TypeError, ValueError):
        return None
    if raw != raw:  # NaN
        return None
    now_s = time.time() if now is None else float(now)
    if abs(raw) > 10_000_000_000:
        return now_s - (raw / 1000.0)
    return now_s - raw


def tick_age_label(time_ms: Any, now: float | None = None) -> str:
    age = tick_age_seconds(time_ms, now)
    if age is None:
        return "missing"
    return f"{age:.3f}"


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def _log_event(event: dict[str, Any], *, live: bool) -> None:
    name = "exit_ws_live" if live else "exit_ws_event"
    try:
        from logger import LOG_DIR
        import os

        path = os.path.join(LOG_DIR, "exit_ws_events.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        pass
    try:
        log(
            f"{name} symbol={event.get('symbol')} src={event.get('source')} "
            f"gain={event.get('gain_pct')} drop={event.get('drop_from_high_pct')} "
            f"executed={event.get('executed')} px={event.get('price')} "
            f":: {str(event.get('rationale') or event.get('message') or '')[:80]}",
            "INFO",
        )
    except Exception:
        pass


class ExitRealtimeHub:
    """Background Gate ticker stream → trail exits + optional gainer board identify.

    - OPEN positions: trail/TTP eval → SELL (unchanged)
    - Watch set (REST-seeded): ticks feed gainer_universe.ws_board (shadow log only)
    """

    def __init__(self, raw_config: dict | None = None) -> None:
        self._raw = raw_config
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._app: Any = None
        self._pos_lock = threading.Lock()
        self._book: dict[str, dict[str, Any]] = {}
        # WS trailing extremes survive update_book. Keyed like the book.
        self._trail_extremes: dict[tuple[str, str], dict[str, float]] = {}
        # Ledger scope last resolved by book refresh / tenant context.
        self._tenant_scopes: dict[str, str] = {}
        self._demo_mode_at_refresh: bool | None = None
        # Immutable lot views for the WS prefilter. Built under
        # _positions_lock, then swapped by reference. The reader never
        # takes that lock and never mutates a published view.
        self._lot_snapshot: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        # Authoritative eval and fires share this lock. The refresh backstop
        # runs on the refresh thread so the WS reader is not held in Mongo.
        self._eval_lock = threading.Lock()
        # Would-fire decisions run here so the WS reader never touches Mongo.
        self._decision_q: list[dict[str, Any]] = []
        self._decision_inflight: set[tuple[str, str]] = set()
        self._decision_cv = threading.Condition()
        self._decision_thread: threading.Thread | None = None
        self._gate_to_symbol: dict[str, str] = {}
        # Identify watch (non-position); unioned into subscribe set
        self._watch_symbols: set[str] = set()
        self._watch_gate: dict[str, str] = {}
        # Permanent correlated-tier proxy watch (independent of gainer-board set)
        self._ct_watch_symbols: set[str] = set()
        self._ct_watch_gate: dict[str, str] = {}
        self._ct_trackers: dict[str, Any] = {}
        self._ct_last_eval: float = 0.0
        self._ct_eval_interval: float = 5.0
        self._ct_flag_ttl: float = 30.0
        self._last_fire: dict[str, float] = {}
        # Action that opened the venue-minimum pause, keyed like that cooldown.
        self._below_min_action: dict[str, str] = {}
        self._last_prices: dict[str, float] = {}
        self._last_bids: dict[str, Any] = {}
        self._connected = False
        self._ws: Any = None
        self._subscribed: set[str] = set()
        self._event_q: deque[dict[str, Any]] = deque(maxlen=200)
        self._gui_clients: list[queue.Queue] = []
        self._gui_lock = threading.Lock()
        self._stats = {
            "ticks": 0,
            "fires": 0,
            "executed": 0,
            "blocked": 0,
            "reconnects": 0,
            "last_tick_at": 0.0,
            "symbols": 0,
            "watch": 0,
            "ct_watch": 0,
            "connected": False,
            "book_tenant_collisions": 0,
            "ws_stop_skip_no_bid": 0,
            "ws_stop_skip_no_base": 0,
            "ws_stop_below_min": 0,
            "ws_stale_tick_skip": 0,
            "watchdog_reconnects": 0,
            "watchdog_resubscribes": 0,
            "app_pings": 0,
            "last_disconnect_sec": 0.0,
        }
        # #710 watchdog state (monotonic clock)
        self._pair_last_tick: dict[str, float] = {}
        self._pair_last_resub: dict[str, float] = {}
        self._last_any_tick: float = 0.0
        self._connected_since: float = 0.0
        self._disconnected_at: float = 0.0
        self._last_app_ping: float = 0.0
        self._watchdog_thread: threading.Thread | None = None
        self._last_forced_reconnect: float = 0.0
        # Smallest (local now - Gate time_ms) seen on this connection: clock
        # skew plus base latency. The stale guard measures age above it, so a
        # host clock that runs ahead of Gate never mutes every tick (fail-open).
        self._tick_lag_min: float | None = None
        self._ws_send_lock = threading.Lock()
        self.sync_correlated_tier_watch()
        self._liq_stream: Any = None
        self._cascade_detector: Any = None
        self._cascade_state: Any = None
        self._init_cascade()

    def stats(self) -> dict[str, Any]:
        out = dict(self._stats)
        out["connected"] = self._connected
        out["gui_clients"] = len(self._gui_clients)
        return out

    def last_prices(self) -> dict[str, float]:
        with self._pos_lock:
            return dict(self._last_prices)

    def book_snapshot(self) -> list[dict[str, Any]]:
        with self._pos_lock:
            rows = []
            for key, row in self._book.items():
                if isinstance(key, tuple) and len(key) > 1:
                    sym = str(row.get("symbol") or key[1])
                else:
                    sym = str(row.get("symbol") or key)
                r = {
                    "symbol": sym,
                    "timeframe": row.get("timeframe"),
                    "tenant_id": row.get("tenant_id"),
                    "average_entry": row.get("average_entry")
                    or (row.get("position") or {}).get("average_entry"),
                    "recent_high": row.get("recent_high")
                    or (row.get("position") or {}).get("recent_high"),
                    "last_price": self._last_prices.get(sym),
                    "strategy_tier": row.get("strategy_tier"),
                    "position": dict(row.get("position") or {}),
                    "strategy_params": dict(row.get("strategy_params") or {}),
                    "atr_pct": row.get("atr_pct"),
                }
                rows.append(r)
            return rows

    def subscribe_gui(self) -> queue.Queue:
        cq: queue.Queue = queue.Queue(maxsize=300)
        with self._gui_lock:
            self._gui_clients.append(cq)
        return cq

    def unsubscribe_gui(self, cq: queue.Queue) -> None:
        with self._gui_lock:
            try:
                self._gui_clients.remove(cq)
            except ValueError:
                pass

    def _broadcast_gui(self, event: dict[str, Any]) -> None:
        self._event_q.appendleft(event)
        with self._gui_lock:
            dead: list[queue.Queue] = []
            for cq in self._gui_clients:
                try:
                    cq.put_nowait(event)
                except queue.Full:
                    try:
                        cq.get_nowait()
                    except Exception:
                        pass
                    try:
                        cq.put_nowait(event)
                    except Exception:
                        dead.append(cq)
            for cq in dead:
                try:
                    self._gui_clients.remove(cq)
                except ValueError:
                    pass

    def update_book(self, positions: list[dict[str, Any]]) -> list[str]:
        book: dict[tuple[str, str], dict[str, Any]] = {}
        gmap: dict[str, str] = {}
        collisions = 0
        for row in positions:
            sym = str(row.get("symbol") or "")
            if not sym:
                continue
            key = book_key(row.get("tenant_id"), sym)
            existing = book.get(key)
            if existing is not None:
                # Same (tenant, symbol) twice (two timeframes). Keep the
                # incumbent. Different tenants never share a key, so
                # book_tenant_collisions stays 0 for them (#657 R10).
                collisions += 1
                log(
                    f"exit_realtime book collision tenant={key[0]} symbol={sym} "
                    f"— keeping incumbent row",
                    "WARNING",
                )
                continue
            book[key] = row
            gmap[to_gate_pair(sym)] = sym
        with self._pos_lock:
            for key, row in book.items():
                self._merge_trail_extremes(key, row)
            self._book = book
            self._gate_to_symbol = gmap
            live_keys = set(book)
            for stale_key in list(self._trail_extremes):
                if stale_key not in live_keys:
                    self._trail_extremes.pop(stale_key, None)
            self._stats["symbols"] = len(book)
            if collisions:
                self._stats["book_tenant_collisions"] = int(
                    self._stats.get("book_tenant_collisions") or 0
                ) + collisions
        self.publish_lot_snapshot()
        self._request_subscribe_sync()
        return sorted(gmap.keys())

    def update_watch_set(self, symbols: list[str]) -> list[str]:
        """REST-seeded identify universe (no exit eval). Empty clears watch."""
        wset: set[str] = set()
        wgate: dict[str, str] = {}
        for raw in symbols or []:
            sym = str(raw or "").strip().upper().replace("-", "/")
            if not sym:
                continue
            if "_" in sym and "/" not in sym:
                a, b = sym.rsplit("_", 1)
                sym = f"{a}/{b}"
            wset.add(sym)
            wgate[to_gate_pair(sym)] = sym
        with self._pos_lock:
            self._watch_symbols = wset
            self._watch_gate = wgate
            self._stats["watch"] = len(wset)
        self._request_subscribe_sync()
        return sorted(wset)

    def sync_correlated_tier_watch(self, raw: dict | None = None) -> list[str]:
        """Permanent proxy-symbol watch, kept separate from gainer-board update_watch_set."""
        if raw is not None:
            self._raw = raw
        try:
            from services.correlated_tier.config import (
                correlated_tier_config,
                correlated_tier_groups,
            )
            from services.correlated_tier.drawdown_tracker import GroupDrawdownTracker

            cfg_raw = self._raw if isinstance(self._raw, dict) else None
            ct = correlated_tier_config(cfg_raw)
            if not ct.get("enabled"):
                with self._pos_lock:
                    self._ct_watch_symbols = set()
                    self._ct_watch_gate = {}
                    self._ct_trackers = {}
                    self._stats["ct_watch"] = 0
                return []

            groups = correlated_tier_groups(cfg_raw)
            trackers: dict[str, Any] = {}
            wset: set[str] = set()
            wgate: dict[str, str] = {}
            with self._pos_lock:
                existing = dict(self._ct_trackers)
            for name, g in groups.items():
                if not isinstance(g, dict) or g.get("enabled") is False:
                    continue
                proxies = [str(s) for s in (g.get("proxy_symbols") or []) if s]
                if not proxies:
                    continue
                old = existing.get(name)
                if old is not None:
                    trackers[name] = old
                else:
                    try:
                        dd = float(g.get("drawdown_pct") or 5.0)
                    except (TypeError, ValueError):
                        dd = 5.0
                    try:
                        win = float(g.get("window_sec") or 600.0)
                    except (TypeError, ValueError):
                        win = 600.0
                    try:
                        mc = int(g.get("min_confirming") or 1)
                    except (TypeError, ValueError):
                        mc = 1
                    trackers[name] = GroupDrawdownTracker(
                        name,
                        proxies,
                        drawdown_pct=dd,
                        window_sec=win,
                        min_confirming=mc,
                    )
                for raw_sym in proxies:
                    sym = str(raw_sym or "").strip().upper().replace("-", "/")
                    if "_" in sym and "/" not in sym:
                        a, b = sym.rsplit("_", 1)
                        sym = f"{a}/{b}"
                    if not sym:
                        continue
                    wset.add(sym)
                    wgate[to_gate_pair(sym)] = sym

            with self._pos_lock:
                self._ct_trackers = trackers
                self._ct_watch_symbols = wset
                self._ct_watch_gate = wgate
                self._ct_eval_interval = float(ct.get("eval_interval_sec") or 5)
                self._ct_flag_ttl = float(ct.get("flag_ttl_sec") or 30)
                self._stats["ct_watch"] = len(wset)
            self._request_subscribe_sync()
            return sorted(wset)
        except Exception as exc:
            log(f"exit_realtime correlated_tier watch: {exc}", "DEBUG")
            return []

    def _desired_gate_pairs(self) -> list[str]:
        with self._pos_lock:
            pairs = (
                set(self._gate_to_symbol.keys())
                | set(self._watch_gate.keys())
                | set(self._ct_watch_gate.keys())
            )
        return sorted(pairs)

    def _request_subscribe_sync(self) -> None:
        """Best-effort subscribe new pairs on live WS (no-op if disconnected)."""
        ws = self._ws
        if ws is None or not self._connected:
            return
        try:
            desired = set(self._desired_gate_pairs())
            new = desired - self._subscribed
            for gp in sorted(new):
                try:
                    ws.send(
                        json.dumps(
                            {
                                "time": int(time.time()),
                                "channel": CHANNEL,
                                "event": "subscribe",
                                "payload": [gp],
                            }
                        )
                    )
                    self._subscribed.add(gp)
                    time.sleep(0.03)
                except Exception as exc:
                    log(f"exit_realtime watch-sub {gp}: {exc}", "DEBUG")
        except Exception as exc:
            log(f"exit_realtime subscribe sync: {exc}", "DEBUG")

    def _init_cascade(self) -> None:
        try:
            from services.exit_realtime.cascade_detector import CascadeDetector
            from services.exit_realtime.cascade_state import CascadeState
            from services.exit_realtime.config import cascade_config

            cc = cascade_config(self._raw if isinstance(self._raw, dict) else None)
            self._cascade_detector = CascadeDetector(cc)
            self._cascade_state = CascadeState(
                cooldown_sec=float(cc.get("cooldown_sec") or 600)
            )
        except Exception as exc:
            log(f"exit_realtime cascade init: {exc}", "DEBUG")
            self._cascade_detector = None
            self._cascade_state = None

    def on_liq_batch(self, payload: Any, *, now_ms: int | None = None) -> dict[str, Any]:
        """Ingest a public_liquidates batch (live WS or synthetic fixture)."""
        from services.exit_realtime.config import cascade_config
        from services.exit_realtime.execute import (
            execute_cascade_exit,
            execute_cascade_exit_batch,
        )
        from services.exit_realtime.liq_stream import parse_liq_batch

        cc = cascade_config(self._raw if isinstance(self._raw, dict) else None)
        out: dict[str, Any] = {"ingested": 0, "fires": []}
        if not cc.get("enabled"):
            return out
        if self._cascade_detector is None or self._cascade_state is None:
            self._init_cascade()
        if self._cascade_detector is None or self._cascade_state is None:
            return out
        events = parse_liq_batch(payload, quanto_btc=cc.get("quanto_btc") or 0.0001)
        if events:
            self._cascade_detector.ingest(events)
            out["ingested"] = len(events)
        ts = int(now_ms if now_ms is not None else time.time() * 1000)
        if events and now_ms is None:
            ts = max(ts, max(ev.ts_ms for ev in events))
        snaps = self._cascade_detector.evaluate(ts)
        now_mono = time.monotonic()
        for side, snap in snaps.items():
            want = self._cascade_state.should_execute(
                side, is_fire=bool(snap.fire), now_mono=now_mono
            )
            if snap.fire:
                out["fires"].append(
                    {
                        "side": side,
                        "window_usd": str(snap.window_usd),
                        "ratio": snap.ratio,
                        "want_execute": want,
                    }
                )
            if not want:
                continue
            if not cc.get("fire_enabled"):
                log(
                    f"liq_cascade fire side={side} fire_enabled=false "
                    f"window_usd={snap.window_usd} ratio={snap.ratio:.3g}",
                    "INFO",
                )
                continue
            exit_kwargs = {
                "side": side,
                "prices": self.last_prices(),
                "raw_config": self._raw if isinstance(self._raw, dict) else None,
                "fire_enabled": True,
                "now_mono": now_mono,
                "state": self._cascade_state,
            }
            if cc.get("batch_enabled"):
                result = execute_cascade_exit_batch(**exit_kwargs)
            else:
                result = execute_cascade_exit(**exit_kwargs)
            out.setdefault("exits", []).append(result)
        return out

    def _start_liq_cascade(self) -> None:
        from services.exit_realtime.config import cascade_config
        from services.exit_realtime.liq_stream import LiqStream

        cc = cascade_config(self._raw if isinstance(self._raw, dict) else None)
        if not cc.get("enabled"):
            return
        if self._liq_stream is not None:
            return
        self._liq_stream = LiqStream(
            stop_event=self._stop,
            config=cc,
            on_batch=self.on_liq_batch,
            ssl_context_factory=_ssl_context,
        )
        self._liq_stream.start()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="exit-realtime-ws", daemon=True
        )
        self._thread.start()
        self._start_decision_worker()
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop, name="exit-realtime-watchdog", daemon=True
            )
            self._watchdog_thread.start()
        self._start_liq_cascade()
        mode = exit_realtime_mode(self._raw)
        log(f"exit_realtime hub started mode={mode}", "INFO")

    def stop(self) -> None:
        self._stop.set()
        with self._decision_cv:
            self._decision_cv.notify_all()
        app = self._app
        if app is not None:
            try:
                app.keep_running = False
            except Exception:
                pass
            try:
                app.close()
            except Exception:
                pass
        ws = self._ws
        if ws is not None and ws is not app:
            try:
                ws.close()
            except Exception:
                pass
        liq = self._liq_stream
        self._liq_stream = None
        if liq is not None:
            try:
                liq.stop()
            except Exception:
                pass

    def _debounce_ok(
        self,
        symbol: str,
        source: str,
        cooldown_sec: float,
        tenant_id: str | None = None,
    ) -> bool:
        key = f"{str(tenant_id or '').strip()}|{symbol}|{source}"
        now = time.monotonic()
        # A missing stamp is "never fired". Defaulting to 0 treats process start
        # (monotonic 0) as a fire, so the first stop is swallowed for the whole
        # cooldown after boot.
        last = self._last_fire.get(key)
        if last is not None and now - last < cooldown_sec:
            return False
        self._last_fire[key] = now
        return True

    def _cooldown_active(
        self,
        symbol: str,
        source: str,
        cooldown_sec: float,
        tenant_id: str | None = None,
    ) -> bool:
        """True when a prior ``_debounce_ok`` for this key is still inside the window.

        Does not record a new timestamp, so a suppressed retry stays silent.
        """
        key = f"{str(tenant_id or '').strip()}|{symbol}|{source}"
        last = self._last_fire.get(key, 0.0)
        if last <= 0:
            return False
        return (time.monotonic() - last) < cooldown_sec

    def on_ticker(
        self,
        gate_pair: str,
        price: float,
        *,
        pct_24h: float | None = None,
        quote_volume: float | None = None,
        highest_bid: Any = None,
        time_ms: Any = None,
    ) -> None:
        if price <= 0:
            return
        self._stats["ticks"] += 1
        self._stats["last_tick_at"] = time.time()
        mono = time.monotonic()
        # #710 review: only a tick that passes the stale guard proves the stream
        # is alive. A stream that keeps delivering late frames must not keep the
        # watchdog quiet while every WS stop on it is skipped as stale.
        _max_age = _cfg_float(exit_realtime_config(self._raw), "max_tick_age_sec", DEFAULT_MAX_TICK_AGE_SEC)
        _age = self.stale_tick_age(time_ms)
        if not (_max_age > 0 and _age is not None and _age > _max_age):
            self._last_any_tick = mono
            self._pair_last_tick[gate_pair] = mono
        with self._pos_lock:
            sym = (
                self._gate_to_symbol.get(gate_pair)
                or self._watch_gate.get(gate_pair)
                or self._ct_watch_gate.get(gate_pair)
                or from_gate_pair(gate_pair)
            )
            self._last_prices[sym] = float(price)
            if highest_bid is not None:
                self._last_bids[sym] = highest_bid
            in_watch = sym in self._watch_symbols or gate_pair in self._watch_gate
            in_ct = sym in self._ct_watch_symbols or gate_pair in self._ct_watch_gate
            snapshots: list[dict[str, Any]] = []
            for key, row in self._book.items():
                row_sym = str(row.get("symbol") or "")
                key_sym = key[1] if isinstance(key, tuple) and len(key) > 1 else ""
                if row_sym != sym and key_sym != sym:
                    continue
                rh = float(row.get("recent_high") or 0)
                if price > rh:
                    row["recent_high"] = price
                    pos0 = row.get("position")
                    if isinstance(pos0, dict):
                        pos0["recent_high"] = price
                    self._note_trail_extreme(key, recent_high=price)
                pos_low = row.get("position") if isinstance(row.get("position"), dict) else {}
                try:
                    rl = float((pos_low or {}).get("recent_low") or row.get("recent_low") or 0)
                except (TypeError, ValueError):
                    rl = 0.0
                if price > 0 and (rl <= 0 or price < rl):
                    row["recent_low"] = price
                    if isinstance(pos_low, dict):
                        pos_low["recent_low"] = price
                    self._note_trail_extreme(key, recent_low=price)
                snap = {
                    "symbol": row.get("symbol") or sym,
                    "timeframe": row.get("timeframe"),
                    "tenant_id": row.get("tenant_id"),
                    "strategy_params": dict(row.get("strategy_params") or {}),
                    "atr_pct": row.get("atr_pct"),
                    "position": dict(row.get("position") or {}),
                    "recent_high": row.get("recent_high"),
                }
                pos = snap["position"]
                if snap.get("recent_high"):
                    pos["recent_high"] = snap["recent_high"]
                if row.get("recent_low"):
                    pos["recent_low"] = row["recent_low"]
                if not pos.get("average_entry") and row.get("average_entry"):
                    pos["average_entry"] = row["average_entry"]
                snapshots.append(snap)

        # Identify board (watch or any tick we track) — never places orders
        if in_watch or not snapshots:
            try:
                from services.gainer_universe.ws_board import (
                    get_ws_board,
                    ws_board_enabled,
                )

                if ws_board_enabled(self._raw if isinstance(self._raw, dict) else None):
                    get_ws_board().on_tick(
                        sym,
                        last=float(price),
                        pct_24h=pct_24h,
                        quote_volume=quote_volume,
                    )
                    get_ws_board().maybe_log_board(
                        self._raw if isinstance(self._raw, dict) else None
                    )
            except Exception:
                pass

        # Correlated-tier drawdown: feed proxy ticks (parallel to gainer watch)
        if in_ct:
            try:
                self._on_correlated_tier_tick(sym, price)
            except Exception:
                pass

        # No open position → identify-only path done
        if not snapshots:
            return

        # GUI tick stream (UI further samples feed lines)
        self._broadcast_gui(
            {
                "type": "tick",
                "stage": "tick_in",
                "symbol": sym,
                "last": price,
                "delta_pct": 0,
            }
        )

        for snapshot in snapshots:
            self._eval_row(
                sym,
                price,
                snapshot,
                highest_bid=highest_bid,
                time_ms=time_ms,
            )

    def _drop_book_row(self, symbol: str, tenant_id: str | None) -> None:
        key = book_key(tenant_id, symbol)
        with self._pos_lock:
            self._book.pop(key, None)
            still = False
            for other, row in self._book.items():
                row_sym = str(row.get("symbol") or "")
                key_sym = other[1] if isinstance(other, tuple) and len(other) > 1 else ""
                if row_sym == symbol or key_sym == symbol:
                    still = True
                    break
            if not still:
                self._gate_to_symbol.pop(to_gate_pair(symbol), None)
            self._stats["symbols"] = len(self._book)
            if key not in self._book:
                self._trail_extremes.pop(key, None)

    def _note_trail_extreme(
        self,
        key: tuple[str, str],
        *,
        recent_high: float | None = None,
        recent_low: float | None = None,
    ) -> None:
        slot = self._trail_extremes.setdefault(key, {})
        if recent_high is not None and recent_high > 0:
            prev = float(slot.get("recent_high") or 0)
            slot["recent_high"] = max(prev, float(recent_high))
        if recent_low is not None and recent_low > 0:
            prev = float(slot.get("recent_low") or 0)
            slot["recent_low"] = float(recent_low) if prev <= 0 else min(prev, float(recent_low))

    def _merge_trail_extremes(self, key: tuple[str, str], row: dict[str, Any]) -> None:
        """Keep the WS high/low when a book refresh reloads an older ledger lot."""
        held = self._trail_extremes.get(key) or {}
        pos = row.get("position") if isinstance(row.get("position"), dict) else None
        try:
            row_high = float(row.get("recent_high") or (pos or {}).get("recent_high") or 0)
        except (TypeError, ValueError):
            row_high = 0.0
        try:
            row_low = float(row.get("recent_low") or (pos or {}).get("recent_low") or 0)
        except (TypeError, ValueError):
            row_low = 0.0
        high = max(row_high, float(held.get("recent_high") or 0))
        lows = [v for v in (row_low, float(held.get("recent_low") or 0)) if v > 0]
        low = min(lows) if lows else 0.0
        if high > 0:
            row["recent_high"] = high
            if isinstance(pos, dict):
                pos["recent_high"] = high
            self._note_trail_extreme(key, recent_high=high)
        if low > 0:
            row["recent_low"] = low
            if isinstance(pos, dict):
                pos["recent_low"] = low
            self._note_trail_extreme(key, recent_low=low)

    def remember_tenant_scope(self, tenant_id: str, scope: str) -> None:
        tid = str(tenant_id or "").strip()
        sc = str(scope or "").strip()
        if tid and sc:
            self._tenant_scopes[tid] = sc
        try:
            from data_manager import is_demo_mode

            self._demo_mode_at_refresh = bool(is_demo_mode())
        except Exception as exc:
            log(f"exit_realtime demo flag cache: {exc}", "WARNING")

    def _active_ledger_scope(self, tenant_id: str) -> str | None:
        """Active ledger scope for RAM reads. None means unknown: do not guess.

        Same resolution as staging tenant_cycle_context: demo mode uses the
        runtime scope; otherwise a satellite uses the scope recorded when the
        book was refreshed. A missing satellite scope is unknown.
        """
        from core.tenant_context import DEFAULT_TENANT
        from core.tenant_routing import _effective_ledger_scope
        from data_manager import is_demo_mode

        tid = str(tenant_id or "").strip() or DEFAULT_TENANT
        # Demo mode and the default tenant resolve in memory. A remembered
        # satellite scope is used only when the current scope needs Mongo.
        if tid == DEFAULT_TENANT or is_demo_mode():
            scope = str(_effective_ledger_scope(None) or "").strip()
            return scope or None
        cached = str(self._tenant_scopes.get(tid) or "").strip()
        if cached:
            return cached
        return None

    def publish_lot_snapshot(self) -> None:
        """Deep-copy every tenant store under the lock and swap the view.

        The refresh thread and the decision worker call this. The WebSocket
        reader only reads the published reference.
        """
        from strategies import positions as pm

        views: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        with pm._positions_lock:
            views[("default", "")] = {
                str(key): copy.deepcopy(lot)
                for key, lot in pm.positions.items()
                if isinstance(lot, dict)
            }
            for store_key, store in pm._position_stores.items():
                if not isinstance(store, dict):
                    continue
                tid = str(store_key[0] or "")
                scope = str(store_key[1] or "")
                views[(tid, scope)] = {
                    str(key): copy.deepcopy(lot)
                    for key, lot in store.items()
                    if isinstance(lot, dict)
                }
        self._lot_snapshot = views

    def _ram_lot(
        self,
        tenant_id: str | None,
        symbol: str,
        timeframe: str,
    ) -> dict[str, Any] | None:
        """Read the published lot view for this tenant's active ledger scope.

        Never takes ``_positions_lock``. Never returns a leftover store from
        another scope. No Mongo and no store activate. None means the
        active-scope key is absent from the latest published snapshot.
        """
        try:
            from core.tenant_context import DEFAULT_TENANT
            from strategies.positions import get_key

            tid = str(tenant_id or "").strip() or DEFAULT_TENANT
            pos_key = get_key(symbol, timeframe)
            scope = self._active_ledger_scope(tid)
            if not scope:
                return None
            views = self._lot_snapshot
            if tid == DEFAULT_TENANT:
                store = views.get(("default", ""))
            else:
                store = views.get((tid, scope))
            if not isinstance(store, dict):
                return None
            lot = store.get(pos_key)
            return copy.deepcopy(lot) if isinstance(lot, dict) else None
        except Exception as exc:
            log(f"exit_realtime RAM lot read {symbol}: {exc}", "WARNING")
            return None

    def _ram_lot_via_tenant_context(
        self,
        tenant_id: str,
        symbol: str,
        timeframe: str,
    ) -> dict[str, Any] | None:
        """Authoritative RAM read when the active scope is unknown."""
        try:
            from core.tenant_context import resolve_tenant_scope
            from strategies.positions import get_position, has_position_amount

            with self._row_tenant_context(tenant_id):
                self.remember_tenant_scope(tenant_id, resolve_tenant_scope())
                lot = get_position(symbol, timeframe)
                if isinstance(lot, dict) and (
                    has_position_amount(lot) or float(lot.get("average_entry") or 0) > 0
                ):
                    return dict(lot)
                return None
        except Exception as exc:
            log(
                f"exit_realtime tenant-context RAM read {symbol} tenant={tenant_id}: {exc}",
                "WARNING",
            )
            return None

    def _overlay_ram_lot(
        self,
        snapshot_pos: dict[str, Any],
        ram: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Prefer live RAM exit fields; keep the more extreme WS trail prices."""
        if not isinstance(ram, dict):
            return dict(snapshot_pos)
        out = dict(ram)
        try:
            snap_high = float(snapshot_pos.get("recent_high") or 0)
        except (TypeError, ValueError):
            snap_high = 0.0
        try:
            ram_high = float(out.get("recent_high") or 0)
        except (TypeError, ValueError):
            ram_high = 0.0
        high = max(snap_high, ram_high)
        if high > 0:
            out["recent_high"] = high
        lows = []
        for raw in (snapshot_pos.get("recent_low"), out.get("recent_low")):
            try:
                val = float(raw or 0)
            except (TypeError, ValueError):
                val = 0.0
            if val > 0:
                lows.append(val)
        if lows:
            out["recent_low"] = min(lows)
        return out

    def _row_tenant_context(self, row_tenant: str | None):
        """Tenant cycle context only when a row names a tenant."""
        if row_tenant:
            return restoring_tenant_cycle_context(row_tenant)
        return nullcontext()

    def _skip_stale_tick(
        self,
        sym: str,
        price: float,
        snapshot: dict[str, Any],
        *,
        row_tenant: str | None,
        time_ms: Any = None,
    ) -> bool:
        """#710 stale-price guard. True when this tick must not be evaluated.

        Runs without tenant context and without Mongo: the check uses the
        hub clock and the cached snapshot only.
        """
        cfg = exit_realtime_config(self._raw)
        cooldown = float(
            cfg.get("live_cooldown_sec")
            or cfg.get("shadow_cooldown_sec")
            or 15
            or 15
        )
        # Never decide an exit on a tick older than max_tick_age_sec
        # (backlog after a reconnect, a stuck stream). A tick without a
        # usable time stays allowed: the cycle path is the backstop.
        max_age = _cfg_float(cfg, "max_tick_age_sec", DEFAULT_MAX_TICK_AGE_SEC)
        age = self.stale_tick_age(time_ms)
        if not (max_age > 0 and age is not None and age > max_age):
            return False
        # #826: no fill at a stale tick price for any lot, sandbox-tagged
        # shorts included. Their unpriced cover is left to the cycle
        # backstop (last-good quote capped by stale_price_max_age_sec).
        if self._stale_tick_reaches_tagged_short(sym, snapshot):
            self._stats["stale_tagged_short_deferred"] = (
                int(self._stats.get("stale_tagged_short_deferred") or 0) + 1
            )
        self._stats["ws_stale_tick_skip"] = int(self._stats.get("ws_stale_tick_skip") or 0) + 1
        if self._debounce_ok(sym, "ws_stale_tick_skip", cooldown, tenant_id=row_tenant):
            log(
                f"ws_stale_tick_skip symbol={sym} tenant={row_tenant or ''} "
                f"last={price} tick_age={age:.1f}s max={max_age:g}s",
                "WARNING",
            )
        return True

    def _cached_lot_blocks_auto_sell(self, pos: dict[str, Any]) -> bool:
        """Lock check on the cached book row. Fail-closed on errors."""
        try:
            from strategies.position_lock import auto_sell_blocked

            locked, _ = auto_sell_blocked(pos, "exit_ws")
            return bool(locked)
        except Exception as exc:
            log(f"exit_realtime cached lock check fail-closed: {exc}", "WARNING")
            return True

    def _fresh_lot_for_exit(
        self,
        sym: str,
        tf: str,
        snapshot: dict[str, Any],
        *,
        action: str = "",
        exit_source: str = "",
        price: float = 0.0,
        strategy_params: dict | None = None,
    ) -> dict[str, Any] | None:
        """Re-read lock and position in tenant context right before a fire.

        Returns the live lot when the exit may proceed. None means skip:
        locked, closed, or the re-check itself failed (fail-closed).
        """
        try:
            from strategies.position_lock import attach_lock_from_ledger, auto_sell_blocked
            from strategies.positions import (
                get_position,
                has_position_amount,
                is_below_venue_minimum,
                is_open_position,
            )

            live = get_position(sym, tf) or {}
            snap = dict(snapshot.get("position") or {})
            # RAM can be empty in tests that only seed the hub book. A closed
            # lot is amount 0 in RAM after the ledger sync; try_execute still
            # refuses that fill. Prefer the live lot when it has size.
            candidate = dict(live) if has_position_amount(live) else snap
            candidate = attach_lock_from_ledger(candidate, sym, tf) or candidate
            locked, _ = auto_sell_blocked(candidate, "exit_ws")
            if locked:
                return None
            if has_position_amount(live) and not is_open_position(live):
                if (
                    isinstance(live, dict)
                    and is_below_venue_minimum(live)
                    and str(action or "") == "SELL_STOP_FULL"
                    and str(exit_source or "") == "stop_loss"
                ):
                    from strategies.dca import confirmed_full_long_hard_stop

                    if confirmed_full_long_hard_stop(
                        action=str(action or ""),
                        exit_source=str(exit_source or ""),
                        source="exit_ws",
                        price=float(price or 0),
                        position=live,
                        strategy_params=strategy_params,
                    ):
                        return candidate
                return None
            if not has_position_amount(candidate):
                return None
            return candidate
        except Exception as exc:
            log(f"exit_realtime fire-time lot re-check fail-closed: {exc}", "WARNING")
            return None

    def _remember_book_recent_low(
        self,
        sym: str,
        tenant_id: str | None,
        timeframe: str,
        price: float,
    ) -> None:
        """Keep a short lot's recent_low on the cached book between refreshes."""
        key = book_key(tenant_id, sym)
        with self._pos_lock:
            row = self._book.get(key)
            if not isinstance(row, dict):
                return
            pos = row.get("position")
            if isinstance(pos, dict):
                pos["recent_low"] = price
            row["recent_low"] = price

    def _scope_needs_authoritative(self, tenant_id: str | None) -> bool:
        try:
            from data_manager import is_demo_mode

            demo_now = bool(is_demo_mode())
        except Exception as exc:
            log(f"exit_realtime demo flag read: {exc}", "WARNING")
            return True
        if self._demo_mode_at_refresh is not None and demo_now != self._demo_mode_at_refresh:
            return True
        tid = str(tenant_id or "").strip()
        if not tid:
            return False
        current = self._active_ledger_scope(tid)
        if current is None:
            return True
        cached = str(self._tenant_scopes.get(tid) or "").strip()
        if cached and cached != current:
            return True
        return False

    def _ram_prefilter_non_firing(
        self,
        sym: str,
        price: float,
        snapshot: dict[str, Any],
        *,
        row_tenant: str | None,
        highest_bid: Any = None,
    ) -> bool:
        """True only when RAM says this fresh tick cannot exit.

        A would-fire, unknown scope, demo/scope mismatch, or refresh backstop
        returns False so the caller runs the staging decision.
        """
        if self._scope_needs_authoritative(row_tenant):
            return False
        # The refresh backstop runs on the refresh thread. Doing that Mongo
        # reload here stalls the WS reader until queued frames are older
        # than max_tick_age_sec.
        tf = str(snapshot.get("timeframe") or "1h")
        ram = self._ram_lot(row_tenant, sym, tf)
        snap = dict(snapshot.get("position") or {})
        try:
            from strategies.positions import has_position_amount

            book_held = has_position_amount(snap) or float(snap.get("average_entry") or 0) > 0
            ram_held = isinstance(ram, dict) and has_position_amount(ram)
            # Book says held, RAM missing or empty: unknown, not flat. Evaluate
            # the book snapshot. A non-firing snapshot stays off Mongo. A
            # would-fire snapshot goes to the authoritative worker.
            if book_held and not ram_held:
                ram = None
            elif isinstance(ram, dict) and not has_position_amount(ram):
                if float(ram.get("average_entry") or 0) > 0 and not book_held:
                    return True
                ram = None
        except Exception as exc:
            log(f"exit_realtime RAM prefilter {sym}: {exc}", "WARNING")
            return False
        lot = self._overlay_ram_lot(snap, ram if isinstance(ram, dict) else None)
        if ram is None and not snap:
            return False
        if self._cached_lot_blocks_auto_sell(lot):
            return True
        try:
            from strategies.short_math import is_short as _lot_is_short

            short_lot = bool(_lot_is_short(lot))
        except Exception as exc:
            log(f"exit_realtime RAM prefilter side {sym}: {exc}", "WARNING")
            return False
        if short_lot:
            return not self._ram_short_would_cover(sym, price, lot)
        cfg = exit_realtime_config(self._raw)
        sources = exit_realtime_sources(self._raw)
        atr = float(snapshot.get("atr_pct") or cfg.get("default_atr_pct", 3.0) or 3.0)
        params = dict(snapshot.get("strategy_params") or {})
        events = evaluate_would_sells(
            symbol=sym,
            timeframe=tf,
            price=price,
            position=lot,
            strategy_params=params,
            sources=sources,
            atr_pct=atr,
            bid=highest_bid,
            stop_position=lot,
        )
        for ev in events:
            if ev.get("skip") or ev.get("error") or ev.get("action"):
                return False
        return True

    def _ram_short_would_cover(self, sym: str, price: float, lot: dict[str, Any]) -> bool:
        try:
            from datetime import datetime, timezone

            from strategies.climax_fade import (
                climax_cover_decision,
                climax_fade_config,
                is_climax_lot,
            )

            if is_climax_lot(lot):
                cfg = climax_fade_config(self._raw if isinstance(self._raw, dict) else None)
                hit = climax_cover_decision(
                    lot,
                    closed_4h_close=None,
                    mark=price,
                    now=datetime.now(timezone.utc),
                    cfg=cfg,
                    ws_tick=True,
                )
                return bool(hit)
            from strategies.short_cover import evaluate_short_cover
            from strategies.short_cover_wiring import sandbox_cover_inputs

            cover_raw = self._raw if isinstance(self._raw, dict) else None
            hit = evaluate_short_cover(
                lot,
                price,
                symbol=sym,
                config_raw=cover_raw,
                **sandbox_cover_inputs(lot, cover_raw),
            )
            return bool(hit)
        except Exception as exc:
            log(f"exit_realtime RAM short prefilter {sym}: {exc}", "WARNING")
            return True

    def _eval_row(
        self,
        sym: str,
        price: float,
        snapshot: dict[str, Any],
        *,
        highest_bid: Any = None,
        time_ms: Any = None,
    ) -> None:
        row_tenant = str(snapshot.get("tenant_id") or "").strip() or None
        # Stale ticks never enter tenant context or Mongo. RAM may only
        # decide that a fresh tick is clearly non-firing. Any would-fire,
        # scope mismatch, or refresh backstop uses the staging decision
        # under tenant context.
        if self._skip_stale_tick(
            sym, price, snapshot, row_tenant=row_tenant, time_ms=time_ms
        ):
            return
        if self._ram_prefilter_non_firing(
            sym, price, snapshot, row_tenant=row_tenant, highest_bid=highest_bid
        ):
            return
        self._enqueue_authoritative(
            sym,
            price,
            snapshot,
            row_tenant=row_tenant,
            highest_bid=highest_bid,
            time_ms=time_ms,
        )

    def _start_decision_worker(self) -> None:
        if self._decision_thread is not None and self._decision_thread.is_alive():
            return
        self._decision_thread = threading.Thread(
            target=self._decision_loop, name="exit-realtime-decide", daemon=True
        )
        self._decision_thread.start()

    def _decision_key(self, tenant_id: str | None, symbol: str) -> tuple[str, str]:
        return (str(tenant_id or "").strip(), str(symbol or ""))

    def _enqueue_authoritative(
        self,
        sym: str,
        price: float,
        snapshot: dict[str, Any],
        *,
        row_tenant: str | None,
        highest_bid: Any = None,
        time_ms: Any = None,
    ) -> None:
        key = self._decision_key(row_tenant, sym)
        item = {
            "sym": sym,
            "price": price,
            "snapshot": snapshot,
            "row_tenant": row_tenant,
            "highest_bid": highest_bid,
            "time_ms": time_ms,
            "key": key,
        }
        worker = self._decision_thread
        if worker is None or not worker.is_alive():
            # Unit tests call on_ticker without hub.start(). Keep that path
            # synchronous. A started hub never decides on the WS thread.
            self._run_authoritative(item)
            return
        with self._decision_cv:
            if key in self._decision_inflight:
                return
            self._decision_inflight.add(key)
            self._decision_q.append(item)
            self._decision_cv.notify()

    def _decision_loop(self) -> None:
        while not self._stop.is_set():
            with self._decision_cv:
                while not self._decision_q and not self._stop.is_set():
                    self._decision_cv.wait(timeout=0.5)
                if self._stop.is_set():
                    return
                item = self._decision_q.pop(0)
            try:
                self._run_authoritative(item)
            except Exception as exc:
                log(f"exit_realtime decision worker: {exc}", "WARNING")
            finally:
                with self._decision_cv:
                    self._decision_inflight.discard(item["key"])

    def _run_authoritative(self, item: dict[str, Any]) -> None:
        time_ms = item.get("time_ms")
        if time_ms is not None and self._skip_stale_tick(
            item["sym"],
            float(item["price"]),
            item["snapshot"],
            row_tenant=item.get("row_tenant"),
            time_ms=time_ms,
        ):
            return
        try:
            with self._eval_lock:
                with self._row_tenant_context(item.get("row_tenant")):
                    self._eval_row_in_context(
                        item["sym"],
                        float(item["price"]),
                        item["snapshot"],
                        row_tenant=item.get("row_tenant"),
                        highest_bid=item.get("highest_bid"),
                        time_ms=time_ms,
                        stale_already_checked=True,
                    )
        finally:
            # Local exit writes must reach the prefilter before the next tick.
            self.publish_lot_snapshot()

    def run_refresh_backstop(self) -> None:
        """Authoritative eval for each held symbol, off the WS reader thread.

        A RAM prefilter can hide an exit for at most one refresh interval.
        This pass uses the last fresh tick price and the staging decision
        under tenant context. It does not run on the socket thread, so a
        ledger reload cannot age the next Gate frame past max_tick_age_sec.
        """
        cfg = exit_realtime_config(self._raw)
        max_age = _cfg_float(cfg, "max_tick_age_sec", DEFAULT_MAX_TICK_AGE_SEC)
        now_m = time.monotonic()
        with self._pos_lock:
            rows = [dict(row) for row in self._book.values()]
            prices = dict(self._last_prices)
            bids = dict(self._last_bids)
            pair_ticks = dict(self._pair_last_tick)
        for row in rows:
            sym = str(row.get("symbol") or "")
            if not sym:
                continue
            price = float(prices.get(sym) or 0)
            if price <= 0:
                continue
            pair = to_gate_pair(sym)
            last_tick = pair_ticks.get(pair)
            if last_tick is None:
                continue
            if max_age > 0 and (now_m - last_tick) > max_age:
                continue
            snapshot = {
                "symbol": sym,
                "timeframe": row.get("timeframe"),
                "tenant_id": row.get("tenant_id"),
                "strategy_params": dict(row.get("strategy_params") or {}),
                "atr_pct": row.get("atr_pct"),
                "position": dict(row.get("position") or {}),
                "recent_high": row.get("recent_high"),
            }
            pos = snapshot["position"]
            if snapshot.get("recent_high"):
                pos["recent_high"] = snapshot["recent_high"]
            if row.get("recent_low"):
                pos["recent_low"] = row["recent_low"]
            row_tenant = str(row.get("tenant_id") or "").strip() or None
            try:
                self._enqueue_authoritative(
                    sym,
                    price,
                    snapshot,
                    row_tenant=row_tenant,
                    highest_bid=bids.get(sym, price),
                    time_ms=None,
                )
            except Exception as exc:
                log(
                    f"exit_realtime refresh backstop {sym} tenant={row_tenant or ''}: {exc}",
                    "WARNING",
                )

    def _eval_row_in_context(
        self,
        sym: str,
        price: float,
        snapshot: dict[str, Any],
        *,
        row_tenant: str | None,
        highest_bid: Any = None,
        time_ms: Any = None,
        stale_already_checked: bool = False,
    ) -> None:
        cfg = exit_realtime_config(self._raw)
        mode = exit_realtime_mode(self._raw)
        sources = exit_realtime_sources(self._raw)
        cooldown = float(
            cfg.get("live_cooldown_sec")
            or cfg.get("shadow_cooldown_sec")
            or 15
            or 15
        )
        if not stale_already_checked and self._skip_stale_tick(
            sym, price, snapshot, row_tenant=row_tenant, time_ms=time_ms
        ):
            return
        atr = float(snapshot.get("atr_pct") or cfg.get("default_atr_pct", 3.0) or 3.0)
        params = dict(snapshot.get("strategy_params") or {})
        tf = str(snapshot.get("timeframe") or "1h")
        pos = dict(snapshot.get("position") or {})
        row_tenant = str(snapshot.get("tenant_id") or "").strip() or None

        # Authoritative staging decision: live lot + ledger lock, inside
        # the tenant context opened by _eval_row. Direct test callers that
        # skip _eval_row still get this path.
        try:
            from strategies.position_lock import attach_lock_from_ledger, auto_sell_blocked
            from strategies.positions import get_position, has_position_amount, load_positions

            live_pos = get_position(sym, tf)
            book_held = has_position_amount(pos) or float(pos.get("average_entry") or 0) > 0
            if book_held and (not isinstance(live_pos, dict) or not has_position_amount(live_pos)):
                load_positions()
                live_pos = get_position(sym, tf)
            live_pos = live_pos or pos
            live_pos = attach_lock_from_ledger(live_pos, sym, tf) or live_pos
            locked, _ = auto_sell_blocked(live_pos, "exit_ws")
            if locked:
                return
        except Exception as exc:
            log(f"exit_realtime authoritative lock check fail-closed {sym}: {exc}", "WARNING")
            return
        live_for_side = dict(live_pos)
        # Trail eval stays on the book snapshot, as staging did. Hard-stop
        # and short cover read the live lot.
        if pos.get("recent_high") and not live_for_side.get("recent_high"):
            live_for_side["recent_high"] = pos["recent_high"]
        if pos.get("recent_low"):
            try:
                live_low = float(live_for_side.get("recent_low") or 0)
            except (TypeError, ValueError):
                live_low = 0.0
            try:
                snap_low = float(pos.get("recent_low") or 0)
            except (TypeError, ValueError):
                snap_low = 0.0
            if snap_low > 0 and (live_low <= 0 or snap_low < live_low):
                live_for_side["recent_low"] = snap_low

        short_lot = False
        try:
            from strategies.short_math import is_short as _lot_is_short

            short_lot = bool(_lot_is_short(live_for_side))
        except Exception as exc:
            log(f"exit_realtime short side check fail {sym}: {exc}", "ERROR")
            return

        if short_lot:
            try:
                from datetime import datetime, timezone

                from strategies.climax_fade import (
                    climax_cover_decision,
                    climax_fade_config,
                    is_climax_lot,
                )

                if is_climax_lot(live_for_side):
                    cfg = climax_fade_config(
                        self._raw if isinstance(self._raw, dict) else None
                    )
                    hit = climax_cover_decision(
                        live_for_side,
                        closed_4h_close=None,
                        mark=price,
                        now=datetime.now(timezone.utc),
                        cfg=cfg,
                        ws_tick=True,
                    )
                    if not hit:
                        return
                    src = str(hit.get("source") or "climax_stop")
                    with self._row_tenant_context(row_tenant):
                        live = self._fresh_lot_for_exit(
                            sym, tf, snapshot, action="COVER", exit_source=src, price=price
                        )
                        if live is None:
                            return
                        if not self._debounce_ok(sym, src, cooldown, tenant_id=row_tenant):
                            return
                        result = try_execute_trail_exit(
                            symbol=sym,
                            timeframe=tf,
                            price=price,
                            action="COVER",
                            exit_source=src,
                            rationale=str(hit.get("rationale") or ""),
                            tenant_id=row_tenant,
                        )
                    if result.get("executed"):
                        self._stats["executed"] += 1
                        self._drop_book_row(sym, row_tenant)
                        self._broadcast_gui(
                            {
                                "type": "would_exit",
                                "stage": "short_cover",
                                "symbol": sym,
                                "msg": f"COVER {sym} {src} @ {price}",
                                "executed": True,
                            }
                        )
                    return

                from strategies.short_cover import evaluate_short_cover
                from strategies.short_cover_wiring import (
                    sandbox_cover_inputs,
                    wiring_log_line,
                )

                try:
                    rl = float(live_for_side.get("recent_low") or price)
                    if price < rl:
                        live_for_side["recent_low"] = price
                        pos["recent_low"] = price
                        self._remember_book_recent_low(sym, row_tenant, tf, price)
                except Exception:
                    pass
                cover_raw = self._raw if isinstance(self._raw, dict) else None
                # #826: empty for untagged lots, so their call is unchanged.
                # Stale ticks never get here (#710 skip above), and the WS
                # path has no fetch timeout of its own.
                cover_inputs = sandbox_cover_inputs(live_for_side, cover_raw)
                hit = evaluate_short_cover(
                    live_for_side,
                    price,
                    symbol=sym,
                    config_raw=cover_raw,
                    **cover_inputs,
                )
                if not hit:
                    return
                src = str(hit.get("source") or "short_cover")
                with self._row_tenant_context(row_tenant):
                    live = self._fresh_lot_for_exit(
                        sym, tf, snapshot, action="COVER", exit_source=src, price=price
                    )
                    if live is None:
                        return
                    if not self._debounce_ok(sym, src, cooldown, tenant_id=row_tenant):
                        return
                    try:
                        from strategies.positions import flush_positions, set_position_field

                        set_position_field(
                            sym, tf, "recent_low", float(live_for_side.get("recent_low") or price)
                        )
                        flush_positions(force=True)
                    except Exception:
                        pass
                    result = try_execute_trail_exit(
                        symbol=sym,
                        timeframe=tf,
                        price=price,
                        action="COVER",
                        exit_source=src,
                        rationale=str(hit.get("rationale") or ""),
                        tenant_id=row_tenant,
                    )
                try:
                    line = wiring_log_line(
                        sym, cover_inputs, hit, executed=bool(result.get("executed"))
                    )
                    if line:
                        log(line, "INFO")
                except Exception:
                    pass
                if result.get("executed"):
                    self._stats["executed"] += 1
                    self._drop_book_row(sym, row_tenant)
                    self._broadcast_gui(
                        {
                            "type": "would_exit",
                            "stage": "short_cover",
                            "symbol": sym,
                            "msg": f"COVER {sym} {src} @ {price}",
                            "executed": True,
                        }
                    )
            except Exception as exc:
                log(f"exit_realtime short cover skip {sym}: {exc}", "WARNING")
            return

        # Book snapshot params come from resolve_strategy_params at refresh,
        # the same call the cycle uses. They can be up to book_refresh_sec old.
        events = evaluate_would_sells(
            symbol=sym,
            timeframe=tf,
            price=price,
            position=pos,
            strategy_params=params,
            sources=sources,
            atr_pct=atr,
            bid=highest_bid,
            stop_position=live_for_side,
        )
        age_label = tick_age_label(time_ms)
        for ev in events:
            if ev.get("skip") == "ws_stop_skip_no_bid":
                if self._debounce_ok(
                    sym, "ws_stop_skip_no_bid", cooldown, tenant_id=row_tenant
                ):
                    self._stats["ws_stop_skip_no_bid"] = (
                        int(self._stats.get("ws_stop_skip_no_bid") or 0) + 1
                    )
                    log(
                        f"ws_stop_skip_no_bid symbol={sym} tenant={row_tenant or ''} "
                        f"last={price} bid={ev.get('bid_raw')!r} tick_age={age_label}",
                        "INFO",
                    )
                continue
            if ev.get("skip") == "ws_stop_skip_no_base":
                if self._debounce_ok(
                    sym, "ws_stop_skip_no_base", cooldown, tenant_id=row_tenant
                ):
                    self._stats["ws_stop_skip_no_base"] = (
                        int(self._stats.get("ws_stop_skip_no_base") or 0) + 1
                    )
                    log(
                        f"ws_stop_skip_no_base symbol={sym} tenant={row_tenant or ''}",
                        "WARNING",
                    )
                continue
            if ev.get("error") or not ev.get("action"):
                continue
            # Skip pure strategy-shadow candidates (mode=shadow inside trail config)
            if ev.get("strategy_shadow") and mode == "live":
                # still fire if strategy is live; strategy_shadow means trail rule in shadow
                continue
            src = str(ev.get("source") or "")
            action = str(ev.get("action") or "SELL_FULL")
            # A sell the venue already refused stays quiet for this window,
            # the same per-tenant per-symbol throttle as ws_stop_skip_no_bid.
            # A full hard stop still goes out when that refusal was not itself
            # a full stop: the pause must not swallow it.
            pause_key = f"{str(row_tenant or '').strip()}|{sym}|ws_stop_below_min"
            venue_min_pause = self._cooldown_active(
                sym, "ws_stop_below_min", cooldown, tenant_id=row_tenant
            )
            full_hard_stop = action == "SELL_STOP_FULL" and src == "stop_loss"
            # H2 (concept from #723 P723-KEY): a hard partial has its own debounce key, so a
            # rejected partial does not consume the full-stop window.
            debounce_src = (
                f"{src}:partial"
                if src == "stop_loss" and action == "SELL_STOP_PARTIAL"
                else src
            )  # H2-KEY
            full_stop_outranks_pause = (
                venue_min_pause
                and full_hard_stop
                and self._below_min_action.get(pause_key) != "SELL_STOP_FULL"
            )
            if venue_min_pause and not full_stop_outranks_pause:
                continue

            fire_ctx = (
                self._row_tenant_context(row_tenant) if mode == "live" else nullcontext()
            )
            with fire_ctx:
                if mode == "live":
                    live_for_side = self._fresh_lot_for_exit(
                        sym,
                        tf,
                        snapshot,
                        action=action,
                        exit_source=src,
                        price=price,
                        strategy_params=params if src == "stop_loss" else None,
                    )
                    if live_for_side is None:
                        continue
                if full_stop_outranks_pause:
                    # The rejected partial already stamped stop_loss. One full-stop
                    # attempt still leaves during this window.
                    if not self._debounce_ok(
                        sym,
                        "ws_full_stop_during_below_min",
                        cooldown,
                        tenant_id=row_tenant,
                    ):
                        continue
                elif not self._debounce_ok(
                    sym, debounce_src, cooldown, tenant_id=row_tenant
                ):
                    continue

                ev["mode"] = mode
                ev["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self._stats["fires"] += 1

                if mode != "live":
                    # log-only path (if someone leaves mode=shadow)
                    _log_event(ev, live=False)
                    continue

                sell_amount = None
                if src == "stop_loss":
                    from strategies.positions import sell_fraction_for_signal

                    held = float((live_for_side or {}).get("amount") or 0)
                    fraction = sell_fraction_for_signal(
                        action, sym, tf, float(price), params
                    )
                    sell_amount = held * float(fraction or 0)
                    log(
                        f"exit_ws stop fire symbol={sym} tenant={row_tenant or ''} "
                        f"signal={action} source=exit_ws exit_source=stop_loss "
                        f"last={price} tick_age={age_label}",
                        "INFO",
                    )

                result = try_execute_trail_exit(
                    symbol=sym,
                    timeframe=tf,
                    price=price,
                    action=action,
                    exit_source=src,
                    rationale=str(ev.get("rationale") or ""),
                    tenant_id=row_tenant,
                    sell_amount=sell_amount,
                    strategy_params=params if src == "stop_loss" else None,
                )
                ev["executed"] = bool(result.get("executed"))
                ev["message"] = result.get("message")
                if result.get("executed"):
                    self._stats["executed"] += 1
                    if debounce_src != src:
                        # H2-STAMP: an executed partial (or its escalated FULL) also closes the full-stop window
                        self._debounce_ok(sym, src, 0.0, tenant_id=row_tenant)
                    # drop this tenant's row until the next book refresh
                    self._drop_book_row(sym, row_tenant)
                    self._broadcast_gui(
                        {
                            "type": "would_exit",
                            "stage": "exit_eval",
                            "symbol": sym,
                            "msg": f"LIVE SELL {sym} {src} @ {price}",
                            "executed": True,
                        }
                    )
                else:
                    self._stats["blocked"] += 1
                    msg = str(result.get("message") or "")
                    if "below Gate minimum" in msg and self._debounce_ok(
                        sym, "ws_stop_below_min", cooldown, tenant_id=row_tenant
                    ):
                        self._below_min_action[pause_key] = action
                        self._stats["ws_stop_below_min"] = (
                            int(self._stats.get("ws_stop_below_min") or 0) + 1
                        )
                        log(
                            f"ws_stop_below_min symbol={sym} tenant={row_tenant or ''}",
                            "INFO",
                        )
                _log_event(ev, live=True)
                self._broadcast_gui({**ev, "type": "hub", "msg": f"{src} executed={ev.get('executed')}"})

    def _on_correlated_tier_tick(self, symbol: str, price: float) -> None:
        now = time.time()
        with self._pos_lock:
            trackers = list(self._ct_trackers.items())
            interval = float(self._ct_eval_interval or 5)
            last = float(self._ct_last_eval or 0)
        for _name, tr in trackers:
            try:
                tr.on_tick(symbol, price, now=now)
            except Exception:
                continue
        if now - last < interval:
            return
        with self._pos_lock:
            self._ct_last_eval = now
        self._eval_correlated_tier(now=now)

    def _eval_correlated_tier(self, *, now: float | None = None) -> None:
        try:
            from bus.correlated_tier_flag import set_correlated_tier_flag
        except Exception:
            return
        now = float(now if now is not None else time.time())
        with self._pos_lock:
            items = list(self._ct_trackers.items())
            ttl = float(self._ct_flag_ttl or 30)
        raw = self._raw if isinstance(self._raw, dict) else None
        for name, tr in items:
            try:
                payload = tr.evaluate(now=now)
                try:
                    from services.correlated_tier.amplifiers import apply_amplifiers
                    from services.correlated_tier.config import correlated_tier_config

                    ct_cfg = correlated_tier_config(raw)
                    groups = ct_cfg.get("groups") or {}
                    group_cfg = groups.get(name) if isinstance(groups, dict) else {}
                    if not isinstance(group_cfg, dict):
                        group_cfg = {}
                    payload = apply_amplifiers(payload, group_cfg, ct_cfg)
                except Exception:
                    pass
                set_correlated_tier_flag(name, payload, config_raw=raw, ttl_sec=ttl)
            except Exception:
                continue

    def handle_ws_message(self, message: str) -> None:
        """Parse one Gate ``spot.tickers`` frame and hand it to ``on_ticker``.

        ``highest_bid`` and ``time_ms`` stay on the payload. Size keys are
        ignored: this channel does not carry them (#657 R7 / R12).
        """
        try:
            data = json.loads(message)
        except Exception:
            return
        if data.get("event") in ("subscribe", "unsubscribe"):
            return
        result = data.get("result")
        if not isinstance(result, dict):
            return
        pair = result.get("currency_pair") or result.get("s")
        last = result.get("last") or result.get("c")
        if not pair or last is None:
            return
        try:
            px = float(last)
        except (TypeError, ValueError):
            return
        pct: float | None = None
        for k in ("change_percentage", "change_percent", "change"):
            if result.get(k) is not None:
                try:
                    pct = float(result.get(k))
                    break
                except (TypeError, ValueError):
                    pass
        qv: float | None = None
        for k in ("quote_volume", "quoteVolume", "base_volume"):
            if result.get(k) is not None:
                try:
                    qv = float(result.get(k))
                    break
                except (TypeError, ValueError):
                    pass
        self.on_ticker(
            str(pair).upper(),
            px,
            pct_24h=pct,
            quote_volume=qv,
            highest_bid=result.get("highest_bid"),
            time_ms=result.get("time_ms") if result.get("time_ms") is not None else data.get("time_ms"),
        )

    def _run_loop(self) -> None:
        try:
            import websocket
        except ImportError:
            log(
                "exit_realtime: websocket-client missing — hub idle "
                "(pip install websocket-client)",
                "WARNING",
            )
            return

        cfg = exit_realtime_config(self._raw)
        base_backoff = float(cfg.get("reconnect_backoff_sec", 3) or 3)
        backoff = base_backoff
        max_backoff = float(cfg.get("reconnect_max_sec", 60) or 60)
        stable_sec = _cfg_float(cfg, "stable_connection_sec", DEFAULT_STABLE_CONNECTION_SEC)

        while not self._stop.is_set():
            pairs = self._desired_gate_pairs()
            if not pairs:
                if self._stop.wait(5):
                    break
                continue

            def on_message(_ws, message: str) -> None:
                self.handle_ws_message(message)

            def on_open(ws) -> None:
                self._ws = ws
                self._connected = True
                self._stats["connected"] = True
                self._subscribed = set()
                now_m = time.monotonic()
                self._connected_since = now_m
                self._last_any_tick = now_m  # silent-stream clock starts at connect
                self._pair_last_tick = {}
                self._pair_last_resub = {}
                self._tick_lag_min = None
                down = (now_m - self._disconnected_at) if self._disconnected_at else 0.0
                self._stats["last_disconnect_sec"] = round(down, 1)
                failed: list[str] = []
                self._broadcast_gui(
                    {"type": "stage", "stage": "connect", "msg": "Gate WSS connected"}
                )
                live_pairs = self._desired_gate_pairs()
                for gp in live_pairs:
                    try:
                        self._ws_send(
                            ws,
                            {
                                "time": int(time.time()),
                                "channel": CHANNEL,
                                "event": "subscribe",
                                "payload": [gp],
                            },
                        )
                        self._subscribed.add(gp)
                        time.sleep(0.05)
                    except Exception as exc:
                        failed.append(gp)
                        log(f"exit_realtime subscribe {gp}: {exc}", "DEBUG")
                log(
                    f"exit_realtime ws connected: down_for={down:.1f}s "
                    f"subscribed={len(self._subscribed)} failed={len(failed)}"
                    + (f" failed_pairs={','.join(failed[:10])}" if failed else ""),
                    "INFO",
                )
                self._broadcast_gui(
                    {
                        "type": "stage",
                        "stage": "subscribe",
                        "msg": f"subscribed {len(live_pairs)} pairs",
                    }
                )

            def on_error(_ws, err) -> None:
                log(f"exit_realtime ws error: {err}", "WARNING")
                self._broadcast_gui({"type": "error", "msg": str(err)[:160]})

            def on_close(_ws, *_a) -> None:
                self._disconnected_at = time.monotonic()
                self._connected = False
                self._stats["connected"] = False
                self._ws = None
                self._subscribed = set()

            try:
                ws = websocket.WebSocketApp(
                    WS_URL,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                self._app = ws
                self._stats["reconnects"] += 1
                self._connected_since = 0.0
                # No protocol ping_timeout by default: on staging (04.11.2026 21:57 MEZ)
                # ping_timeout=10 dropped the Gate WS every ~37 s ("ping/pong timed out").
                # Silent/half-open streams are caught by the #710 watchdog instead.
                run_kw: dict[str, Any] = {"sslopt": {"context": _ssl_context()}, "ping_interval": 20}
                pto = _cfg_float(exit_realtime_config(self._raw), "ws_ping_timeout_sec", 0.0)
                if pto > 0:
                    run_kw["ping_timeout"] = pto
                ws.run_forever(**run_kw)
            except Exception as exc:
                log(f"exit_realtime run_forever: {exc}", "WARNING")
            finally:
                lasted = self.connection_lasted()
                self._disconnected_at = time.monotonic()
                self._connected = False
                self._stats["connected"] = False
                self._ws = None
                self._app = None
                self._subscribed = set()

            if self._stop.is_set():
                break
            # #710: a connection that held for stable_sec resets the backoff, so
            # a drop every ~12 min reconnects after base_backoff, not after 60 s.
            backoff = next_backoff(backoff, lasted, base=base_backoff, cap=max_backoff, stable_sec=stable_sec)
            if self._stop.wait(backoff):
                break

    def connection_lasted(self, now: float | None = None) -> float:
        """Seconds the current/last connection held (0 when on_open never ran).

        ``_connected_since`` is cleared before ``run_forever`` and stamped by
        ``on_open`` (which runs inside ``run_forever``), so after a drop this
        is the real connection length that decides the backoff reset.
        """
        if not self._connected_since:
            return 0.0
        now_m = time.monotonic() if now is None else float(now)
        return max(0.0, now_m - self._connected_since)

    def _stale_tick_reaches_tagged_short(self, sym: str, snapshot: dict[str, Any]) -> bool:
        """True for an open sandbox-tagged, non-climax short (#826 stat only).

        It does not change the #710 skip. Any error counts as False.
        """
        try:
            from strategies.short_cover_wiring import stale_defers_tagged_short
            from strategies.short_expiry import sandbox_expiry_enabled

            raw = self._raw if isinstance(self._raw, dict) else None
            if not sandbox_expiry_enabled(raw):
                return False  # flag off: no ledger lookup on the stale path
            lot = dict(snapshot.get("position") or {})
            return stale_defers_tagged_short(lot, raw)
        except Exception:
            return False

    def stale_tick_age(self, time_ms: Any, now: float | None = None) -> float | None:
        """Tick age above the connection's minimum observed lag (skew-corrected).

        The raw age (``tick_age_seconds``) includes any host/Gate clock skew.
        A host clock 60 s ahead would make every fresh tick look 60 s old and
        mute all stops. The minimum lag on this connection absorbs that skew,
        so only a tick that is late *relative to the stream* counts as stale.
        """
        raw = tick_age_seconds(time_ms, now=now)
        if raw is None:
            return None
        lag_min = self._tick_lag_min
        if lag_min is None or raw < lag_min:
            self._tick_lag_min = lag_min = raw
        return raw - lag_min

    def _ws_send(self, ws: Any, payload: dict) -> None:
        with self._ws_send_lock:
            ws.send(json.dumps(payload))

    # ------------------------------------------------------------------ #710 watchdog
    def _watchdog_loop(self) -> None:
        while not self._stop.is_set():
            cfg = exit_realtime_config(self._raw)
            interval = _cfg_float(cfg, "watchdog_interval_sec", DEFAULT_WATCHDOG_INTERVAL_SEC)
            try:
                self.watchdog_check()
            except Exception as exc:
                log(f"exit_realtime watchdog: {exc}", "DEBUG")
            if self._stop.wait(max(1.0, interval)):
                break

    def watchdog_check(self, now: float | None = None) -> dict[str, Any]:
        """One watchdog pass. Returns what it did (for tests and logs).

        * app-level ``spot.ping`` every ``app_ping_sec``;
        * connected, but no tick on any pair for ``silent_reconnect_sec`` ->
          close the socket so ``_run_loop`` reconnects;
        * an open-lot pair without a tick for ``stale_resubscribe_sec`` ->
          send its subscribe again (at most once per window per pair).
        """
        cfg = exit_realtime_config(self._raw)
        now_m = time.monotonic() if now is None else float(now)
        out: dict[str, Any] = {"pinged": False, "reconnect": False, "resubscribed": []}
        ws = self._ws
        if ws is None or not self._connected:
            return out
        ping_sec = _cfg_float(cfg, "app_ping_sec", DEFAULT_APP_PING_SEC)
        if ping_sec > 0 and now_m - self._last_app_ping >= ping_sec:
            try:
                self._ws_send(ws, {"time": int(time.time()), "channel": PING_CHANNEL})
                self._last_app_ping = now_m
                self._stats["app_pings"] = int(self._stats.get("app_pings") or 0) + 1
                out["pinged"] = True
            except Exception as exc:
                log(f"exit_realtime app ping: {exc}", "DEBUG")
        silent = _cfg_float(cfg, "silent_reconnect_sec", DEFAULT_SILENT_RECONNECT_SEC)
        since = max(self._last_any_tick, self._connected_since)
        min_gap = _cfg_float(cfg, "forced_reconnect_min_gap_sec", DEFAULT_FORCED_RECONNECT_MIN_GAP_SEC)
        with self._pos_lock:
            has_book = bool(self._gate_to_symbol)
        if (
            silent > 0
            and since > 0
            and now_m - since >= silent
            and (self._subscribed or has_book)
            and (not self._last_forced_reconnect or now_m - self._last_forced_reconnect >= min_gap)
        ):
            self._last_forced_reconnect = now_m
            self._stats["watchdog_reconnects"] = int(self._stats.get("watchdog_reconnects") or 0) + 1
            log(
                f"exit_realtime watchdog: no tick for {now_m - since:.0f}s on "
                f"{len(self._subscribed)} pairs, forcing reconnect",
                "WARNING",
            )
            out["reconnect"] = True
            app = self._app or ws
            try:
                with self._ws_send_lock:
                    app.close()
            except Exception as exc:
                log(f"exit_realtime watchdog close: {exc}", "DEBUG")
            return out
        stale = _cfg_float(cfg, "stale_resubscribe_sec", DEFAULT_STALE_RESUBSCRIBE_SEC)
        if stale <= 0:
            return out
        with self._pos_lock:
            book_pairs = sorted(self._gate_to_symbol.keys())
        for gp in book_pairs:
            last = self._pair_last_tick.get(gp) or self._connected_since
            if not last or now_m - last < stale:
                continue
            if now_m - self._pair_last_resub.get(gp, 0.0) < stale:
                continue
            try:
                self._ws_send(
                    ws, {"time": int(time.time()), "channel": CHANNEL, "event": "subscribe", "payload": [gp]}
                )
                self._subscribed.add(gp)
                self._pair_last_resub[gp] = now_m
                self._stats["watchdog_resubscribes"] = int(self._stats.get("watchdog_resubscribes") or 0) + 1
                out["resubscribed"].append(gp)
            except Exception as exc:
                log(f"exit_realtime watchdog resubscribe {gp}: {exc}", "DEBUG")
        if out["resubscribed"]:
            log(
                f"exit_realtime watchdog: resubscribed {len(out['resubscribed'])} open-lot pairs "
                f"without a tick for >= {stale:g}s: {','.join(out['resubscribed'][:10])}",
                "INFO",
            )
        return out


_hub: ExitRealtimeHub | None = None
_hub_lock = threading.Lock()
_refresh_thread: threading.Thread | None = None
_refresh_stop = threading.Event()


def get_hub() -> ExitRealtimeHub | None:
    return _hub


def next_backoff(current: float, lasted_sec: float, *, base: float, cap: float, stable_sec: float) -> float:
    """Wait before the next reconnect. A connection that held ``stable_sec`` resets to ``base``."""
    if lasted_sec >= stable_sec > 0:
        return base
    return min(cap, max(base, current * 1.5))


# #710: real ATR% per (symbol, timeframe) for WS trail/TTP eval instead of the
# flat atr_reference_pct (3.0). Fetched in the book-refresh thread, never on
# the WS thread; TTL-cached; a fetch budget per refresh bounds REST load.
_atr_cache_lock = threading.Lock()
_atr_cache: dict[tuple[str, str], tuple[float, float]] = {}  # (sym, tf) -> (atr_pct, monotonic ts)


def _fetch_live_atr_pct(
    symbol: str,
    timeframe: str,
    price: float,
    service: Any | None = None,
) -> float | None:
    if service is None:
        from services.market_service import MarketService

        service = MarketService()
    svc = service
    df = svc._fetch_ohlcv(symbol, timeframe, 100)
    # indicators_from_df() answers an empty frame with a flat 3.0 fallback;
    # that must not be labelled "live". ATR(14) needs at least 15 bars.
    if df is None or getattr(df, "empty", True) or len(df) < 15:
        return None
    # ATR% against the last candle close, not the caller's lot price, so the
    # (symbol, timeframe) cache is the same for every tenant.
    try:
        ref_px = float(df["close"].iloc[-1])
    except Exception:
        ref_px = float(price or 0)
    if not ref_px > 0:
        return None
    ind = svc.indicators_from_df(df, timeframe, ref_px, symbol=symbol)
    if not ind:
        return None
    val = ind.get("atr_pct")
    if val is None:
        return None
    val = float(val)
    return val if val > 0 and val == val else None


def resolve_row_atr(
    symbol: str,
    timeframe: str,
    *,
    price: float,
    reference: float,
    cfg: dict | None,
    budget: list[int] | None = None,
    fetch_fn: Callable[[str, str, float], float | None] | None = None,
    now: float | None = None,
) -> tuple[float, str]:
    """(atr_pct, source) for one book row. source: live | cached | stale_cached | reference.

    ``exit_realtime.live_atr`` (default True) switches the live lookup on.
    Any failure falls back to ``reference`` (atr_reference_pct, else 3.0).
    """
    cfg = cfg or {}
    if not bool(cfg.get("live_atr", True)):
        return reference, "reference"
    ttl = _cfg_float(cfg, "atr_ttl_sec", DEFAULT_ATR_TTL_SEC)
    now_m = time.monotonic() if now is None else float(now)
    key = (symbol, timeframe or "1h")
    with _atr_cache_lock:
        hit = _atr_cache.get(key)
    if hit and now_m - hit[1] <= ttl:
        return hit[0], "cached"
    if budget is not None:
        if budget[0] <= 0:
            return (hit[0], "stale_cached") if hit else (reference, "reference")
        budget[0] -= 1
    try:
        val = (fetch_fn or _fetch_live_atr_pct)(symbol, key[1], price)
    except Exception as exc:
        log(f"exit_realtime atr fetch {symbol} {key[1]}: {exc}", "DEBUG")
        val = None
    if val is None:
        return (hit[0], "stale_cached") if hit else (reference, "reference")
    with _atr_cache_lock:
        _atr_cache[key] = (float(val), now_m)
    return float(val), "live"


def _run_bounded(fn: Callable[..., Any], args: tuple, timeout_sec: float) -> Any:
    """Run ``fn(*args)`` and return None when it is still running at ``timeout_sec``.

    The worker is a daemon. Callers that pass a blocking ``fn`` must release it
    so the thread can exit (a hung socket is not killable from here).
    """
    if timeout_sec <= 0:
        return None
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            box["val"] = fn(*args)
        except Exception as exc:
            box["err"] = exc

    worker = threading.Thread(target=_run, daemon=True, name="exit-rt-atr")
    worker.start()
    worker.join(timeout=timeout_sec)
    if worker.is_alive() or "err" in box:
        return None
    return box.get("val")


def fill_live_atr(
    rows: list[dict[str, Any]],
    *,
    raw: dict | None = None,
    budget_sec: float = ATR_FETCH_WALL_SEC,
    fetch_fn: Callable[[str, str, float], float | None] | None = None,
    service: Any | None = None,
    now: float | None = None,
) -> list[dict[str, Any]] | None:
    """Second pass: live ATR inside one wall-clock budget. None if nothing changed.

    One ``MarketService`` for the whole pass when the caller does not inject a
    fetcher. The cache key stays ``(symbol, timeframe)`` inside ``resolve_row_atr``.
    """
    cfg = exit_realtime_config(raw)
    if not bool(cfg.get("live_atr", True)):
        return None
    deadline = time.monotonic() + float(budget_sec)
    if fetch_fn is None and service is None:
        from services.market_service import MarketService

        service = MarketService()
    count_budget = [int(cfg.get("atr_fetch_max_per_refresh", DEFAULT_ATR_FETCH_MAX_PER_REFRESH))]

    def bounded(symbol: str, timeframe: str, price: float) -> float | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if fetch_fn is not None:
            target = fetch_fn
        else:
            def target(sym: str, tf: str, px: float) -> float | None:
                return _fetch_live_atr_pct(sym, tf, px, service=service)

        return _run_bounded(target, (symbol, timeframe, price), remaining)

    out: list[dict[str, Any]] = []
    changed = False
    for row in rows:
        if time.monotonic() >= deadline:
            out.append(row)
            continue
        reference = float(row.get("atr_pct") or 3.0)
        atr, src = resolve_row_atr(
            str(row.get("symbol") or ""),
            str(row.get("timeframe") or "1h"),
            price=float(row.get("average_entry") or row.get("position", {}).get("current_price") or 1.0),
            reference=reference,
            cfg=cfg,
            budget=count_budget,
            fetch_fn=bounded,
            now=now,
        )
        if atr != row.get("atr_pct") or src != row.get("atr_source"):
            updated = dict(row)
            updated["atr_pct"] = atr
            updated["atr_source"] = src
            out.append(updated)
            changed = True
        else:
            out.append(row)
    return out if changed else None


def publish_open_book(
    hub: ExitRealtimeHub,
    raw: dict | None,
    **atr_kwargs: Any,
) -> list[dict[str, Any]]:
    """Publish cached/reference rows first. ATR REST cannot delay that call."""
    rows = _load_open_book(raw)
    hub.update_book(rows)
    try:
        filled = fill_live_atr(rows, raw=raw, **atr_kwargs)
    except Exception as exc:
        log(f"exit_realtime atr refresh: {exc}", "WARNING")
        filled = None
    if filled:
        hub.update_book(filled)
    return rows


def _book_row_for_position(
    *,
    key: str,
    pos: dict[str, Any],
    tenant_id: str,
    cfg: Any,
    atr_budget: list[int] | None = None,
) -> dict[str, Any] | None:
    from strategies.positions import is_open_position, parse_position_key

    if not is_open_position(pos):
        return None
    sym, tf = parse_position_key(key)
    if not sym:
        sym = str(pos.get("symbol") or "").replace("_", "/")
        tf = str(pos.get("timeframe") or "1h")
    if not sym:
        return None
    if not tf:
        tf = "1h"

    try:
        from strategies.registry import resolve_strategy_params

        params = resolve_strategy_params(
            {"symbol": sym, "timeframe": tf},
            has_position=True,
            frozen_tier=pos.get("strategy_tier"),
        )
    except Exception:
        try:
            params = cfg.strategy_params(sym, tf)
        except Exception:
            params = {}

    reference = float(
        (params or {}).get("atr_reference_pct")
        or (getattr(cfg, "risk_config", None) or {}).get("atr_reference_pct")
        or 3.0
    )
    try:
        raw_cfg = getattr(cfg, "raw", None)
        rt_cfg = exit_realtime_config(raw_cfg if isinstance(raw_cfg, dict) else None)
    except Exception:
        rt_cfg = {}
    price = float(pos.get("current_price") or pos.get("average_entry") or 1.0)
    atr, atr_source = resolve_row_atr(sym, tf, price=price, reference=reference, cfg=rt_cfg, budget=atr_budget)
    return {
        "symbol": sym,
        "timeframe": tf,
        "tenant_id": tenant_id,
        "position": dict(pos),
        "average_entry": float(pos.get("average_entry") or 0),
        "recent_high": float(pos.get("recent_high") or 0),
        "strategy_params": params,
        "atr_pct": atr,
        "atr_source": atr_source,
        "strategy_tier": pos.get("strategy_tier"),
    }


def _load_open_book(raw: dict | None) -> list[dict[str, Any]]:
    from core.config import get_bot_config
    from core.tenant_context import DEFAULT_TENANT
    from core.tenant_routing import iter_price_cycle_tenants
    from services.exit_realtime.config import is_exit_radar_sidecar_process
    from services.exit_realtime.execute import restoring_tenant_cycle_context
    from strategies.positions import load_positions

    rows: list[dict[str, Any]] = []
    sidecar = is_exit_radar_sidecar_process()
    # No REST here. A zero budget serves cache or reference only, so a hanging
    # Gate call cannot sit in front of update_book. Live ATR is fill_live_atr.
    atr_budget = [0]
    # Daemon thread: contextvars do not inherit. Walk each tenant store
    # explicitly; do not iterate the module `positions` dict (default-only).
    # Build rows *inside* tenant_cycle_context so resolve_strategy_params /
    # get_bot_config see that tenant's strategy_params and atr_pct.
    for tid in iter_price_cycle_tenants():
        try:
            with restoring_tenant_cycle_context(tid):
                try:
                    from core.tenant_context import resolve_tenant_scope

                    hub = get_hub()
                    if hub is not None:
                        hub.remember_tenant_scope(tid, resolve_tenant_scope())
                except Exception as exc:
                    log(f"exit_realtime scope cache tenant={tid}: {exc}", "WARNING")
                cfg = get_bot_config()
                if (not sidecar) and tid == DEFAULT_TENANT:
                    # Bot process: load_positions() store.clear()s the live
                    # default dict. Snapshot RAM instead (same guard as
                    # activate_tenant_positions for DEFAULT).
                    from strategies.positions import positions as _default_store

                    store = {
                        k: dict(v) if isinstance(v, dict) else v
                        for k, v in list(_default_store.items())
                    }
                else:
                    store = load_positions(tenant_id=tid)
                for key, pos in list((store or {}).items()):
                    if not isinstance(pos, dict):
                        continue
                    row = _book_row_for_position(
                        key=str(key), pos=pos, tenant_id=tid, cfg=cfg, atr_budget=atr_budget
                    )
                    if row is not None:
                        rows.append(row)
        except Exception as exc:
            log(f"exit_realtime book load tenant={tid}: {exc}", "WARNING")
    return rows


_book_io_lock = threading.Lock()


def _sync_positions_from_ledger() -> None:
    """Sidecar: read-only reload of open positions from Mongo into memory.

    Uses strategies.positions.load_positions (not rebuild_positions_from_orders)
    so we never write the ledger from the radar process and avoid thrashing
    concurrent Flask IO. Walks every price-cycle tenant — ledger scope comes
    from tenant_cycle_context (do not assume henry/ctexp are live-scope).
    """
    try:
        from core.tenant_routing import iter_price_cycle_tenants, tenant_cycle_context
        from strategies.positions import load_positions

        with _book_io_lock:
            for tid in iter_price_cycle_tenants():
                try:
                    with tenant_cycle_context(tid):
                        load_positions(tenant_id=tid)
                        try:
                            from core.tenant_context import resolve_tenant_scope

                            hub = get_hub()
                            if hub is not None:
                                hub.remember_tenant_scope(tid, resolve_tenant_scope())
                        except Exception as exc:
                            log(f"exit_realtime scope cache tenant={tid}: {exc}", "WARNING")
                except Exception as exc:
                    log(f"exit_realtime ledger sync tenant={tid}: {exc}", "DEBUG")
    except Exception as exc:
        log(f"exit_realtime ledger sync: {exc}", "DEBUG")


def _refresh_loop(raw_getter: Callable[[], dict | None]) -> None:
    from services.exit_realtime.config import is_exit_radar_sidecar_process

    while not _refresh_stop.is_set():
        hub = get_hub()
        if hub is None:
            break
        try:
            raw = raw_getter()
            if not exit_realtime_enabled(raw) or exit_realtime_mode(raw) == "off":
                if _refresh_stop.wait(10):
                    break
                continue
            if is_exit_radar_sidecar_process():
                _sync_positions_from_ledger()
            publish_open_book(hub, raw)
            try:
                hub.run_refresh_backstop()
            except Exception as exc:
                log(f"exit_realtime refresh backstop: {exc}", "WARNING")
            try:
                hub.publish_lot_snapshot()
            except Exception as exc:
                log(f"exit_realtime lot snapshot: {exc}", "WARNING")
            try:
                hub.sync_correlated_tier_watch(raw)
            except Exception:
                pass
        except Exception as exc:
            log(f"exit_realtime book refresh: {exc}", "WARNING")
        cfg = exit_realtime_config(raw_getter())
        if _refresh_stop.wait(float(cfg.get("book_refresh_sec", 30) or 30)):
            break


def ensure_started(raw: dict | None = None) -> ExitRealtimeHub | None:
    """Idempotent start when config enables exit_realtime and this process owns the hub."""
    global _hub, _refresh_thread
    if raw is None:
        try:
            from core.config import get_bot_config

            raw = get_bot_config().raw
        except Exception:
            raw = {}

    from services.exit_realtime.config import exit_realtime_should_run_hub

    if not exit_realtime_should_run_hub(raw):
        return None
    mode = exit_realtime_mode(raw)
    if mode == "off":
        return None

    with _hub_lock:
        if _hub is None:
            _hub = ExitRealtimeHub(raw)
            try:
                publish_open_book(_hub, raw)
            except Exception as exc:
                log(f"exit_realtime initial book: {exc}", "WARNING")
            _hub.start()
        if _refresh_thread is None or not _refresh_thread.is_alive():
            _refresh_stop.clear()

            def _getter() -> dict | None:
                try:
                    from core.config import get_bot_config

                    return get_bot_config().raw
                except Exception:
                    return raw

            _refresh_thread = threading.Thread(
                target=_refresh_loop, args=(_getter,), daemon=True, name="exit-rt-book"
            )
            _refresh_thread.start()
        return _hub


def reset_exit_realtime_for_tests() -> None:
    """Stop hub + book-refresh daemons so they cannot outlive a pytest test (#329)."""
    global _hub, _refresh_thread
    _refresh_stop.set()
    hub = None
    with _hub_lock:
        hub = _hub
        _hub = None
        thread = _refresh_thread
        _refresh_thread = None
    if hub is not None:
        hub.stop()
        ws_thread = hub._thread
        if (
            ws_thread is not None
            and ws_thread.is_alive()
            and ws_thread is not threading.current_thread()
        ):
            ws_thread.join(timeout=2.0)
        wd = hub._watchdog_thread
        if wd is not None and wd.is_alive() and wd is not threading.current_thread():
            wd.join(timeout=2.0)
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    with _atr_cache_lock:
        _atr_cache.clear()
    _refresh_stop.clear()
