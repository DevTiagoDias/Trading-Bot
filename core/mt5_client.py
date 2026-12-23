"""
Cliente MetaTrader 5 Thread-Safe com padrão Singleton, Lock Assíncrono e Reconexão.

Melhorias desta versão:
- Serialização via asyncio.Lock + execução real em worker thread (asyncio.to_thread),
  evitando bloqueio do event loop e condições de corrida na API IPC do MetaTrader 5.
- Guarda de importação multiplataforma (permite suíte de testes fora do Windows).
- Exposição de permissões de AutoTrading (trade_allowed), stops_level e cálculo real
  de margem requerida (calc_order_margin).
"""

import asyncio
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional
import pandas as pd

try:
    import MetaTrader5 as mt5
except ImportError:  # Ambiente Linux/CI sem binário Windows do MetaTrader5
    mt5 = None  # type: ignore[assignment]

from core.decorators import retry_with_backoff, singleton
from core.logger import get_logger

logger = get_logger(__name__)


class FatalMT5ConfigError(RuntimeError):
    """Erro de configuração não recuperável por retry (ex.: credenciais ausentes ou binário indisponível)."""


@singleton
class MT5Client:
    """
    Cliente Singleton assíncrono e thread-safe para MetaTrader 5.
    """

    def __init__(
        self,
        login: int,
        password: str,
        server: str,
        timeout: int = 60000,
        path: str = "",
    ):
        self.login = int(login) if login else 0
        self.password = str(password or "")
        self.server = str(server or "")
        self.timeout = int(timeout)
        self.path = str(path or "")
        self.connected = False
        self._lock = asyncio.Lock()

        logger.info(f"MT5Client inicializado - Login: {self.login}, Server: {self.server}")

    async def run_mt5(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """
        Executa qualquer chamada bloqueante da API C do MT5 em thread separada
        protegida por Lock assíncrono para garantir thread-safety no pipe IPC.
        """
        if mt5 is None:
            raise FatalMT5ConfigError(
                "Biblioteca MetaTrader5 não está instalada neste sistema operacional."
            )
        async with self._lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    @retry_with_backoff(
        max_attempts=5,
        base_delay=2.0,
        max_delay=60.0,
        exponential=True,
        exceptions=(ConnectionError,),
    )
    async def connect(self) -> bool:
        """
        Estabelece conexão com o terminal MetaTrader 5.
        Erros fatais de credenciais/ambiente falham imediatamente sem retries inúteis.
        """
        if mt5 is None:
            raise FatalMT5ConfigError(
                "Pacote MetaTrader5 indisponível (suportado nativamente apenas no Windows)."
            )

        if self.login <= 0 or not self.password or not self.server:
            raise FatalMT5ConfigError(
                "Credenciais MT5 não configuradas. Defina MT5_LOGIN, MT5_PASSWORD e MT5_SERVER no arquivo .env."
            )

        if self.connected:
            term = await self.run_mt5(mt5.terminal_info)
            if term is not None:
                return True

        init_kwargs: Dict[str, Any] = {
            "login": self.login,
            "password": self.password,
            "server": self.server,
            "timeout": self.timeout,
        }
        if self.path:
            init_kwargs["path"] = self.path

        initialized = await self.run_mt5(mt5.initialize, **init_kwargs)
        if not initialized:
            error_code = await self.run_mt5(mt5.last_error)
            error_msg = f"Falha ao inicializar MT5: {error_code}"
            logger.error(error_msg)
            # Código -6 no MT5 indica falha definitiva de autorização (login/senha inválidos)
            if isinstance(error_code, tuple) and len(error_code) > 0 and error_code[0] == -6:
                raise FatalMT5ConfigError(f"Autorização recusada pelo MT5: {error_code}")
            raise ConnectionError(error_msg)

        terminal_info = await self.run_mt5(mt5.terminal_info)
        account_info = await self.run_mt5(mt5.account_info)

        if terminal_info is None or account_info is None:
            error_code = await self.run_mt5(mt5.last_error)
            error_msg = f"Falha ao obter informações do terminal: {error_code}"
            logger.error(error_msg)
            await self.run_mt5(mt5.shutdown)
            raise ConnectionError(error_msg)

        self.connected = True

        logger.info("=" * 80)
        logger.info("✓ Conexão MT5 Estabelecida com Sucesso")
        logger.info(f"Conta: {account_info.login} | Servidor: {account_info.server}")
        logger.info(f"Broker: {account_info.company}")
        logger.info(f"Saldo: {account_info.balance:.2f} {account_info.currency}")
        logger.info(f"Equity: {account_info.equity:.2f} {account_info.currency}")
        logger.info(
            f"AutoTrading Terminal: {'ATIVO' if getattr(terminal_info, 'trade_allowed', True) else 'DESATIVADO'}"
        )
        logger.info("=" * 80)

        return True

    async def disconnect(self) -> None:
        if self.connected and mt5 is not None:
            await self.run_mt5(mt5.shutdown)
            self.connected = False
            logger.info("Desconectado do MT5")

    async def ensure_connected(self) -> bool:
        if mt5 is None:
            return False
        if not self.connected:
            logger.warning("Cliente MT5 desconectado. Tentando reconectar...")
            return await self.connect()
        term = await self.run_mt5(mt5.terminal_info)
        if term is None:
            self.connected = False
            logger.warning("Conexão com terminal MT5 perdida. Tentando reconectar...")
            return await self.connect()
        return True

    async def get_account_info(self) -> Optional[Dict[str, Any]]:
        if not await self.ensure_connected():
            return None

        account_info = await self.run_mt5(mt5.account_info)
        terminal_info = await self.run_mt5(mt5.terminal_info)
        if account_info is None:
            err = await self.run_mt5(mt5.last_error)
            logger.error(f"Erro ao obter informações da conta: {err}")
            return None

        acct_trade_ok = bool(getattr(account_info, "trade_allowed", True))
        term_trade_ok = (
            bool(getattr(terminal_info, "trade_allowed", True))
            if terminal_info is not None
            else True
        )

        return {
            "login": account_info.login,
            "server": account_info.server,
            "balance": float(account_info.balance),
            "equity": float(account_info.equity),
            "margin": float(account_info.margin),
            "margin_free": float(account_info.margin_free),
            "margin_level": float(getattr(account_info, "margin_level", 0.0)),
            "profit": float(account_info.profit),
            "currency": account_info.currency,
            "leverage": int(account_info.leverage),
            "trade_allowed": acct_trade_ok and term_trade_ok,
            "account_trade_allowed": acct_trade_ok,
            "terminal_trade_allowed": term_trade_ok,
        }

    async def get_symbol_info(self, symbol: str) -> Optional[Dict[str, Any]]:
        if not await self.ensure_connected():
            return None

        selected = await self.run_mt5(mt5.symbol_select, symbol, True)
        if not selected:
            err = await self.run_mt5(mt5.last_error)
            logger.error(f"Falha ao selecionar símbolo {symbol}: {err}")
            return None

        symbol_info = await self.run_mt5(mt5.symbol_info, symbol)
        if symbol_info is None:
            err = await self.run_mt5(mt5.last_error)
            logger.error(f"Erro ao obter informações de {symbol}: {err}")
            return None

        return {
            "symbol": symbol_info.name,
            "bid": float(symbol_info.bid),
            "ask": float(symbol_info.ask),
            "spread": int(symbol_info.spread),
            "digits": int(symbol_info.digits),
            "point": float(symbol_info.point),
            "trade_tick_value": float(symbol_info.trade_tick_value),
            "trade_tick_size": float(symbol_info.trade_tick_size),
            "volume_min": float(symbol_info.volume_min),
            "volume_max": float(symbol_info.volume_max),
            "volume_step": float(symbol_info.volume_step),
            "filling_mode": int(symbol_info.filling_mode),
            "trade_contract_size": float(symbol_info.trade_contract_size),
            "trade_stops_level": int(getattr(symbol_info, "trade_stops_level", 0)),
        }

    async def calc_order_margin(
        self,
        order_type: str,
        symbol: str,
        volume: float,
        price: float,
    ) -> Optional[float]:
        """Calcula margem exata exigida pela corretora na moeda da conta."""
        if not await self.ensure_connected():
            return None

        mt5_action = mt5.ORDER_TYPE_BUY if order_type == "BUY" else mt5.ORDER_TYPE_SELL
        margin = await self.run_mt5(
            mt5.order_calc_margin, mt5_action, symbol, float(volume), float(price)
        )
        if margin is None:
            return None
        return float(margin)

    async def get_rates(
        self,
        symbol: str,
        timeframe: str,
        count: int = 500,
    ) -> Optional[pd.DataFrame]:
        if not await self.ensure_connected():
            return None

        timeframe_map = {
            "M1": mt5.TIMEFRAME_M1,
            "M5": mt5.TIMEFRAME_M5,
            "M15": mt5.TIMEFRAME_M15,
            "M30": mt5.TIMEFRAME_M30,
            "H1": mt5.TIMEFRAME_H1,
            "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
            "W1": mt5.TIMEFRAME_W1,
            "MN1": mt5.TIMEFRAME_MN1,
        }

        tf = timeframe_map.get(timeframe.upper())
        if tf is None:
            logger.error(f"Timeframe inválido: {timeframe}")
            return None

        rates = await self.run_mt5(mt5.copy_rates_from_pos, symbol, tf, 0, int(count))
        if rates is None or len(rates) == 0:
            err = await self.run_mt5(mt5.last_error)
            logger.error(f"Erro ao obter dados de {symbol}: {err}")
            return None

        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        df.set_index("time", inplace=True)
        return df

    async def get_positions(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        if not await self.ensure_connected():
            return []

        if symbol:
            positions = await self.run_mt5(mt5.positions_get, symbol=symbol)
        else:
            positions = await self.run_mt5(mt5.positions_get)

        if positions is None:
            return []

        position_list: List[Dict[str, Any]] = []
        for pos in positions:
            position_list.append(
                {
                    "ticket": int(pos.ticket),
                    "symbol": str(pos.symbol),
                    "type": "BUY" if int(pos.type) == 0 else "SELL",
                    "type_code": int(pos.type),
                    "volume": float(pos.volume),
                    "price_open": float(pos.price_open),
                    "price_current": float(pos.price_current),
                    "sl": float(pos.sl),
                    "tp": float(pos.tp),
                    "profit": float(pos.profit),
                    "magic": int(pos.magic),
                    "comment": str(pos.comment),
                }
            )
        return position_list

    async def get_daily_realized_pnl(self, magic_number: Optional[int] = None) -> float:
        """
        Soma o resultado líquido realizado no dia atual (lucro + comissão + swap + taxas),
        ignorando movimentações de depósito/saque (DEAL_TYPE_BALANCE).
        """
        if not await self.ensure_connected():
            return 0.0

        now = datetime.now()
        day_start = datetime(now.year, now.month, now.day, 0, 0, 0)
        deals = await self.run_mt5(mt5.history_deals_get, day_start, now)
        if deals is None:
            return 0.0

        deal_type_buy = getattr(mt5, "DEAL_TYPE_BUY", 0)
        deal_type_sell = getattr(mt5, "DEAL_TYPE_SELL", 1)
        valid_entries = {
            getattr(mt5, "DEAL_ENTRY_OUT", 1),
            getattr(mt5, "DEAL_ENTRY_INOUT", 2),
            getattr(mt5, "DEAL_ENTRY_OUT_BY", 3),
        }

        realized_pnl = 0.0
        for deal in deals:
            if int(getattr(deal, "type", -1)) not in (deal_type_buy, deal_type_sell):
                continue
            if int(getattr(deal, "entry", -1)) not in valid_entries:
                continue
            if magic_number is not None and int(getattr(deal, "magic", 0)) != int(magic_number):
                continue
            realized_pnl += (
                float(getattr(deal, "profit", 0.0))
                + float(getattr(deal, "commission", 0.0))
                + float(getattr(deal, "swap", 0.0))
                + float(getattr(deal, "fee", 0.0))
            )
        return float(realized_pnl)

    async def check_connection(self) -> bool:
        if mt5 is None or not self.connected:
            return False
        try:
            terminal_info = await self.run_mt5(mt5.terminal_info)
            return terminal_info is not None
        except Exception as e:
            logger.error(f"Erro ao verificar conexão: {e}")
            return False
