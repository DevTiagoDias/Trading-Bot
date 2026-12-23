"""
Suíte de testes unitários e de integração do Trading Bot Quantitativo v4.

Valida:
1. Segurança de configuração (.json sem segredos + sobrescrita via env/.env).
2. FeatureEngine: presença de macd_signal, invariância de escala e ausência de look-ahead bias.
3. CUSUMFilter: deduplicação estrita por timestamp de vela fechada e warm-up.
4. PrimaryStrategy + MetaLabeler: geração real de sinais BUY/SELL, persistência independente
   dos dois lados (sem sobrescrita) e ausência de colunas faltantes.
5. KellyRiskManager: bloqueio em Kelly <= 0, teto por margem livre e precisão Decimal.
6. OrderManager + TelegramBot: normalização de digits/stops, não-retry em 10019/10027,
   fallback de filling mode e comandos /status, /fechar e /fechar_todas sem ValueError.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import numpy as np
import pandas as pd
import pytest

from core.config import load_settings
from core.telegram import TelegramBot
from data.features import BarrierLabeler, CUSUMFilter, FeatureEngine
from execution import order_manager as om_module
from execution.order_manager import OrderManager
from risk.manager import KellyRiskManager
from strategies.ai_logic import AITradingLogic, MetaLabeler, PrimaryStrategy


def _make_synthetic_ohlcv(
    n_bars: int = 700,
    base_price: float = 1.1000,
    trend: str = "mixed",
    seed: int = 42,
) -> pd.DataFrame:
    """Gera série OHLCV realista com DatetimeIndex M15."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-05 00:00:00", periods=n_bars, freq="15min")

    if trend == "up":
        drift = np.full(n_bars, 0.00045)
        # Pequeno pullback antes do impulso final para manter RSI < 75 e MACD cruzando para cima
        drift[-25:-8] = -0.00025
        drift[-8:] = 0.00090
        noise = rng.normal(0.0, 0.0002, size=n_bars)
        log_ret = drift + noise
    elif trend == "down":
        drift = np.full(n_bars, 0.00045)
        drift[-25:-8] = -0.00025
        drift[-8:] = 0.00090
        noise = rng.normal(0.0, 0.0002, size=n_bars)
        log_ret = -(drift + noise)
    else:
        # Alterna ciclos de tendência com ruído para gerar wins e losses em BUY e SELL
        t = np.linspace(0, 14 * np.pi, n_bars)
        drift = 0.0007 * np.sin(t)
        noise = rng.normal(0.0, 0.0008, size=n_bars)
        log_ret = drift + noise
    close = base_price * np.exp(np.cumsum(log_ret))
    open_p = np.roll(close, 1)
    open_p[0] = base_price

    spread_bar = base_price * np.abs(rng.normal(0.0008, 0.0003, size=n_bars))
    high = np.maximum(open_p, close) + spread_bar
    low = np.minimum(open_p, close) - spread_bar
    tick_vol = rng.integers(200, 1500, size=n_bars)

    return pd.DataFrame(
        {
            "open": open_p,
            "high": high,
            "low": low,
            "close": close,
            "tick_volume": tick_vol,
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# 1. Segurança e Configuração
# ---------------------------------------------------------------------------

def test_tracked_configs_have_no_hardcoded_secrets():
    for cfg_file in ("config/settings.json", "config/settings_conservative.json"):
        with open(cfg_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        assert raw["mt5"]["password"] == ""
        assert raw["mt5"]["login"] == 0
        assert raw["telegram"]["token"] == ""
        assert raw["telegram"]["chat_id"] == ""


def test_load_settings_env_override(monkeypatch):
    monkeypatch.setenv("MT5_LOGIN", "99887766")
    monkeypatch.setenv("MT5_PASSWORD", "test_only_pwd")
    monkeypatch.setenv("MT5_SERVER", "Broker-Demo")
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "555666")

    cfg = load_settings("config/settings.json")
    assert cfg["mt5"]["login"] == 99887766
    assert cfg["mt5"]["password"] == "test_only_pwd"
    assert cfg["mt5"]["server"] == "Broker-Demo"
    assert cfg["telegram"]["enabled"] is True
    assert cfg["telegram"]["token"] == "123:ABC"
    assert cfg["telegram"]["chat_id"] == "555666"


# ---------------------------------------------------------------------------
# 2. FeatureEngine e Ausência de Look-Ahead Bias
# ---------------------------------------------------------------------------

def test_feature_engine_produces_all_columns_and_no_lookahead():
    df = _make_synthetic_ohlcv(n_bars=400)
    engine = FeatureEngine(ema_period=200, rsi_period=14, atr_period=14)

    ind = engine.calculate_indicators(df)
    assert "macd_signal" in ind.columns
    assert "adx_plus" in ind.columns
    assert "adx_minus" in ind.columns

    feat = engine.create_ml_features(ind)
    assert not feat.empty
    for col in FeatureEngine.ML_FEATURE_COLUMNS:
        assert col in feat.columns, f"Coluna ML ausente: {col}"
        assert not feat[col].isna().any(), f"NaN encontrado em: {col}"

    # Teste causal estrito (sem look-ahead / sem bfill): alterar barras futuras não muda barra t
    cutoff_ts = feat.index[50]
    df_mutated = df.copy()
    future_mask = df_mutated.index > cutoff_ts
    df_mutated.loc[future_mask, ["open", "high", "low", "close"]] *= 2.5

    feat_mutated = engine.create_ml_features(engine.calculate_indicators(df_mutated))
    pd.testing.assert_series_equal(
        feat.loc[cutoff_ts, FeatureEngine.ML_FEATURE_COLUMNS],
        feat_mutated.loc[cutoff_ts, FeatureEngine.ML_FEATURE_COLUMNS],
        check_exact=False,
        rtol=1e-12,
        atol=1e-12,
    )


def test_feature_scale_invariance_eurusd_vs_usdjpy():
    df_eur = _make_synthetic_ohlcv(n_bars=350, base_price=1.0800, seed=7)
    df_jpy = df_eur.copy()
    df_jpy[["open", "high", "low", "close"]] *= 145.0  # Escala USDJPY (~156.6)

    engine = FeatureEngine(ema_period=200, rsi_period=14, atr_period=14)
    f_eur = engine.create_ml_features(engine.calculate_indicators(df_eur))
    f_jpy = engine.create_ml_features(engine.calculate_indicators(df_jpy))

    pd.testing.assert_frame_equal(
        f_eur[FeatureEngine.ML_FEATURE_COLUMNS],
        f_jpy[FeatureEngine.ML_FEATURE_COLUMNS],
        rtol=1e-6,
        atol=1e-6,
    )


# ---------------------------------------------------------------------------
# 3. CUSUMFilter por Vela Fechada
# ---------------------------------------------------------------------------

def test_cusum_deduplicates_same_candle_timestamp():
    cusum = CUSUMFilter(threshold=0.0010, drift=0.0001)
    ts1 = pd.Timestamp("2026-06-11 13:00:00")
    ts2 = pd.Timestamp("2026-06-11 13:15:00")
    ts3 = pd.Timestamp("2026-06-11 13:30:00")

    # 1ª leitura da vela ts1 acumula 0.0006 - 0.0001 = 0.0005 (< 0.0010)
    fired, _ = cusum.update(0.0006, ts1)
    assert not fired
    sp_after_first = cusum.sp

    # 50 leituras repetidas na MESMA vela ts1 são ignoradas
    for _ in range(50):
        fired, _ = cusum.update(0.0006, ts1)
        assert not fired
    assert cusum.sp == pytest.approx(sp_after_first)

    # Novas velas fechadas ts2 e ts3 acumulam normalmente até cruzar o threshold
    fired2, _ = cusum.update(0.0004, ts2)
    assert not fired2
    fired3, direction = cusum.update(0.0005, ts3)
    assert fired3 is True
    assert direction == "UP"


# ---------------------------------------------------------------------------
# 4. PrimaryStrategy + MetaLabeler (BUY & SELL separados)
# ---------------------------------------------------------------------------

def test_primary_strategy_generates_buy_and_sell_signals():
    engine = FeatureEngine(ema_period=50, rsi_period=14, atr_period=14)
    strategy = PrimaryStrategy(
        ema_period=50,
        rsi_period=14,
        rsi_overbought=85.0,
        rsi_oversold=15.0,
        adx_threshold=10.0,
    )

    df_up = engine.create_ml_features(
        engine.calculate_indicators(_make_synthetic_ohlcv(200, trend="up", seed=11))
    )
    sig_buy = strategy.generate_signal(df_up)
    assert sig_buy["action"] == "BUY"
    assert sig_buy["side"] == 1
    assert sig_buy["tp"] > sig_buy["entry_price"] > sig_buy["sl"]

    df_down = engine.create_ml_features(
        engine.calculate_indicators(_make_synthetic_ohlcv(200, trend="down", seed=11))
    )
    sig_sell = strategy.generate_signal(df_down)
    assert sig_sell["action"] == "SELL"
    assert sig_sell["side"] == -1
    assert sig_sell["tp"] < sig_sell["entry_price"] < sig_sell["sl"]


def test_meta_labeler_saves_both_buy_and_sell_models_without_overwrite(tmp_path):
    model_file = tmp_path / "meta_classifier.pkl"
    engine = FeatureEngine(ema_period=50, rsi_period=14, atr_period=14)
    strategy = PrimaryStrategy(ema_period=50, adx_threshold=12.0)

    df_mixed = engine.create_ml_features(
        engine.calculate_indicators(_make_synthetic_ohlcv(900, trend="mixed", seed=99))
    )

    labeler = MetaLabeler(
        n_estimators=30,
        max_depth=4,
        min_samples_split=10,
        model_path=str(model_file),
    )

    res_buy = labeler.train(df=df_mixed, side=1, primary_strategy=strategy)
    res_sell = labeler.train(df=df_mixed, side=-1, primary_strategy=strategy)

    assert res_buy["success"] is True
    assert res_sell["success"] is True
    assert res_buy["n_features"] == len(FeatureEngine.ML_FEATURE_COLUMNS)

    # Recarrega em nova instância para provar que VENDA não sobrescreveu COMPRA em disco
    reloaded = MetaLabeler(model_path=str(model_file))
    assert reloaded.is_trained is True
    assert reloaded.has_side_model(1) is True
    assert reloaded.has_side_model(-1) is True

    prob_buy = reloaded.predict_probability(df_mixed, side=1)
    prob_sell = reloaded.predict_probability(df_mixed, side=-1)
    assert 0.0 <= prob_buy <= 1.0
    assert 0.0 <= prob_sell <= 1.0

    # Orquestrador completo AITradingLogic
    logic = AITradingLogic(engine, strategy, reloaded, meta_threshold=0.01)
    raw_up = _make_synthetic_ohlcv(200, trend="up", seed=11)
    decision = logic.analyze(raw_up)
    assert decision["action"] in ("BUY", "HOLD")


# ---------------------------------------------------------------------------
# 5. KellyRiskManager (Edge Negativo, Margem Livre e Decimal)
# ---------------------------------------------------------------------------

def test_kelly_rejects_negative_edge_and_caps_by_free_margin():
    rm = KellyRiskManager(
        kelly_fraction=0.20,
        max_risk_per_trade=0.02,
        min_kelly_exposure=0.01,
        max_kelly_exposure=0.05,
        max_margin_usage_pct=0.50,
    )

    # 1. Edge negativo (30% win rate com payoff 1.33 -> Kelly = -0.225 <= 0)
    assert rm.calculate_kelly_fraction(win_rate=0.30, payoff_ratio=1.33) == 0.0

    jpy_info = {
        "point": 0.001,
        "digits": 3,
        "trade_tick_value": 0.65,
        "trade_tick_size": 0.001,
        "volume_min": 0.01,
        "volume_max": 100.0,
        "volume_step": 0.01,
    }

    neg_pos = rm.calculate_position_size(
        account_balance=100000.0,
        entry_price=159.200,
        stop_loss=159.290,
        symbol_info=jpy_info,
        win_rate=0.30,
        payoff_ratio=1.33,
    )
    assert neg_pos["valid"] is False
    assert neg_pos["volume"] == 0.0

    # 2. SL curto que pediria >34 lotes pelo risco de 2%, mas limitado pela margem livre
    capped_pos = rm.calculate_position_size(
        account_balance=100000.0,
        entry_price=159.200,
        stop_loss=159.290,
        symbol_info=jpy_info,
        win_rate=0.65,
        payoff_ratio=1.50,
        margin_free=6000.0,
        margin_per_lot=1000.0,  # Teto de 50% da margem livre = 3.00 lotes
    )
    assert capped_pos["valid"] is True
    assert capped_pos["volume"] == 3.00

    # 3. Precisão Decimal exata sem artefatos IEEE-754
    assert rm._floor_to_step(0.30000000000000004, 0.01) == 0.30
    assert rm._floor_to_step(0.149, 0.01) == 0.14


# ---------------------------------------------------------------------------
# 6. OrderManager e TelegramBot
# ---------------------------------------------------------------------------

def test_order_manager_normalizes_digits_and_handles_retcodes(monkeypatch):
    import asyncio

    async def _run():
        sent_requests = []
        responses = [
            SimpleNamespace(retcode=10030, comment="Unsupported filling mode", order=0, volume=0, price=0),
            SimpleNamespace(retcode=10009, comment="Done", order=777111, volume=0.5, price=159.205),
        ]

        fake_mt5 = SimpleNamespace(
            order_send=lambda req: (sent_requests.append(req), responses.pop(0))[1],
            last_error=lambda: (0, "OK"),
        )
        monkeypatch.setattr(om_module, "mt5", fake_mt5)

        mock_client = SimpleNamespace(
            ensure_connected=AsyncMock(return_value=True),
            get_account_info=AsyncMock(return_value={"trade_allowed": True}),
            get_symbol_info=AsyncMock(
                return_value={
                    "symbol": "USDJPY",
                    "bid": 159.200,
                    "ask": 159.205,
                    "digits": 3,
                    "point": 0.001,
                    "filling_mode": 3,  # FOK + IOC
                    "trade_stops_level": 10,
                }
            ),
            run_mt5=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        )

        mgr = OrderManager(mt5_client=mock_client, deviation=20, max_retries=3)
        res = await mgr.send_market_order(
            symbol="USDJPY",
            order_type="SELL",
            volume=0.50,
            stop_loss=159.30188813210796,
            take_profit=159.08514915718936,
            reference_entry=159.200,
        )

        assert res["success"] is True
        assert len(sent_requests) == 2  # 1ª FOK recusada (10030) -> 2ª IOC executada (10009)
        assert sent_requests[0]["type_filling"] != sent_requests[1]["type_filling"]
        # Verifica arredondamento exato para 3 casas decimais de USDJPY
        assert sent_requests[1]["sl"] == 159.302
        assert sent_requests[1]["tp"] == 159.085

        # Erro permanente (10019 No money) NÃO deve sofrer retry
        sent_requests.clear()
        responses[:] = [SimpleNamespace(retcode=10019, comment="No money", order=0, volume=0, price=0)]
        fail_res = await mgr.send_market_order(
            symbol="USDJPY",
            order_type="BUY",
            volume=1.0,
            stop_loss=159.000,
            take_profit=159.500,
        )
        assert fail_res["success"] is False
        assert len(sent_requests) == 1  # Zero retries desperdiçados!

    asyncio.run(_run())


def test_telegram_status_and_force_close_handle_string_types():
    import asyncio

    async def _run():
        closed_tickets = []

        async def fake_close(ticket: int, comment: str = "", deviation_override: int = 200):
            closed_tickets.append(ticket)
            return {"success": True, "ticket": ticket}

        mock_om = SimpleNamespace(close_position=AsyncMock(side_effect=fake_close))
        tg = TelegramBot(token="123:TEST", chat_id="999", enabled=True, order_manager=mock_om)

        sent_messages = []
        tg.send_message = AsyncMock(side_effect=lambda msg: (sent_messages.append(msg), True)[1])

        positions = [
            {"ticket": 101, "symbol": "EURUSD", "type": "BUY", "volume": 0.10, "profit": 15.50},
            {"ticket": 102, "symbol": "EURUSD", "type": "SELL", "volume": 0.20, "profit": -4.20},
        ]
        mock_mt5_client = SimpleNamespace(
            ensure_connected=AsyncMock(return_value=True),
            get_positions=AsyncMock(return_value=positions),
        )

        # 1. /status deve exibir COMPRA para 'BUY' e VENDA para 'SELL'
        await tg._reply_status(mock_mt5_client)
        status_html = sent_messages[-1]
        assert "#101" in status_html and "COMPRA 🟢" in status_html
        assert "#102" in status_html and "VENDA 🔴" in status_html

        # 2. /fechar_todas deve fechar cada ticket exatamente uma vez sem ValueError
        await tg._reply_fechar_todas(mock_mt5_client)
        assert closed_tickets == [101, 102]

    asyncio.run(_run())


def test_trading_bot_process_symbol_end_to_end():
    import asyncio
    from main import TradingBot

    async def _run():
        bot = TradingBot("config/settings.json")
        bot.load_config()
        bot.config["strategy"]["min_data_points"] = 180
        bot.config["strategy"]["lookback_bars"] = 200
        bot.config["strategy"]["cusum_threshold"] = 0.0005

        symbol = "EURUSD"
        bot.cusum_filters[symbol] = CUSUMFilter(threshold=0.0005, drift=0.00005)
        bot.risk_manager = KellyRiskManager()

        # Série com 201 barras (200 fechadas + 1 em formação)
        df_initial = _make_synthetic_ohlcv(201, trend="up", seed=11)

        get_rates_mock = AsyncMock(return_value=df_initial)
        bot.mt5_client = SimpleNamespace(
            get_rates=get_rates_mock,
            get_positions=AsyncMock(return_value=[]),
            get_account_info=AsyncMock(
                return_value={
                    "balance": 10000.0,
                    "equity": 10000.0,
                    "margin_free": 9000.0,
                    "trade_allowed": True,
                }
            ),
            get_symbol_info=AsyncMock(
                return_value={
                    "symbol": symbol,
                    "bid": 1.20000,
                    "ask": 1.20015,
                    "digits": 5,
                    "point": 0.00001,
                    "trade_tick_value": 1.0,
                    "trade_tick_size": 0.00001,
                    "volume_min": 0.01,
                    "volume_max": 50.0,
                    "volume_step": 0.01,
                    "filling_mode": 1,
                    "trade_stops_level": 5,
                }
            ),
            calc_order_margin=AsyncMock(return_value=1200.0),
        )

        bot.ai_logic = SimpleNamespace(
            analyze=lambda _df: {
                "action": "BUY",
                "side": 1,
                "meta_approved": True,
                "meta_probability": 0.68,
                "entry_price": 1.20000,
                "sl": 1.19800,
                "tp": 1.20300,
            }
        )

        sent_orders = []
        bot.order_manager = SimpleNamespace(
            send_market_order=AsyncMock(
                side_effect=lambda **kw: (
                    sent_orders.append(kw),
                    {
                        "success": True,
                        "ticket": 555001,
                        "price": 1.20015,
                        "sl": kw["stop_loss"],
                        "tp": kw["take_profit"],
                    },
                )[1]
            )
        )
        bot.telegram = SimpleNamespace(send_trade_alert=AsyncMock())

        # 1ª passagem: apenas warm-up do CUSUM (não deve abrir ordem retroativa)
        await bot.process_symbol(symbol)
        assert bot.cusum_filters[symbol].is_warmed_up is True
        assert len(sent_orders) == 0

        # 2ª passagem com a MESMA vela fechada: ignorada imediatamente
        await bot.process_symbol(symbol)
        assert len(sent_orders) == 0

        # 3ª passagem: fecha uma nova vela com forte movimento de alta (+0.30%)
        next_ts = df_initial.index[-1] + pd.Timedelta(minutes=15)
        last_close = float(df_initial["close"].iloc[-1])
        jumped_close = last_close * 1.0030
        df_updated = df_initial.copy()
        df_updated.iloc[-1, df_updated.columns.get_loc("close")] = jumped_close
        df_updated.iloc[-1, df_updated.columns.get_loc("high")] = jumped_close * 1.0005
        forming_row = pd.DataFrame(
            {
                "open": [jumped_close],
                "high": [jumped_close],
                "low": [jumped_close],
                "close": [jumped_close],
                "tick_volume": [100],
            },
            index=[next_ts],
        )
        get_rates_mock.return_value = pd.concat([df_updated, forming_row])

        await bot.process_symbol(symbol)
        assert len(sent_orders) == 1
        assert sent_orders[0]["symbol"] == symbol
        assert sent_orders[0]["order_type"] == "BUY"
        assert sent_orders[0]["volume"] > 0.0
        bot.telegram.send_trade_alert.assert_awaited_once()

    asyncio.run(_run())
