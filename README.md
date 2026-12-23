# 🤖 Trading Bot Quantitativo Institucional com IA (v5.0)

[![CI](https://github.com/DevTiagoDias/Trading-Bot/actions/workflows/ci.yml/badge.svg)](https://github.com/DevTiagoDias/Trading-Bot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B%20%7C%203.12-3776AB?logo=python&logoColor=white)
![MetaTrader 5](https://img.shields.io/badge/Broker-MetaTrader%205%20(ECN%2FSTP)-2ea44f)
![Architecture](https://img.shields.io/badge/ML-Meta--Labeling%20Calibrado-blueviolet)

Sistema institucional de trading algorítmico quantitativo para **Forex (MetaTrader 5)** com **Meta-Labeling probabilístico calibrado**, **gestão de risco de portfólio multi-camada** e **motor de Backtesting Walk-Forward Out-of-Sample** com custos operacionais reais.

---

## ✨ Destaques da Arquitetura (v5.0)

### 🧠 Engenharia Quantitativa & Machine Learning
- **Filtro CUSUM por Vela Fechada**: Detecta mudanças estruturais de regime (*regime shifts*) exclusivamente no fechamento de cada candle (`M15`), com *warm-up* histórico e zero repintura (*no repainting*).
- **29 Features Estacionárias Vetorizadas**: Indicadores normalizados por `ATR` e retornos logarítmicos — invariantes de escala entre pares (`EURUSD`, `USDJPY`, `GBPUSD`, etc.) e 100% livres de *look-ahead bias*.
- **Meta-Labeling Real (Modelos `BUY` e `SELL` Independentes)**: Classificadores treinados exclusivamente sobre sinais da estratégia primária via *Triple-Barrier Method*, com divisão cronológica **Purge + Embargo** (Marcos López de Prado).
- **Calibração Probabilística (`CalibratedClassifierCV`)**: *Platt Scaling* (`sigmoid`) / *Isotonic* sobre `TimeSeriesSplit` com *gap* temporal e auditoria por **Brier Score**, entregando probabilidades reais para dimensionamento ótimo de lote.

### 🛡️ Gestão de Risco de Portfólio & Pós-Entrada
- **Critério de Kelly Fracionário Seguro**: Bloqueio automático em *edge* matemático negativo ($f^* \le 0$), arredondamento exato de lotes via `Decimal` (`ROUND_DOWN` no `volume_step`) e teto dinâmico pela margem livre (`order_calc_margin`).
- **Filtro de Correlação Cambial por Moeda**: Controla a exposição direcional líquida por divisa individual (ex.: impede abrir 3 ou 4 posições simultaneamente vendidas em `USD`).
- **Daily Loss Circuit Breaker**: Trava diária que bloqueia novas entradas ao atingir `max_daily_loss_pct` (somando PnL realizado no dia + PnL flutuante aberto).
- **Proteção Dinâmica de Break-Even**: Move automaticamente o *Stop Loss* para o preço de entrada (+ *buffer* em pontos) assim que a operação atinge o gatilho configurável em múltiplos de risco (`breakeven_trigger_r`).

### 📈 Motor de Backtesting Walk-Forward Integrado
- **100% Out-of-Sample**: Janelas deslizantes de treino → *purge* → teste, com execução realista na abertura da barra seguinte (`t + 1`) e resolução conservadora de *stop* intrabarra.
- **Custos Operacionais ECN Reais**: Desconta *spread* Bid/Ask histórico, *slippage* adverso, comissão por lote negociado e *swap* diário (incluindo **swap triplo às quartas-feiras**).
- **Tear-Sheet Institucional**: Calcula *Profit Factor*, *Sharpe Ratio*, *Sortino Ratio*, *Calmar Ratio*, *Payoff Ratio*, *Expectativa Matemática* e *Max Drawdown*, com exportação opcional de trades para CSV.

### ⚙️ Infraestrutura, Segurança & Operação
- **IPC MT5 Assíncrono e Thread-Safe**: Todas as chamadas nativas da API C do MetaTrader 5 são serializadas via `asyncio.Lock` + `asyncio.to_thread`, sem bloquear o *event loop*.
- **Segurança Zero-Trust de Credenciais (`.env`)**: Senhas do MT5 e token do Telegram carregados exclusivamente por variáveis de ambiente (`core/config.py`), nunca versionados em JSON.
- **Painel Operacional via Telegram**: Comandos em tempo real (`/saldo`, `/status`, `/fechar ATIVO`, `/fechar_todas`, `/parar` e `/retomar`) restritos ao `TELEGRAM_CHAT_ID` autorizado.
- **Qualidade Auditada em CI (`pytest`)**: Suíte automatizada validando causalidade temporal, invariância de escala, execução ECN, Kelly/margem/correlação/circuit breaker e *Walk-Forward Backtester* a cada *push*.

---

## 🔄 Pipeline de Decisão e Execução

```mermaid
flowchart LR
    A["Vela Fechada (M15)"] --> B["FeatureEngine (29 features estacionárias)"]
    B --> C{"CUSUMFilter (Mudança de Regime?)"}
    C -- "Não" --> Z["Aguarda Próximo Candle"]
    C -- "Sim" --> D["PrimaryStrategy (Tendência EMA + RSI + ADX)"]
    D --> E{"MetaLabeler Calibrado P(win) >= Threshold?"}
    E -- "Não" --> Z
    E -- "Sim" --> F["KellyRiskManager (Kelly + Margem + Moeda + Circuit Breaker)"]
    F --> G["OrderManager ECN (Digits + StopsLevel + Filling)"]
    G --> H["Gestão Pós-Entrada (Break-Even Dinâmico + Telegram)"]
```

---

## 📁 Estrutura do Repositório

```text
Trading-Bot/
├── .github/workflows/
│   └── ci.yml                      # Pipeline CI (GitHub Actions: pytest + smoke backtest)
├── backtesting/
│   ├── __init__.py
│   └── engine.py                   # Motor Walk-Forward Out-of-Sample com custos ECN reais
├── config/
│   ├── settings.json               # Configuração operacional padrão M15 (sem segredos)
│   └── settings_conservative.json  # Perfil conservador (baixo risco)
├── core/
│   ├── __init__.py
│   ├── config.py                   # Fusão segura de settings.json + variáveis .env
│   ├── decorators.py               # @singleton, @retry_with_backoff, @measure_time
│   ├── logger.py                   # Logging rotativo centralizado (console + arquivo)
│   ├── mt5_client.py               # Cliente MT5 assíncrono, thread-safe e resiliente
│   └── telegram.py                 # Bot Telegram assíncrono de monitoramento e emergência
├── data/
│   ├── __init__.py
│   └── features.py                 # FeatureEngine, CUSUMFilter e BarrierLabeler (Triple-Barrier)
├── execution/
│   ├── __init__.py
│   └── order_manager.py            # Envio/modificação ECN com fallback FOK/IOC/RETURN
├── risk/
│   ├── __init__.py
│   └── manager.py                  # KellyRiskManager, correlação FX e circuit breaker diário
├── strategies/
│   ├── __init__.py
│   └── ai_logic.py                 # PrimaryStrategy, MetaLabeler calibrado e AITradingLogic
├── tests/
│   └── test_trading_bot.py         # 15 testes unitários e de integração (pytest)
├── DOCUMENTAÇÃO/                   # Guias detalhados de arquitetura, operação e boas práticas
├── .env.example                    # Modelo seguro para configuração local de credenciais
├── backtest.py                     # CLI do Backtester (MT5, CSV local ou Sintético offline)
├── diagnostic.py                   # Diagnóstico completo de dependências, .env e terminal MT5
├── main.py                         # Orquestrador principal de trading ao vivo
├── train_model.py                  # Treinamento multi-símbolo dos modelos BUY e SELL
├── pytest.ini                      # Configuração da suíte de testes
└── requirements.txt                # Dependências Python (MetaTrader5 condicional ao Windows)
```

---

## 🚀 Instalação e Configuração Rápida

### 1. Ambiente Virtual e Dependências
```bash
python -m venv venv

# Windows:
venv\Scripts\activate
# Linux / macOS:
source venv/bin/activate

pip install -r requirements.txt
```

### 2. Credenciais Seguras via `.env`
Copie o template `.env.example` para `.env` (este arquivo é ignorado pelo Git):
```bash
# Windows:
copy .env.example .env

# Linux / macOS:
cp .env.example .env
```

Preencha suas credenciais locais no arquivo `.env`:
```dotenv
MT5_LOGIN=12345678
MT5_PASSWORD=SuaSenhaAqui
MT5_SERVER=MetaQuotes-Demo
MT5_PATH=C:\Program Files\MetaTrader 5\terminal64.exe
MT5_TIMEOUT=60000

TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=0000000000:SEU_TOKEN_DO_BOTFATHER
TELEGRAM_CHAT_ID=123456789
```

---

## 🎮 Como Executar

### 1. Validar Suíte de Testes Automatizados (Qualquer SO)
```bash
pytest -v
```

### 2. Rodar Backtest Walk-Forward com Custos Reais
```bash
# Offline / Multiplataforma com gerador sintético multi-regime:
python backtest.py --synthetic --symbols EURUSD,GBPUSD,USDJPY --bars 3500

# A partir de arquivos CSV históricos locais (Qualquer SO):
python backtest.py --csv EURUSD=dados/eurusd_m15.csv --csv GBPUSD=dados/gbpusd_m15.csv

# Direto do terminal MetaTrader 5 conectado (Windows):
python backtest.py --bars 8000 --export-trades logs/backtest_trades.csv
```

### 3. Diagnóstico Completo do Ambiente MT5 (Windows)
```bash
python diagnostic.py
```

### 4. Treinamento do Meta-Modelo e Operação ao Vivo
```bash
python train_model.py
python main.py
```

---

## 📚 Documentação Detalhada

Consulte a pasta [`DOCUMENTAÇÃO/`](DOCUMENTAÇÃO/) para manuais aprofundados:
- **[Guia de Início Rápido (5 min)](DOCUMENTAÇÃO/QUICKSTART.md)** — Passo a passo em conta Demo e checklist inicial.
- **[Arquitetura Técnica (v5.0)](DOCUMENTAÇÃO/ARCHITECTURE.md)** — Fluxo assíncrono, fórmulas matemáticas e responsabilidades por módulo.
- **[Estrutura Completa do Projeto](DOCUMENTAÇÃO/PROJECT_STRUCTURE.md)** — Organização de pacotes, artefatos gerados e estatísticas.
- **[Melhores Práticas de Produção](DOCUMENTAÇÃO/BEST_PRACTICES.md)** — Governança de risco, VPS, monitoramento e manutenção.
- **[Arquivos `__init__.py` e API Pública](DOCUMENTAÇÃO/INIT_FILES_EXPLAINED.md)** — Padrão de imports limpos entre pacotes.

---

## ⚠️ Aviso de Risco (Disclaimer)

Operações no mercado cambial (*Forex*) e derivativos alavancados envolvem alto risco de perda de capital. Este software é disponibilizado exclusivamente para fins quantitativos, educacionais e de pesquisa. **Nunca opere em conta Real sem antes validar extensivamente os resultados via `backtest.py` e em conta Demo.**
