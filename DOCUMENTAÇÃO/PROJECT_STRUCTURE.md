# 📂 Estrutura Completa do Projeto — Trading Bot v5.0

## 🌳 Visão em Árvore

```text
Trading-Bot/                                    # Raiz do repositório
├── .github/
│   └── workflows/
│       └── ci.yml                              # Pipeline CI no GitHub Actions (pytest + backtest)
│
├── backtesting/                                # 📈 Motor Walk-Forward Out-of-Sample
│   ├── __init__.py                             # Exporta: WalkForwardBacktester, BacktestConfig, BacktestResult, SymbolSpec
│   └── engine.py                               # Simulação barra-a-barra com spread, slippage, comissão e swap 3x
│
├── config/                                     # ⚙️ Parâmetros Operacionais (SEM SEGREDOS)
│   ├── settings.json                           # Perfil padrão M15 (6 pares Majors)
│   └── settings_conservative.json              # Perfil conservador de baixo risco
│
├── core/                                       # 🔧 Infraestrutura e Segurança
│   ├── __init__.py                             # API pública do pacote core
│   ├── config.py                               # Carregamento unificado de JSON + variáveis .env
│   ├── decorators.py                           # @singleton, @retry_with_backoff, @measure_time
│   ├── logger.py                               # Logging rotativo (console + logs/trading_bot.log)
│   ├── mt5_client.py                           # Cliente MT5 assíncrono e thread-safe (asyncio.Lock)
│   └── telegram.py                             # Bot Telegram assíncrono com comandos operacionais
│
├── data/                                       # 📊 Engenharia Quantitativa de Dados
│   ├── __init__.py                             # Exporta: FeatureEngine, CUSUMFilter, BarrierLabeler
│   └── features.py                             # 29 features estacionárias, filtro CUSUM e Triple-Barrier
│
├── execution/                                  # 💼 Execução ECN/STP e Pós-Entrada
│   ├── __init__.py                             # Exporta: OrderManager
│   └── order_manager.py                        # Envio ECN, digits/stops_level, fallback filling e Break-Even
│
├── risk/                                       # 🛡️ Gestão de Risco de Portfólio
│   ├── __init__.py                             # Exporta: KellyRiskManager
│   └── manager.py                              # Kelly Fracionário, Decimal, margem, correlação FX e circuit breaker
│
├── strategies/                                 # 🤖 Inteligência Artificial Calibrada
│   ├── __init__.py                             # Exporta: PrimaryStrategy, MetaLabeler, AITradingLogic, BarrierLabeler
│   └── ai_logic.py                             # Estratégia primária + RF calibrado (BUY/SELL) + Brier Score
│
├── tests/                                      # 🧪 Auditoria e Qualidade Automatizada
│   └── test_trading_bot.py                     # 15 testes cobrindo causalidade, risco, execução e backtest
│
├── DOCUMENTAÇÃO/                               # 📚 Manuais Técnicos Detalhados
│   ├── README.md                               # Resumo executivo da documentação
│   ├── QUICKSTART.md                           # Guia rápido de 5 minutos
│   ├── ARCHITECTURE.md                         # Arquitetura técnica e fluxo de dados
│   ├── PROJECT_STRUCTURE.md                    # Este guia de organização de pastas
│   ├── BEST_PRACTICES.md                       # Checklist de produção e governança de risco
│   └── INIT_FILES_EXPLAINED.md                 # Convenções de pacotes e API pública (__all__)
│
├── models/                                     # 🧠 Artefatos de ML (ignorados no Git, exceto .gitkeep)
│   └── .gitkeep
│
├── .env.example                                # 🔐 Modelo seguro de variáveis de ambiente
├── .gitignore                                  # 🚫 Proteção contra commit de .env, logs, venv e .pkl
├── README.md                                   # 📖 Vitrine principal do repositório no GitHub
├── backtest.py                                 # 🏁 CLI do Backtester (MT5, CSV ou Sintético)
├── diagnostic.py                               # 🩺 Validação completa de ambiente e conta MT5
├── main.py                                     # ⭐ Orquestrador principal de operação ao vivo
├── pytest.ini                                  # ⚙️ Configuração do pytest
├── requirements.txt                            # 📦 Dependências Python multiplataforma
├── train_model.py                              # 🎓 Treinamento multi-símbolo dos modelos BUY e SELL
└── tree_view.txt                               # 🗺️ Resumo visual rápido em texto
```

---

## 📊 Estatísticas do Código (v5.0)

| Componente | Arquivos Python | Linhas Aprox. | Papel Principal |
| :--- | :---: | :---: | :--- |
| `core/` | 6 | ~1.290 | Config `.env`, MT5 thread-safe, logging rotativo, Telegram |
| `backtesting/` | 2 | ~940 | Motor Walk-Forward Out-of-Sample com custos ECN reais |
| `strategies/` | 2 | ~900 | Estratégia primária + Meta-Labeling calibrado (`BUY`/`SELL`) |
| `tests/` | 1 | ~750 | 15 testes automatizados de regressão e invariantes quantitativos |
| `risk/` | 2 | ~560 | Kelly seguro, margem livre, correlação cambial e circuit breaker |
| `data/` | 2 | ~510 | 29 features estacionárias, filtro CUSUM e Triple-Barrier |
| `execution/` | 2 | ~420 | Ordem ECN/STP, normalização de stops/digits e Break-Even |
| Scripts raiz (`main`, `train_model`, `diagnostic`, `backtest`) | 4 | ~1.215 | Orquestração ao vivo, treino, diagnóstico e CLI de backtest |
| **Total** | **21** | **~6.585** | **Sistema Quantitativo Completo** |

---

## 🔒 Governança de Arquivos e Segurança (`.gitignore`)

Arquivos **nunca versionados** no Git:
- `.env` — Credenciais reais do MetaTrader 5 e token do Telegram;
- `logs/` — Logs operacionais rotativos e exportações locais de backtest;
- `models/*.pkl` — Binários serializados treinados localmente;
- `venv/` / `.venv/` e `__pycache__/` — Ambientes virtuais e bytecode Python.

Arquivos **versionados com segurança**:
- `.env.example` — Modelo limpo de variáveis de ambiente;
- `config/settings.json` e `config/settings_conservative.json` — Parâmetros quantitativos e operacionais sem segredos;
- Todo o código-fonte, suíte `tests/`, pipeline `.github/workflows/ci.yml` e documentação.
