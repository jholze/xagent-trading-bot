from data_manager import get_config, is_dry_run_enhanced as _is_dry_run_enhanced, reload_config
from logger import log


class BotConfig:
    """Typed accessors over config (supports per-tenant via tenant_id).

    One orchestrator is shared by the price loop and the eval worker. Each
    thread's ``refresh()`` stores that tenant's snapshot. A read on the
    calling thread sees its own snapshot, not the other thread's overlay (#699).
    """

    def __init__(self, raw: dict | None = None, *, tenant_id: str | None = None):
        object.__setattr__(self, "_snapshots", {})
        object.__setattr__(self, "_fallback_raw", {})
        object.__setattr__(self, "_tenant_id", tenant_id)
        # Set once refresh() has run. Until then an explicit raw may be served
        # to any reader. After that, a tenant context with no snapshot must
        # not see _fallback_raw (#699 tenant check 4).
        object.__setattr__(self, "_seen_refresh", False)
        if raw is not None:
            self._raw = raw
        elif tenant_id:
            self._raw = get_config(tenant_id=tenant_id)
        else:
            self._raw = get_config()

    def __setattr__(self, name, value):
        if name == "_raw":
            self._assign_raw(value)
            return
        object.__setattr__(self, name, value)

    def __getattribute__(self, name):
        if name == "_raw":
            return object.__getattribute__(self, "_visible_raw")()
        return object.__getattribute__(self, name)

    def _assign_raw(self, raw: dict) -> None:
        """Publish ``raw`` for this thread's tenant and as the fallback.

        Assignment replaces this tenant's view. It does not delete another
        tenant's snapshot already stored by ``refresh()``.
        """
        from core.tenant_context import resolve_tenant_id

        explicit = object.__getattribute__(self, "_tenant_id")
        tid = explicit or resolve_tenant_id()
        snaps = object.__getattribute__(self, "_snapshots")
        snaps[tid] = raw
        object.__setattr__(self, "_fallback_raw", raw)
        # Keep a real instance attribute. unittest.mock.patch.object treats
        # the name as local only when it is in __dict__; otherwise __exit__
        # delattr's it and raises AttributeError.
        object.__setattr__(self, "_raw", raw)

    def _visible_raw(self) -> dict:
        from core.tenant_context import current_tenant_context, resolve_tenant_id

        explicit = object.__getattribute__(self, "_tenant_id")
        tid = explicit or resolve_tenant_id()
        snaps = object.__getattribute__(self, "_snapshots")
        found = snaps.get(tid)
        if found is not None:
            return found
        # Shared config, refresh already used, caller is inside a tenant
        # context: do not serve _fallback_raw (another tenant's overlay or
        # the process base). Load this tenant, or fail closed if that load
        # does not return a config dict.
        seen = object.__getattribute__(self, "_seen_refresh")
        if seen and explicit is None and current_tenant_context() is not None:
            return object.__getattribute__(self, "_materialize_tenant_snapshot")(tid)
        return object.__getattribute__(self, "_fallback_raw")

    def _materialize_tenant_snapshot(self, tid: str) -> dict:
        """Load ``tid`` after refresh() without adopting ``_fallback_raw``."""
        try:
            loaded = reload_config(tenant_id=tid)
        except Exception as exc:
            log(
                f"BotConfig refused tenant {tid}: reload_config failed ({exc})",
                "ERROR",
            )
            raise
        if not isinstance(loaded, dict):
            log(
                f"BotConfig refused tenant {tid}: reload_config did not return a config",
                "ERROR",
            )
            raise RuntimeError(f"config snapshot missing for tenant {tid}")
        snaps = object.__getattribute__(self, "_snapshots")
        snaps[tid] = loaded
        return loaded

    def refresh(self):
        from core.tenant_context import resolve_tenant_id

        explicit = object.__getattribute__(self, "_tenant_id")
        tid = explicit or resolve_tenant_id()
        loaded = reload_config(tenant_id=tid)
        snaps = object.__getattribute__(self, "_snapshots")
        snaps[tid] = loaded
        object.__setattr__(self, "_seen_refresh", True)
        # A context-free reader still sees the latest single-tenant refresh.
        # Once two tenants have snapshots, fallback must not track the last
        # writer or the other thread observes that overlay.
        if explicit or len(snaps) == 1:
            object.__setattr__(self, "_fallback_raw", loaded)
            object.__setattr__(self, "_raw", loaded)
        return self

    @property
    def raw(self) -> dict:
        return self._raw

    @property
    def virtual_trading(self) -> bool:
        return self._raw.get("virtual_trading", True)

    @property
    def trading_mode(self) -> str:
        mode = self._raw.get("trading_mode")
        if mode == "gate_testnet":
            log(
                "trading_mode gate_testnet is deprecated — use paper or live; treating as paper",
                "WARNING",
            )
            return "paper"
        if mode:
            return mode
        return "paper" if self.virtual_trading else "off"

    @property
    def trading_block(self) -> dict:
        block = self._raw.get("trading")
        return dict(block) if isinstance(block, dict) else {}

    @property
    def entries_enabled(self) -> bool:
        """New buys/shorts. Default true when the key is missing."""
        if "entries_enabled" not in self.trading_block:
            return True
        return bool(self.trading_block.get("entries_enabled"))

    @property
    def exits_enabled(self) -> bool:
        """Normal sells/covers. Emergency sells ignore this. Default true."""
        if "exits_enabled" not in self.trading_block:
            return True
        return bool(self.trading_block.get("exits_enabled"))

    @property
    def live_confirmed(self) -> bool:
        return bool(self._raw.get("live_confirmed", False))

    @property
    def live_config(self) -> dict:
        return self._raw.get("live", {})

    @property
    def live_execution(self) -> str:
        """Raw ``live.execution`` key (``shadow`` | ``testnet`` | ``real``), default shadow.

        Does not apply credential / DEMO_MODE / live_confirmed guards — those
        live in ``core.execution_mode.resolve_execution_mode``.
        """
        raw = self.live_config.get("execution", "shadow")
        value = str(raw or "shadow").strip().lower()
        return value or "shadow"

    @property
    def exchange(self) -> str:
        """Primary exchange for live trading (e.g. 'gate', 'binance')."""
        return self.live_config.get("exchange", "gate")

    @property
    def dry_run_defaults(self) -> dict:
        return self._raw.get("dry_run_defaults", {})

    @property
    def dry_run_enhanced(self) -> bool:
        return self.is_dry_run_enhanced()

    @property
    def simulated_balance_usdt(self) -> float:
        return float(self.live_config.get("simulated_balance_usdt", 5000))

    @property
    def trending_watchlist_config(self) -> dict:
        defaults = {
            "enabled": True,
            "live_enabled": True,
            "max_coins": 15,
            # Pull more CMC names than max_coins so Gate filter can still fill the cap
            "fetch_limit": 0,  # 0 → same as max_coins unless set
            "refresh_hours": 1,
            "exchange_only": True,
            "gate_only": True,  # legacy
            "prune_non_gate": True,
            "prune_base_watchlist": True,
            "max_open_from_trending": 8,
            "source_priority": [
                "trending/latest",
                "trending/gainers-losers",
                "listings/latest",
            ],
        }
        cmc_tw = self.cmc_config.get("trending_watchlist") or {}
        live_tw = self.live_config.get("trending_watchlist") or {}
        merged = {**defaults, **live_tw, **cmc_tw}
        try:
            max_c = int(merged.get("max_coins") or 15)
        except (TypeError, ValueError):
            max_c = 15
        try:
            fl = int(merged.get("fetch_limit") or 0)
        except (TypeError, ValueError):
            fl = 0
        if fl <= 0:
            fl = max_c
        merged["max_coins"] = max_c
        merged["fetch_limit"] = max(fl, max_c)
        return merged

    @property
    def universe_config(self) -> dict:
        """Observe vs trade universe split (option C)."""
        from services.universe.split import universe_split_config

        return universe_split_config(self._raw)

    @property
    def cmc_trending_fusion_config(self) -> dict:
        defaults = {
            "enabled": True,
            "min_confidence_trending": 50,
            "allow_cmc_only_buy_top_n": 8,
            "cmc_only_buy_min_confidence": 58,
            "block_buy_if_rsi_above": 68,
            "require_volatile_atr_tier": True,
            "trending_trade_size_pct": 50,
        }
        raw = self.cmc_config.get("cmc_trending_fusion") or {}
        return {**defaults, **raw}

    def is_dry_run_enhanced(self) -> bool:
        return _is_dry_run_enhanced(self._raw)

    @property
    def paper_config(self) -> dict:
        return self._raw.get("paper", {})

    @property
    def initial_capital_usdt(self) -> float:
        paper = self.paper_config.get("initial_capital_usdt")
        if paper:
            return float(paper)
        return float(self._raw.get("initial_capital_usdt", 5000))

    @property
    def max_daily_trades(self) -> int:
        return int(self._raw.get("max_daily_trades", 5))

    @property
    def trade_cooldown_hours(self) -> float:
        return float(self._raw.get("trade_cooldown_hours", 1.0))

    @property
    def max_usdt_per_trade(self) -> float:
        return float(self._raw.get("max_usdt_per_trade", 150))

    @property
    def max_open_positions(self) -> int:
        return int(self._raw.get("max_open_positions", 5))

    @property
    def costs(self) -> dict:
        block = self._raw.get("costs")
        return dict(block) if isinstance(block, dict) else {}

    @property
    def update_interval(self) -> int:
        return int(self._raw.get("update_interval", 600))

    @property
    def stop_loss_pct(self) -> float:
        return float(self._raw.get("stop_loss_pct", 12.0))

    @property
    def max_position_percent(self) -> float:
        return float(self._raw.get("max_position_percent", 30))

    @property
    def aggression_config(self) -> dict:
        return self._raw.get("aggression", {})

    @property
    def risk_config(self) -> dict:
        return self._raw.get("risk", {})

    @property
    def strategy_backtest_config(self) -> dict:
        return self._raw.get("strategy_backtest", {})

    @property
    def sandbox_config(self) -> dict:
        return self._raw.get("sandbox", {})

    @property
    def sandbox_enabled(self) -> bool:
        return bool(self.sandbox_config.get("enabled", True))

    @property
    def cmc_config(self) -> dict:
        return self._raw.get("cmc", {})

    @property
    def lunarcrush_config(self) -> dict:
        return self._raw.get("lunarcrush", {})

    @property
    def altcoin_social_config(self) -> dict:
        return self._raw.get("altcoin_social", {})

    @property
    def volatile_altcoin_config(self) -> dict:
        return self._raw.get("volatile_altcoin", {})

    @property
    def stable_altcoin_config(self) -> dict:
        return self._raw.get("stable_altcoin", {})

    @property
    def mid_cap_defaults_config(self) -> dict:
        return self._raw.get("mid_cap_defaults", {})

    @property
    def x_weight(self) -> float:
        return float(self._raw.get("x_weight", 0.45))

    @property
    def technical_weight(self) -> float:
        return float(self._raw.get("technical_weight", 0.35))

    @property
    def onchain_weight(self) -> float:
        return float(self._raw.get("onchain_weight", 0.2))

    @property
    def lc_weight(self) -> float:
        return float(self._raw.get("lc_weight", 0.18))

    @property
    def observability_config(self) -> dict:
        """Ops/Telegram flags including morning_briefing_enabled,
        morning_briefing_hour (display/operator TZ, default 8) and
        daily_report_telegram — both drive the background_runtime daily tick.
        """
        return self._raw.get("observability", {})

    @property
    def terminal_dashboard_enabled(self) -> bool:
        return bool(self.observability_config.get("terminal_dashboard", True))

    @property
    def notify_on_cycle(self) -> bool:
        return bool(self.observability_config.get("notify_on_cycle", False))

    @property
    def cycle_notifications_config(self) -> dict:
        # Balanced quiet: fewer Telegram pings; fills always surface.
        defaults = {
            "mode": "delta",
            "send_on_trade": True,
            "send_on_blocked": False,
            "send_on_nav_delta_pct": 2.0,
            "send_on_new_decision": False,
            "min_interval_sec": 900,
            "heartbeat_sec": 3600,
            "hold_explanation_max_per_cycle": 0,
            "hold_explanation_cooldown_hours": 6,
            "digest_merge": True,
            "notify_hermes_rejected": False,
            "summary_style": "compact",
            "social_digest_min_interval_sec": 1800,
        }
        raw = self.observability_config.get("cycle_notifications", {})
        return {**defaults, **raw}

    @property
    def decisions_audit_enabled(self) -> bool:
        return bool(self.observability_config.get("decisions_audit", True))

    @property
    def telegram_explanations_config(self) -> dict:
        defaults = {
            "enabled": True,
            "verbosity": "verbose",
            "language": "de",
            "show_technical_codes": True,
            "notify_hermes_every_cycle": True,
            "notify_cmc_digest": True,
            "notify_lc_digest": True,
            "notify_x_digest": True,
            "notify_social_hold_explanations": True,
            "notify_blocked_trades": True,
            "cmc_digest_min_confidence": 60,
            "lc_digest_min_confidence": 55,
            "x_digest_min_effective_confidence": 70,
        }
        raw = self.observability_config.get("telegram_explanations", {})
        return {**defaults, **raw}

    @property
    def telegram_command_menu_config(self) -> dict:
        defaults = {
            "enabled": True,
            "button_text": "Menü",
            "reply_keyboard": True,
            "default_language": "de",
        }
        raw = self.observability_config.get("telegram_command_menu", {})
        return {**defaults, **raw}

    @property
    def coin_links_config(self) -> dict:
        defaults = {
            "enabled": True,
            "show_cmc": True,
            "show_gate": True,
            "show_tradingview": True,
            "inline_buttons_on_signals": True,
            "chart_image_on_executed_trades": True,
            "chart_bars": 48,
            "chart_timeframe": "4h",
        }
        raw = self.observability_config.get("coin_links", {})
        return {**defaults, **raw}

    @property
    def hermes_config(self) -> dict:
        return self._raw.get("hermes", {})

    @property
    def hermes_enabled(self) -> bool:
        return bool(self.hermes_config.get("enabled", False))

    @property
    def watchlist_quality_config(self) -> dict:
        """WQE-R11: defaults mode=off; unknown modes coerced via wqe_mode()."""
        defaults = {
            "mode": "off",
            "event_log": True,  # logs/wqe_events.jsonl when mode != off
            "min_buy_score": 0.40,
            "honor_memory_soft_block": True,
            "drop_t3": True,
            "vol_floors": {"t1_min_quote_vol_usd": 750_000},
            "memory": {
                "enabled": True,
                "prefer_boost": 0.15,
                "soft_penalty": 0.40,
                "soft_penalty_sensor_only": 0.15,
                "exclude_new_adds_on_soft_block": True,
                "apply_size_bias_to_score": True,
            },
            "ai": {
                "enabled": True,
                "mode": "shadow",
                "max_coins_per_cycle": 12,
                "max_adjust": 0.2,
                "require_evidence": True,
                "background_ai": False,
                "sort_by": "",
            },
        }
        raw = self._raw.get("watchlist_quality") or {}
        if not isinstance(raw, dict):
            raw = {}
        merged = {**defaults, **raw}
        for k in ("memory", "ai", "vol_floors"):
            if isinstance(defaults.get(k), dict):
                merged[k] = {**defaults[k], **(raw.get(k) if isinstance(raw.get(k), dict) else {})}
        return merged

    @property
    def architecture_config(self) -> dict:
        defaults = {
            "mode": "monolith",
            "redis_url": "redis://127.0.0.1:6379/0",
            "key_prefix": "aria:",
            "notification_mode": "async",
            "notification_rate_limit_sec": 1.0,
            "hermes_external": False,
            "min_hours_after_sell_before_rebuy": 4.0,
            "rebuy_after_stop_loss_hours": 24.0,
            "block_rebuy_if_last_sell_was_stop": True,
            "heartbeat_ttl_sec": 120,
            "heartbeat_warn_enabled": True,
            "use_signal_snapshot": False,
            "price_cache_enabled": True,
            "price_cache_ttl_sec": 120,
            "stale_price_max_age_sec": 300,
            "gate_ticker_snapshot_ttl_sec": 25,
            "ohlcv_cache_enabled": True,
            "ohlcv_cache_ttl_sec": {"15m": 60, "1h": 90, "4h": 120},
            "ohlcv_serve_from_larger": True,
            "funding_cache_ttl_sec": 300,
            "coin_query_webhook_enabled": True,
            "signal_webhook_enabled": True,
            "signal_webhook_token": "",
            "signal_event_ttl_sec": 3600,
            "signal_webhook_rate_limit_per_min": 10,
            "background_social_enabled": True,
            "background_backtest_enabled": True,
            "background_social_interval_sec": 0,
            "social_snapshot_max_age_sec": 300,
            "dedup_ttl_sec": 86400,
            "trading_engine_mode": "in_process",
            "ledger_lock_enabled": True,
            "ledger_lock_fail_closed": True,
            "ledger_lock_ttl_sec": 60,
            "ledger_lock_wait_sec": 15,
            "single_writer_lease_enabled": True,
            "lease_ttl_sec": 30,
            "lease_renew_sec": 10,
            "trade_intent_queue_enabled": False,
            "trade_intent_async_auto_only": True,
            "eval_queue_enabled": False,
            "eval_worker_poll_sec": 2.0,
            "eval_batch_size": 3,
            "eval_debounce_sec": 45,
            "eval_position_heartbeat_sec": 300,
            "eval_stale_sec": 7200,
            "eval_meta_interval_sec": 300,
            "eval_queue_max_len": 500,
            "ledger_backend": "local",
            "ledger_dual_write": False,
        }
        raw = self._raw.get("architecture", {})
        return {**defaults, **raw}

    @property
    def ledger_backend(self) -> str:
        return str(self.architecture_config.get("ledger_backend", "local"))

    @property
    def ledger_dual_write(self) -> bool:
        return bool(self.architecture_config.get("ledger_dual_write", False))

    @property
    def architecture_mode(self) -> str:
        return str(self.architecture_config.get("mode", "monolith"))

    @property
    def stale_price_max_age_sec(self) -> float:
        try:
            return float(self.architecture_config.get("stale_price_max_age_sec", 300) or 300)
        except (TypeError, ValueError):
            return 300.0

    @property
    def gate_ticker_snapshot_ttl_sec(self) -> float:
        try:
            return float(
                self.architecture_config.get("gate_ticker_snapshot_ttl_sec", 25) or 25
            )
        except (TypeError, ValueError):
            return 25.0

    @property
    def min_hours_after_sell_before_rebuy(self) -> float:
        arch = self.architecture_config
        risk = self.risk_config
        return float(
            arch.get("min_hours_after_sell_before_rebuy")
            or risk.get("min_hours_after_sell_before_rebuy")
            or 4.0
        )

    @property
    def hermes_live_evidence_config(self) -> dict:
        return self.hermes_config.get("live_evidence", {})

    def strategy_params(self, symbol: str, timeframe: str) -> dict:
        from strategies.registry import is_identity_strategy_entry

        for entry in self._raw.get("strategies", []):
            if entry.get("symbol") == symbol and entry.get("timeframe") == timeframe:
                # Identity must be {} like unlisted. _partial_sell_limits
                # (risk/risk_manager.py:2034) has no resolve fallback — returning
                # the bare identity dict would starve its defaults.
                if is_identity_strategy_entry(entry):
                    continue
                return entry
        return {}

    @property
    def entry_sensor_15m_config(self) -> dict:
        defaults = {
            "enabled": True,
            "mode": "shadow",
            "timeframe": "15m",
            "poll_interval_sec": 20,
            "exchange_only": True,
            "gate_only": True,  # legacy
            "market_cap_min_usd": 5_000_000,
            "watch_ttl_hours": 24,
            "setup_modes": ["buy_signal", "setup_zone", "trending", "watchlist"],
            "vol_spike_mult": 3.0,
            "vol_avg_period": 20,
            "ema_period": 9,
            "require_ema_breakout": False,
            "block_buy_if_rsi_4h_above": 65,
            "fakeout_min_body_atr_ratio": 0.3,
            "cooldown_after_reject_hours": 2,
            "max_watched_coins": 40,
            "min_poll_gap_sec_per_coin": 20,
            "ignore_aggression_boost": True,
            "max_usdt_absolute": 1000,
            "hold_override_by_mode": {
                "GRID": "slice_only",
                "HYBRID": "allow_with_conditions",
                "MOMENTUM": "block",
                "DEFENSIVE": "off",
            },
            # Memory gates (coin facts + soft_block) — proactive bad-name filter
            "memory_enabled": True,
            "memory_honor_soft_block": True,
            "memory_block_hard_negative": True,
            "memory_block_structure_risk": True,
            "memory_block_unlock": True,
            "memory_size_down_flow_only": True,
            "memory_flow_only_size_mult": 0.5,
            "memory_size_down_profit_taking": True,
            "memory_profit_taking_size_mult": 0.7,
            "shared_watchlist": {
                "mode": "off",
                "seed_sources": ["relative_strength", "quote_volume_24h"],
                "rank_by": "relative_strength",
                "entry_timeframe": "4h",
            },
        }
        raw = self._raw.get("entry_sensor_15m", {})
        merged = {**defaults, **raw}
        if "exchange_only" not in raw and "gate_only" in raw:
            merged["exchange_only"] = raw["gate_only"]
        return merged

    @property
    def entry_sensor_15m_enabled(self) -> bool:
        return bool(self.entry_sensor_15m_config.get("enabled", False))

    # ============================================================
    # NEW: Regime-aware adaptive system configuration (opt-in)
    # ============================================================
    # To enable: set "regime_detector": {"enabled": true, ...} and "strategy_allocator": {"enabled": true}
    # in config.json (or per-tenant). Extends (does not replace) volatility_tier / buy_regime.
    # See intelligence/regime_detector.py, strategy_allocator.py, strategies/grid.py
    # Logs: [Regime] ... will appear; regime info attached to SignalAnalysis for notifiers.
    # Backward compatible: defaults keep legacy behavior.

    @property
    def regime_detector_config(self) -> dict:
        defaults = {
            "enabled": False,  # opt-in (set true to activate adaptive regime switching)
            "tech_weight": 0.62,
            "sentiment_weight": 0.38,
            "cooldown_bars": 6,
            "hysteresis": 0.15,
            "sentiment_sources": ["lunarcrush", "santiment", "x", "fear_greed"],
            "dynamic_social": {
                "enabled": False,
                "min_sources": 2,
                "bull_sentiment_weight": 0.55,
                "bear_sentiment_weight": 0.48,
                "cmc_chorus_trust_mult": 1.25,
                "quotes_bull_min_conf": 80.0,
                "block_on_fusion_risk_off": True,
                "block_on_climax_harvest": True,
            },
            "regimes": {
                "RANGING": {"tech_score_range": [-0.4, 0.4]},
                "STRONG_UPTREND": {"tech_score_min": 0.55},
                "STRONG_DOWNTREND": {"tech_score_max": -0.55},
                "CHOPPY_HIGH_VOL": {"volatility_min": 0.7},
                "TRANSITION": {}
            }
        }
        raw = self._raw.get("regime_detector", {})
        return {**defaults, **raw}

    @property
    def strategy_allocator_config(self) -> dict:
        defaults = {
            "enabled": False,  # tied to regime_detector
            "neutral_sentiment_threshold": 0.35,
            "confirm_sentiment_threshold": 0.45,
            "defensive_sentiment_threshold": -0.55,
            # Experiment grid-share v1 (2026-08-10): was 0.6/0.4
            "default_grid_weight": 0.4,
            "default_momentum_weight": 0.6
        }
        raw = self._raw.get("strategy_allocator", {})
        return {**defaults, **raw}

    @property
    def grid_config(self) -> dict:
        defaults = {
            "enabled": True,
            # Plans / level hits on 1h; regime can stay on coin TF (often 4h)
            "level_timeframe": "1h",
            "use_bar_range_hits": True,
            "bar_lookback": 2,
            "default_spacing_atr_mult": 0.8,
            "re_center_atr_mult": 2.5,
            # Phase B: respect volatile_altcoin stable/volatile split
            "volatile_spacing_atr_mult": 1.15,
            "stable_spacing_atr_mult": 0.55,
            "meme_spacing_atr_mult": 1.25,
            "volatile_re_center_atr_mult": 3.2,
            "fee_aware": True,
            "max_levels": 12,
            # Staging: market slices feel live; real multi-limits later
            "use_limit_orders": False,
            "pure_grid_tiers": ["stable"],
            "pure_grid_classes": ["large_cap"],
            "hybrid_tiers": ["volatile"],
            "no_pure_grid_classes": ["meme"],
            # Sell soft-guard (staging)
            "sell_policy": {
                "enabled": True,
                "require_sell_above_center": True,
                # Harvest only above min gain (GRID+HYBRID). Soft underwater is opt-in.
                # 1.0 ≈ fee-aware floor; with green_buffer_pct 0.15 → ~+1.15% over entry.
                "min_sell_gain_pct": 1.0,
                "green_only_modes": ["GRID", "HYBRID"],
                "soft_underwater_modes": [],
                "underwater_max_slice": 0.12,
                "green_buffer_pct": 0.15,
                "block_recenter_below_entry": True,
                "re_center_max_drawdown_pct": 3.0,
                "allow_defensive_underwater": True,
                # Memory coin-facts (fail-open if memory down)
                "memory_enabled": True,
                "memory_hard_neg_min_gain_pct": 5.0,
                "memory_structure_min_gain_pct": 2.0,
                "memory_runner_hold_below_gain_pct": 8.0,
                "memory_flow_only_min_gain_pct": 0.0,
            },
        }
        raw = self._raw.get("grid", {})
        merged = {**defaults, **raw}
        # deep-merge sell_policy
        sp = dict(defaults.get("sell_policy") or {})
        sp.update(dict((raw or {}).get("sell_policy") or {}))
        merged["sell_policy"] = sp
        return merged

    @property
    def entry_sensor_15m_mode(self) -> str:
        return str(self.entry_sensor_15m_config.get("mode", "shadow")).strip().lower()

    @property
    def trading_profile(self) -> str | None:
        raw = self._raw.get("trading_profile")
        return str(raw).strip().lower() if raw else None

    @property
    def coin_filters_config(self) -> dict:
        from core.trading_profiles import coin_filters_config
        return coin_filters_config(self._raw)

    @property
    def multi_tenant_config(self) -> dict:
        defaults = {
            "enabled": False,
            "default_tenant": "default",
            "onboarding_enabled": True,
            "require_webhook_secret": True,
        }
        raw = self._raw.get("multi_tenant", {})
        return {**defaults, **raw}

    @property
    def entry_guard_config(self) -> dict:
        defaults = {
            "enabled": True,
            "sources": ["entry_sensor_15m"],
            "fresh_entry_window_minutes": 120,
            "vol_spike_mult": 2.0,
            "vol_exhaustion_15m_max": 0.85,
            "exhaustion_min_gain_pct": 5.0,
            "mega_pump_gain_pct": 12.0,
            "block_loss_sells_minutes": 15,
            "by_tier": {
                "meme": {"min_hold_minutes": 30, "min_gain_structure_pct": 6},
                "volatile": {"min_hold_minutes": 45, "min_gain_structure_pct": 8},
                "normal": {"min_hold_minutes": 60, "min_gain_structure_pct": 10},
                "large_cap": {"min_hold_minutes": 90, "min_gain_structure_pct": 12},
            },
        }
        raw = self._raw.get("entry_guard") or {}
        merged = {**defaults, **raw}
        if raw.get("by_tier"):
            merged["by_tier"] = {**defaults["by_tier"], **raw["by_tier"]}
        return merged

    @property
    def exit_sensor_config(self) -> dict:
        defaults = {
            "enabled": True,
            "mode": "live",
            "min_gain_pct": 7,
            "vol_avg_period": 20,
            "weakness_15m": {
                "enabled": True,
                "ema_period": 20,
                "min_gain_pct": 7,
            },
            "volume_climax": {
                "enabled": True,
                "vol_spike_min": 3.0,
                "upper_wick_min_pct": 55,
                "max_body_atr_ratio": 0.35,
                "near_high_tolerance_pct": 2.0,
                "min_gain_pct": 7,
            },
            "pullback": {
                "enabled": True,
                "min_drop_pct": 3.5,
                "require_vol_above_avg": True,
                "min_gain_pct": 6,
            },
            "btc_rs": {
                "enabled": True,
                "min_underperformance_pct": 2.0,
                "min_gain_pct": 7,
                "timeframe": "4h",
                "periods": 1,
            },
            "rsi_rollover_1h": {
                "enabled": True,
                "peak_rsi_min": 70,
                "current_rsi_max": 60,
                "min_gain_pct": 7,
            },
        }
        raw = self._raw.get("exit_sensor") or {}
        merged = {**defaults, **raw}
        for key in (
            "weakness_15m",
            "volume_climax",
            "pullback",
            "btc_rs",
            "rsi_rollover_1h",
        ):
            if key in raw:
                merged[key] = {**defaults[key], **raw[key]}
        return merged


def get_bot_config(tenant_id: str | None = None) -> BotConfig:
    return BotConfig(tenant_id=tenant_id)