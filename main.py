"""
Orquestrador Principal do Sistema de Trading Quantitativo Institucional (v5).

Melhorias v5:
- Integração de calibração probabilística (MetaLabeler), filtro de correlação cambial
  por moeda (USD/EUR/JPY/...) e Circuit Breaker de perda máxima diária (realizada + flutuante).
- Gestão ativa pós-entrada: proteção automática de Break-Even ao atingir gatilho em R.
- Processamento estrito sobre velas FECHADAS (iloc[:-1]) com warm-up do CUSUMFilter.
"""

import os
import warnings

os.environ["PYTHONWARNINGS"] = "ignore"
warnings.filterwarnings("ignore", message=".*sklearn.utils.parallel.delayed.*")
warnings.filterwarnings("ignore", category=UserWarning, module="sklearn")

import asyncio
import signal
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional
import numpy as np

from core import (
    MT5Client,
    TelegramBot,
    configure_logging_from_config,
    get_logger,
    load_settings,
    measure_time,
)
from data.features import CUSUMFilter, FeatureEngine
from execution.order_manager import OrderManager
from risk.manager import KellyRiskManager
from strategies.ai_logic import AITradingLogic, MetaLabeler, PrimaryStrategy
from train_model import train_meta_model

logger = get_logger(__name__)


class TradingBot:
    def __init__(self, config_path: str = "config/settings.json"):
        self.config_path = config_path
        self.config: Dict[str, Any] = {}
        self.running = False
        self.telegram_task: Optional[asyncio.Task] = None

        self.mt5_client: Optional[MT5Client] = None
        self.feature_engine: Optional[FeatureEngine] = None
        self.cusum_filters: Dict[str, CUSUMFilter] = {}
        self.primary_strategy: Optional[PrimaryStrategy] = None
        self.meta_labeler: Optional[MetaLabeler] = None
        self.ai_logic: Optional[AITradingLogic] = None
        self.risk_manager: Optional[KellyRiskManager] = None
        self.order_manager: Optional[OrderManager] = None
        self.telegram: Optional[TelegramBot] = None

        self.symbols: List[str] = []
        self.last_retrain_check = datetime.now()

        logger.info("=" * 80)
        logger.info("   TRADING BOT QUANTITATIVO v5 - INICIALIZANDO   ")
        logger.info("=" * 80)

    def load_config(self) -> None:
        try:
            self.config = load_settings(self.config_path)
            logger.info("Configurações carregadas com sucesso.")
        except Exception as e:
            logger.critical(f"Erro ao carregar configurações: {e}")
            raise

    async def setup(self) -> None:
        logger.info("Iniciando setup dos componentes...")
        configure_logging_from_config(self.config_path)
        self.load_config()

        mt5_config = self.config["mt5"]
        self.mt5_client = MT5Client(
            login=mt5_config["login"],
            password=mt5_config["password"],
            server=mt5_config["server"],
            timeout=mt5_config.get("timeout", 60000),
            path=mt5_config.get("path", ""),
        )

        if not await self.mt5_client.connect():
            raise ConnectionError("Falha crítica ao conectar com MetaTrader 5")

        st_config = self.config["strategy"]
        self.feature_engine = FeatureEngine(
            ema_period=st_config["ema_period"],
            rsi_period=st_config["rsi_period"],
            atr_period=st_config["atr_period"],
        )

        self.symbols = list(self.config["trading"]["symbols"])
        for symbol in self.symbols:
            self.cusum_filters[symbol] = CUSUMFilter(
                threshold=st_config["cusum_threshold"],
                drift=st_config["cusum_drift"],
            )

        r_config = self.config["risk"]
        self.primary_strategy = PrimaryStrategy(
            ema_period=st_config["ema_period"],
            rsi_period=st_config["rsi_period"],
            rsi_overbought=st_config["rsi_overbought"],
            rsi_oversold=st_config["rsi_oversold"],
            sl_atr_mult=r_config["stop_loss_atr_multiplier"],
            tp_atr_mult=r_config["take_profit_atr_multiplier"],
            adx_threshold=st_config.get("adx_threshold", 20.0),
        )

        ml_config = self.config["ml"]
        self.meta_labeler = MetaLabeler(
            n_estimators=ml_config["n_estimators"],
            max_depth=ml_config["max_depth"],
            min_samples_split=ml_config["min_samples_split"],
            random_state=ml_config["random_state"],
            model_path=ml_config["model_path"],
            calibration_method=ml_config.get("calibration_method", "sigmoid"),
        )

        self.ai_logic = AITradingLogic(
            feature_engine=self.feature_engine,
            primary_strategy=self.primary_strategy,
            meta_labeler=self.meta_labeler,
            meta_threshold=st_config["meta_model_threshold"],
        )

        self.risk_manager = KellyRiskManager(
            kelly_fraction=r_config["kelly_fraction"],
            max_risk_per_trade=r_config["max_risk_per_trade"],
            estimated_win_rate=r_config["estimated_win_rate"],
            min_kelly_exposure=r_config["min_kelly_exposure"],
            max_kelly_exposure=r_config["max_kelly_exposure"],
            max_drawdown_pct=r_config.get("max_drawdown_pct", 20.0),
            max_margin_usage_pct=r_config.get("max_margin_usage_pct", 0.50),
            max_daily_loss_pct=r_config.get("max_daily_loss_pct", 5.0),
            max_currency_exposure=r_config.get("max_currency_exposure", 2),
        )

        trading_config = self.config["trading"]
        sys_config = self.config.get("system", {})
        self.order_manager = OrderManager(
            mt5_client=self.mt5_client,
            magic_number=trading_config["magic_number"],
            deviation=trading_config["deviation"],
            max_retries=sys_config.get("retry_attempts", 3),
        )

        tg_config = self.config.get("telegram", {"enabled": False})
        self.telegram = TelegramBot(
            token=tg_config.get("token", ""),
            chat_id=tg_config.get("chat_id", ""),
            enabled=tg_config.get("enabled", False),
            order_manager=self.order_manager,
        )

        account_info = await self.mt5_client.get_account_info()
        if account_info:
            logger.info(f"Conectado à conta. Saldo: {account_info['balance']:.2f}")
            if not account_info.get("trade_allowed", True):
                logger.warning(
                    "⚠ ATENÇÃO: Botão 'Algo Trading' está DESATIVADO no terminal MetaTrader 5!"
                )
            await self.telegram.send_startup_message(balance=account_info["balance"])

        await self.check_and_retrain_model()
        logger.info("✓ Setup concluído.")

    async def check_and_retrain_model(self) -> None:
        if not self.meta_labeler:
            return
        try:
            interval_hours = self.config["ml"].get("retrain_interval_hours", 168)
            last_training = self.meta_labeler.last_training_date
            both_sides_ready = (
                self.meta_labeler.has_side_model(1)
                and self.meta_labeler.has_side_model(-1)
            )

            should_retrain = False
            if not both_sides_ready or last_training is None:
                should_retrain = True
            else:
                elapsed_seconds = (datetime.now() - last_training).total_seconds()
                if elapsed_seconds > (interval_hours * 3600):
                    should_retrain = True

            if should_retrain:
                logger.info("Iniciando treinamento/calibração automática dos modelos BUY e SELL...")
                if self.telegram:
                    await self.telegram.send_message(
                        "⚙️ <b>Manutenção:</b> Calibrando modelos de IA (COMPRA e VENDA)..."
                    )

                result = await train_meta_model(
                    symbol="ALL",
                    side=3,
                    silent=True,
                    config_path=self.config_path,
                    mt5_client=self.mt5_client,
                )

                if result.get("success"):
                    self.meta_labeler.reload()
                    if self.telegram:
                        await self.telegram.send_message(
                            f"✅ <b>IA Atualizada e Calibrada!</b>\n"
                            f"Acurácia Out-of-Sample: {result['acc']:.1%}"
                        )
        except Exception as e:
            logger.error(f"Erro no retreinamento automático: {e}", exc_info=True)

    async def manage_open_positions(self) -> None:
        """
        Gestão ativa pós-entrada: move Stop Loss para Break-Even (+ buffer em pontos)
        quando o lucro flutuante atinge `breakeven_trigger_r` vezes o risco inicial.
        """
        if not (self.mt5_client and self.order_manager):
            return

        r_cfg = self.config.get("risk", {})
        trigger_r = float(r_cfg.get("breakeven_trigger_r", 0.0))
        lock_points = int(r_cfg.get("breakeven_lock_points", 5))
        if trigger_r <= 0.0:
            return

        magic = int(self.config["trading"]["magic_number"])
        positions = await self.mt5_client.get_positions()
        for pos in positions:
            try:
                if int(pos.get("magic", 0)) != magic:
                    continue
                sl = float(pos.get("sl", 0.0))
                tp = float(pos.get("tp", 0.0))
                open_p = float(pos.get("price_open", 0.0))
                curr_p = float(pos.get("price_current", 0.0))
                if sl <= 0.0 or open_p <= 0.0 or curr_p <= 0.0:
                    continue

                sym = str(pos["symbol"])
                is_buy = str(pos.get("type", "")).upper() == "BUY"

                if is_buy and sl < open_p:
                    initial_risk = open_p - sl
                    if initial_risk > 0 and (curr_p - open_p) >= trigger_r * initial_risk:
                        sym_info = await self.mt5_client.get_symbol_info(sym)
                        point = float(sym_info["point"]) if sym_info else 0.00001
                        new_sl = open_p + (lock_points * point)
                        if new_sl < curr_p:
                            await self.order_manager.modify_position(
                                ticket=int(pos["ticket"]), new_sl=new_sl, new_tp=tp
                            )
                elif (not is_buy) and sl > open_p:
                    initial_risk = sl - open_p
                    if initial_risk > 0 and (open_p - curr_p) >= trigger_r * initial_risk:
                        sym_info = await self.mt5_client.get_symbol_info(sym)
                        point = float(sym_info["point"]) if sym_info else 0.00001
                        new_sl = open_p - (lock_points * point)
                        if new_sl > curr_p:
                            await self.order_manager.modify_position(
                                ticket=int(pos["ticket"]), new_sl=new_sl, new_tp=tp
                            )
            except Exception as e:
                logger.debug(f"Erro ao gerenciar break-even da posição {pos.get('ticket')}: {e}")

    @measure_time
    async def process_symbol(self, symbol: str) -> None:
        if not (
            self.mt5_client
            and self.ai_logic
            and self.risk_manager
            and self.order_manager
        ):
            return

        try:
            timeframe = self.config["trading"]["timeframe"]
            lookback = int(self.config["strategy"]["lookback_bars"])
            min_points = int(self.config["strategy"]["min_data_points"])

            raw_df = await self.mt5_client.get_rates(symbol, timeframe, lookback + 1)
            if raw_df is None or len(raw_df) < min_points + 1:
                return

            df_closed = raw_df.iloc[:-1].copy()
            last_timestamp = df_closed.index[-1]
            cusum = self.cusum_filters[symbol]

            if (
                cusum.is_warmed_up
                and cusum.last_timestamp is not None
                and last_timestamp <= cusum.last_timestamp
            ):
                return

            log_returns = np.log(
                df_closed["close"] / df_closed["close"].shift(1).replace(0.0, np.nan)
            ).fillna(0.0)

            if not cusum.is_warmed_up:
                cusum.warmup(log_returns)
                return

            last_return = float(log_returns.iloc[-1])
            event_detected, direction = cusum.update(last_return, last_timestamp)
            if not event_detected:
                return

            logger.info(f"{symbol}: ⚡ EVENTO CUSUM em vela fechada [{last_timestamp}] ({direction})")

            existing_positions = await self.mt5_client.get_positions(symbol)
            if existing_positions:
                logger.debug(f"{symbol}: posição já aberta, ignorando novo sinal.")
                return

            signal_data = await asyncio.to_thread(self.ai_logic.analyze, df_closed)
            if signal_data["action"] == "HOLD" or not signal_data.get("meta_approved", False):
                return

            logger.info(
                f"{symbol}: ✓ SINAL {signal_data['action']} APROVADO! "
                f"Prob Calibrada IA: {signal_data['meta_probability']:.2%}"
            )

            account_info = await self.mt5_client.get_account_info()
            symbol_info = await self.mt5_client.get_symbol_info(symbol)
            if not account_info or not symbol_info:
                return

            exec_quote = (
                symbol_info["ask"] if signal_data["action"] == "BUY" else symbol_info["bid"]
            )
            margin_per_lot = await self.mt5_client.calc_order_margin(
                signal_data["action"], symbol, 1.0, exec_quote
            )

            payoff_ratio = self.risk_manager.calculate_payoff_ratio(
                signal_data["entry_price"], signal_data["sl"], signal_data["tp"]
            )
            position_size = self.risk_manager.calculate_position_size(
                account_balance=account_info["balance"],
                entry_price=signal_data["entry_price"],
                stop_loss=signal_data["sl"],
                symbol_info=symbol_info,
                win_rate=signal_data["meta_probability"],
                payoff_ratio=payoff_ratio,
                margin_free=account_info.get("margin_free"),
                margin_per_lot=margin_per_lot,
            )

            if not position_size["valid"]:
                return

            required_margin = (
                position_size["volume"] * margin_per_lot
                if margin_per_lot is not None
                else None
            )
            all_positions = await self.mt5_client.get_positions()

            daily_pnl: Optional[float] = None
            get_daily_fn = getattr(self.mt5_client, "get_daily_realized_pnl", None)
            if callable(get_daily_fn):
                daily_pnl = await get_daily_fn()

            risk_validation = self.risk_manager.validate_trade(
                account_balance=account_info["balance"],
                account_equity=account_info["equity"],
                existing_positions=len(all_positions),
                max_positions=self.config["trading"]["max_positions"],
                proposed_risk=position_size["risk_amount"],
                margin_free=account_info.get("margin_free"),
                required_margin=required_margin,
                symbol=symbol,
                action=signal_data["action"],
                open_positions_list=all_positions,
                daily_realized_pnl=daily_pnl,
            )

            if not risk_validation["approved"]:
                return

            logger.info(
                f"{symbol}: Executando {signal_data['action']} ({position_size['volume']:.2f} lotes)..."
            )
            order_result = await self.order_manager.send_market_order(
                symbol=symbol,
                order_type=signal_data["action"],
                volume=position_size["volume"],
                stop_loss=signal_data["sl"],
                take_profit=signal_data["tp"],
                comment=f"AI-{signal_data['meta_probability']:.0%}",
                reference_entry=signal_data["entry_price"],
            )

            if order_result["success"]:
                logger.info(f"✓ ORDEM EXECUTADA! Ticket: {order_result['ticket']}")
                if self.telegram:
                    await self.telegram.send_trade_alert(
                        symbol=symbol,
                        action=signal_data["action"],
                        price=order_result["price"],
                        volume=position_size["volume"],
                        sl=order_result["sl"],
                        tp=order_result["tp"],
                        prob=signal_data["meta_probability"],
                        ticket=order_result["ticket"],
                        balance=account_info["balance"],
                        equity=account_info["equity"],
                    )
            else:
                logger.error(f"{symbol}: FALHA NA EXECUÇÃO: {order_result.get('error')}")

        except Exception as e:
            logger.error(f"Erro ao processar {symbol}: {e}", exc_info=True)

    async def trading_loop(self) -> None:
        loop_interval = float(self.config["system"]["loop_interval"])
        logger.info(f"LOOP DE TRADING INICIADO - Intervalo: {loop_interval}s")

        while self.running:
            try:
                if not self.mt5_client or not await self.mt5_client.ensure_connected():
                    await asyncio.sleep(5.0)
                    continue

                if (datetime.now() - self.last_retrain_check).total_seconds() > 300:
                    await self.check_and_retrain_model()
                    self.last_retrain_check = datetime.now()

                await self.manage_open_positions()

                for symbol in self.symbols:
                    if not self.running:
                        break
                    await self.process_symbol(symbol)
                    await asyncio.sleep(0.02)

                await asyncio.sleep(loop_interval)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Erro no loop principal: {e}", exc_info=True)
                await asyncio.sleep(5.0)

    def request_stop(self) -> None:
        self.running = False

    async def run(self) -> None:
        try:
            await self.setup()
            self.running = True

            if self.telegram and self.telegram.enabled:
                logger.info("Iniciando serviço Telegram...")
                self.telegram_task = asyncio.create_task(
                    self.telegram.start(self.mt5_client)
                )

            await self.trading_loop()
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        logger.info("Iniciando shutdown...")
        self.running = False
        if self.telegram:
            self.telegram.stop()
        if self.telegram_task and not self.telegram_task.done():
            self.telegram_task.cancel()
            try:
                await self.telegram_task
            except asyncio.CancelledError:
                pass
        if self.mt5_client:
            await self.mt5_client.disconnect()
        logger.info("Shutdown concluído.")


async def main() -> None:
    bot = TradingBot()
    loop = asyncio.get_running_loop()

    def stop_signal_handler(_sig: int, _frame: Any) -> None:
        loop.call_soon_threadsafe(bot.request_stop)

    signal.signal(signal.SIGINT, stop_signal_handler)
    signal.signal(signal.SIGTERM, stop_signal_handler)
    await bot.run()


if __name__ == "__main__":
    try:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(main())
    except KeyboardInterrupt:
        pass