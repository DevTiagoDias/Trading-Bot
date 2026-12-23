"""
Gestão de Risco Institucional: Critério de Kelly, Teto de Margem, Correlação Cambial
e Circuit Breaker de Perda Diária.

Melhorias v5.0:
- Filtro de Exposição Líquida por Moeda (evita superexposição correlacionada em USD/EUR/JPY).
- Daily Loss Circuit Breaker (bloqueia novas entradas ao atingir perda máxima diária,
  combinando PnL realizado do dia + PnL flutuante aberto).
- Bloqueio automático quando Kelly <= 0, teto por margem livre e precisão Decimal exata.
"""

from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, List, Optional, Sequence, Tuple
from core.logger import get_logger

logger = get_logger(__name__)

KNOWN_CURRENCY_CODES = {
    "USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD",
    "XAU", "XAG", "BTC", "ETH", "CNH", "SEK", "NOK", "SGD",
    "MXN", "ZAR", "HKD", "TRY", "PLN", "BRL",
}


class KellyRiskManager:
    """
    Gestor de risco de portfólio baseado no Critério de Kelly Fracionário,
    controle de margem, correlação cambial e circuit breaker diário.
    """

    def __init__(
        self,
        kelly_fraction: float = 0.20,
        max_risk_per_trade: float = 0.02,
        estimated_win_rate: float = 0.55,
        min_kelly_exposure: float = 0.005,
        max_kelly_exposure: float = 0.05,
        max_drawdown_pct: float = 20.0,
        max_margin_usage_pct: float = 0.50,
        max_daily_loss_pct: float = 5.0,
        max_currency_exposure: int = 2,
    ):
        self.kelly_fraction = float(kelly_fraction)
        self.max_risk_per_trade = float(max_risk_per_trade)
        self.estimated_win_rate = float(estimated_win_rate)
        self.min_kelly_exposure = float(min_kelly_exposure)
        self.max_kelly_exposure = float(max_kelly_exposure)
        self.max_drawdown_pct = float(max_drawdown_pct)
        self.max_margin_usage_pct = float(max_margin_usage_pct)
        self.max_daily_loss_pct = float(max_daily_loss_pct)
        self.max_currency_exposure = int(max_currency_exposure)

        self._daily_anchor_date: Optional[date] = None
        self._daily_start_equity: Optional[float] = None

        logger.info(
            f"KellyRiskManager v5 inicializado | "
            f"Kelly: {self.kelly_fraction:.2f} | "
            f"Max Risk/Trade: {self.max_risk_per_trade:.1%} | "
            f"Max Daily Loss: {self.max_daily_loss_pct:.1f}% | "
            f"Max Exposição/Moeda: ±{self.max_currency_exposure}"
        )

    # ------------------------------------------------------------------
    # Correlação / Exposição Líquida por Moeda
    # ------------------------------------------------------------------

    @staticmethod
    def parse_currency_pair(symbol: str) -> Optional[Tuple[str, str]]:
        """
        Extrai (moeda_base, moeda_cotação) de símbolos Forex/Metais,
        ignorando sufixos de corretora (ex.: 'EURUSDm', 'USDJPY.ecn' -> ('USD', 'JPY')).
        """
        if not symbol:
            return None
        letters_only = "".join(ch for ch in symbol.strip() if ch.isalpha())
        if len(letters_only) < 6:
            return None
        prefix = letters_only[:6].upper()
        base, quote = prefix[:3], prefix[3:6]
        if base == quote:
            return None
        if base in KNOWN_CURRENCY_CODES and quote in KNOWN_CURRENCY_CODES:
            return base, quote
        # Aceita par de 6 letras totalmente maiúsculas no símbolo original (ex.: EURUSD.r)
        raw_head = symbol.strip()[:6]
        if len(raw_head) == 6 and raw_head.isalpha() and raw_head.isupper():
            return raw_head[:3], raw_head[3:6]
        return None

    @classmethod
    def calculate_currency_exposures(
        cls, open_positions: Sequence[Dict[str, Any]]
    ) -> Dict[str, int]:
        """
        Calcula a exposição direcional líquida em unidades de posição por moeda.
        Ex.: BUY EURUSD (+1 EUR, -1 USD) + BUY GBPUSD (+1 GBP, -1 USD) -> USD = -2.
        """
        exposures: Dict[str, int] = {}
        for pos in open_positions or ():
            sym = str(pos.get("symbol", "") if isinstance(pos, dict) else getattr(pos, "symbol", ""))
            pair = cls.parse_currency_pair(sym)
            if pair is None:
                continue
            p_type = pos.get("type") if isinstance(pos, dict) else getattr(pos, "type", None)
            is_buy = (
                p_type.strip().upper() == "BUY"
                if isinstance(p_type, str)
                else int(p_type or 0) == 0
            )
            sign = 1 if is_buy else -1
            base, quote = pair
            exposures[base] = exposures.get(base, 0) + sign
            exposures[quote] = exposures.get(quote, 0) - sign
        return exposures

    def check_currency_exposure(
        self,
        symbol: str,
        action: str,
        open_positions: Sequence[Dict[str, Any]],
    ) -> Tuple[bool, str, Dict[str, int]]:
        """
        Verifica se a nova ordem aumentaria a concentração direcional em alguma moeda
        acima de `max_currency_exposure`. Operações que reduzem exposição (hedge) são permitidas.
        """
        current = self.calculate_currency_exposures(open_positions)
        if self.max_currency_exposure <= 0:
            return True, "Filtro cambial desativado", current

        pair = self.parse_currency_pair(symbol)
        if pair is None:
            return True, f"Símbolo {symbol} fora da grade cambial", current

        base, quote = pair
        sign = 1 if action.strip().upper() == "BUY" else -1
        cur_base = current.get(base, 0)
        cur_quote = current.get(quote, 0)
        new_base = cur_base + sign
        new_quote = cur_quote - sign

        if abs(new_base) > self.max_currency_exposure and abs(new_base) > abs(cur_base):
            return (
                False,
                f"Concentração máxima em {base} atingida ({cur_base:+d} -> {new_base:+d}, limite ±{self.max_currency_exposure})",
                current,
            )

        if abs(new_quote) > self.max_currency_exposure and abs(new_quote) > abs(cur_quote):
            return (
                False,
                f"Concentração máxima em {quote} atingida ({cur_quote:+d} -> {new_quote:+d}, limite ±{self.max_currency_exposure})",
                current,
            )

        return (
            True,
            f"Exposição cambial OK ({base}:{new_base:+d}, {quote}:{new_quote:+d})",
            current,
        )

    # ------------------------------------------------------------------
    # Circuit Breaker Diário (Perda Realizada + Flutuante do Dia)
    # ------------------------------------------------------------------

    def evaluate_daily_loss(
        self,
        account_balance: float,
        account_equity: float,
        daily_realized_pnl: Optional[float] = None,
        current_time: Optional[datetime] = None,
    ) -> Tuple[bool, float, str]:
        """
        Avalia perda acumulada no dia (realizada + flutuante).
        Retorna (aprovado, daily_loss_pct, mensagem).
        """
        if self.max_daily_loss_pct <= 0.0:
            return True, 0.0, "Circuit breaker diário desativado"

        now_dt = current_time or datetime.now()
        today = now_dt.date() if isinstance(now_dt, datetime) else now_dt

        if self._daily_anchor_date != today or self._daily_start_equity is None:
            self._daily_anchor_date = today
            if daily_realized_pnl is not None:
                self._daily_start_equity = max(account_balance - daily_realized_pnl, 1e-9)
            else:
                self._daily_start_equity = max(account_balance, account_equity, 1e-9)

        if daily_realized_pnl is not None:
            start_ref = max(account_balance - float(daily_realized_pnl), 1e-9)
            floating_pnl = account_equity - account_balance
            total_daily_pnl = float(daily_realized_pnl) + floating_pnl
        else:
            start_ref = max(self._daily_start_equity, 1e-9)
            total_daily_pnl = account_equity - start_ref

        daily_loss_pct = max(0.0, (-total_daily_pnl / start_ref) * 100.0)
        if daily_loss_pct >= self.max_daily_loss_pct:
            return (
                False,
                daily_loss_pct,
                (
                    f"Circuit Breaker Diário acionado: perda do dia {daily_loss_pct:.2f}% "
                    f">= limite {self.max_daily_loss_pct:.1f}%"
                ),
            )

        return True, daily_loss_pct, f"Perda diária: {daily_loss_pct:.2f}%"

    # ------------------------------------------------------------------
    # Dimensionamento de Kelly e Validação Multi-Camada
    # ------------------------------------------------------------------

    def calculate_kelly_fraction(
        self,
        win_rate: Optional[float] = None,
        payoff_ratio: float = 1.5,
    ) -> float:
        """
        Calcula a fração de Kelly ajustada.
        Retorna 0.0 se a expectativa matemática (edge) for nula ou negativa.
        """
        if payoff_ratio <= 0.0:
            return 0.0

        p = float(win_rate if win_rate is not None else self.estimated_win_rate)
        p = min(max(p, 0.0), 1.0)
        q = 1.0 - p
        b = float(payoff_ratio)

        kelly = (p * b - q) / b
        if kelly <= 0.0:
            logger.debug(
                f"Kelly <= 0 ({kelly:.2%}) para WinRate={p:.2%}, Payoff={b:.2f}. "
                f"Expectativa negativa — exposição zerada."
            )
            return 0.0

        fractional_kelly = kelly * self.kelly_fraction
        fractional_kelly = max(self.min_kelly_exposure, fractional_kelly)
        fractional_kelly = min(self.max_kelly_exposure, fractional_kelly)

        logger.debug(
            f"Kelly Calc | WinRate: {p:.2%} | Payoff: {b:.2f} | "
            f"Full Kelly: {kelly:.2%} | Fractional: {fractional_kelly:.2%}"
        )
        return fractional_kelly

    def calculate_position_size(
        self,
        account_balance: float,
        entry_price: float,
        stop_loss: float,
        symbol_info: Dict[str, Any],
        win_rate: Optional[float] = None,
        payoff_ratio: float = 1.5,
        margin_free: Optional[float] = None,
        margin_per_lot: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Calcula volume em lotes respeitando Kelly calibrado, risco máximo por trade,
        step/limites da corretora e margem livre disponível.
        """
        if account_balance <= 0.0:
            return self._invalid_position("Saldo da conta não positivo")

        point = float(symbol_info.get("point", 0.0))
        tick_value = float(symbol_info.get("trade_tick_value", 0.0))
        tick_size = float(symbol_info.get("trade_tick_size", 0.0))
        volume_min = float(symbol_info.get("volume_min", 0.01))
        volume_max = float(symbol_info.get("volume_max", 100.0))
        volume_step = float(symbol_info.get("volume_step", 0.01))

        if point <= 0.0 or tick_size <= 0.0 or tick_value <= 0.0:
            logger.error("Metadados de tick/point inválidos no símbolo")
            return self._invalid_position("Metadados do símbolo inválidos")

        sl_distance_points = abs(entry_price - stop_loss) / point
        if sl_distance_points <= 0.0:
            return self._invalid_position("Distância de Stop Loss igual a zero")

        risk_per_point = tick_value * (point / tick_size)
        risk_for_one_lot = sl_distance_points * risk_per_point
        if risk_for_one_lot <= 0.0:
            return self._invalid_position("Risco por lote inválido")

        kelly_frac = self.calculate_kelly_fraction(win_rate, payoff_ratio)
        if kelly_frac <= 0.0:
            logger.info("Position Sizing rejeitado: Kelly <= 0 (expectativa negativa).")
            return self._invalid_position("Expectativa matemática negativa (Kelly <= 0)")

        kelly_risk_amount = account_balance * kelly_frac
        max_risk_amount = account_balance * self.max_risk_per_trade
        target_risk_amount = min(kelly_risk_amount, max_risk_amount)

        raw_volume = target_risk_amount / risk_for_one_lot

        # Limita volume pela margem livre disponível (evita Erro 10019: No money)
        if (
            margin_free is not None
            and margin_per_lot is not None
            and margin_per_lot > 0.0
        ):
            if margin_free <= 0.0:
                return self._invalid_position("Sem margem livre disponível")
            max_volume_by_margin = (margin_free * self.max_margin_usage_pct) / margin_per_lot
            if max_volume_by_margin < volume_min:
                logger.warning(
                    f"Margem livre insuficiente ({margin_free:.2f}) para lote mínimo "
                    f"({volume_min} requer ~{volume_min * margin_per_lot:.2f} dentro do teto de margem)."
                )
                return self._invalid_position("Margem livre insuficiente para lote mínimo")
            if raw_volume > max_volume_by_margin:
                logger.info(
                    f"Volume limitado por margem livre: {raw_volume:.2f} -> {max_volume_by_margin:.2f} lotes"
                )
                raw_volume = max_volume_by_margin

        raw_volume = min(raw_volume, volume_max)
        volume = self._floor_to_step(raw_volume, volume_step)

        if volume < volume_min:
            min_lot_risk = volume_min * risk_for_one_lot
            if min_lot_risk <= max_risk_amount:
                volume = volume_min
            else:
                logger.warning(
                    f"Lote mínimo ({volume_min}) implica risco de {min_lot_risk:.2f} "
                    f"(>{max_risk_amount:.2f} permitido). Trade abortado."
                )
                return self._invalid_position(
                    "Lote mínimo excede risco máximo permitido para o saldo atual"
                )

        actual_risk = volume * risk_for_one_lot
        actual_risk_pct = (actual_risk / account_balance) * 100.0

        logger.info(
            f"Position Sizing | Balance: {account_balance:.2f} | "
            f"Kelly: {kelly_frac:.2%} | Volume: {volume:.2f} lots | "
            f"Actual Risk: {actual_risk:.2f} ({actual_risk_pct:.2f}%)"
        )

        return {
            "volume": volume,
            "risk_amount": actual_risk,
            "risk_percentage": actual_risk_pct,
            "kelly_fraction": kelly_frac,
            "sl_distance_points": sl_distance_points,
            "risk_per_point": risk_per_point,
            "valid": True,
        }

    def validate_trade(
        self,
        account_balance: float,
        account_equity: float,
        existing_positions: int,
        max_positions: int,
        proposed_risk: float,
        margin_free: Optional[float] = None,
        required_margin: Optional[float] = None,
        symbol: Optional[str] = None,
        action: Optional[str] = None,
        open_positions_list: Optional[Sequence[Dict[str, Any]]] = None,
        daily_realized_pnl: Optional[float] = None,
        current_time: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Valida limites globais da conta e do portfólio antes do envio da ordem.
        """
        if account_balance <= 0.0:
            return {
                "approved": False,
                "validations": [
                    {
                        "rule": "positive_balance",
                        "passed": False,
                        "message": "Saldo não positivo",
                    }
                ],
                "drawdown": 100.0,
                "risk_percentage": 0.0,
                "daily_loss_pct": 0.0,
            }

        validations: List[Dict[str, Any]] = []

        # 1. Máximo de posições simultâneas
        pos_ok = existing_positions < max_positions
        validations.append(
            {
                "rule": "max_positions",
                "passed": pos_ok,
                "message": (
                    f"Posições: {existing_positions}/{max_positions}"
                    if pos_ok
                    else f"Máximo de {max_positions} posições atingido"
                ),
            }
        )

        # 2. Drawdown flutuante atual
        drawdown = max(0.0, ((account_balance - account_equity) / account_balance) * 100.0)
        dd_ok = drawdown <= self.max_drawdown_pct
        validations.append(
            {
                "rule": "max_drawdown",
                "passed": dd_ok,
                "message": (
                    f"Drawdown: {drawdown:.2f}%"
                    if dd_ok
                    else f"Drawdown de {drawdown:.2f}% excede limite de {self.max_drawdown_pct:.1f}%"
                ),
            }
        )

        # 3. Circuit Breaker de Perda Diária
        daily_ok, daily_loss_pct, daily_msg = self.evaluate_daily_loss(
            account_balance=account_balance,
            account_equity=account_equity,
            daily_realized_pnl=daily_realized_pnl,
            current_time=current_time,
        )
        validations.append(
            {
                "rule": "daily_loss_limit",
                "passed": daily_ok,
                "message": daily_msg,
            }
        )

        # 4. Risco por operação
        risk_pct = (proposed_risk / account_balance) * 100.0
        max_risk_pct = self.max_risk_per_trade * 100.0
        risk_ok = risk_pct <= (max_risk_pct + 1e-6)
        validations.append(
            {
                "rule": "max_trade_risk",
                "passed": risk_ok,
                "message": (
                    f"Risco: {risk_pct:.2f}%"
                    if risk_ok
                    else f"Risco de {risk_pct:.2f}% excede máximo de {max_risk_pct:.2f}%"
                ),
            }
        )

        # 5. Equity positivo
        eq_ok = account_equity > 0.0
        validations.append(
            {
                "rule": "positive_equity",
                "passed": eq_ok,
                "message": f"Equity: {account_equity:.2f}" if eq_ok else "Equity não positivo",
            }
        )

        # 6. Margem livre (quando informada)
        if margin_free is not None and required_margin is not None:
            margin_ok = margin_free >= required_margin and margin_free > 0.0
            validations.append(
                {
                    "rule": "free_margin",
                    "passed": margin_ok,
                    "message": (
                        f"Margem requerida: {required_margin:.2f} <= Livre: {margin_free:.2f}"
                        if margin_ok
                        else f"Margem insuficiente (requer {required_margin:.2f}, livre {margin_free:.2f})"
                    ),
                }
            )

        # 7. Exposição cambial correlacionada por moeda (ex.: concentração em USD)
        if symbol and action and open_positions_list is not None:
            ccy_ok, ccy_msg, _ = self.check_currency_exposure(
                symbol=symbol,
                action=action,
                open_positions=open_positions_list,
            )
            validations.append(
                {
                    "rule": "currency_exposure",
                    "passed": ccy_ok,
                    "message": ccy_msg,
                }
            )

        all_passed = all(v["passed"] for v in validations)
        if all_passed:
            logger.info("✓ Validação de risco de portfólio APROVADA")
        else:
            failed = [v["message"] for v in validations if not v["passed"]]
            logger.warning(f"✗ Validação de risco REJEITADA: {', '.join(failed)}")

        return {
            "approved": all_passed,
            "validations": validations,
            "drawdown": drawdown,
            "risk_percentage": risk_pct,
            "daily_loss_pct": daily_loss_pct,
        }

    @staticmethod
    def _floor_to_step(value: float, step: float) -> float:
        if step <= 0.0:
            return max(0.0, float(value))
        if value <= 0.0:
            return 0.0

        d_val = Decimal(str(value))
        d_step = Decimal(str(step))
        steps_count = (d_val / d_step).to_integral_value(rounding=ROUND_DOWN)
        return float(steps_count * d_step)

    def _round_to_step(self, value: float, step: float) -> float:
        return self._floor_to_step(value, step)

    @staticmethod
    def _invalid_position(reason: str = "") -> Dict[str, Any]:
        return {
            "volume": 0.0,
            "risk_amount": 0.0,
            "risk_percentage": 0.0,
            "kelly_fraction": 0.0,
            "sl_distance_points": 0.0,
            "risk_per_point": 0.0,
            "valid": False,
            "reason": reason,
        }

    @staticmethod
    def calculate_payoff_ratio(
        entry_price: float,
        stop_loss: float,
        take_profit: float,
    ) -> float:
        risk = abs(entry_price - stop_loss)
        reward = abs(take_profit - entry_price)
        if risk <= 0.0:
            return 0.0
        return reward / risk
