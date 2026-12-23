"""
Script de Treinamento do Meta-Modelo (Multi-Símbolo e Multi-Direção BUY/SELL).

Uso Manual:
    python train_model.py

Uso Automático:
    Importado pelo main.py para retreinamento periódico não bloqueante.
"""

import asyncio
import sys
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional

warnings.filterwarnings("ignore", message=".*sklearn.utils.parallel.delayed.*")
warnings.filterwarnings("ignore", category=UserWarning, module="sklearn")

sys.path.insert(0, str(Path(__file__).parent))

from core import MT5Client, configure_logging_from_config, get_logger, load_settings
from data import FeatureEngine
from strategies import MetaLabeler, PrimaryStrategy

logger = get_logger(__name__)


def _fit_sides_sync(
    datasets: List[Any],
    sides_to_train: List[int],
    labeler: MetaLabeler,
    primary_strategy: PrimaryStrategy,
    sl_mult: float,
    tp_mult: float,
    max_bars: int,
) -> Dict[int, Dict[str, Any]]:
    """Executa o treinamento CPU-bound dos modelos fora do event loop."""
    results: Dict[int, Dict[str, Any]] = {}
    for s in sides_to_train:
        results[s] = labeler.train(
            datasets=datasets,
            side=s,
            sl_mult=sl_mult,
            tp_mult=tp_mult,
            max_bars=max_bars,
            primary_strategy=primary_strategy,
        )
    return results


async def train_meta_model(
    symbol: str = "ALL",
    timeframe: Optional[str] = None,
    lookback: int = 10000,
    side: int = 3,  # 1 = COMPRA, -1 = VENDA, 3 = AMBOS
    silent: bool = False,
    config_path: str = "config/settings.json",
    mt5_client: Optional[MT5Client] = None,
) -> Dict[str, Any]:
    """
    Treina os meta-modelos (COMPRA e/ou VENDA) com dados históricos de velas fechadas.
    """
    if not silent:
        logger.info("=" * 80)
        logger.info("Iniciando Treinamento do Meta-Modelo v4 (Purged Time-Series)")
        logger.info("=" * 80)

    config = load_settings(config_path)
    mt5_config = config["mt5"]
    trading_config = config["trading"]
    strategy_config = config["strategy"]
    ml_config = config["ml"]
    risk_config = config["risk"]

    tf = timeframe or trading_config.get("timeframe", "M15")

    if symbol.upper() == "ALL":
        target_symbols = list(trading_config.get("symbols", ["EURUSD"]))
    else:
        target_symbols = [s.strip().upper() for s in symbol.split(",") if s.strip()]

    owns_client = mt5_client is None
    client = mt5_client or MT5Client(
        login=mt5_config["login"],
        password=mt5_config["password"],
        server=mt5_config["server"],
        timeout=mt5_config.get("timeout", 60000),
        path=mt5_config.get("path", ""),
    )

    metrics_summary: Dict[str, Any] = {"success": False, "acc": 0.0, "sides": {}}

    try:
        await client.connect()

        engine = FeatureEngine(
            ema_period=strategy_config["ema_period"],
            rsi_period=strategy_config["rsi_period"],
            atr_period=strategy_config["atr_period"],
        )

        primary_strategy = PrimaryStrategy(
            ema_period=strategy_config["ema_period"],
            rsi_period=strategy_config["rsi_period"],
            rsi_overbought=strategy_config["rsi_overbought"],
            rsi_oversold=strategy_config["rsi_oversold"],
            sl_atr_mult=risk_config["stop_loss_atr_multiplier"],
            tp_atr_mult=risk_config["take_profit_atr_multiplier"],
            adx_threshold=strategy_config.get("adx_threshold", 20.0),
        )

        datasets = []
        for sym in target_symbols:
            if not silent:
                logger.info(f"Obtendo {lookback} barras fechadas de {sym} ({tf})...")
            raw_df = await client.get_rates(sym, tf, lookback + 1)
            if raw_df is None or len(raw_df) <= strategy_config["ema_period"] + 25:
                logger.warning(f"Dados insuficientes para {sym}, pulando ativo.")
                continue

            # Descarta a última barra ainda em formação (iloc[:-1])
            closed_df = raw_df.iloc[:-1].copy()
            feat_df = await asyncio.to_thread(
                lambda d=closed_df: engine.create_ml_features(
                    engine.calculate_indicators(d)
                )
            )
            if not feat_df.empty:
                datasets.append(feat_df)
                if not silent:
                    logger.info(f"✓ {sym}: {len(feat_df)} amostras limpas preparadas.")

        if not datasets:
            logger.error("Falha ao obter dados históricos válidos para treinamento.")
            return metrics_summary

        labeler = MetaLabeler(
            n_estimators=ml_config["n_estimators"],
            max_depth=ml_config["max_depth"],
            min_samples_split=ml_config["min_samples_split"],
            random_state=ml_config["random_state"],
            model_path=ml_config["model_path"],
            calibration_method=ml_config.get("calibration_method", "sigmoid"),
        )

        if side == 1:
            sides_to_train = [1]
        elif side == -1:
            sides_to_train = [-1]
        else:
            sides_to_train = [1, -1]

        max_bars = int(strategy_config.get("max_bars_barrier", 20))
        side_results = await asyncio.to_thread(
            _fit_sides_sync,
            datasets,
            sides_to_train,
            labeler,
            primary_strategy,
            risk_config["stop_loss_atr_multiplier"],
            risk_config["take_profit_atr_multiplier"],
            max_bars,
        )

        accuracies: List[float] = []
        for s, metrics in side_results.items():
            side_name = "COMPRA" if s == 1 else "VENDA"
            metrics_summary["sides"][side_name] = metrics
            if metrics.get("success"):
                accuracies.append(float(metrics["test_accuracy"]))
                if not silent:
                    logger.info(f"[{side_name}] Amostras: {metrics['n_samples']} | Calibrado: {metrics.get('calibrated')}")
                    logger.info(f"[{side_name}] Acurácia Treino: {metrics['train_accuracy']:.2%}")
                    logger.info(f"[{side_name}] Acurácia Teste (Purged): {metrics['test_accuracy']:.2%}")
                    logger.info(f"[{side_name}] Precisão Teste: {metrics['test_precision']:.2%}")
                    logger.info(f"[{side_name}] ROC-AUC Teste: {metrics['test_roc_auc']:.3f}")
                    logger.info(f"[{side_name}] Brier Score: {metrics.get('test_brier_score', 0.0):.4f}")

                    importances = metrics.get("feature_importance", {})
                    top_5 = sorted(importances.items(), key=lambda x: x[1], reverse=True)[:5]
                    logger.info(f"Top 5 Features ({side_name}):")
                    for idx, (feat, score) in enumerate(top_5, 1):
                        logger.info(f"   {idx}. {feat}: {score:.4f}")
                    logger.info("-" * 50)

        if accuracies:
            metrics_summary["success"] = True
            metrics_summary["acc"] = sum(accuracies) / len(accuracies)
            if not silent:
                logger.info("=" * 80)
                logger.info(
                    f"✓ TREINAMENTO CONCLUÍDO | Acurácia Média Out-of-Sample: {metrics_summary['acc']:.2%}"
                )
                logger.info("=" * 80)
        else:
            logger.error("Falha no treinamento de todos os lados selecionados.")

    except Exception as e:
        logger.error(f"Erro durante treinamento: {e}", exc_info=True)

    finally:
        if owns_client and not silent:
            await client.disconnect()

    return metrics_summary


async def main() -> None:
    configure_logging_from_config("config/settings.json")
    print("\n" + "=" * 60)
    print("TREINAMENTO DO META-MODELO v4 (Multi-Símbolo + Purged Split)")
    print("=" * 60)
    print("\nOpções:")
    print("1. Treinar apenas modelo de COMPRA")
    print("2. Treinar apenas modelo de VENDA")
    print("3. Treinar AMBOS os modelos separados (recomendado)")
    print("0. Sair")

    choice = input("\nEscolha uma opção: ").strip()
    if choice == "0":
        return

    symbol = input("Símbolo(s) [ALL para todos do settings.json ou ex: EURUSD]: ").strip() or "ALL"
    timeframe = input("Timeframe [M15]: ").strip() or "M15"
    lookback = int(input("Barras históricas por símbolo [10000]: ").strip() or "10000")

    side_map = {"1": 1, "2": -1, "3": 3}
    if choice in side_map:
        await train_meta_model(
            symbol=symbol,
            timeframe=timeframe,
            lookback=lookback,
            side=side_map[choice],
            silent=False,
        )
    else:
        print("Opção inválida!")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass