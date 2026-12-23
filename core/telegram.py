"""
Cliente Telegram Assíncrono Thread-Safe com Controle Operacional.

Melhorias desta versão:
- Corrige ValueError fatal em /fechar e /fechar_todas (tratamento unificado de 'BUY'/'SELL' e códigos int).
- Corrige exibição invertida de posições de COMPRA em /status.
- Deduplica fechamento em /fechar_todas por ticket individual (sem fechar o mesmo símbolo repetidamente)
  usando OrderManager / mt5_client.run_mt5 com segurança de thread.
- Reutiliza sessão HTTP aiohttp durante o ciclo de vida do serviço.
"""

import asyncio
import html
from typing import Any, Dict, Optional
import aiohttp

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None  # type: ignore[assignment]

from core.logger import get_logger

logger = get_logger(__name__)

ORDER_TYPE_BUY = getattr(mt5, "ORDER_TYPE_BUY", 0)
ORDER_TYPE_SELL = getattr(mt5, "ORDER_TYPE_SELL", 1)
TRADE_ACTION_DEAL = getattr(mt5, "TRADE_ACTION_DEAL", 1)
ORDER_TIME_GTC = getattr(mt5, "ORDER_TIME_GTC", 0)
ORDER_FILLING_FOK = getattr(mt5, "ORDER_FILLING_FOK", 0)
ORDER_FILLING_IOC = getattr(mt5, "ORDER_FILLING_IOC", 1)
ORDER_FILLING_RETURN = getattr(mt5, "ORDER_FILLING_RETURN", 2)
TRADE_RETCODE_DONE = getattr(mt5, "TRADE_RETCODE_DONE", 10009)


class TelegramBot:
    """
    Cliente para interação e monitoramento via Telegram Bot API.
    """

    def __init__(
        self,
        token: str,
        chat_id: str,
        enabled: bool = True,
        order_manager: Optional[Any] = None,
    ):
        self.token = str(token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.enabled = bool(enabled and self.token and self.chat_id)
        self.order_manager = order_manager
        self.running = False
        self.alerts_muted = False
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self.last_update_id = 0
        self._session: Optional[aiohttp.ClientSession] = None

        if self.enabled:
            logger.info("TelegramBot ativado e configurado.")
        else:
            logger.info("TelegramBot desativado.")

    @staticmethod
    def _get_field(pos: Any, key: str, default: Any = None) -> Any:
        if isinstance(pos, dict):
            return pos.get(key, default)
        return getattr(pos, key, default)

    @classmethod
    def _is_buy_position(cls, pos: Any) -> bool:
        """Identifica com segurança se uma posição é COMPRA independente do formato (str ou int)."""
        p_type = cls._get_field(pos, "type")
        if isinstance(p_type, str):
            return p_type.strip().upper() == "BUY"
        if isinstance(p_type, int):
            return p_type == ORDER_TYPE_BUY
        type_code = cls._get_field(pos, "type_code")
        if isinstance(type_code, int):
            return type_code == ORDER_TYPE_BUY
        return False

    async def start(self, mt5_client: Any) -> None:
        """Inicia o loop de long-polling de mensagens em background."""
        if not self.enabled:
            return
        self.running = True
        logger.info("Telegram: iniciando escuta de comandos em background...")

        timeout_cfg = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            self._session = session
            try:
                while self.running:
                    try:
                        payload = {
                            "offset": self.last_update_id + 1,
                            "timeout": 2,
                            "allowed_updates": ["message"],
                        }
                        async with session.post(
                            f"{self.base_url}/getUpdates", json=payload
                        ) as response:
                            if response.status == 200:
                                data = await response.json()
                                if data.get("ok"):
                                    for update in data.get("result", []):
                                        self.last_update_id = update["update_id"]
                                        if "message" in update:
                                            await self._handle_message(
                                                update["message"], mt5_client
                                            )
                    except asyncio.CancelledError:
                        break
                    except asyncio.TimeoutError:
                        pass
                    except Exception as e:
                        logger.debug(f"Erro temporário no polling do Telegram: {e}")
                        await asyncio.sleep(2.0)

                    await asyncio.sleep(0.1)
            finally:
                self._session = None

    def stop(self) -> None:
        self.running = False

    async def _handle_message(self, message: Dict[str, Any], mt5_client: Any) -> None:
        sender_id = str(message.get("chat", {}).get("id", ""))
        text = str(message.get("text", "")).strip()
        cmd = text.lower()

        # Autorização estrita pelo chat_id configurado
        if sender_id != self.chat_id:
            return

        if cmd == "/saldo":
            await self._reply_balance(mt5_client)
        elif cmd == "/status":
            await self._reply_status(mt5_client)
        elif cmd == "/fechar" or cmd.startswith("/fechar "):
            parts = cmd.split()
            if len(parts) >= 2 and parts[1].strip():
                await self._reply_fechar(mt5_client, parts[1].strip().upper())
            else:
                await self.send_message("⚠️ Formato inválido. Use: <code>/fechar EURUSD</code>")
        elif cmd == "/fechar_todas":
            await self._reply_fechar_todas(mt5_client)
        elif cmd == "/parar":
            self.alerts_muted = True
            await self.send_message(
                "🔕 <b>Alertas Pausados.</b>\nO robô continua operando silenciosamente."
            )
        elif cmd == "/retomar":
            self.alerts_muted = False
            await self.send_message("🔔 <b>Alertas Retomados.</b>")
        elif cmd in ("/ajuda", "/start"):
            await self.send_message(
                "🤖 <b>Painel de Controle:</b>\n\n"
                "💰 /saldo - Ver saldo e patrimônio\n"
                "📊 /status - Ver negociações abertas\n"
                "🛑 /fechar ATIVO - Encerrar posições do ativo\n"
                "💥 /fechar_todas - Fechar TODAS as posições\n"
                "🔕 /parar - Silenciar alertas de ordens\n"
                "🔔 /retomar - Reativar alertas de ordens"
            )

    async def _reply_balance(self, mt5_client: Any) -> None:
        if not await mt5_client.ensure_connected():
            await self.send_message("⚠️ MT5 Desconectado.")
            return
        info = await mt5_client.get_account_info()
        if info:
            emoji = "🟢" if info["profit"] >= 0 else "🔴"
            await self.send_message(
                f"💰 <b>Financeiro</b>\n"
                f"💵 Saldo: <b>${info['balance']:,.2f}</b>\n"
                f"📈 Equity: <b>${info['equity']:,.2f}</b>\n"
                f"🛡 Margem Livre: <b>${info.get('margin_free', 0.0):,.2f}</b>\n"
                f"{emoji} Lucro Aberto: <b>${info['profit']:,.2f}</b>"
            )

    async def _reply_status(self, mt5_client: Any) -> None:
        if not await mt5_client.ensure_connected():
            await self.send_message("⚠️ MT5 Desconectado.")
            return
        positions = await mt5_client.get_positions()
        if not positions:
            await self.send_message("✅ Nenhuma negociação aberta no momento.")
            return

        msg = f"📊 <b>Posições Abertas ({len(positions)}):</b>\n\n"
        for pos in positions:
            sym = html.escape(str(self._get_field(pos, "symbol", "?")))
            ticket = self._get_field(pos, "ticket", "?")
            vol = float(self._get_field(pos, "volume", 0.0))
            prof = float(self._get_field(pos, "profit", 0.0))
            action = "COMPRA 🟢" if self._is_buy_position(pos) else "VENDA 🔴"
            msg += (
                f"🔸 <b>{sym}</b> (<code>#{ticket}</code>) | {action} | Lote {vol:.2f}\n"
                f"   Lucro: ${prof:.2f}\n\n"
            )
        await self.send_message(msg)

    async def _close_single_position(
        self, mt5_client: Any, pos: Any
    ) -> Dict[str, Any]:
        """Fecha uma única posição de forma thread-safe via OrderManager ou run_mt5."""
        ticket = int(self._get_field(pos, "ticket"))
        symbol = str(self._get_field(pos, "symbol"))
        vol = float(self._get_field(pos, "volume"))
        prof = float(self._get_field(pos, "profit", 0.0))

        # Caminho preferencial: reutiliza OrderManager com normalização e Lock compartilhado
        if self.order_manager is not None:
            res = await self.order_manager.close_position(
                ticket=ticket,
                comment="TG Force Close",
                deviation_override=200,
            )
            res.setdefault("profit", prof)
            res.setdefault("symbol", symbol)
            res.setdefault("ticket", ticket)
            return res

        # Caminho alternativo standalone (ainda protegido por mt5_client.run_mt5)
        is_buy = self._is_buy_position(pos)
        close_order_type = ORDER_TYPE_SELL if is_buy else ORDER_TYPE_BUY
        filling_types = [ORDER_FILLING_IOC, ORDER_FILLING_FOK, ORDER_FILLING_RETURN]

        final_result = None
        for filling in filling_types:
            symbol_info = await mt5_client.get_symbol_info(symbol)
            if not symbol_info:
                continue
            digits = int(symbol_info.get("digits", 5))
            raw_price = (
                symbol_info["bid"]
                if close_order_type == ORDER_TYPE_SELL
                else symbol_info["ask"]
            )
            request = {
                "action": TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": vol,
                "type": close_order_type,
                "position": ticket,
                "price": round(float(raw_price), digits),
                "deviation": 200,
                "type_time": ORDER_TIME_GTC,
                "type_filling": filling,
            }
            result = await mt5_client.run_mt5(mt5.order_send, request)
            final_result = result
            if result is not None and result.retcode == TRADE_RETCODE_DONE:
                return {
                    "success": True,
                    "ticket": ticket,
                    "symbol": symbol,
                    "profit": prof,
                }
            await asyncio.sleep(0.3)

        code = getattr(final_result, "retcode", "N/A")
        comment = getattr(final_result, "comment", "Sem resposta da corretora")
        return {
            "success": False,
            "ticket": ticket,
            "symbol": symbol,
            "error": f"Código {code}: {comment}",
        }

    async def _reply_fechar(self, mt5_client: Any, symbol: str) -> None:
        if not await mt5_client.ensure_connected():
            await self.send_message("⚠️ MT5 Desconectado.")
            return

        safe_sym = html.escape(symbol)
        positions = await mt5_client.get_positions(symbol)
        if not positions:
            await self.send_message(f"⚠️ Nenhuma negociação aberta para <b>{safe_sym}</b>.")
            return

        await self.send_message(f"⏳ Encerrando {len(positions)} posição(ões) em <b>{safe_sym}</b>...")
        for pos in positions:
            try:
                res = await self._close_single_position(mt5_client, pos)
                ticket = res.get("ticket", "?")
                if res.get("success"):
                    prof = float(res.get("profit", 0.0))
                    emoji = "🟢" if prof >= 0 else "🔴"
                    await self.send_message(
                        f"✅ <b>{safe_sym}</b> (<code>#{ticket}</code>) fechado!\n"
                        f"{emoji} Resultado: ${prof:.2f}"
                    )
                else:
                    err = html.escape(str(res.get("error", "Erro desconhecido")))
                    await self.send_message(
                        f"❌ <b>Falha ao fechar {safe_sym}</b> (<code>#{ticket}</code>):\n{err}"
                    )
            except Exception as e:
                logger.error(f"Erro no fechamento de {symbol}: {e}", exc_info=True)
                await self.send_message(f"❌ Erro interno ao fechar <b>{safe_sym}</b>.")

    async def _reply_fechar_todas(self, mt5_client: Any) -> None:
        if not await mt5_client.ensure_connected():
            await self.send_message("⚠️ MT5 Desconectado.")
            return

        positions = await mt5_client.get_positions()
        if not positions:
            await self.send_message("⚠️ Nenhuma posição aberta no momento.")
            return

        await self.send_message(
            f"🚨 <b>EMERGÊNCIA:</b> Encerrando TODAS as {len(positions)} posições abertas..."
        )
        closed_count = 0
        for pos in positions:
            res = await self._close_single_position(mt5_client, pos)
            sym = html.escape(str(res.get("symbol", "?")))
            ticket = res.get("ticket", "?")
            if res.get("success"):
                closed_count += 1
                prof = float(res.get("profit", 0.0))
                emoji = "🟢" if prof >= 0 else "🔴"
                await self.send_message(
                    f"✅ <b>{sym}</b> (<code>#{ticket}</code>) encerrado ({emoji} ${prof:.2f})"
                )
            else:
                err = html.escape(str(res.get("error", "Falha")))
                await self.send_message(
                    f"❌ Falha em <b>{sym}</b> (<code>#{ticket}</code>): {err}"
                )
            await asyncio.sleep(0.2)

        await self.send_message(
            f"🏁 Operação concluída: <b>{closed_count}/{len(positions)}</b> posições encerradas."
        )

    async def send_message(self, message: str) -> bool:
        if not self.enabled:
            return False
        payload = {
            "chat_id": self.chat_id,
            "text": message,
            "parse_mode": "HTML",
        }
        try:
            if self._session is not None and not self._session.closed:
                async with self._session.post(
                    f"{self.base_url}/sendMessage", json=payload
                ) as resp:
                    return resp.status == 200

            timeout_cfg = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
                async with session.post(
                    f"{self.base_url}/sendMessage", json=payload
                ) as resp:
                    return resp.status == 200
        except Exception as e:
            logger.error(f"Falha ao enviar mensagem para Telegram: {e}")
            return False

    async def send_trade_alert(
        self,
        symbol: str,
        action: str,
        price: float,
        volume: float,
        sl: float,
        tp: float,
        prob: float,
        ticket: int,
        balance: float,
        equity: float,
    ) -> None:
        if self.alerts_muted or not self.enabled:
            return
        emoji = "🟢" if action == "BUY" else "🔴"
        msg = (
            f"{emoji} <b>NOVA ORDEM: {html.escape(symbol)}</b>\n\n"
            f"<b>Ação:</b> {html.escape(action)}\n"
            f"<b>Lote:</b> {volume:.2f}\n"
            f"<b>Preço:</b> {price}\n"
            f"<b>Ticket:</b> <code>{ticket}</code>\n\n"
            f"🎯 <b>Alvo (TP):</b> {tp}\n"
            f"🛑 <b>Risco (SL):</b> {sl}\n"
            f"🤖 <b>Confiança IA:</b> {prob:.1%}\n"
            f"──────────────\n"
            f"💰 Saldo: ${balance:,.2f} | Equity: ${equity:,.2f}"
        )
        await self.send_message(msg)

    async def send_startup_message(self, balance: float) -> None:
        if self.enabled:
            await self.send_message(
                f"🚀 <b>Trading Bot Iniciado</b>\n"
                f"💰 Saldo Inicial: ${balance:,.2f}\n"
                f"👉 Digite /ajuda para ver os comandos."
            )