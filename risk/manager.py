"""
Gestão de Risco Quantitativa com Critério de Kelly Fracionário e Controle de Margem.

Melhorias desta versão:
- Bloqueia operação quando Kelly <= 0 (expectativa matemática negativa), em vez de
  forçar exposição mínima com edge negativo.
- Arredondamento exato para baixo (Decimal ROUND_DOWN) no step do lote, evitando
  erros de ponto flutuante IEEE-754 (ex.: 0.030000000000000002) e violação de teto de risco.
- Limitação automática do volume pela margem livre disponível (evita Erro 10019: No money).
- Limite de drawdown configurável.
"""

from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, Optional
from core.logger import get_logger

logger = get_logger(__name__)


class KellyRiskManager:
    """
    Gestor de risco baseado no Critério de Kelly Fracionário:
        f* = (p * b - q) / b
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
    ):
        self.kelly_fraction = float(kelly_fraction)
        self.max_risk_per_trade = float(max_risk_per_trade)
        self.estimated_win_rate = float(estimated_win_rate)
        self.min_kelly_exposure = float(min_kelly_exposure)
        self.max_kelly_exposure = float(max_kelly_exposure)
        self.max_drawdown_pct = float(max_drawdown_pct)
        self.max_margin_usage_pct = float(max_margin_usage_pct)

        logger.info(
            f"KellyRiskManager inicializado | "
            f"Fração: {self.kelly_fraction:.2f} | "
            f"Max Risk/Trade: {self.max_risk_per_trade:.1%} | "
            f"Max Drawdown: {self.max_drawdown_pct:.1f}% | "
            f"Max Margem/Trade: {self.max_margin_usage_pct:.0%}"
        )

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
        Calcula volume em lotes respeitando Kelly, risco máximo por trade,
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
            # Permite volume_min apenas se ele não violar o risco máximo permitido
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
    ) -> Dict[str, Any]:
        """
        Valida limites globais da conta antes do envio da ordem.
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
            }

        validations = []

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

        # 3. Risco por operação (com tolerância numérica de 1e-6)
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

        # 4. Equity positivo
        eq_ok = account_equity > 0.0
        validations.append(
            {
                "rule": "positive_equity",
                "passed": eq_ok,
                "message": f"Equity: {account_equity:.2f}" if eq_ok else "Equity não positivo",
            }
        )

        # 5. Margem livre (quando informada)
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

        all_passed = all(v["passed"] for v in validations)
        if all_passed:
            logger.info("✓ Validação de risco APROVADA")
        else:
            failed = [v["message"] for v in validations if not v["passed"]]
            logger.warning(f"✗ Validação de risco REJEITADA: {', '.join(failed)}")

        return {
            "approved": all_passed,
            "validations": validations,
            "drawdown": drawdown,
            "risk_percentage": risk_pct,
        }

    @staticmethod
    def _floor_to_step(value: float, step: float) -> float:
        """
        Arredonda o volume para baixo no múltiplo exato de `step` usando Decimal,
        eliminando imprecisões binárias de float e nunca excedendo o risco alvo.
        """
        if step <= 0.0:
            return max(0.0, float(value))
        if value <= 0.0:
            return 0.0

        d_val = Decimal(str(value))
        d_step = Decimal(str(step))
        steps_count = (d_val / d_step).to_integral_value(rounding=ROUND_DOWN)
        return float(steps_count * d_step)

    def _round_to_step(self, value: float, step: float) -> float:
        """Alias mantido por compatibilidade."""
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
