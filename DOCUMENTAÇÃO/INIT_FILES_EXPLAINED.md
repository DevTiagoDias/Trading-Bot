# 📚 Guia: Arquivos `__init__.py` e API Pública dos Pacotes (v5.0)

## Por que todos os pacotes possuem `__init__.py` explícitos?

Em projetos Python modulares de padrão institucional, cada pacote declara explicitamente sua **interface pública** através da lista `__all__` no arquivo `__init__.py`.

### ❌ Sem `__init__.py` estruturado (imports acoplados a arquivos internos):
```python
from core.config import load_settings
from core.mt5_client import MT5Client
from core.logger import get_logger, configure_logging_from_config
from core.telegram import TelegramBot
from data.features import FeatureEngine, CUSUMFilter, BarrierLabeler
from strategies.ai_logic import PrimaryStrategy, MetaLabeler, AITradingLogic
from backtesting.engine import WalkForwardBacktester, BacktestConfig
```

### ✅ Com `__init__.py` estruturado (imports limpos e desacoplados):
```python
from core import MT5Client, TelegramBot, configure_logging_from_config, get_logger, load_settings
from data import BarrierLabeler, CUSUMFilter, FeatureEngine
from strategies import AITradingLogic, MetaLabeler, PrimaryStrategy
from risk import KellyRiskManager
from execution import OrderManager
from backtesting import BacktestConfig, WalkForwardBacktester
```

---

## 📖 Interface Pública de Cada Pacote na v5.0

### 1. `core/__init__.py`
Exporta configuração segura, decoradores, logging, cliente MT5 e bot Telegram:
```python
__all__ = [
    "load_settings",
    "resolve_config_path",
    "singleton",
    "retry_with_backoff",
    "measure_time",
    "get_logger",
    "configure_logging_from_config",
    "LoggerManager",
    "MT5Client",
    "TelegramBot",
]
```

### 2. `data/__init__.py`
Exporta engenharia de features estacionárias, filtro estrutural e rotulagem:
```python
__all__ = [
    "FeatureEngine",
    "CUSUMFilter",
    "BarrierLabeler",
]
```

### 3. `strategies/__init__.py`
Exporta estratégia primária, meta-modelo calibrado e orquestrador de IA:
```python
__all__ = [
    "PrimaryStrategy",
    "MetaLabeler",
    "AITradingLogic",
    "BarrierLabeler",
]
```

### 4. `risk/__init__.py`
Exporta o gestor quantitativo de risco de portfólio:
```python
__all__ = [
    "KellyRiskManager",
]
```

### 5. `execution/__init__.py`
Exporta o gestor de execução ECN/STP e proteção pós-entrada:
```python
__all__ = [
    "OrderManager",
]
```

### 6. `backtesting/__init__.py`
Exporta o motor *Walk-Forward Out-of-Sample* e estruturas de configuração/resultado:
```python
__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "SymbolSpec",
    "WalkForwardBacktester",
]
```

---

## 🎓 Boas Práticas ao Estender o Projeto

1. **Prefira importar do pacote** (`from core import load_settings`) nos scripts de alto nível (`main.py`, `train_model.py`, `backtest.py`, `diagnostic.py`).
2. **Evite wildcard imports** (`from core import *`), pois dificultam auditoria estática e leitura do namespace.
3. **Ao criar uma nova classe pública**, adicione-a ao `__init__.py` e ao `__all__` do respectivo pacote e cubra-a em `tests/test_trading_bot.py`.
