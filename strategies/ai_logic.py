"""
Lógica de Inteligência Artificial para Trading Quantitativo — v5.0

Melhorias v5.0
--------------
• Calibração probabilística temporal (CalibratedClassifierCV com Platt Scaling / Isotonic
  sobre TimeSeriesSplit com gap de purge), corrigindo a distorção de probabilidades do
  RandomForest com class_weight para alimentar o Critério de Kelly com p real calibrado.
• Ordenação cronológica multi-ativo antes da calibração e métrica Brier Score out-of-sample.
• Extração transparente de feature_importances_ a partir dos estimadores calibrados internos.
• Modelos independentes para COMPRA (side=1) e VENDA (side=-1) + split Purged/Embargoed.
"""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import joblib
import numpy as np
import pandas as pd

from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    brier_score_loss,
    precision_score,
    roc_auc_score,
)
from sklearn.model_selection import TimeSeriesSplit

from core.logger import get_logger
from data.features import BarrierLabeler, FeatureEngine

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 1. PrimaryStrategy
# ---------------------------------------------------------------------------

class PrimaryStrategy:
    """
    Estratégia Primária Direcional:
        • ADX >= adx_threshold -> Filtra mercados laterais
        • Preço vs EMA         -> Direção estrutural da tendência
        • MACD vs MACD Signal  -> Gatilho de momentum
        • RSI                  -> Filtro contra entrada em exaustão extrema
    """

    REQUIRED_COLUMNS: Tuple[str, ...] = (
        "close",
        "ema",
        "rsi",
        "atr",
        "adx",
        "macd",
        "macd_signal",
    )

    def __init__(
        self,
        ema_period: int = 200,
        rsi_period: int = 14,
        rsi_overbought: float = 70.0,
        rsi_oversold: float = 30.0,
        sl_atr_mult: float = 1.5,
        tp_atr_mult: float = 2.0,
        adx_threshold: float = 20.0,
    ):
        self.ema_period = int(ema_period)
        self.rsi_period = int(rsi_period)
        self.rsi_overbought = float(rsi_overbought)
        self.rsi_oversold = float(rsi_oversold)
        self.sl_atr_mult = float(sl_atr_mult)
        self.tp_atr_mult = float(tp_atr_mult)
        self.adx_threshold = float(adx_threshold)

        logger.info(
            f"PrimaryStrategy v5 Inicializada | "
            f"EMA: {self.ema_period} | RSI: {self.rsi_period} "
            f"({self.rsi_oversold}/{self.rsi_overbought}) | "
            f"ADX mín: {self.adx_threshold} | "
            f"SL: {self.sl_atr_mult}x / TP: {self.tp_atr_mult}x"
        )

    def generate_signal_series(self, df: pd.DataFrame) -> pd.Series:
        """
        Gera série histórica vetorizada de sinais primários (+1 BUY, -1 SELL, 0 HOLD).
        Usada pelo MetaLabeler para treinar exclusivamente nos eventos da estratégia.
        """
        if df is None or df.empty:
            return pd.Series(dtype=int)

        for col in self.REQUIRED_COLUMNS:
            if col not in df.columns:
                return pd.Series(0, index=df.index, dtype=int)

        trending = df["adx"] >= self.adx_threshold
        buy_mask = (
            trending
            & (df["close"] > df["ema"])
            & (df["macd"] > df["macd_signal"])
            & (df["rsi"] < self.rsi_overbought)
        )
        sell_mask = (
            trending
            & (df["close"] < df["ema"])
            & (df["macd"] < df["macd_signal"])
            & (df["rsi"] > self.rsi_oversold)
        )

        signals = pd.Series(0, index=df.index, dtype=int)
        signals.loc[buy_mask] = 1
        signals.loc[sell_mask] = -1
        return signals

    def generate_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Analisa a última vela fechada e retorna um sinal estruturado.
        """
        if df is None or len(df) == 0:
            return self._hold("DataFrame vazio ou dados insuficientes para warm-up")

        bar = df.iloc[-1]

        for col in self.REQUIRED_COLUMNS:
            if col not in bar.index or pd.isna(bar[col]):
                return self._hold(f"Indicador ausente ou NaN: '{col}'")

        close = float(bar["close"])
        ema = float(bar["ema"])
        rsi = float(bar["rsi"])
        atr = float(bar["atr"])
        adx = float(bar["adx"])
        macd = float(bar["macd"])
        macd_signal = float(bar["macd_signal"])

        if atr <= 0.0:
            return self._hold("ATR inválido (<= 0)")

        if adx < self.adx_threshold:
            return self._hold(
                f"Mercado lateral (ADX={adx:.1f} < {self.adx_threshold:.1f})."
            )

        if close > ema and macd > macd_signal and rsi < self.rsi_overbought:
            return self._signal("BUY", 1, close, atr, ema, rsi, adx)

        if close < ema and macd < macd_signal and rsi > self.rsi_oversold:
            return self._signal("SELL", -1, close, atr, ema, rsi, adx)

        return self._hold("Indicadores não alinhados. Aguardando confluência.")

    def _signal(
        self,
        action: str,
        side: int,
        close: float,
        atr: float,
        ema: float,
        rsi: float,
        adx: float,
    ) -> Dict[str, Any]:
        sl = (
            close - (self.sl_atr_mult * atr)
            if side == 1
            else close + (self.sl_atr_mult * atr)
        )
        tp = (
            close + (self.tp_atr_mult * atr)
            if side == 1
            else close - (self.tp_atr_mult * atr)
        )

        dist_ema = abs(close - ema) / max(atr, 1e-9)
        rsi_score = ((rsi - 50.0) / 20.0) if side == 1 else ((50.0 - rsi) / 20.0)
        adx_score = min((adx - self.adx_threshold) / 30.0, 1.0)
        confidence = 0.40 + (0.10 * dist_ema) + (0.15 * rsi_score) + (0.15 * adx_score)
        confidence = float(min(max(confidence, 0.10), 0.99))

        return {
            "action": action,
            "side": side,
            "confidence": confidence,
            "entry_price": close,
            "sl": sl,
            "tp": tp,
            "atr": atr,
            "ema": ema,
            "rsi": rsi,
            "adx": adx,
        }

    def _hold(self, reason: str = "") -> Dict[str, Any]:
        if reason:
            logger.debug(f"PrimaryStrategy -> HOLD | {reason}")
        return {
            "action": "HOLD",
            "side": 0,
            "confidence": 0.0,
            "entry_price": 0.0,
            "sl": 0.0,
            "tp": 0.0,
            "atr": 0.0,
            "ema": 0.0,
            "rsi": 0.0,
            "reason": reason,
        }


# ---------------------------------------------------------------------------
# 2. MetaLabeler com Calibração de Probabilidades
# ---------------------------------------------------------------------------

class MetaLabeler:
    """
    Meta-Modelo Random Forest Calibrado com modelos dedicados por direção (BUY=1 e SELL=-1),
    validação temporal Purged/Embargoed e CalibratedClassifierCV (Platt / Isotonic).
    """

    ALL_FEATURES: List[str] = list(FeatureEngine.ML_FEATURE_COLUMNS)
    MIN_SAMPLES_FOR_TRAINING: int = 60

    def __init__(
        self,
        n_estimators: int = 200,
        max_depth: int = 8,
        min_samples_split: int = 50,
        random_state: int = 42,
        model_path: str = "models/meta_classifier.pkl",
        calibration_method: Optional[str] = "sigmoid",
    ):
        self.n_estimators = int(n_estimators)
        self.max_depth = int(max_depth)
        self.min_samples_split = int(min_samples_split)
        self.random_state = int(random_state)
        self.model_path = model_path
        norm_cal = (calibration_method or "none").strip().lower()
        self.calibration_method: Optional[str] = (
            norm_cal if norm_cal in ("sigmoid", "isotonic") else None
        )

        self.models: Dict[int, Any] = {}
        self.feature_columns: Optional[List[str]] = None
        self.is_trained: bool = False
        self.last_training_date: Optional[datetime] = None

        self._load_model()

        logger.info(
            f"MetaLabeler v5 Configurado | Trees: {self.n_estimators} | "
            f"Depth: {self.max_depth} | Calibração: {self.calibration_method or 'off'} | "
            f"Path: '{self.model_path}'"
        )

    @property
    def model(self) -> Optional[Any]:
        """Propriedade de compatibilidade legada."""
        return self.models.get(1) or self.models.get(-1)

    def has_side_model(self, side: int) -> bool:
        return side in self.models and self.models[side] is not None

    def reload(self) -> bool:
        logger.info("MetaLabeler: recarregando modelos do disco...")
        self._load_model()
        return self.is_trained

    @staticmethod
    def _extract_timestamps(df: pd.DataFrame) -> np.ndarray:
        if isinstance(df.index, pd.DatetimeIndex):
            return df.index.asi8.copy()
        return np.arange(len(df), dtype=np.int64)

    @staticmethod
    def _purged_chronological_split(
        X: np.ndarray,
        y: np.ndarray,
        ts: np.ndarray,
        max_bars: int,
        test_size: float = 0.2,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """
        Divide série temporal cronologicamente aplicando Purge + Embargo na fronteira.
        """
        n = len(X)
        split_idx = int(n * (1.0 - test_size))
        purge_gap = max(1, int(max_bars))

        train_end = max(1, split_idx - purge_gap)
        test_start = min(n - 1, split_idx + max(1, purge_gap // 4))

        if test_start <= train_end or (n - test_start) < 10 or train_end < 20:
            train_end = max(1, split_idx - 1)
            test_start = split_idx

        return X[:train_end], X[test_start:], y[:train_end], y[test_start:], ts[:train_end]

    def _prepare_dataset_split(
        self,
        df: pd.DataFrame,
        side: int,
        available_cols: List[str],
        labeler: BarrierLabeler,
        primary_strategy: Optional[PrimaryStrategy] = None,
        test_size: float = 0.2,
    ) -> Optional[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
        """
        Gera rótulos Triple Barrier no DataFrame completo de um ativo, filtra pelos
        eventos da PrimaryStrategy (Meta-Labeling real) e aplica split cronológico
        com purge temporal ANTES de concatenar múltiplos ativos.
        """
        labels = labeler.generate_labels(df, side=side)
        ts_all = self._extract_timestamps(df)

        n_bars = len(df)
        split_bar = int(n_bars * (1.0 - test_size))
        purge_bars = labeler.max_bars
        embargo_bars = max(2, labeler.max_bars // 4)

        train_bar_end = max(1, split_bar - purge_bars)
        test_bar_start = min(n_bars, split_bar + embargo_bars)
        if test_bar_start >= n_bars or train_bar_end <= 10:
            train_bar_end = split_bar
            test_bar_start = split_bar

        position_idx = np.arange(n_bars)
        is_train_window = position_idx < train_bar_end
        is_test_window = position_idx >= test_bar_start

        X_all = df[available_cols].values
        y_all = labels.values
        valid_mask = ~np.isnan(X_all).any(axis=1) & ~np.isnan(y_all)

        event_mask = valid_mask
        if primary_strategy is not None:
            sig_series = primary_strategy.generate_signal_series(df)
            primary_mask = valid_mask & (sig_series.values == side)
            if int(primary_mask.sum()) >= self.MIN_SAMPLES_FOR_TRAINING:
                event_mask = primary_mask
            elif "ema" in df.columns:
                regime_mask = valid_mask & (
                    (df["close"].values > df["ema"].values)
                    if side == 1
                    else (df["close"].values < df["ema"].values)
                )
                if int(regime_mask.sum()) >= self.MIN_SAMPLES_FOR_TRAINING:
                    event_mask = regime_mask

        train_mask = event_mask & is_train_window
        test_mask = event_mask & is_test_window

        if int(train_mask.sum()) < 10 or int(test_mask.sum()) < 5:
            X_ev, y_ev, ts_ev = X_all[event_mask], y_all[event_mask], ts_all[event_mask]
            if len(X_ev) < 20:
                return None
            return self._purged_chronological_split(
                X_ev, y_ev, ts_ev, max_bars=1, test_size=test_size
            )

        return (
            X_all[train_mask],
            X_all[test_mask],
            y_all[train_mask],
            y_all[test_mask],
            ts_all[train_mask],
        )

    def _build_and_fit_classifier(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        effective_min_split: int,
        purge_gap: int,
    ) -> Tuple[Any, bool]:
        """
        Ajusta RandomForestClassifier e aplica CalibratedClassifierCV sobre folds
        temporais estritos (TimeSeriesSplit com gap) quando há variância suficiente
        em cada fold, garantindo probabilidades fiéis para o Critério de Kelly.
        """
        base_rf = RandomForestClassifier(
            n_estimators=self.n_estimators,
            max_depth=self.max_depth,
            min_samples_split=effective_min_split,
            random_state=self.random_state,
            n_jobs=-1,
            class_weight="balanced_subsample",
        )

        if self.calibration_method is None or len(X_train) < 80:
            base_rf.fit(X_train, y_train)
            return base_rf, False

        # Isotonic exige mais amostras para não superajustar a curva monotônica
        method = self.calibration_method
        if method == "isotonic" and len(X_train) < 1000:
            method = "sigmoid"

        # Tenta 3 folds temporais com purge gap; reduz para 2 folds em datasets menores
        for n_splits in (3, 2):
            gap = min(max(1, purge_gap // 2), max(1, len(X_train) // (n_splits * 5)))
            tscv = TimeSeriesSplit(n_splits=n_splits, gap=gap)
            try:
                folds_valid = True
                for tr_idx, va_idx in tscv.split(X_train):
                    if (
                        len(tr_idx) < 20
                        or len(va_idx) < 10
                        or len(np.unique(y_train[tr_idx])) < 2
                        or len(np.unique(y_train[va_idx])) < 2
                    ):
                        folds_valid = False
                        break

                if folds_valid:
                    cal_clf = CalibratedClassifierCV(
                        estimator=base_rf,
                        method=method,
                        cv=tscv,
                    )
                    cal_clf.fit(X_train, y_train)
                    return cal_clf, True
            except Exception as e:
                logger.debug(f"MetaLabeler: fallback de calibração ({n_splits} splits): {e}")

        logger.warning(
            "MetaLabeler: folds temporais sem ambas as classes para calibração; "
            "usando RandomForest base."
        )
        base_rf.fit(X_train, y_train)
        return base_rf, False

    def train(
        self,
        df: Optional[pd.DataFrame] = None,
        side: int = 1,
        sl_mult: float = 1.5,
        tp_mult: float = 2.0,
        max_bars: int = 20,
        primary_strategy: Optional[PrimaryStrategy] = None,
        datasets: Optional[Sequence[pd.DataFrame]] = None,
        save_to_disk: bool = True,
    ) -> Dict[str, Any]:
        """
        Treina e calibra o modelo para um lado específico (1=COMPRA ou -1=VENDA).
        Quando `save_to_disk=False` (ex.: janelas Walk-Forward do backtest), mantém
        os modelos apenas em memória sem sobrescrever o arquivo de produção.
        """
        if side not in (1, -1):
            return {"success": False, "error": f"Side inválido: {side}. Use 1 ou -1."}

        df_list: List[pd.DataFrame] = []
        if datasets is not None:
            df_list = [d for d in datasets if d is not None and not d.empty]
        elif df is not None and not df.empty:
            df_list = [df]

        if not df_list:
            msg = "Nenhum DataFrame válido fornecido para treinamento."
            logger.error(f"MetaLabeler: {msg}")
            return {"success": False, "error": msg}

        if self.feature_columns and all(
            all(c in d.columns for d in df_list) for c in self.feature_columns
        ):
            available = list(self.feature_columns)
        else:
            available = [
                c for c in self.ALL_FEATURES if all(c in d.columns for d in df_list)
            ]

        if not available:
            msg = "Nenhuma feature compatível encontrada nos DataFrames para treino."
            logger.error(f"MetaLabeler: {msg}")
            return {"success": False, "error": msg}

        missing = [c for c in self.ALL_FEATURES if c not in available]
        if missing:
            logger.warning(
                f"MetaLabeler: {len(missing)} features ausentes ignoradas: {missing}"
            )

        labeler = BarrierLabeler(
            sl_multiplier=sl_mult,
            tp_multiplier=tp_mult,
            max_bars=max_bars,
        )

        X_train_parts, X_test_parts, y_train_parts, y_test_parts, ts_train_parts = (
            [],
            [],
            [],
            [],
            [],
        )
        for single_df in df_list:
            split_res = self._prepare_dataset_split(
                df=single_df,
                side=side,
                available_cols=available,
                labeler=labeler,
                primary_strategy=primary_strategy,
            )
            if split_res is not None:
                x_tr, x_te, y_tr, y_te, ts_tr = split_res
                X_train_parts.append(x_tr)
                X_test_parts.append(x_te)
                y_train_parts.append(y_tr)
                y_test_parts.append(y_te)
                ts_train_parts.append(ts_tr)

        if not X_train_parts or not X_test_parts:
            msg = "Amostras insuficientes após filtragem e purge temporal."
            logger.warning(f"MetaLabeler: {msg}")
            return {"success": False, "error": msg}

        X_train = np.vstack(X_train_parts)
        X_test = np.vstack(X_test_parts)
        y_train = np.concatenate(y_train_parts)
        y_test = np.concatenate(y_test_parts)
        ts_train = np.concatenate(ts_train_parts)

        # Ordena globalmente X_train por timestamp para que TimeSeriesSplit respeite
        # a cronologia real quando múltiplos símbolos são concatenados
        chron_order = np.argsort(ts_train, kind="mergesort")
        X_train = X_train[chron_order]
        y_train = y_train[chron_order]

        total_samples = len(X_train) + len(X_test)
        if total_samples < self.MIN_SAMPLES_FOR_TRAINING:
            msg = (
                f"Dados insuficientes: {total_samples} amostras "
                f"(mínimo: {self.MIN_SAMPLES_FOR_TRAINING})."
            )
            logger.warning(f"MetaLabeler: {msg}")
            return {"success": False, "error": msg}

        if len(np.unique(y_train)) < 2:
            msg = "Conjunto de treino contém apenas uma classe (sem variância de alvo)."
            logger.warning(f"MetaLabeler: {msg}")
            return {"success": False, "error": msg}

        effective_min_split = min(self.min_samples_split, max(4, len(X_train) // 5))
        clf, is_calibrated = self._build_and_fit_classifier(
            X_train=X_train,
            y_train=y_train,
            effective_min_split=effective_min_split,
            purge_gap=max_bars,
        )

        train_pred = clf.predict(X_train)
        test_pred = clf.predict(X_test)
        train_acc = float(accuracy_score(y_train, train_pred))
        test_acc = float(accuracy_score(y_test, test_pred))
        test_prec = float(precision_score(y_test, test_pred, zero_division=0))

        classes = list(clf.classes_)
        pos_idx = classes.index(1) if 1 in classes else (classes.index(1.0) if 1.0 in classes else 1)
        test_proba = clf.predict_proba(X_test)[:, pos_idx]
        test_brier = float(brier_score_loss(y_test, test_proba))

        test_auc = 0.5
        if len(np.unique(y_test)) == 2:
            test_auc = float(roc_auc_score(y_test, test_proba))

        side_label = "COMPRA" if side == 1 else "VENDA"
        logger.info(
            f"MetaLabeler [{side_label}] treinado | Calibrado: {is_calibrated} | "
            f"Train Acc: {train_acc:.2%} | Test Acc: {test_acc:.2%} | "
            f"Precision: {test_prec:.2%} | ROC-AUC: {test_auc:.3f} | "
            f"Brier: {test_brier:.4f} | Amostras: {total_samples}"
        )

        gap = train_acc - test_acc
        if gap > 0.15:
            logger.warning(
                f"MetaLabeler [{side_label}]: possível overfitting (gap={gap:.2%})."
            )

        self.feature_columns = available
        self.models[side] = clf
        self.is_trained = len(self.models) > 0
        if save_to_disk:
            self._save_model()
        else:
            self.last_training_date = datetime.now()

        return {
            "success": True,
            "side": side,
            "calibrated": is_calibrated,
            "train_accuracy": train_acc,
            "test_accuracy": test_acc,
            "test_precision": test_prec,
            "test_roc_auc": test_auc,
            "test_brier_score": test_brier,
            "n_samples": total_samples,
            "n_features": len(available),
            "feature_importance": self.get_feature_importance(side=side),
        }

    def predict_probability(self, df: pd.DataFrame, side: int = 1) -> float:
        """
        Retorna a probabilidade calibrada (0.0 a 1.0) de o sinal do lado `side` (1 ou -1)
        atingir Take Profit antes do Stop Loss.
        """
        if not self.is_trained or not self.feature_columns:
            logger.warning(
                "MetaLabeler: modelo não treinado. Retornando probabilidade neutra (0.5)."
            )
            return 0.5

        clf = self.models.get(side)
        if clf is None:
            logger.warning(
                f"MetaLabeler: modelo para side={side} não encontrado. Retornando 0.5."
            )
            return 0.5

        if df is None or len(df) == 0:
            logger.warning("MetaLabeler: DataFrame vazio na predição. Retornando 0.5.")
            return 0.5

        current = df.iloc[-1]

        try:
            X = np.array([[float(current[col]) for col in self.feature_columns]])
            if np.isnan(X).any():
                nan_cols = [
                    col
                    for col, val in zip(self.feature_columns, X[0])
                    if np.isnan(val)
                ]
                logger.debug(
                    f"MetaLabeler: NaN nas features {nan_cols}. Retornando 0.5."
                )
                return 0.5

            classes = list(clf.classes_)
            if 1 in classes or 1.0 in classes:
                pos_idx = classes.index(1) if 1 in classes else classes.index(1.0)
                return float(clf.predict_proba(X)[0][pos_idx])
            return 0.5

        except KeyError as e:
            logger.error(f"MetaLabeler: feature ausente nos dados de entrada: {e}")
            return 0.5
        except Exception as e:
            logger.error(f"MetaLabeler: erro inesperado na predição: {e}")
            return 0.5

    def predict_probabilities_batch(self, df: pd.DataFrame, side: int = 1) -> pd.Series:
        """
        Predição vetorizada em lote para avaliação rápida em motores de Backtesting.
        """
        if (
            not self.is_trained
            or not self.feature_columns
            or df is None
            or df.empty
            or side not in self.models
        ):
            idx = df.index if df is not None else []
            return pd.Series(0.5, index=idx, dtype=float)

        clf = self.models[side]
        X = df[self.feature_columns].values.astype(float)
        valid_rows = ~np.isnan(X).any(axis=1)
        probs = np.full(len(df), 0.5, dtype=float)

        if valid_rows.any():
            classes = list(clf.classes_)
            if 1 in classes or 1.0 in classes:
                pos_idx = classes.index(1) if 1 in classes else classes.index(1.0)
                probs[valid_rows] = clf.predict_proba(X[valid_rows])[:, pos_idx]

        return pd.Series(probs, index=df.index, dtype=float)

    def get_feature_importance(self, side: int = 1) -> Dict[str, float]:
        """
        Extrai importância das features tanto de RandomForest puro quanto de
        CalibratedClassifierCV (média entre os estimadores calibrados dos folds).
        """
        clf = self.models.get(side) or self.model
        if not self.is_trained or clf is None or self.feature_columns is None:
            return {}
        try:
            if hasattr(clf, "feature_importances_"):
                importances = np.asarray(clf.feature_importances_, dtype=float)
            elif hasattr(clf, "calibrated_classifiers_"):
                fold_imps = [
                    np.asarray(c.estimator.feature_importances_, dtype=float)
                    for c in clf.calibrated_classifiers_
                    if hasattr(getattr(c, "estimator", None), "feature_importances_")
                ]
                if not fold_imps:
                    return {}
                importances = np.mean(fold_imps, axis=0)
            else:
                return {}

            return {
                col: float(imp)
                for col, imp in zip(self.feature_columns, importances)
            }
        except Exception as e:
            logger.error(f"MetaLabeler: erro ao extrair importâncias: {e}")
            return {}

    def _save_model(self) -> None:
        try:
            path = Path(self.model_path)
            path.parent.mkdir(parents=True, exist_ok=True)

            existing_models: Dict[int, Any] = {}
            if path.exists():
                try:
                    existing_data = joblib.load(path)
                    if isinstance(existing_data, dict) and "models" in existing_data:
                        for k, v in existing_data["models"].items():
                            if v is not None:
                                existing_models[int(k)] = v
                except Exception:
                    pass

            existing_models.update(self.models)
            self.models = existing_models

            now = datetime.now()
            payload = {
                "models": self.models,
                "feature_columns": self.feature_columns,
                "calibration_method": self.calibration_method,
                "trained_at": now.isoformat(),
                "version": "5.0",
            }
            joblib.dump(payload, path)
            self.last_training_date = now
            logger.info(
                f"MetaLabeler: modelos {list(self.models.keys())} salvos em '{path}'."
            )
        except Exception as e:
            logger.error(
                f"MetaLabeler: falha ao salvar modelo em '{self.model_path}': {e}"
            )

    def _load_model(self) -> None:
        try:
            path = Path(self.model_path)
            if not path.exists():
                logger.warning(
                    f"MetaLabeler: modelo não encontrado em '{self.model_path}'. "
                    f"Execute train_model.py para treinar."
                )
                self.is_trained = False
                return

            data = joblib.load(path)
            self.feature_columns = data.get("feature_columns")
            self.models = {}

            if "models" in data and isinstance(data["models"], dict):
                for k, v in data["models"].items():
                    if v is not None:
                        self.models[int(k)] = v
            elif "model" in data and data["model"] is not None:
                logger.warning(
                    "MetaLabeler: modelo legado v3 detectado (único). "
                    "Execute train_model.py para treinar modelos BUY e SELL separados."
                )
                self.models[1] = data["model"]

            self.is_trained = len(self.models) > 0 and bool(self.feature_columns)

            trained_at_str = data.get("trained_at")
            if trained_at_str:
                try:
                    self.last_training_date = datetime.fromisoformat(trained_at_str)
                except ValueError:
                    self.last_training_date = datetime.now()

            if self.is_trained:
                logger.info(
                    f"MetaLabeler: carregado com sucesso | "
                    f"Sides ativos: {list(self.models.keys())} | "
                    f"Features: {len(self.feature_columns or [])}"
                )
        except Exception as e:
            logger.error(f"MetaLabeler: falha ao carregar modelo: {e}")
            self.is_trained = False


# ---------------------------------------------------------------------------
# 3. AITradingLogic — Orquestrador
# ---------------------------------------------------------------------------

class AITradingLogic:
    """
    Orquestrador que integra FeatureEngine, PrimaryStrategy e MetaLabeler.
    """

    def __init__(
        self,
        feature_engine: FeatureEngine,
        primary_strategy: PrimaryStrategy,
        meta_labeler: MetaLabeler,
        meta_threshold: float = 0.55,
    ):
        self.feature_engine = feature_engine
        self.primary_strategy = primary_strategy
        self.meta_labeler = meta_labeler
        self.meta_threshold = float(meta_threshold)

        logger.info(
            f"AITradingLogic v5 Pronta | "
            f"Threshold de Confiança Mínimo: {self.meta_threshold:.1%}"
        )

    def analyze(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Executa o pipeline completo sobre DataFrame de velas fechadas.
        """
        if df is None or len(df) < self.primary_strategy.ema_period:
            count = 0 if df is None else len(df)
            return {
                "action": "HOLD",
                "side": 0,
                "confidence": 0.0,
                "entry_price": 0.0,
                "sl": 0.0,
                "tp": 0.0,
                "atr": 0.0,
                "meta_probability": 0.0,
                "meta_approved": False,
                "reason": (
                    f"Barras insuficientes ({count} < {self.primary_strategy.ema_period})"
                ),
            }

        df_ind = self.feature_engine.calculate_indicators(df)
        df_feat = self.feature_engine.create_ml_features(df_ind)

        signal = self.primary_strategy.generate_signal(df_feat)
        if signal["action"] == "HOLD":
            signal.setdefault("meta_approved", False)
            signal.setdefault("meta_probability", 0.0)
            return signal

        prob = self.meta_labeler.predict_probability(df_feat, side=signal["side"])

        logger.info(
            f"Análise Cruzada | Sinal Técnico: {signal['action']} | "
            f"Probabilidade Calibrada IA: {prob:.2%} | Corte Mínimo: {self.meta_threshold:.2%}"
        )

        if prob >= self.meta_threshold:
            signal["meta_probability"] = prob
            signal["meta_approved"] = True
            signal["timestamp"] = datetime.now()
            logger.info(
                f">>> SINAL {signal['action']} APROVADO PELA IA (prob={prob:.2%}) <<<"
            )
            return signal

        logger.info(
            f"Sinal {signal['action']} REJEITADO pela IA | "
            f"Prob: {prob:.2%} < Corte: {self.meta_threshold:.2%}"
        )
        return {
            "action": "HOLD",
            "side": 0,
            "confidence": 0.0,
            "entry_price": 0.0,
            "sl": 0.0,
            "tp": 0.0,
            "atr": 0.0,
            "meta_probability": prob,
            "meta_approved": False,
            "rejection_reason": (
                f"Probabilidade insuficiente ({prob:.2%} < {self.meta_threshold:.2%})"
            ),
            "original_signal": signal["action"],
        }