# 🏗️ Arquitetura do Sistema - Visão Geral Técnica (v5.0)

## 📁 Estrutura Modular Completa

```text
Trading-Bot/
├── .github/workflows/
│   └── ci.yml                      # CI automatizado (pytest + backtest sintético)
├── backtesting/
│   ├── __init__.py                 # Exporta WalkForwardBacktester, BacktestConfig, etc.
│   └── engine.py                   # Simulador Walk-Forward Out-of-Sample com custos ECN
├── config/
│   ├── settings.json               # Parâmetros operacionais M15 (sem segredos)
│   └── settings_conservative.json  # Perfil conservador (baixo risco)
├── core/
│   ├── __init__.py                 # API pública de infraestrutura
│   ├── config.py                   # Carregador seguro (.json + variáveis .env)
│   ├── decorators.py               # @singleton, @retry_with_backoff, @measure_time
│   ├── logger.py                   # Sistema de logging rotativo centralizado
│   ├── mt5_client.py               # Cliente MT5 assíncrono e thread-safe (asyncio.Lock)
│   └── telegram.py                 # Painel operacional e alertas via Telegram
├── data/
│   ├── __init__.py                 # Exporta FeatureEngine, CUSUMFilter, BarrierLabeler
│   └── features.py                 # 29 features estacionárias + CUSUM + Triple-Barrier
├── execution/
│   ├── __init__.py                 # Exporta OrderManager
│   └── order_manager.py            # Execução ECN/STP, normalização de digits/stops_level
├── risk/
│   ├── __init__.py                 # Exporta KellyRiskManager
│   └── manager.py                  # Kelly Fracionário, margem, correlação FX e circuit breaker
├── strategies/
│   ├── __init__.py                 # Exporta PrimaryStrategy, MetaLabeler, AITradingLogic
│   └── ai_logic.py                 # Estratégia primária + RF calibrado (BUY e SELL separados)
├── tests/
│   └── test_trading_bot.py         # 15 testes automatizados (pytest)
├── .env.example                    # Template seguro de credenciais locais
├── backtest.py                     # CLI do Backtester (MT5 / CSV / Sintético)
├── diagnostic.py                   # Diagnóstico de ambiente, .env e terminal MT5
├── main.py                         # Orquestrador assíncrono de trading ao vivo
├── train_model.py                  # Treinamento multi-símbolo dos modelos BUY e SELL
└── README.md                       # Documentação principal do repositório
```

---

## 📊 Fluxo de Dados e Processamento (v5.0)

```mermaid
flowchart TD
    Init["1. Inicialização: core.config (settings.json + .env) -> Logger -> MT5Client -> TelegramBot"] --> Loop["2. Loop Assíncrono por Símbolo"]
    Loop --> BE["Gerencia Posições Abertas: Break-Even Dinâmico em múltiplos de R"]
    BE --> BarCheck{"Nova Vela M15 Fechada?"}
    BarCheck -- "Não" --> Sleep["await asyncio.sleep(loop_interval)"]
    BarCheck -- "Sim" --> Feat["FeatureEngine: 29 features estacionárias normalizadas por ATR"]
    Feat --> Cusum{"CUSUMFilter (com warm-up): Mudança Estrutural?"}
    Cusum -- "Não" --> Sleep
    Cusum -- "Sim" --> Prim["PrimaryStrategy: Tendência EMA200 + Pullback/Momentum RSI + ADX"]
    Prim --> Meta{"MetaLabeler Calibrado (BUY ou SELL): P(win) >= Threshold?"}
    Meta -- "Não" --> Sleep
    Meta -- "Sim" --> Risk{"KellyRiskManager: Edge > 0 + Circuit Breaker Diário + Correlação FX + Margem Livre"}
    Risk -- "Bloqueado" --> Sleep
    Risk -- "Aprovado" --> Exec["OrderManager ECN: Normaliza Digits/StopsLevel + Fallback FOK/IOC/RETURN"]
    Exec --> Notify["Notifica Execução no Log e Telegram"]
    Notify --> Sleep
```

### Garantias de Integridade Temporal
1. **Processamento Exclusivo de Velas Fechadas**: Em `main.py`, o candle em formação (`iloc[-1]`) é descartado para decisão; apenas velas fechadas inéditas alimentam o `CUSUMFilter` e a `PrimaryStrategy`, eliminando *repainting* intrabarra.
2. **Zero Look-Ahead Bias**: Todas as janelas móveis em `FeatureEngine` utilizam apenas observações passadas ($t-k \dots t$). O `BarrierLabeler` avalia os toques em *Take Profit* / *Stop Loss* estritamente nas barras futuras ($t+1 \dots t+H$) e resolve empates na mesma barra de forma conservadora (assumindo *Stop Loss*).
3. **Purge + Embargo Cronológico**: No treinamento do `MetaLabeler`, as últimas `max_bars_barrier` amostras do conjunto de treino são purgadas antes do bloco de validação/teste para impedir vazamento de rótulos sobrepostos.

---

## 🧩 Módulos e Responsabilidades

### 1. `core/config.py`
- Carrega `config/settings.json` e injeta segredos a partir de variáveis de ambiente / arquivo `.env` (`MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`, `MT5_PATH`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
- Mantém o repositório livre de credenciais hardcoded.

### 2. `core/mt5_client.py` & `core/decorators.py`
- **`MT5Client` (`@singleton`)**: Encapsula toda comunicação IPC com o terminal MetaTrader 5.
- **Concorrência Thread-Safe**: Como a biblioteca C do MetaTrader 5 não é *thread-safe*, todas as chamadas bloqueantes são protegidas por um `asyncio.Lock` e despachadas via `asyncio.to_thread`.
- Inclui consulta de histórico diário (`get_daily_realized_pnl`), cálculo real de margem (`calc_margin`) e reconexão automática com `@retry_with_backoff`.

### 3. `core/telegram.py`
- Cliente HTTP assíncrono (`aiohttp`) para notificações operacionais e comandos remotos autenticados por `chat_id`:
  - `/saldo`, `/status`, `/fechar ATIVO`, `/fechar_todas`, `/parar` e `/retomar`.

### 4. `data/features.py`
- **`FeatureEngine`**: Gera indicadores técnicos vetorizados (EMA 20/50/200, RSI, ATR, ADX, Bandas de Bollinger, MACD) e **29 features estacionárias** escaladas por ATR ou adimensionais, permitindo treinar um único modelo multi-par (`EURUSD`, `USDJPY`, `GBPUSD`, etc.).
- **`CUSUMFilter`**: Filtro simétrico de soma acumulada com *drift* e método `warmup()` para sincronizar estado histórico na inicialização.
- **`BarrierLabeler`**: Implementação do *Triple-Barrier Method* alinhada à direção exata do sinal primário (`BUY` ou `SELL`).

### 5. `strategies/ai_logic.py`
- **`PrimaryStrategy`**: Estratégia direcional seguidora de tendência e estrutura de volatilidade (`EMA`, `RSI`, `ADX`), definindo `stop_loss` e `take_profit` dinâmicos por `ATR`.
- **`MetaLabeler`**:
  - Mantém modelos separados para `BUY` e `SELL` (`RandomForestClassifier` regularizado com `class_weight="balanced_subsample"`).
  - Envolve cada classificador com **`CalibratedClassifierCV`** (*Platt Scaling* `sigmoid` ou `isotonic`) sobre `TimeSeriesSplit` com *gap* temporal igual ao horizonte da barreira.
  - Registra acurácia *Out-of-Sample* e **Brier Score** antes/depois da calibração.
- **`AITradingLogic`**: Orquestra sinal primário + probabilidade calibrada + agendamento não bloqueante de retreinamento periódico.

### 6. `risk/manager.py` (`KellyRiskManager`)
- **Critério de Kelly Fracionário**:
  $$f^* = \frac{p \cdot b - q}{b}, \quad q = 1 - p$$
  Se $f^* \le 0$ (*edge* esperado nulo ou negativo), o lote retornado é **zero** e a operação é abortada.
- **Precisão Monetária e Margem**: Arredonda volumes estritamente para baixo (`ROUND_DOWN`) via `Decimal` respeitando `volume_step`, `volume_min`, `volume_max` e limita o lote pela margem livre real (`max_margin_usage_pct`).
- **Governança de Portfólio**:
  1. Limite global de posições (`max_positions`) e *Max Drawdown* (`max_drawdown_pct`);
  2. **Daily Loss Circuit Breaker** (`max_daily_loss_pct` sobre PnL realizado hoje + flutuante);
  3. **Filtro de Correlação Cambial** (`max_currency_exposure`), decompondo cada par em moeda-base e moeda-cotação (`+1` comprada / `-1` vendida).

### 7. `execution/order_manager.py` (`OrderManager`)
- Normaliza preços na precisão exata de `digits` do ativo e valida distância mínima `trade_stops_level` / `trade_freeze_level`.
- Testa automaticamente modos de preenchimento ECN/STP suportados pelo símbolo (`ORDER_FILLING_FOK`, `ORDER_FILLING_IOC`, `ORDER_FILLING_RETURN`).
- Gerencia **Break-Even Dinâmico** (`manage_open_positions_breakeven`), movendo o *Stop Loss* para `price_open ± lock_points` ao atingir `breakeven_trigger_r`.

### 8. `backtesting/engine.py` (`WalkForwardBacktester`)
- Motor *Walk-Forward* 100% *Out-of-Sample* que reutiliza os mesmos componentes de produção (`FeatureEngine`, `CUSUMFilter`, `PrimaryStrategy`, `MetaLabeler` calibrado e `KellyRiskManager`).
- Simula execução na abertura da barra seguinte (`t + 1`) aplicando *spread*, *slippage* adverso, comissão por lote e *swap* diário (com *swap* triplo às quartas-feiras), além do mesmo *Break-Even*, filtro cambial e *Circuit Breaker* diário.
