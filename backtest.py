"""
Executor CLI do Motor de Backtesting Walk-Forward Institucional.

Modos de uso:
1. Conectado ao MetaTrader 5 (Windows):
    python backtest.py --bars 8000

2. Arquivos CSV locais (qualquer SO):
    python backtest.py --csv EURUSD=dados/eurusd_m15.csv --csv GBPUSD=dados/gbpusd_m15.csv

3. Benchmark sintético multi-ativo (auditoria offline imediata do motor):
    python backtest.py --synthetic --bars 3500 --export-trades logs/backtest_trades.csv
"""

import argparse
import asyncio
from pathlib import Path
import sys
from typing import Dict
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))

from backtesting import BacktestConfig, WalkForwardBacktester
from core import MT5Client, configure_logging_from_config, get_logger, load_settings

logger = get_logger(__name__)


def generate_synthetic_multi_symbol_data(
    symbols: list[str], n_bars: int = 3500, seed: int = 42
) -> Dict[str, pd.DataFrame]:
    """
    Gera séries M15 sintéticas correlacionadas com fator comum USD, ciclos de tendência,
    volatilidade variável e spread realista para validação offline do motor Walk-Forward.
    """
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-02 00:00:00", periods=n_bars, freq="15min")

    # Fator macro comum do USD + regimes persistentes (AR(1) em retornos)
    t = np.linspace(0, 36 * np.pi, n_bars)
    usd_cycle = 0.00035 * np.sin(t) + 0.00020 * np.cos(t / 2.3)

    base_prices = {
        "EURUSD": 1.0850,
        "GBPUSD": 1.2700,
        "AUDUSD": 0.6600,
        "USDJPY": 154.50,
        "USDCHF": 0.8850,
        "USDCAD": 1.3650,
    }

    datasets: Dict[str, pd.DataFrame] = {}
    for i, sym in enumerate(symbols):
        base_p = base_prices.get(sym.upper(), 1.1000)
        usd_sign = -1.0 if sym.upper().endswith("USD") else 1.0
        idio_cycle = 0.00030 * np.sin(t * (1.1 + 0.15 * i) + i)
        noise = rng.normal(0.0, 0.00065, size=n_bars)

        log_ret = (usd_sign * usd_cycle) + idio_cycle + noise
        close = base_p * np.exp(np.cumsum(log_ret))
        open_p = np.roll(close, 1)
        open_p[0] = base_p

        bar_wick = base_p * np.abs(rng.normal(0.0005, 0.00025, size=n_bars))
        high = np.maximum(open_p, close) + bar_wick
        low = np.minimum(open_p, close) - bar_wick
        tick_vol = rng.integers(180, 1800, size=n_bars)
        spread = rng.integers(8, 18, size=n_bars)

        datasets[sym] = pd.DataFrame(
            {
                "open": open_p,
                "high": high,
                "low": low,
                "close": close,
                "tick_volume": tick_vol,
                "spread": spread,
            },
            index=idx,
        )
    return datasets


def load_csv_datasets(csv_args: list[str]) -> Dict[str, pd.DataFrame]:
    datasets: Dict[str, pd.DataFrame] = {}
    for item in csv_args:
        if "=" not in item:
            raise ValueError(f"Formato inválido em --csv '{item}'. Use SIMBOLO=caminho.csv")
        sym, _, file_path = item.partition("=")
        df = pd.read_csv(file_path.strip())
        col_map = {c.lower(): c for c in df.columns}
        time_col = col_map.get("time") or col_map.get("datetime") or col_map.get("date")
        if time_col:
            df[time_col] = pd.to_datetime(df[time_col])
            df.set_index(time_col, inplace=True)
        df.columns = [c.lower() for c in df.columns]
        datasets[sym.strip().upper()] = df
    return datasets


async def fetch_mt5_datasets(
    settings: dict, symbols: list[str], n_bars: int
) -> Dict[str, pd.DataFrame]:
    mt5_cfg = settings["mt5"]
    tf = settings["trading"].get("timeframe", "M15")
    client = MT5Client(
        login=mt5_cfg["login"],
        password=mt5_cfg["password"],
        server=mt5_cfg["server"],
        timeout=mt5_cfg.get("timeout", 60000),
        path=mt5_cfg.get("path", ""),
    )
    datasets: Dict[str, pd.DataFrame] = {}
    await client.connect()
    try:
        for sym in symbols:
            df = await client.get_rates(sym, tf, n_bars + 1)
            if df is not None and len(df) > 250:
                datasets[sym] = df.iloc[:-1].copy()
    finally:
        await client.disconnect()
    return datasets


async def async_main() -> int:
    parser = argparse.ArgumentParser(
        description="Backtester Walk-Forward Institucional com Custos Operacionais Reais"
    )
    parser.add_argument("--config", default="config/settings.json", help="Arquivo de configuração")
    parser.add_argument("--symbols", default="", help="Lista de símbolos separados por vírgula")
    parser.add_argument("--bars", type=int, default=5000, help="Quantidade de barras por ativo")
    parser.add_argument("--csv", action="append", default=[], help="Par SIMBOLO=arquivo.csv")
    parser.add_argument("--synthetic", action="store_true", help="Executa sobre dados sintéticos multi-ativo")
    parser.add_argument("--spread", type=int, default=None, help="Sobrescreve spread em pontos")
    parser.add_argument("--commission", type=float, default=None, help="Sobrescreve comissão por lote ($)")
    parser.add_argument("--export-trades", default="", help="Exporta histórico de trades para CSV")
    args = parser.parse_args()

    configure_logging_from_config(args.config)
    settings = load_settings(args.config)

    symbols = (
        [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        if args.symbols
        else list(settings["trading"]["symbols"])
    )

    if args.csv:
        market_data = load_csv_datasets(args.csv)
    elif args.synthetic:
        market_data = generate_synthetic_multi_symbol_data(symbols, n_bars=args.bars)
    else:
        market_data = await fetch_mt5_datasets(settings, symbols, n_bars=args.bars)

    bt_cfg = BacktestConfig.from_settings(settings)
    if args.spread is not None:
        bt_cfg.spread_points = args.spread
    if args.commission is not None:
        bt_cfg.commission_per_lot = args.commission

    backtester = WalkForwardBacktester(settings=settings, backtest_config=bt_cfg)
    result = backtester.run(market_data)

    print("\n" + result.format_report())

    if args.export_trades and result.trades:
        out_path = Path(args.export_trades)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        result.trades_dataframe().to_csv(out_path, index=False)
        print(f"\n✓ Histórico de {result.total_trades} operações exportado para: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
