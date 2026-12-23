"""
Motor de Backtesting Event-Driven & Walk-Forward Out-of-Sample com Custos Reais.

Simula fielmente o pipeline completo de produção:
- FeatureEngine causal + CUSUMFilter por vela fechada + PrimaryStrategy
- Retreinamento Walk-Forward Out-of-Sample do MetaLabeler Calibrado (Platt/Isotonic)
  com janela de Purge entre treino e teste (100% das ordens são fora da amostra!)
- Execução realista na abertura da barra seguinte (t + 1)
- Custos operacionais completos:
    * Spread Bid/Ask (histórico da barra MT5 ou configurável em pontos)
    * Slippage adverso na entrada e no acionamento de Stop Loss
    * Comissão ECN proporcional ao lote (ida e volta)
    * Swap / Rollover diário (com swap triplo nas quartas-feiras)
- Regras completas de portfólio via KellyRiskManager:
    * Dimensionamento Kelly calibrado + teto de margem livre
    * Filtro de correlação / exposição líquida por moeda (USD, EUR, JPY...)
    * Daily Loss Circuit Breaker + proteção dinâmica de Break-Even
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

from core.logger import get_logger
from data.features import CUSUMFilter, FeatureEngine
from risk.manager import KellyRiskManager
from strategies.ai_logic import MetaLabeler, PrimaryStrategy

logger = get_logger(__name__)


@dataclass
class SymbolSpec:
    """Especificação contratual de um símbolo para simulação precisa de PnL e margem."""

    symbol: str
    digits: int = 5
    point: float = 0.00001
    trade_tick_size: float = 0.00001
    trade_tick_value: float = 1.0
    trade_contract_size: float = 100000.0
    volume_min: float = 0.01
    volume_max: float = 100.0
    volume_step: float = 0.01

    def to_symbol_info(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "digits": self.digits,
            "point": self.point,
            "trade_tick_size": self.trade_tick_size,
            "trade_tick_value": self.trade_tick_value,
            "trade_contract_size": self.trade_contract_size,
            "volume_min": self.volume_min,
            "volume_max": self.volume_max,
            "volume_step": self.volume_step,
        }

    @classmethod
    def infer(cls, symbol: str, reference_price: float) -> "SymbolSpec":
        sym = symbol.upper().strip()
        clean = "".join(c for c in sym if c.isalpha())[:6]

        if clean.startswith("XAU"):
            return cls(
                symbol=symbol,
                digits=2,
                point=0.01,
                trade_tick_size=0.01,
                trade_tick_value=1.0,
                trade_contract_size=100.0,
            )

        if clean.endswith("JPY"):
            ref = max(reference_price, 1.0)
            # 1 ponto (0.001) em 1 lote (100.000) = 100 JPY -> convertido para USD
            tick_val_usd = 100.0 / ref if clean.startswith("USD") else 100.0 / 150.0
            return cls(
                symbol=symbol,
                digits=3,
                point=0.001,
                trade_tick_size=0.001,
                trade_tick_value=tick_val_usd,
                trade_contract_size=100000.0,
            )

        if clean.startswith("USD") and len(clean) == 6:
            # Ex.: USDCHF, USDCAD -> 1 ponto (0.00001) = 1 unidade da moeda cotada / preço
            ref = max(reference_price, 1e-6)
            return cls(
                symbol=symbol,
                digits=5,
                point=0.00001,
                trade_tick_size=0.00001,
                trade_tick_value=1.0 / ref,
                trade_contract_size=100000.0,
            )

        return cls(symbol=symbol)


@dataclass
class BacktestConfig:
    """Parâmetros de simulação e custos operacionais do Backtest Walk-Forward."""

    initial_balance: float = 10000.0
    leverage: int = 100
    spread_points: int = 12
    slippage_points: int = 3
    commission_per_lot: float = 7.0
    swap_per_lot_per_day: float = -2.5
    train_window_bars: int = 1500
    test_window_bars: int = 500
    purge_bars: int = 20
    max_holding_bars: int = 0
    max_positions: int = 4
    breakeven_trigger_r: float = 1.0
    breakeven_lock_points: int = 5
    use_cusum_gate: bool = True

    @classmethod
    def from_settings(cls, settings: Dict[str, Any]) -> "BacktestConfig":
        bt = settings.get("backtest", {})
        tr = settings.get("trading", {})
        rk = settings.get("risk", {})
        st = settings.get("strategy", {})
        return cls(
            initial_balance=float(bt.get("initial_balance", 10000.0)),
            leverage=int(bt.get("leverage", 100)),
            spread_points=int(bt.get("spread_points", 12)),
            slippage_points=int(bt.get("slippage_points", 3)),
            commission_per_lot=float(bt.get("commission_per_lot", 7.0)),
            swap_per_lot_per_day=float(bt.get("swap_per_lot_per_day", -2.5)),
            train_window_bars=int(bt.get("train_window_bars", 2500)),
            test_window_bars=int(bt.get("test_window_bars", 800)),
            purge_bars=int(st.get("max_bars_barrier", 20)),
            max_positions=int(tr.get("max_positions", 4)),
            breakeven_trigger_r=float(rk.get("breakeven_trigger_r", 1.0)),
            breakeven_lock_points=int(rk.get("breakeven_lock_points", 5)),
        )


@dataclass
class _OpenTrade:
    ticket: int
    symbol: str
    type: str  # 'BUY' ou 'SELL'
    side: int
    volume: float
    entry_time: pd.Timestamp
    entry_price: float
    sl: float
    tp: float
    initial_risk_dist: float
    prob: float
    margin_used: float
    commission_paid: float
    spread_slippage_cost: float
    swap_accumulated: float = 0.0
    bars_held: int = 0
    moved_to_be: bool = False
    last_mark_price: float = 0.0

    def to_position_dict(self) -> Dict[str, Any]:
        return {
            "ticket": self.ticket,
            "symbol": self.symbol,
            "type": self.type,
            "volume": self.volume,
            "price_open": self.entry_price,
            "sl": self.sl,
            "tp": self.tp,
        }


@dataclass
class BacktestResult:
    """Relatório consolidado de performance líquida e métricas institucionais."""

    initial_balance: float
    final_balance: float
    net_profit: float
    net_return_pct: float
    gross_profit: float
    gross_loss: float
    total_commission: float
    total_swap: float
    total_spread_slippage_cost: float
    total_costs: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    payoff_ratio: float
    profit_factor: float
    expectancy_per_trade: float
    max_drawdown_abs: float
    max_drawdown_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    folds_completed: int
    trades: List[Dict[str, Any]] = field(default_factory=list)
    equity_curve: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))

    def trades_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(self.trades)

    def format_report(self) -> str:
        lines = [
            "=" * 72,
            "   RELATÓRIO DE BACKTEST WALK-FORWARD OUT-OF-SAMPLE (CUSTOS REAIS)   ",
            "=" * 72,
            f"Capital Inicial          : ${self.initial_balance:,.2f}",
            f"Capital Final Líquido    : ${self.final_balance:,.2f}",
            f"Lucro Líquido            : ${self.net_profit:+,.2f} ({self.net_return_pct:+.2f}%)",
            f"Lucro Bruto / Perda Bruta: ${self.gross_profit:,.2f} / -${abs(self.gross_loss):,.2f}",
            "-" * 72,
            f"Custos Operacionais Totais: ${self.total_costs:,.2f}",
            f"  • Spread + Slippage     : ${self.total_spread_slippage_cost:,.2f}",
            f"  • Comissões ECN         : ${self.total_commission:,.2f}",
            f"  • Swap / Rollover       : ${self.total_swap:+,.2f}",
            "-" * 72,
            f"Janelas Walk-Forward     : {self.folds_completed}",
            f"Total de Operações       : {self.total_trades} ({self.winning_trades} gains / {self.losing_trades} losses)",
            f"Taxa de Acerto (Win Rate): {self.win_rate:.2%}",
            f"Payoff Ratio (Gain/Loss) : {self.payoff_ratio:.2f}",
            f"Profit Factor Líquido    : {self.profit_factor:.2f}",
            f"Expectativa / Trade      : ${self.expectancy_per_trade:+,.2f}",
            "-" * 72,
            f"Max Drawdown             : ${self.max_drawdown_abs:,.2f} ({self.max_drawdown_pct:.2f}%)",
            f"Sharpe Ratio (Anualizado): {self.sharpe_ratio:.2f}",
            f"Sortino Ratio (Anualiz.) : {self.sortino_ratio:.2f}",
            f"Calmar Ratio             : {self.calmar_ratio:.2f}",
            "=" * 72,
        ]
        return "\n".join(lines)


class WalkForwardBacktester:
    """
    Simulador Walk-Forward Multi-Ativo com re-treino periódico sem vazamento de futuro.
    """

    def __init__(
        self,
        settings: Dict[str, Any],
        backtest_config: Optional[BacktestConfig] = None,
        symbol_specs: Optional[Dict[str, SymbolSpec]] = None,
    ):
        self.settings = settings
        self.bt_cfg = backtest_config or BacktestConfig.from_settings(settings)
        self.custom_specs = symbol_specs or {}

        st = settings["strategy"]
        rk = settings["risk"]
        ml = settings["ml"]

        self.feature_engine = FeatureEngine(
            ema_period=st["ema_period"],
            rsi_period=st["rsi_period"],
            atr_period=st["atr_period"],
        )
        self.primary_strategy = PrimaryStrategy(
            ema_period=st["ema_period"],
            rsi_period=st["rsi_period"],
            rsi_overbought=st["rsi_overbought"],
            rsi_oversold=st["rsi_oversold"],
            sl_atr_mult=rk["stop_loss_atr_multiplier"],
            tp_atr_mult=rk["take_profit_atr_multiplier"],
            adx_threshold=st.get("adx_threshold", 20.0),
        )
        self.meta_threshold = float(st["meta_model_threshold"])
        self.cusum_threshold = float(st["cusum_threshold"])
        self.cusum_drift = float(st["cusum_drift"])
        self.ml_cfg = ml
        self.risk_cfg = rk

    @staticmethod
    def _calc_pnl_currency(
        side: int,
        entry_price: float,
        exit_price: float,
        volume: float,
        spec: SymbolSpec,
    ) -> float:
        price_diff = (exit_price - entry_price) if side == 1 else (entry_price - exit_price)
        ticks = price_diff / spec.trade_tick_size
        return float(ticks * spec.trade_tick_value * volume)

    def _calc_margin_per_lot(self, price: float, spec: SymbolSpec) -> float:
        sym = spec.symbol.upper()
        clean = "".join(c for c in sym if c.isalpha())[:6]
        lev = max(1, self.bt_cfg.leverage)
        if clean.startswith("USD"):
            return spec.trade_contract_size / lev
        return (spec.trade_contract_size * price) / lev

    def run(self, market_data: Dict[str, pd.DataFrame]) -> BacktestResult:
        """
        Executa o backtest Walk-Forward sobre um dicionário {symbol: df_ohlcv}.
        """
        prepared: Dict[str, pd.DataFrame] = {}
        specs: Dict[str, SymbolSpec] = {}

        for sym, raw_df in market_data.items():
            if raw_df is None or raw_df.empty:
                continue
            df_sorted = raw_df.sort_index()
            feat_df = self.feature_engine.create_ml_features(
                self.feature_engine.calculate_indicators(df_sorted)
            )
            if len(feat_df) < (self.bt_cfg.train_window_bars + 50):
                logger.warning(
                    f"Backtest: {sym} possui {len(feat_df)} barras úteis "
                    f"(mínimo recomendado: {self.bt_cfg.train_window_bars + 50})."
                )
            if len(feat_df) >= 120:
                feat_df["primary_sig"] = self.primary_strategy.generate_signal_series(feat_df)
                prepared[sym] = feat_df
                specs[sym] = self.custom_specs.get(sym) or SymbolSpec.infer(
                    sym, float(feat_df["close"].iloc[-1])
                )

        if not prepared:
            raise ValueError("Nenhum ativo com histórico suficiente para executar o Backtest.")

        # Constrói linha do tempo unificada ordenada
        all_timestamps = sorted(
            set().union(*(df.index.tolist() for df in prepared.values()))
        )
        n_total_ts = len(all_timestamps)

        train_win = min(self.bt_cfg.train_window_bars, max(80, int(n_total_ts * 0.6)))
        test_win = min(self.bt_cfg.test_window_bars, max(30, n_total_ts - train_win - self.bt_cfg.purge_bars))
        purge = max(1, min(self.bt_cfg.purge_bars, max(1, (n_total_ts - train_win) // 4)))

        if train_win + purge >= n_total_ts:
            raise ValueError(
                f"Histórico curto demais ({n_total_ts} timestamps) para janela de treino ({train_win}) + purge ({purge})."
            )

        # Pré-calcula probabilidades Out-of-Sample janela a janela (Walk-Forward)
        oos_prob_buy: Dict[str, pd.Series] = {
            sym: pd.Series(np.nan, index=df.index, dtype=float)
            for sym, df in prepared.items()
        }
        oos_prob_sell: Dict[str, pd.Series] = {
            sym: pd.Series(np.nan, index=df.index, dtype=float)
            for sym, df in prepared.items()
        }

        folds_completed = 0
        cursor = train_win + purge
        first_oos_ts = all_timestamps[cursor]

        while cursor < n_total_ts:
            train_start_idx = max(0, cursor - purge - train_win)
            train_end_ts = all_timestamps[cursor - purge - 1]
            test_start_ts = all_timestamps[cursor]
            test_end_idx = min(n_total_ts - 1, cursor + test_win - 1)
            test_end_ts = all_timestamps[test_end_idx]

            train_start_ts = all_timestamps[train_start_idx]
            train_slices = [
                df.loc[(df.index >= train_start_ts) & (df.index <= train_end_ts)]
                for df in prepared.values()
            ]
            train_slices = [s for s in train_slices if len(s) >= 40]

            fold_labeler = MetaLabeler(
                n_estimators=int(self.ml_cfg.get("n_estimators", 100)),
                max_depth=int(self.ml_cfg.get("max_depth", 6)),
                min_samples_split=int(self.ml_cfg.get("min_samples_split", 40)),
                random_state=int(self.ml_cfg.get("random_state", 42)),
                model_path="models/_backtest_in_memory.pkl",
                calibration_method=self.ml_cfg.get("calibration_method", "sigmoid"),
            )
            # Limpa qualquer estado carregado de disco para garantir isolamento 100% OOS
            fold_labeler.models = {}
            fold_labeler.is_trained = False

            sl_m = float(self.risk_cfg["stop_loss_atr_multiplier"])
            tp_m = float(self.risk_cfg["take_profit_atr_multiplier"])

            r_buy = fold_labeler.train(
                datasets=train_slices,
                side=1,
                sl_mult=sl_m,
                tp_mult=tp_m,
                max_bars=purge,
                primary_strategy=self.primary_strategy,
                save_to_disk=False,
            )
            r_sell = fold_labeler.train(
                datasets=train_slices,
                side=-1,
                sl_mult=sl_m,
                tp_mult=tp_m,
                max_bars=purge,
                primary_strategy=self.primary_strategy,
                save_to_disk=False,
            )

            if r_buy.get("success") or r_sell.get("success"):
                folds_completed += 1

            for sym, df in prepared.items():
                test_mask = (df.index >= test_start_ts) & (df.index <= test_end_ts)
                if not test_mask.any():
                    continue
                df_test = df.loc[test_mask]
                if fold_labeler.has_side_model(1):
                    oos_prob_buy[sym].loc[test_mask] = fold_labeler.predict_probabilities_batch(
                        df_test, side=1
                    )
                if fold_labeler.has_side_model(-1):
                    oos_prob_sell[sym].loc[test_mask] = fold_labeler.predict_probabilities_batch(
                        df_test, side=-1
                    )

            cursor = test_end_idx + 1

        # Inicializa estado de simulação de portfólio no período Out-of-Sample
        risk_manager = KellyRiskManager(
            kelly_fraction=self.risk_cfg["kelly_fraction"],
            max_risk_per_trade=self.risk_cfg["max_risk_per_trade"],
            estimated_win_rate=self.risk_cfg["estimated_win_rate"],
            min_kelly_exposure=self.risk_cfg["min_kelly_exposure"],
            max_kelly_exposure=self.risk_cfg["max_kelly_exposure"],
            max_drawdown_pct=self.risk_cfg.get("max_drawdown_pct", 20.0),
            max_margin_usage_pct=self.risk_cfg.get("max_margin_usage_pct", 0.50),
            max_daily_loss_pct=self.risk_cfg.get("max_daily_loss_pct", 5.0),
            max_currency_exposure=self.risk_cfg.get("max_currency_exposure", 2),
        )

        cusum_filters: Dict[str, CUSUMFilter] = {}
        for sym, df in prepared.items():
            cf = CUSUMFilter(threshold=self.cusum_threshold, drift=self.cusum_drift)
            pre_oos = df.loc[df.index < first_oos_ts, "log_return"]
            cf.warmup(pre_oos)
            cusum_filters[sym] = cf

        balance = float(self.bt_cfg.initial_balance)
        open_trades: List[_OpenTrade] = []
        pending_signals: Dict[str, Dict[str, Any]] = {}
        closed_trades: List[Dict[str, Any]] = []
        equity_records: List[tuple[pd.Timestamp, float]] = []

        next_ticket = 1
        current_day: Optional[date] = None
        daily_realized_pnl = 0.0

        sl_mult = float(self.risk_cfg["stop_loss_atr_multiplier"])
        tp_mult = float(self.risk_cfg["take_profit_atr_multiplier"])

        oos_timestamps = [ts for ts in all_timestamps if ts >= first_oos_ts]

        for ts in oos_timestamps:
            ts_date = ts.date() if hasattr(ts, "date") else None

            # Virada de dia: reseta PnL realizado diário e aplica Swap/Rollover às posições abertas
            if ts_date is not None and current_day is not None and ts_date != current_day:
                # Quarta-feira -> Quinta-feira aplica swap triplo padrão do mercado Forex
                rollover_mult = 3.0 if current_day.weekday() == 2 else 1.0
                daily_realized_pnl = 0.0
                for tr in open_trades:
                    swap_charge = self.bt_cfg.swap_per_lot_per_day * tr.volume * rollover_mult
                    tr.swap_accumulated += swap_charge
                    balance += swap_charge
                    daily_realized_pnl += swap_charge

            if ts_date is not None:
                current_day = ts_date

            # 1. Atualiza posições abertas (SL / TP / Tempo / Break-Even) na barra atual
            still_open: List[_OpenTrade] = []
            for tr in open_trades:
                df_sym = prepared[tr.symbol]
                if ts not in df_sym.index:
                    still_open.append(tr)
                    continue

                bar = df_sym.loc[ts]
                spec = specs[tr.symbol]
                spread_pts = (
                    float(bar["spread"])
                    if ("spread" in bar.index and float(bar["spread"]) > 0)
                    else float(self.bt_cfg.spread_points)
                )
                spread_price = spread_pts * spec.point
                slip_price = self.bt_cfg.slippage_points * spec.point

                bid_o = float(bar["open"])
                bid_h = float(bar["high"])
                bid_l = float(bar["low"])
                bid_c = float(bar["close"])

                ask_o = bid_o + spread_price
                ask_h = bid_h + spread_price
                ask_l = bid_l + spread_price
                ask_c = bid_c + spread_price

                tr.bars_held += 1
                tr.last_mark_price = bid_c if tr.side == 1 else ask_c

                exit_price: Optional[float] = None
                exit_reason = ""
                extra_slip_cost = 0.0

                if tr.side == 1:
                    if bid_l <= tr.sl:
                        raw_exit = min(bid_o, tr.sl)
                        exit_price = raw_exit - slip_price
                        extra_slip_cost = self._calc_pnl_currency(
                            1, exit_price, raw_exit, tr.volume, spec
                        )
                        exit_reason = "BE" if tr.moved_to_be else "SL"
                    elif bid_h >= tr.tp:
                        exit_price = max(bid_o, tr.tp)
                        exit_reason = "TP"
                    elif (
                        self.bt_cfg.max_holding_bars > 0
                        and tr.bars_held >= self.bt_cfg.max_holding_bars
                    ):
                        exit_price = bid_c - slip_price
                        extra_slip_cost = self._calc_pnl_currency(
                            1, exit_price, bid_c, tr.volume, spec
                        )
                        exit_reason = "TIME"
                    elif (
                        self.bt_cfg.breakeven_trigger_r > 0.0
                        and not tr.moved_to_be
                        and (bid_h - tr.entry_price)
                        >= self.bt_cfg.breakeven_trigger_r * tr.initial_risk_dist
                    ):
                        new_sl = round(
                            tr.entry_price + self.bt_cfg.breakeven_lock_points * spec.point,
                            spec.digits,
                        )
                        if new_sl > tr.sl:
                            tr.sl = new_sl
                            tr.moved_to_be = True
                else:
                    if ask_h >= tr.sl:
                        raw_exit = max(ask_o, tr.sl)
                        exit_price = raw_exit + slip_price
                        extra_slip_cost = self._calc_pnl_currency(
                            -1, raw_exit, exit_price, tr.volume, spec
                        )
                        exit_reason = "BE" if tr.moved_to_be else "SL"
                    elif ask_l <= tr.tp:
                        exit_price = min(ask_o, tr.tp)
                        exit_reason = "TP"
                    elif (
                        self.bt_cfg.max_holding_bars > 0
                        and tr.bars_held >= self.bt_cfg.max_holding_bars
                    ):
                        exit_price = ask_c + slip_price
                        extra_slip_cost = self._calc_pnl_currency(
                            -1, ask_c, exit_price, tr.volume, spec
                        )
                        exit_reason = "TIME"
                    elif (
                        self.bt_cfg.breakeven_trigger_r > 0.0
                        and not tr.moved_to_be
                        and (tr.entry_price - ask_l)
                        >= self.bt_cfg.breakeven_trigger_r * tr.initial_risk_dist
                    ):
                        new_sl = round(
                            tr.entry_price - self.bt_cfg.breakeven_lock_points * spec.point,
                            spec.digits,
                        )
                        if new_sl < tr.sl:
                            tr.sl = new_sl
                            tr.moved_to_be = True

                if exit_price is not None:
                    price_pnl = self._calc_pnl_currency(
                        tr.side, tr.entry_price, exit_price, tr.volume, spec
                    )
                    balance += price_pnl
                    daily_realized_pnl += price_pnl
                    net_trade_pnl = price_pnl - tr.commission_paid + tr.swap_accumulated
                    total_spread_slip = tr.spread_slippage_cost + max(0.0, extra_slip_cost)
                    # PnL bruto teórico antes de spread/slippage/comissão/swap
                    gross_before_costs = net_trade_pnl + tr.commission_paid - tr.swap_accumulated + total_spread_slip

                    closed_trades.append(
                        {
                            "ticket": tr.ticket,
                            "symbol": tr.symbol,
                            "type": tr.type,
                            "volume": tr.volume,
                            "entry_time": tr.entry_time,
                            "exit_time": ts,
                            "entry_price": round(tr.entry_price, spec.digits),
                            "exit_price": round(exit_price, spec.digits),
                            "prob": tr.prob,
                            "bars_held": tr.bars_held,
                            "exit_reason": exit_reason,
                            "gross_pnl": gross_before_costs,
                            "commission": tr.commission_paid,
                            "swap": tr.swap_accumulated,
                            "spread_slippage_cost": total_spread_slip,
                            "net_pnl": net_trade_pnl,
                        }
                    )
                else:
                    still_open.append(tr)

            open_trades = still_open

            # 2. Executa sinais pendentes da barra anterior na ABERTURA (open) da barra atual
            if pending_signals:
                for sym in list(pending_signals.keys()):
                    df_sym = prepared[sym]
                    if ts not in df_sym.index:
                        continue
                    sig = pending_signals.pop(sym)
                    if any(t.symbol == sym for t in open_trades):
                        continue

                    bar = df_sym.loc[ts]
                    spec = specs[sym]
                    spread_pts = (
                        float(bar["spread"])
                        if ("spread" in bar.index and float(bar["spread"]) > 0)
                        else float(self.bt_cfg.spread_points)
                    )
                    spread_price = spread_pts * spec.point
                    slip_price = self.bt_cfg.slippage_points * spec.point
                    bid_o = float(bar["open"])

                    side = int(sig["side"])
                    action = "BUY" if side == 1 else "SELL"
                    atr = float(sig["atr"])

                    # BUY entra no Ask + slippage; SELL entra no Bid - slippage
                    fill_price = (
                        (bid_o + spread_price + slip_price)
                        if side == 1
                        else (bid_o - slip_price)
                    )
                    sl_dist = sl_mult * atr
                    tp_dist = tp_mult * atr
                    sl_price = (fill_price - sl_dist) if side == 1 else (fill_price + sl_dist)
                    tp_price = (fill_price + tp_dist) if side == 1 else (fill_price - tp_dist)

                    # Patrimônio e margem livre atuais antes da nova ordem
                    floating_pnl = sum(
                        self._calc_pnl_currency(
                            t.side, t.entry_price, t.last_mark_price, t.volume, specs[t.symbol]
                        )
                        for t in open_trades
                    )
                    equity = balance + floating_pnl
                    used_margin = sum(t.margin_used for t in open_trades)
                    margin_free = max(0.0, equity - used_margin)
                    margin_per_lot = self._calc_margin_per_lot(fill_price, spec)

                    payoff = risk_manager.calculate_payoff_ratio(fill_price, sl_price, tp_price)
                    sizing = risk_manager.calculate_position_size(
                        account_balance=balance,
                        entry_price=fill_price,
                        stop_loss=sl_price,
                        symbol_info=spec.to_symbol_info(),
                        win_rate=float(sig["prob"]),
                        payoff_ratio=payoff,
                        margin_free=margin_free,
                        margin_per_lot=margin_per_lot,
                    )
                    if not sizing["valid"]:
                        continue

                    vol = float(sizing["volume"])
                    req_margin = vol * margin_per_lot
                    pos_dicts = [t.to_position_dict() for t in open_trades]

                    val = risk_manager.validate_trade(
                        account_balance=balance,
                        account_equity=equity,
                        existing_positions=len(open_trades),
                        max_positions=self.bt_cfg.max_positions,
                        proposed_risk=sizing["risk_amount"],
                        margin_free=margin_free,
                        required_margin=req_margin,
                        symbol=sym,
                        action=action,
                        open_positions_list=pos_dicts,
                        daily_realized_pnl=daily_realized_pnl,
                        current_time=ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else None,
                    )
                    if not val["approved"]:
                        continue

                    # Deduz comissão round-turn no ato da abertura (padrão ECN)
                    commission = self.bt_cfg.commission_per_lot * vol
                    balance -= commission
                    daily_realized_pnl -= commission

                    # Custo implícito de entrada (spread pago no BUY/fechamento SELL + slippage)
                    entry_cost_pts = (spread_pts + self.bt_cfg.slippage_points) * spec.point
                    entry_spread_slip_usd = (
                        (entry_cost_pts / spec.trade_tick_size) * spec.trade_tick_value * vol
                    )

                    bid_c = float(bar["close"])
                    mark_now = bid_c if side == 1 else (bid_c + spread_price)

                    open_trades.append(
                        _OpenTrade(
                            ticket=next_ticket,
                            symbol=sym,
                            type=action,
                            side=side,
                            volume=vol,
                            entry_time=ts,
                            entry_price=fill_price,
                            sl=sl_price,
                            tp=tp_price,
                            initial_risk_dist=sl_dist,
                            prob=float(sig["prob"]),
                            margin_used=req_margin,
                            commission_paid=commission,
                            spread_slippage_cost=entry_spread_slip_usd,
                            last_mark_price=mark_now,
                        )
                    )
                    next_ticket += 1

            # 3. Avalia fechamento da vela atual `ts` para gerar sinais para `ts + 1`
            for sym, df_sym in prepared.items():
                if ts not in df_sym.index:
                    continue
                bar = df_sym.loc[ts]
                fired, _ = cusum_filters[sym].update(float(bar["log_return"]), ts)
                if self.bt_cfg.use_cusum_gate and not fired:
                    continue
                if any(t.symbol == sym for t in open_trades):
                    continue

                p_sig = int(bar["primary_sig"])
                if p_sig == 0:
                    continue

                prob = (
                    float(oos_prob_buy[sym].loc[ts])
                    if p_sig == 1
                    else float(oos_prob_sell[sym].loc[ts])
                )
                if np.isnan(prob) or prob < self.meta_threshold:
                    continue

                pending_signals[sym] = {
                    "side": p_sig,
                    "prob": prob,
                    "atr": float(bar["atr"]),
                }

            # 4. Marcação a mercado do patrimônio ao fim de `ts`
            floating_end = sum(
                self._calc_pnl_currency(
                    t.side, t.entry_price, t.last_mark_price, t.volume, specs[t.symbol]
                )
                for t in open_trades
            )
            equity_records.append((ts, balance + floating_end))

        # Liquida posições remanescentes ao fim do período para fechamento contábil exato
        if open_trades and oos_timestamps:
            last_ts = oos_timestamps[-1]
            for tr in open_trades:
                spec = specs[tr.symbol]
                price_pnl = self._calc_pnl_currency(
                    tr.side, tr.entry_price, tr.last_mark_price, tr.volume, spec
                )
                balance += price_pnl
                net_trade_pnl = price_pnl - tr.commission_paid + tr.swap_accumulated
                gross_before_costs = (
                    net_trade_pnl
                    + tr.commission_paid
                    - tr.swap_accumulated
                    + tr.spread_slippage_cost
                )
                closed_trades.append(
                    {
                        "ticket": tr.ticket,
                        "symbol": tr.symbol,
                        "type": tr.type,
                        "volume": tr.volume,
                        "entry_time": tr.entry_time,
                        "exit_time": last_ts,
                        "entry_price": round(tr.entry_price, spec.digits),
                        "exit_price": round(tr.last_mark_price, spec.digits),
                        "prob": tr.prob,
                        "bars_held": tr.bars_held,
                        "exit_reason": "EOD",
                        "gross_pnl": gross_before_costs,
                        "commission": tr.commission_paid,
                        "swap": tr.swap_accumulated,
                        "spread_slippage_cost": tr.spread_slippage_cost,
                        "net_pnl": net_trade_pnl,
                    }
                )
            equity_records[-1] = (last_ts, balance)

        return self._compile_metrics(
            closed_trades=closed_trades,
            equity_records=equity_records,
            final_balance=balance,
            folds_completed=folds_completed,
        )

    def _compile_metrics(
        self,
        closed_trades: List[Dict[str, Any]],
        equity_records: List[tuple[pd.Timestamp, float]],
        final_balance: float,
        folds_completed: int,
    ) -> BacktestResult:
        init_bal = float(self.bt_cfg.initial_balance)
        net_profit = final_balance - init_bal
        net_ret_pct = (net_profit / init_bal) * 100.0 if init_bal > 0 else 0.0

        if equity_records:
            eq_idx, eq_vals = zip(*equity_records)
            eq_series = pd.Series(eq_vals, index=pd.DatetimeIndex(eq_idx), dtype=float)
        else:
            eq_series = pd.Series([init_bal], dtype=float)

        # Drawdown máximo sobre a curva de equity marcada a mercado
        running_peak = eq_series.cummax().replace(0.0, 1e-9)
        dd_abs_series = running_peak - eq_series
        dd_pct_series = (dd_abs_series / running_peak) * 100.0
        max_dd_abs = float(dd_abs_series.max()) if len(dd_abs_series) else 0.0
        max_dd_pct = float(dd_pct_series.max()) if len(dd_pct_series) else 0.0

        total_trades = len(closed_trades)
        net_pnls = np.array([t["net_pnl"] for t in closed_trades], dtype=float) if total_trades else np.array([])
        wins = net_pnls[net_pnls > 0.0]
        losses = net_pnls[net_pnls <= 0.0]

        winning_trades = int(len(wins))
        losing_trades = int(len(losses))
        win_rate = (winning_trades / total_trades) if total_trades > 0 else 0.0

        sum_wins = float(wins.sum()) if winning_trades > 0 else 0.0
        sum_losses_abs = float(abs(losses.sum())) if losing_trades > 0 else 0.0

        avg_win = float(wins.mean()) if winning_trades > 0 else 0.0
        avg_loss_abs = float(abs(losses.mean())) if losing_trades > 0 else 0.0
        payoff_ratio = (avg_win / avg_loss_abs) if avg_loss_abs > 0 else 0.0
        profit_factor = (
            (sum_wins / sum_losses_abs)
            if sum_losses_abs > 0
            else (99.99 if sum_wins > 0 else 0.0)
        )
        expectancy = float(net_pnls.mean()) if total_trades > 0 else 0.0

        total_comm = float(sum(t["commission"] for t in closed_trades))
        total_swap = float(sum(t["swap"] for t in closed_trades))
        total_sp_sl = float(sum(t["spread_slippage_cost"] for t in closed_trades))
        # Custo líquido total = comissões + spread/slippage - eventual swap positivo (ou + swap negativo)
        total_costs = total_comm + total_sp_sl - min(0.0, total_swap)

        gross_pos = float(sum(max(0.0, t["gross_pnl"]) for t in closed_trades))
        gross_neg = float(sum(min(0.0, t["gross_pnl"]) for t in closed_trades))

        # Sharpe, Sortino e Calmar anualizados (baseados em retornos diários da curva de equity)
        sharpe = 0.0
        sortino = 0.0
        calmar = 0.0
        if isinstance(eq_series.index, pd.DatetimeIndex) and len(eq_series) > 2:
            daily_eq = eq_series.resample("1D").last().dropna()
            daily_rets = daily_eq.pct_change().dropna()
            if len(daily_rets) >= 3:
                mean_r = float(daily_rets.mean())
                std_r = float(daily_rets.std())
                if std_r > 1e-12:
                    sharpe = float((mean_r / std_r) * np.sqrt(252.0))
                downside = daily_rets[daily_rets < 0.0]
                down_std = float(np.sqrt(np.mean(np.square(downside)))) if len(downside) > 0 else 0.0
                if down_std > 1e-12:
                    sortino = float((mean_r / down_std) * np.sqrt(252.0))

            span_days = max(1.0, (eq_series.index[-1] - eq_series.index[0]).total_seconds() / 86400.0)
            if final_balance <= 0:
                annualized_ret_pct = -100.0
            elif span_days >= 365.0:
                annualized_ret_pct = (((final_balance / init_bal) ** (365.0 / span_days)) - 1.0) * 100.0
            else:
                annualized_ret_pct = net_ret_pct * (365.0 / max(span_days, 30.0))
            if max_dd_pct > 1e-6:
                calmar = float(annualized_ret_pct / max_dd_pct)

        return BacktestResult(
            initial_balance=init_bal,
            final_balance=final_balance,
            net_profit=net_profit,
            net_return_pct=net_ret_pct,
            gross_profit=gross_pos,
            gross_loss=gross_neg,
            total_commission=total_comm,
            total_swap=total_swap,
            total_spread_slippage_cost=total_sp_sl,
            total_costs=total_costs,
            total_trades=total_trades,
            winning_trades=winning_trades,
            losing_trades=losing_trades,
            win_rate=win_rate,
            payoff_ratio=payoff_ratio,
            profit_factor=profit_factor,
            expectancy_per_trade=expectancy,
            max_drawdown_abs=max_dd_abs,
            max_drawdown_pct=max_dd_pct,
            sharpe_ratio=sharpe,
            sortino_ratio=sortino,
            calmar_ratio=calmar,
            folds_completed=folds_completed,
            trades=closed_trades,
            equity_curve=eq_series,
        )
