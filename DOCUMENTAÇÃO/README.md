# 🤖 Sistema de Trading Quantitativo Institucional com IA (v5.0)

Sistema avançado de trading algorítmico quantitativo com Machine Learning calibrado, gestão de risco de portfólio e motor de *Backtesting Walk-Forward* integrado ao MetaTrader 5.

## 🎯 Características Principais (v5.0)

### Arquitetura Quantitativa & Machine Learning
- **Filtro CUSUM por Vela Fechada**: Detecção de mudanças estruturais sem repintura (*no repainting*) e com *warm-up* histórico.
- **29 Features Estacionárias Vetorizadas**: Indicadores normalizados por ATR (invariantes de escala entre pares como `EURUSD` e `USDJPY`) e livres de *look-ahead bias*.
- **Meta-Labeling Real (BUY & SELL Separados)**: Modelos independentes de COMPRA e VENDA treinados exclusivamente sobre os eventos da estratégia primária, com divisão cronológica *Purge + Embargo* (López de Prado).
- **Calibração Probabilística (`CalibratedClassifierCV`)**: *Platt Scaling* / *Isotonic* sobre `TimeSeriesSplit` com *gap* temporal e auditoria por *Brier Score*, entregando probabilidades reais para o Critério de Kelly.

### Gestão de Risco de Portfólio & Pós-Entrada
- **Critério de Kelly Fracionário Seguro**: Bloqueio automático em *edge* negativo ($f^* \le 0$), arredondamento exato via `Decimal` e teto dinâmico pela margem livre (`order_calc_margin`).
- **Filtro de Correlação Cambial por Moeda**: Limita a exposição direcional líquida por divisa (ex.: impede concentrar 3 ou 4 posições simultâneas vendidas em `USD`).
- **Daily Loss Circuit Breaker**: Trava operacional que interrompe novas entradas ao atingir a perda máxima diária (somando PnL realizado no dia + flutuante aberto).
- **Proteção Dinâmica de Break-Even**: Move automaticamente o *Stop Loss* para o ponto de entrada (+ buffer) ao atingir o gatilho configurável em múltiplos de risco (`R`).

### Motor de Backtesting Walk-Forward Integrado
- **100% Out-of-Sample**: Janelas deslizantes de treino, *purge* e teste com execução na abertura da barra seguinte (`t + 1`).
- **Custos Operacionais Reais**: Desconta *spread* Bid/Ask histórico, *slippage* adverso, comissão ECN por lote e *swap* noturno (incluindo *swap* triplo às quartas-feiras).
- **Tear-Sheet Institucional**: Calcula *Profit Factor*, *Sharpe Ratio*, *Sortino Ratio*, *Calmar Ratio*, *Payoff*, *Expectativa* e *Max Drawdown*.

### Infraestrutura & Operação
- **Concorrência Thread-Safe no MT5**: Chamadas IPC serializadas com `asyncio.Lock` + `asyncio.to_thread`.
- **Segurança de Credenciais (`.env`)**: Senhas do MT5 e token do Telegram isolados fora do controle de versão.
- **Painel Telegram**: Comandos `/saldo`, `/status`, `/fechar ATIVO`, `/fechar_todas`, `/parar` e `/retomar`.
- **Suíte Automatizada (`pytest`)**: Testes unitários e de integração cobrindo causalidade temporal, invariância de escala, execução ECN, risco de portfólio e *backtester*.

---

## 📁 Estrutura do Projeto

```text
Trading-Bot/
├── backtesting/
│   └── engine.py               # Motor Walk-Forward Out-of-Sample com custos reais
├── config/
│   ├── settings.json           # Parâmetros operacionais padrão (sem segredos)
│   └── settings_conservative.json
├── core/
│   ├── config.py               # Carregador seguro (.json + .env)
│   ├── decorators.py           # @singleton, @retry_with_backoff, @measure_time
│   ├── logger.py               # Logging rotativo (console + arquivo)
│   ├── mt5_client.py           # Cliente MT5 assíncrono e thread-safe
│   └── telegram.py             # Bot Telegram com controle de emergência
├── data/
│   └── features.py             # FeatureEngine vetorizado, CUSUMFilter e BarrierLabeler
├── execution/
│   └── order_manager.py        # Execução ECN/STP com normalização de digits e stops_level
├── risk/
│   └── manager.py              # Kelly, margem livre, correlação cambial e circuit breaker
├── strategies/
│   └── ai_logic.py             # PrimaryStrategy, MetaLabeler calibrado e AITradingLogic
├── tests/
│   └── test_trading_bot.py     # Suíte completa de testes automatizados (pytest)
├── .env.example                # Modelo seguro para credenciais locais
├── backtest.py                 # CLI do Backtester (MT5, CSV ou Sintético)
├── diagnostic.py               # Diagnóstico completo de ambiente e permissões MT5
├── main.py                     # Orquestrador principal de trading ao vivo
├── train_model.py              # Treinamento multi-símbolo dos modelos BUY e SELL
└── requirements.txt            # Dependências do sistema
```

---

## 🚀 Instalação e Configuração Segura

1. **Crie e ative o ambiente virtual:**
```bash
python -m venv venv
venv\Scripts\activate      # Windows
# ou: source venv/bin/activate  # Linux/macOS
```

2. **Instale as dependências:**
```bash
pip install -r requirements.txt
```

3. **Configure suas credenciais no arquivo `.env` (nunca versione este arquivo):**
```bash
copy .env.example .env     # Windows (ou cp .env.example .env no Linux/macOS)
```
Edite o arquivo `.env` com seus dados:
```dotenv
MT5_LOGIN=SEU_LOGIN
MT5_PASSWORD=SUA_SENHA
MT5_SERVER=MetaQuotes-Demo
MT5_PATH=C:\Program Files\MetaTrader 5\terminal64.exe

TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=SEU_TOKEN_BOTFATHER
TELEGRAM_CHAT_ID=SEU_CHAT_ID
```

---

## 🎮 Como Executar

### 1. Diagnóstico do Sistema
```bash
python diagnostic.py
```

### 2. Suíte de Testes Automatizados
```bash
pytest -v
```

### 3. Backtesting Walk-Forward com Custos Reais
```bash
# Usando dados históricos direto do terminal MT5 (Windows):
python backtest.py --bars 8000 --export-trades logs/backtest_trades.csv

# Usando arquivos CSV locais (qualquer sistema operacional):
python backtest.py --csv EURUSD=dados/eurusd_m15.csv --csv GBPUSD=dados/gbpusd_m15.csv

# Benchmark sintético multi-ativo offline:
python backtest.py --synthetic --bars 3500
```

### 4. Treinamento Manual e Operação ao Vivo
```bash
python train_model.py
python main.py
```

---

## ⚠️ Disclaimers
- Trading algorítmico envolve risco substancial de perda de capital.
- Valide sempre no `backtest.py` e em **conta Demo** antes de operar em conta Real.
