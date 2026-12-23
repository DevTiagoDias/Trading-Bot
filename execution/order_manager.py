"""
Gestor de Execução de Ordens ECN/STP Assíncrono e Thread-Safe.

Melhorias desta versão:
- Todas as chamadas order_send/positions_get passam por mt5_client.run_mt5 (Lock + thread),
  eliminando travamento do event loop e corrida com o Telegram.
- Normalização automática de preços SL/TP para os `digits` do símbolo, recalculados a partir
  do preço real de execução (Ask para BUY, Bid para SELL) e respeitando `trade_stops_level`.
- Verifica `trade_allowed` antes de enviar ordens e interrompe imediatamente sem retries
  inúteis em erros permanentes (10019 No money, 10027 AutoTrading disabled, 10018 Market closed).
- Fechamento resiliente com fallback automático entre todos os filling modes suportados.
"""

import asyncio
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None  # type: ignore[assignment]

from core.logger import get_logger
from core.mt5_client import MT5Client

logger = get_logger(__name__)

# Constantes padrão MT5 (permitem execução de testes mesmo sem o módulo binário C)
ORDER_TYPE_BUY = getattr(mt5, "ORDER_TYPE_BUY", 0)
ORDER_TYPE_SELL = getattr(mt5, "ORDER_TYPE_SELL", 1)
POSITION_TYPE_BUY = getattr(mt5, "POSITION_TYPE_BUY", 0)
TRADE_ACTION_DEAL = getattr(mt5, "TRADE_ACTION_DEAL", 1)
TRADE_ACTION_SLTP = getattr(mt5, "TRADE_ACTION_SLTP", 6)
ORDER_TIME_GTC = getattr(mt5, "ORDER_TIME_GTC", 0)
ORDER_FILLING_FOK = getattr(mt5, "ORDER_FILLING_FOK", 0)
ORDER_FILLING_IOC = getattr(mt5, "ORDER_FILLING_IOC", 1)
ORDER_FILLING_RETURN = getattr(mt5, "ORDER_FILLING_RETURN", 2)
TRADE_RETCODE_DONE = getattr(mt5, "TRADE_RETCODE_DONE", 10009)

# Códigos de erro permanentes que NÃO devem sofrer retry
NON_RETRIABLE_RETCODES = {
    10006,  # TRADE_RETCODE_REJECT
    10014,  # TRADE_RETCODE_INVALID_VOLUME
    10015,  # TRADE_RETCODE_INVALID_PRICE
    10016,  # TRADE_RETCODE_INVALID_STOPS
    10017,  # TRADE_RETCODE_TRADE_DISABLED
    10018,  # TRADE_RETCODE_MARKET_CLOSED
    10019,  # TRADE_RETCODE_NO_MONEY
    10026,  # TRADE_RETCODE_SERVER_DISABLES_AT
    10027,  # TRADE_RETCODE_CLIENT_DISABLES_AT (AutoTrading desativado no terminal)
}


class OrderManager:
    """
    Gestor de ordens para trading no MetaTrader 5.
    """

    def __init__(
        self,
        mt5_client: MT5Client,
        magic_number: int = 987654321,
        deviation: int = 20,
        max_retries: int = 3,
    ):
        self.mt5_client = mt5_client
        self.magic_number = int(magic_number)
        self.deviation = int(deviation)
        self.max_retries = int(max_retries)

        logger.info(
            f"OrderManager inicializado - Magic: {self.magic_number}, Deviation: {self.deviation}"
        )

    @staticmethod
    def _normalize_stops(
        order_type: Literal["BUY", "SELL"],
        execution_price: float,
        reference_entry: float,
        raw_sl: float,
        raw_tp: float,
        symbol_info: Dict[str, Any],
    ) -> tuple[float, float, float]:
        """
        Ajusta SL e TP mantendo as distâncias originais em relação ao preço real
        de execução (Ask/Bid), garante distância mínima exigida pela corretora
        (`trade_stops_level`) e arredonda todos os preços para `digits`.
        """
        digits = int(symbol_info.get("digits", 5))
        point = float(symbol_info.get("point", 10 ** (-digits)))
        stops_level = int(symbol_info.get("trade_stops_level", 0))
        min_dist = max((stops_level + 1) * point, 2.0 * point)

        base_ref = reference_entry if reference_entry > 0.0 else execution_price
        sl_dist = max(abs(base_ref - raw_sl), min_dist) if raw_sl > 0.0 else 0.0
        tp_dist = max(abs(raw_tp - base_ref), min_dist) if raw_tp > 0.0 else 0.0

        price = round(float(execution_price), digits)
        if order_type == "BUY":
            sl = round(price - sl_dist, digits) if sl_dist > 0.0 else 0.0
            tp = round(price + tp_dist, digits) if tp_dist > 0.0 else 0.0
        else:
            sl = round(price + sl_dist, digits) if sl_dist > 0.0 else 0.0
            tp = round(price - tp_dist, digits) if tp_dist > 0.0 else 0.0

        return price, sl, tp

    async def send_market_order(
        self,
        symbol: str,
        order_type: Literal["BUY", "SELL"],
        volume: float,
        stop_loss: float,
        take_profit: float,
        comment: str = "AI Robot",
        reference_entry: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Envia ordem a mercado com normalização de dígitos, validação de AutoTrading
        e tratamento seletivo de erros recuperáveis vs permanentes.
        """
        if not await self.mt5_client.ensure_connected():
            return self._order_failed("Sem conexão com MT5")

        account_info = await self.mt5_client.get_account_info()
        if account_info and not account_info.get("trade_allowed", True):
            msg = (
                "AutoTrading desativado no terminal MT5 ou na conta (Erro 10027). "
                "Ative o botão 'Algo Trading' no MetaTrader 5."
            )
            logger.error(msg)
            return self._order_failed(msg, retcode=10027)

        symbol_info = await self.mt5_client.get_symbol_info(symbol)
        if symbol_info is None:
            return self._order_failed(f"Símbolo {symbol} inválido")

        mt5_order_type = ORDER_TYPE_BUY if order_type == "BUY" else ORDER_TYPE_SELL
        filling_modes = self._get_ordered_filling_modes(symbol_info["filling_mode"])
        filling_idx = 0

        for attempt in range(1, self.max_retries + 1):
            if attempt > 1:
                symbol_info = await self.mt5_client.get_symbol_info(symbol)
                if symbol_info is None:
                    return self._order_failed("Erro ao atualizar cotação")

            raw_quote = symbol_info["ask"] if order_type == "BUY" else symbol_info["bid"]
            price, norm_sl, norm_tp = self._normalize_stops(
                order_type=order_type,
                execution_price=raw_quote,
                reference_entry=reference_entry,
                raw_sl=stop_loss,
                raw_tp=take_profit,
                symbol_info=symbol_info,
            )

            filling_mode = filling_modes[min(filling_idx, len(filling_modes) - 1)]
            request = {
                "action": TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(volume),
                "type": mt5_order_type,
                "price": price,
                "sl": norm_sl,
                "tp": norm_tp,
                "deviation": self.deviation,
                "magic": self.magic_number,
                "comment": comment[:31],  # Limite de 31 chars do MT5
                "type_time": ORDER_TIME_GTC,
                "type_filling": filling_mode,
            }

            logger.info(
                f"Tentativa {attempt}/{self.max_retries} | {order_type} {symbol} "
                f"{volume:.2f} lots @ {price} | SL: {norm_sl} | TP: {norm_tp} | "
                f"Filling: {filling_mode}"
            )

            result = await self.mt5_client.run_mt5(mt5.order_send, request)

            if result is None:
                error = await self.mt5_client.run_mt5(mt5.last_error)
                logger.error(f"Erro IPC ao enviar ordem: {error}")
                if attempt < self.max_retries:
                    await asyncio.sleep(0.4)
                    continue
                return self._order_failed(f"MT5 Error: {error}")

            if result.retcode == TRADE_RETCODE_DONE:
                logger.info(
                    f"✓ ORDEM EXECUTADA | Ticket: {result.order} | "
                    f"Volume: {result.volume} | Preço: {result.price}"
                )
                return {
                    "success": True,
                    "ticket": result.order,
                    "volume": result.volume,
                    "price": result.price,
                    "sl": norm_sl,
                    "tp": norm_tp,
                    "symbol": symbol,
                    "type": order_type,
                    "comment": result.comment,
                    "retcode": result.retcode,
                }

            if result.retcode == 10004:  # REQUOTE
                logger.warning(f"⚠ REQUOTE (10004) em {symbol}. Atualizando preço...")
                if attempt < self.max_retries:
                    await asyncio.sleep(0.2)
                    continue
                return self._order_failed(
                    f"Requote persistente após {self.max_retries} tentativas",
                    retcode=10004,
                )

            if result.retcode in (10013, 10030):  # INVALID_REQUEST ou UNSUPPORTED_FILLING
                logger.warning(
                    f"⚠ Filling mode {filling_mode} recusado ({result.retcode}). "
                    f"Alternando modo de preenchimento..."
                )
                if filling_idx + 1 < len(filling_modes) and attempt < self.max_retries:
                    filling_idx += 1
                    await asyncio.sleep(0.3)
                    continue
                return self._order_failed(
                    f"Ordem rejeitada ({result.retcode}): {result.comment}",
                    retcode=result.retcode,
                )

            if result.retcode in NON_RETRIABLE_RETCODES:
                logger.error(
                    f"✗ Erro permanente ({result.retcode}) em {symbol}: {result.comment}"
                )
                return self._order_failed(
                    f"Erro {result.retcode}: {result.comment}",
                    retcode=result.retcode,
                )

            logger.error(f"✗ Erro MT5 ({result.retcode}): {result.comment}")
            if attempt < self.max_retries:
                await asyncio.sleep(0.5)
                continue
            return self._order_failed(
                f"Erro {result.retcode}: {result.comment}",
                retcode=result.retcode,
            )

        return self._order_failed("Máximo de tentativas excedido")

    async def close_position(
        self,
        ticket: int,
        comment: str = "Close by Bot",
        deviation_override: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Fecha posição aberta pelo ticket tentando todos os modos de filling suportados.
        """
        if not await self.mt5_client.ensure_connected():
            return self._order_failed("Sem conexão com MT5")

        positions = await self.mt5_client.run_mt5(mt5.positions_get, ticket=int(ticket))
        if positions is None or len(positions) == 0:
            return self._order_failed(f"Posição {ticket} não encontrada")

        position = positions[0]
        symbol = str(position.symbol)
        is_buy_pos = int(position.type) == POSITION_TYPE_BUY
        close_order_type = ORDER_TYPE_SELL if is_buy_pos else ORDER_TYPE_BUY
        price_side = "bid" if is_buy_pos else "ask"

        symbol_info = await self.mt5_client.get_symbol_info(symbol)
        if symbol_info is None:
            return self._order_failed(f"Erro ao obter cotação de {symbol} para fechamento")

        filling_modes = self._get_ordered_filling_modes(symbol_info["filling_mode"])
        dev = int(deviation_override if deviation_override is not None else self.deviation)

        last_result = None
        for idx, filling_mode in enumerate(filling_modes):
            if idx > 0:
                symbol_info = await self.mt5_client.get_symbol_info(symbol) or symbol_info

            digits = int(symbol_info.get("digits", 5))
            price = round(float(symbol_info[price_side]), digits)

            request = {
                "action": TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(position.volume),
                "type": close_order_type,
                "position": int(ticket),
                "price": price,
                "deviation": dev,
                "magic": int(getattr(position, "magic", self.magic_number)),
                "comment": comment[:31],
                "type_time": ORDER_TIME_GTC,
                "type_filling": filling_mode,
            }

            result = await self.mt5_client.run_mt5(mt5.order_send, request)
            last_result = result

            if result is not None and result.retcode == TRADE_RETCODE_DONE:
                logger.info(f"✓ Posição {ticket} ({symbol}) encerrada @ {result.price}")
                return {
                    "success": True,
                    "ticket": int(ticket),
                    "symbol": symbol,
                    "close_price": float(result.price),
                    "profit": float(position.profit),
                    "comment": result.comment,
                    "retcode": result.retcode,
                }

            if result is not None and result.retcode in NON_RETRIABLE_RETCODES:
                break

            await asyncio.sleep(0.25)

        if last_result is None:
            err = await self.mt5_client.run_mt5(mt5.last_error)
            return self._order_failed(f"Erro IPC ao fechar posição {ticket}: {err}")

        return self._order_failed(
            f"Falha ao fechar (retcode {last_result.retcode}): {last_result.comment}",
            retcode=last_result.retcode,
        )

    def _get_ordered_filling_modes(self, filling_mode_flags: int) -> List[int]:
        """Retorna lista ordenada de filling modes suportados + fallbacks seguros."""
        modes: List[int] = []
        if filling_mode_flags & 1:
            modes.append(ORDER_FILLING_FOK)
        if filling_mode_flags & 2:
            modes.append(ORDER_FILLING_IOC)
        if filling_mode_flags & 4:
            modes.append(ORDER_FILLING_RETURN)

        for fallback in (ORDER_FILLING_IOC, ORDER_FILLING_FOK, ORDER_FILLING_RETURN):
            if fallback not in modes:
                modes.append(fallback)
        return modes

    def _get_filling_mode(self, filling_mode_flags: int) -> int:
        return self._get_ordered_filling_modes(filling_mode_flags)[0]

    @staticmethod
    def _order_failed(reason: str, retcode: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "success": False,
            "error": reason,
            "timestamp": datetime.now().isoformat(),
        }
        if retcode is not None:
            payload["retcode"] = retcode
        return payload

    async def modify_position(
        self,
        ticket: int,
        new_sl: Optional[float] = None,
        new_tp: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not await self.mt5_client.ensure_connected():
            return self._order_failed("Sem conexão com MT5")

        positions = await self.mt5_client.run_mt5(mt5.positions_get, ticket=int(ticket))
        if positions is None or len(positions) == 0:
            return self._order_failed(f"Posição {ticket} não encontrada")

        position = positions[0]
        symbol_info = await self.mt5_client.get_symbol_info(position.symbol)
        digits = int(symbol_info.get("digits", 5)) if symbol_info else 5

        sl = round(float(new_sl), digits) if new_sl is not None else float(position.sl)
        tp = round(float(new_tp), digits) if new_tp is not None else float(position.tp)

        request = {
            "action": TRADE_ACTION_SLTP,
            "symbol": position.symbol,
            "position": int(ticket),
            "sl": sl,
            "tp": tp,
        }

        result = await self.mt5_client.run_mt5(mt5.order_send, request)
        if result is None:
            error = await self.mt5_client.run_mt5(mt5.last_error)
            return self._order_failed(f"Erro ao modificar: {error}")

        if result.retcode == TRADE_RETCODE_DONE:
            logger.info(f"✓ Posição {ticket} modificada - SL: {sl}, TP: {tp}")
            return {"success": True, "ticket": int(ticket), "sl": sl, "tp": tp}

        return self._order_failed(
            f"Falha ao modificar (retcode {result.retcode}): {result.comment}",
            retcode=result.retcode,
        )
