"""Full DecisionEngine + CMC replay backtest for Hermes 2.0."""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from core.config import get_bot_config
from core.costs import COST_MODEL_VERSION, CostModel, trade_cost_fields
from core.models import MarketContext, SandboxMetrics
from hermes.backtester import BACKTESTER_MIN_BARS
from hermes.cmc_replay import load_posts_for_coin, signals_at_timestamp
from hermes.metrics import enrich_sandbox_metrics, sharpe_from_trades
from strategies.decision_engine import DecisionEngine
from strategies.positions import sell_fraction_for_signal


@dataclass
class PipelineBacktestResult:
    symbol: str
    timeframe: str
    params: dict
    metrics: SandboxMetrics
    trades: list = field(default_factory=list)
    equity_curve: list = field(default_factory=list)
    bars_tested: int = 0
    decision_buys: int = 0
    window_sell_pnl: float = 0.0
    window_sells: int = 0


class PipelineBacktester:
    """Bar-by-bar simulation through DecisionEngine with optional CMC replay."""

    def __init__(self, config=None):
        self.config = config or get_bot_config()
        self.hermes = self.config.hermes_config
        self.decision_engine = DecisionEngine()

    def run(
        self,
        symbol: str,
        timeframe: str,
        params: dict,
        ohlcv_df: pd.DataFrame,
        cmc_ttl_hours: float = 4.0,
        *,
        seed_bar: int | None = None,
        initial_position: dict | None = None,
        initial_sim_state: dict | None = None,
        window_start_ms: int | None = None,
        window_end_ms: int | None = None,
        window_metrics_only: bool = False,
        allow_buys: bool = True,
    ) -> PipelineBacktestResult:
        df = ohlcv_df.copy()
        if df is None or df.empty or len(df) < BACKTESTER_MIN_BARS:
            return PipelineBacktestResult(
                symbol=symbol,
                timeframe=timeframe,
                params=params,
                metrics=SandboxMetrics(),
                bars_tested=len(df) if df is not None else 0,
            )

        df = self._add_indicators(df)
        since_ms = int(df["ts"].iloc[0])
        until_ms = int(df["ts"].iloc[-1])
        cmc_posts = load_posts_for_coin(symbol, since_ms=since_ms, until_ms=until_ms + int(cmc_ttl_hours * 3600 * 1000))
        ttl_ms = int(cmc_ttl_hours * 3600 * 1000)
        trust = float(params.get("cmc_trust_score", 65.0))

        capital = float(self.hermes.get("initial_capital_usdt", 1000))
        usdt_per_trade = float(self.hermes.get("usdt_per_trade", 50))
        cm = CostModel.from_config(self.config, symbol=symbol)

        balance = capital
        position = {"amount": 0.0, "average_entry": 0.0}
        sim_state = {
            "last_rsi": 45.0,
            "last_ampel": "🟡",
            "rsi_sell_tiers_done": {},
        }

        loop_start = seed_bar if seed_bar is not None else 20
        if initial_position and float(initial_position.get("amount") or 0) > 0:
            position["amount"] = float(initial_position["amount"])
            position["average_entry"] = float(initial_position.get("average_entry") or 0)
            entry_cost = position["amount"] * position["average_entry"]
            balance = max(0.0, capital - entry_cost)
            if initial_sim_state:
                sim_state.update(dict(initial_sim_state))

        trades = []
        equity_curve = []
        peak_equity = capital
        max_drawdown_pct = 0.0
        decision_buys = 0
        window_sell_pnl = 0.0
        window_sells = 0

        coin = {"symbol": symbol, "timeframe": timeframe, "strategy_params": params}

        for i in range(loop_start, len(df)):
            row = df.iloc[i]
            price = float(row["close"])
            bar_ts = int(row["ts"])
            recent_vol = df["volume"].iloc[max(0, i - 3):i + 1].mean()
            long_vol = float(row["vol_avg"]) if row["vol_avg"] > 0 else 1.0
            vol_mult = recent_vol / long_vol if long_vol > 0 else 1.0

            open_positions = 1 if position["amount"] > 0 else 0
            market = MarketContext(
                symbol=symbol,
                timeframe=timeframe,
                current_price=price,
                rsi=float(row["rsi"]),
                lower_bb=float(row["lower"]),
                vol_multiplier=float(vol_mult),
                has_position=position["amount"] > 0,
                average_entry=position["average_entry"],
                open_positions=open_positions,
                strategy_params=params,
                sim_state=sim_state,
            )

            cmc_signals = signals_at_timestamp(cmc_posts, bar_ts, trust_score=trust, ttl_ms=ttl_ms)
            from services.entry_sensor_shadow import pause_shadow_publish

            with pause_shadow_publish():
                analysis = self.decision_engine.evaluate_with_market(
                    coin, market, cmc_signals=cmc_signals,
                )
            action = analysis.action if analysis else "HOLD"

            in_window = True
            if window_start_ms is not None and bar_ts < window_start_ms:
                in_window = False
            if window_end_ms is not None and bar_ts > window_end_ms:
                in_window = False

            if (
                allow_buys
                and action == "BUY"
                and position["amount"] <= 0
                and balance >= usdt_per_trade
            ):
                buy_fill = cm.simulate_buy(price, usdt=usdt_per_trade)
                if balance >= buy_fill.quote_net and buy_fill.qty_net > 0:
                    position["amount"] = buy_fill.qty_net
                    position["average_entry"] = buy_fill.quote_net / buy_fill.qty_net
                    balance -= buy_fill.quote_net
                    sim_state["rsi_sell_tiers_done"] = {}
                    decision_buys += 1
                    trade = {
                        "type": "BUY",
                        "price": buy_fill.fill_price,
                        "amount": buy_fill.qty_net,
                        "usdt": buy_fill.quote_net,
                        "bar": i,
                        "ts": bar_ts,
                        "sources": list(analysis.sources or []),
                        "cost_model": COST_MODEL_VERSION,
                        **trade_cost_fields(buy_fill),
                    }
                    if in_window or not window_metrics_only:
                        trades.append(trade)

            elif position["amount"] > 0 and action != "HOLD" and "SELL" in action:
                sell_fraction = sell_fraction_for_signal(action)
                if sell_fraction > 0:
                    entry = position["average_entry"]
                    sell_amount = position["amount"] * sell_fraction
                    sell_fill = cm.simulate_sell(price, sell_amount)
                    pnl = CostModel.realized_pnl(
                        qty_sold=sell_amount, avg_entry_net=entry, sell=sell_fill,
                    )
                    balance += sell_fill.quote_net
                    position["amount"] -= sell_amount
                    if position["amount"] < 1e-10:
                        position["amount"] = 0.0
                        position["average_entry"] = 0.0
                    tiers = dict(sim_state.get("rsi_sell_tiers_done") or {})
                    if "TP" in action.upper():
                        tiers["tp"] = True
                    elif "30" in action:
                        tiers["30"] = True
                    elif "20" in action:
                        tiers["20"] = True
                    sim_state["rsi_sell_tiers_done"] = tiers
                    trade = {
                        "type": "SELL",
                        "price": sell_fill.fill_price,
                        "amount": sell_amount,
                        "pnl": pnl,
                        "usdt_received": sell_fill.quote_net,
                        "bar": i,
                        "ts": bar_ts,
                        "action": action,
                        "cost_model": COST_MODEL_VERSION,
                        **trade_cost_fields(sell_fill),
                    }
                    trades.append(trade)
                    if in_window:
                        window_sell_pnl += pnl
                        window_sells += 1

            sim_state["last_rsi"] = float(row["rsi"])
            equity = balance + position["amount"] * price
            peak_equity = max(peak_equity, equity)
            if peak_equity > 0:
                max_drawdown_pct = max(max_drawdown_pct, (peak_equity - equity) / peak_equity * 100)
            equity_curve.append(equity)

        bars_tested = len(df) - loop_start
        metric_trades = trades
        if window_metrics_only and window_start_ms is not None:
            metric_trades = [
                t for t in trades
                if t.get("type") == "SELL"
                and window_start_ms <= int(t.get("ts", 0)) <= (window_end_ms or until_ms)
            ]
            sells = metric_trades
            realized_pnl = window_sell_pnl
            sell_count = window_sells
        else:
            from storage.order_ledger_v2 import pnl_for_sum

            sells = [t for t in trades if t.get("type") == "SELL"]
            realized_pnl = sum(pnl_for_sum(t) for t in sells)
            sell_count = len(sells)

        from storage.order_ledger_v2 import pnl_for_sum

        wins = [t for t in sells if pnl_for_sum(t) > 0]
        win_rate = (len(wins) / len(sells) * 100) if sells else 0.0
        equity = balance + position.get("amount", 0) * float(df.iloc[-1]["close"])

        metrics = SandboxMetrics(
            win_rate=round(win_rate, 1),
            sharpe=sharpe_from_trades(metric_trades if window_metrics_only else trades),
            max_drawdown_pct=round(max_drawdown_pct, 1),
            trades=sell_count,
            realized_pnl=round(realized_pnl, 2),
            equity=round(equity, 2),
        )
        metrics = enrich_sandbox_metrics(metrics, metric_trades if window_metrics_only else trades, bars_tested)

        return PipelineBacktestResult(
            symbol=symbol,
            timeframe=timeframe,
            params=params,
            metrics=metrics,
            trades=trades,
            equity_curve=equity_curve,
            bars_tested=bars_tested,
            decision_buys=decision_buys,
            window_sell_pnl=round(window_sell_pnl, 4),
            window_sells=window_sells,
        )

    def _add_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        import talib

        out = df.copy()
        out["rsi"] = talib.RSI(out["close"], timeperiod=14)
        _, _, out["lower"] = talib.BBANDS(out["close"], timeperiod=20)
        out["vol_avg"] = out["volume"].rolling(window=20).mean()
        return out.dropna()