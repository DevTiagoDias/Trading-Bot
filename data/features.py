"""
Engenharia de Features Quantitativas, Filtro CUSUM e Rotulagem Triple Barrier.

Melhorias desta versão:
1. FeatureEngine 100% vetorizado em Pandas/NumPy (sem dependência frágil de pandas-ta),
   incluindo macd_signal, ADX (+DI/-DI), Bollinger, volume_ratio e features estacionárias
   normalizadas por ATR (invariantes de escala entre pares como EURUSD e USDJPY).
2. Eliminação de look-ahead bias (removido bfill() e warm-up não convergido da EMA).
3. CUSUMFilter com deduplicação por timestamp de vela fechada e método warmup(),
   impedindo disparos repetidos a cada segundo na mesma vela.
4. BarrierLabeler unificado (única fonte de verdade) com desempate conservador (SL vence).
"""

from typing import Any, List, Optional, Tuple
import numpy as np
import pandas as pd

from core.logger import get_logger

logger = get_logger(__name__)


class FeatureEngine:
    """
    Motor de Engenharia de Features Quantitativas e Estacionárias.
    """

    # Lista canônica de features estacionárias produzidas para o modelo de ML
    ML_FEATURE_COLUMNS: List[str] = [
        "rsi",
        "adx",
        "adx_direction",
        "macd_norm",
        "macd_hist_norm",
        "macd_slope",
        "bb_width",
        "bb_position",
        "price_distance_ema",
        "ema_trend",
        "volume_ratio",
        "return_mean_5",
        "return_mean_10",
        "return_mean_20",
        "volatility_5",
        "volatility_10",
        "volatility_20",
        "rsi_mean_5",
        "rsi_mean_10",
        "rsi_mean_20",
        "momentum_norm",
        "price_acceleration",
        "range_normalized",
        "body_shadow_ratio",
        "close_position_in_bar",
        "hour_sin",
        "hour_cos",
        "day_sin",
        "day_cos",
    ]

    def __init__(
        self,
        ema_period: int = 200,
        rsi_period: int = 14,
        atr_period: int = 14,
        adx_period: int = 14,
        bb_period: int = 20,
        bb_std: float = 2.0,
    ):
        self.ema_period = int(ema_period)
        self.rsi_period = int(rsi_period)
        self.atr_period = int(atr_period)
        self.adx_period = int(adx_period)
        self.bb_period = int(bb_period)
        self.bb_std = float(bb_std)

        logger.info(
            f"FeatureEngine Inicializado | EMA: {self.ema_period} | "
            f"RSI: {self.rsi_period} | ATR: {self.atr_period} | ADX: {self.adx_period}"
        )

    @staticmethod
    def _compute_rsi(close: pd.Series, period: int) -> pd.Series:
        """Calcula RSI clássico de Wilder (RMA)."""
        delta = close.diff()
        gain = delta.clip(lower=0.0)
        loss = -delta.clip(upper=0.0)

        avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

        rs = avg_gain / avg_loss.replace(0.0, np.nan)
        rsi = 100.0 - (100.0 / (1.0 + rs))

        # Casos degenerados (séries monotônicas sem perdas ou sem movimento)
        rsi = np.where((avg_loss == 0.0) & (avg_gain > 0.0), 100.0, rsi)
        rsi = np.where((avg_loss == 0.0) & (avg_gain == 0.0), 50.0, rsi)
        rsi_series = pd.Series(rsi, index=close.index, dtype=float)
        rsi_series.iloc[:period] = np.nan
        return rsi_series

    @staticmethod
    def _compute_true_range(
        high: pd.Series, low: pd.Series, close: pd.Series
    ) -> pd.Series:
        prev_close = close.shift(1)
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        return tr

    def _compute_adx(
        self, high: pd.Series, low: pd.Series, tr: pd.Series
    ) -> Tuple[pd.Series, pd.Series, pd.Series]:
        """Calcula ADX, +DI e -DI segundo suavização de Wilder."""
        period = self.adx_period
        up_move = high.diff()
        down_move = -low.diff()

        plus_dm = pd.Series(
            np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0),
            index=high.index,
            dtype=float,
        )
        minus_dm = pd.Series(
            np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0),
            index=high.index,
            dtype=float,
        )

        atr_smooth = tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        safe_atr = atr_smooth.replace(0.0, 1e-9)

        plus_di = (
            100.0
            * plus_dm.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
            / safe_atr
        )
        minus_di = (
            100.0
            * minus_dm.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
            / safe_atr
        )

        di_sum = (plus_di + minus_di).replace(0.0, 1e-9)
        dx = 100.0 * (plus_di - minus_di).abs() / di_sum
        adx = dx.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        return adx, plus_di, minus_di

    def calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Calcula indicadores técnicos primários sem look-ahead bias (sem bfill).
        """
        if df is None or df.empty:
            return pd.DataFrame()

        required_ohlc = {"open", "high", "low", "close"}
        if not required_ohlc.issubset(df.columns):
            missing = required_ohlc - set(df.columns)
            logger.error(f"FeatureEngine: colunas OHLC ausentes: {missing}")
            return pd.DataFrame()

        out = df.copy()

        try:
            close = out["close"].astype(float)
            high = out["high"].astype(float)
            low = out["low"].astype(float)

            # 1. Tendência, RSI e Volatilidade (ATR)
            out["ema"] = close.ewm(
                span=self.ema_period, min_periods=self.ema_period, adjust=False
            ).mean()
            out["rsi"] = self._compute_rsi(close, self.rsi_period)

            tr = self._compute_true_range(high, low, close)
            out["atr"] = tr.ewm(
                alpha=1.0 / self.atr_period,
                min_periods=self.atr_period,
                adjust=False,
            ).mean()

            # 2. ADX (+DI / -DI)
            adx, plus_di, minus_di = self._compute_adx(high, low, tr)
            out["adx"] = adx
            out["adx_plus"] = plus_di
            out["adx_minus"] = minus_di

            # 3. MACD Completo (MACD, Signal e Histograma)
            ema_fast = close.ewm(span=12, min_periods=12, adjust=False).mean()
            ema_slow = close.ewm(span=26, min_periods=26, adjust=False).mean()
            out["macd"] = ema_fast - ema_slow
            out["macd_signal"] = out["macd"].ewm(span=9, min_periods=9, adjust=False).mean()
            out["macd_hist"] = out["macd"] - out["macd_signal"]

            # 4. Bandas de Bollinger
            rolling_mean = close.rolling(window=self.bb_period, min_periods=self.bb_period).mean()
            rolling_std = close.rolling(window=self.bb_period, min_periods=self.bb_period).std()
            upper_band = rolling_mean + (rolling_std * self.bb_std)
            lower_band = rolling_mean - (rolling_std * self.bb_std)
            band_range = (upper_band - lower_band).replace(0.0, 1e-9)

            out["bb_width"] = (upper_band - lower_band) / rolling_mean.replace(0.0, 1e-9)
            out["bb_position"] = (close - lower_band) / band_range

        except Exception as e:
            logger.error(f"Erro ao calcular indicadores técnicos: {e}", exc_info=True)

        return out

    def create_ml_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Cria features estacionárias e normalizadas por volatilidade para ML.
        Remove apenas as linhas iniciais de warm-up (sem usar bfill do futuro).
        """
        if df is None or df.empty:
            return pd.DataFrame()

        out = df.copy()

        try:
            # Garante que indicadores base existam caso chamado diretamente
            if "ema" not in out.columns or "macd_signal" not in out.columns:
                out = self.calculate_indicators(out)
                if out.empty:
                    return out

            close = out["close"].astype(float)
            open_p = out["open"].astype(float)
            high = out["high"].astype(float)
            low = out["low"].astype(float)
            safe_atr = out["atr"].replace(0.0, 1e-9)

            # 1. Codificação cíclica de tempo (sessões globais e dia útil)
            if isinstance(out.index, pd.DatetimeIndex):
                hours = out.index.hour + (out.index.minute / 60.0)
                days = out.index.day_of_week
                out["hour_sin"] = np.sin(2.0 * np.pi * hours / 24.0)
                out["hour_cos"] = np.cos(2.0 * np.pi * hours / 24.0)
                out["day_sin"] = np.sin(2.0 * np.pi * days / 5.0)
                out["day_cos"] = np.cos(2.0 * np.pi * days / 5.0)
            else:
                out["hour_sin"] = 0.0
                out["hour_cos"] = 1.0
                out["day_sin"] = 0.0
                out["day_cos"] = 1.0

            # 2. Retornos logarítmicos, volatilidade e médias de RSI em múltiplas janelas
            out["log_return"] = np.log(close / close.shift(1).replace(0.0, np.nan))

            for window in (5, 10, 20):
                out[f"return_mean_{window}"] = out["log_return"].rolling(window=window).mean()
                out[f"volatility_{window}"] = out["log_return"].rolling(window=window).std()
                out[f"rsi_mean_{window}"] = out["rsi"].rolling(window=window).mean()

            # 3. Indicadores normalizados por ATR (invariantes entre pares e preços)
            out["macd_norm"] = out["macd"] / safe_atr
            out["macd_hist_norm"] = out["macd_hist"] / safe_atr
            out["macd_slope"] = (out["macd_hist"] - out["macd_hist"].shift(1)) / safe_atr
            out["price_distance_ema"] = (close - out["ema"]) / safe_atr
            out["ema_trend"] = (out["ema"] - out["ema"].shift(5)) / safe_atr
            out["momentum_norm"] = (close - close.shift(10)) / safe_atr
            out["price_acceleration"] = out["log_return"] - out["log_return"].shift(1)

            # Direção normalizada do ADX em [-1, 1]
            di_sum = (out["adx_plus"] + out["adx_minus"]).replace(0.0, 1e-9)
            out["adx_direction"] = (out["adx_plus"] - out["adx_minus"]) / di_sum

            # 4. Volume relativo (tick_volume padrão do Forex no MT5)
            vol_col = (
                "tick_volume"
                if "tick_volume" in out.columns
                else ("volume" if "volume" in out.columns else None)
            )
            if vol_col is not None:
                vol = out[vol_col].astype(float)
                vol_ma = vol.rolling(window=20, min_periods=1).mean().replace(0.0, 1e-9)
                out["volume_ratio"] = (vol / vol_ma).fillna(1.0)
            else:
                out["volume_ratio"] = 1.0

            # 5. Microestrutura da vela (Price Action)
            high_low_range = (high - low).replace(0.0, 1e-9)
            out["range_normalized"] = (high - low) / safe_atr
            out["body_shadow_ratio"] = (close - open_p).abs() / high_low_range
            out["close_position_in_bar"] = (close - low) / high_low_range

            # Limpeza final sem vazamento temporal
            out = out.replace([np.inf, -np.inf], np.nan)
            subset_cols = [c for c in self.ML_FEATURE_COLUMNS if c in out.columns] + [
                "ema",
                "macd",
                "macd_signal",
                "atr",
            ]
            out = out.dropna(subset=list(dict.fromkeys(subset_cols)))

        except Exception as e:
            logger.error(f"Erro na criação de features para ML: {e}", exc_info=True)

        return out


class CUSUMFilter:
    """
    Filtro CUSUM Simétrico (López de Prado) com controle de timestamp por vela fechada.

    Evita acumular múltiplas vezes o retorno da mesma vela quando o loop
    principal consulta o mercado em intervalos menores que o timeframe.
    """

    def __init__(self, threshold: float = 0.0010, drift: float = 0.0001):
        self.threshold = float(threshold)
        self.drift = float(drift)
        self.sp = 0.0
        self.sn = 0.0
        self.last_timestamp: Optional[Any] = None
        self.is_warmed_up: bool = False

    def reset(self) -> None:
        self.sp = 0.0
        self.sn = 0.0
        self.last_timestamp = None
        self.is_warmed_up = False

    def warmup(self, log_returns: pd.Series) -> None:
        """
        Aquece os acumuladores sp/sn com retornos históricos de velas fechadas
        sem disparar sinais retroativos na inicialização do robô.
        """
        if log_returns is None or log_returns.empty:
            self.is_warmed_up = True
            return

        clean = log_returns.dropna()
        for ts, val in clean.items():
            y_t = float(val)
            self.sp = max(0.0, self.sp + y_t - self.drift)
            self.sn = min(0.0, self.sn + y_t + self.drift)
            if self.sp > self.threshold or self.sn < -self.threshold:
                self.sp = 0.0
                self.sn = 0.0
            self.last_timestamp = ts

        self.is_warmed_up = True

    def update(self, y_t: float, timestamp: Any = None) -> Tuple[bool, str]:
        """
        Atualiza o filtro CUSUM apenas quando uma NOVA vela fechada é recebida.
        """
        if pd.isna(y_t):
            return False, ""

        # Deduplicação por timestamp: ignora releituras da mesma vela
        if (
            timestamp is not None
            and self.last_timestamp is not None
            and timestamp <= self.last_timestamp
        ):
            return False, ""

        if timestamp is not None:
            self.last_timestamp = timestamp

        self.sp = max(0.0, self.sp + float(y_t) - self.drift)
        self.sn = min(0.0, self.sn + float(y_t) + self.drift)

        if self.sp > self.threshold:
            self.sp = 0.0
            self.sn = 0.0
            return True, "UP"

        if self.sn < -self.threshold:
            self.sp = 0.0
            self.sn = 0.0
            return True, "DOWN"

        return False, ""


class BarrierLabeler:
    """
    Método de Barreiras Triplas (Triple Barrier Method — López de Prado).

    Rotula cada ponto de entrada como:
        1 -> Take Profit atingido antes do Stop Loss dentro de max_bars
        0 -> Stop Loss atingido primeiro ou tempo esgotado (barreira vertical)

    Nota: Em caso de vela volátil que toque SL e TP simultaneamente, o SL vence
    (critério conservador para evitar viés otimista).
    """

    def __init__(
        self,
        sl_multiplier: float = 1.5,
        tp_multiplier: float = 2.0,
        max_bars: int = 20,
    ):
        self.sl_multiplier = float(sl_multiplier)
        self.tp_multiplier = float(tp_multiplier)
        self.max_bars = int(max_bars)

    def generate_labels(self, df: pd.DataFrame, side: int) -> pd.Series:
        if df is None or df.empty:
            logger.error("BarrierLabeler: DataFrame vazio fornecido para rotulagem.")
            return pd.Series(dtype=float)

        if "atr" not in df.columns:
            logger.error("BarrierLabeler: coluna 'atr' ausente.")
            return pd.Series(index=df.index, data=np.nan, dtype=float)

        if side not in (1, -1):
            logger.warning(f"BarrierLabeler: side inválido ({side}). Use 1 ou -1.")
            return pd.Series(index=df.index, data=np.nan, dtype=float)

        labels = pd.Series(index=df.index, data=np.nan, dtype=float)

        opens = df["open"].values if "open" in df.columns else df["close"].values
        highs = df["high"].values
        lows = df["low"].values
        closes = df["close"].values
        atrs = df["atr"].values
        n = len(df)

        wins = losses = timeouts = 0

        for i in range(n - self.max_bars):
            volatility = atrs[i]
            if np.isnan(volatility) or volatility <= 0.0:
                continue

            # Entrada realista na abertura da barra seguinte ao sinal (ou close[i] se indisponível)
            entry = opens[i + 1] if (i + 1 < n and not np.isnan(opens[i + 1])) else closes[i]

            if side == 1:
                sl_price = entry - (volatility * self.sl_multiplier)
                tp_price = entry + (volatility * self.tp_multiplier)
            else:
                sl_price = entry + (volatility * self.sl_multiplier)
                tp_price = entry - (volatility * self.tp_multiplier)

            outcome = 0.0
            timed_out = True

            for j in range(1, self.max_bars + 1):
                idx = i + j
                if idx >= n:
                    break

                hi = highs[idx]
                lo = lows[idx]

                if side == 1:
                    if lo <= sl_price:
                        outcome = 0.0
                        timed_out = False
                        break
                    if hi >= tp_price:
                        outcome = 1.0
                        timed_out = False
                        break
                else:
                    if hi >= sl_price:
                        outcome = 0.0
                        timed_out = False
                        break
                    if lo <= tp_price:
                        outcome = 1.0
                        timed_out = False
                        break

            if timed_out:
                timeouts += 1
            elif outcome == 1.0:
                wins += 1
            else:
                losses += 1

            labels.iloc[i] = outcome

        total = wins + losses + timeouts
        if total > 0:
            logger.debug(
                f"BarrierLabeler Side={side:+d} | Total: {total} | "
                f"Wins: {wins} ({wins / total:.1%}) | "
                f"Losses: {losses} ({losses / total:.1%}) | "
                f"Timeouts: {timeouts} ({timeouts / total:.1%})"
            )

        return labels