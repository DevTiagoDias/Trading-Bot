# 📋 Melhores Práticas e Checklist de Produção (v5.0)

## ✅ Checklist Pré-Produção

### 1. Segurança de Credenciais e Ambiente
- [ ] Credenciais configuradas **exclusivamente** no arquivo local `.env` (a partir de `.env.example`)
- [ ] `git status` confirma que `.env`, `logs/` e `models/*.pkl` não estão rastreados
- [ ] Servidor MT5 conferido (`Demo` durante homologação; `Real` somente após aprovação completa)
- [ ] `magic_number` exclusivo em `config/settings.json` para isolar as ordens deste robô
- [ ] Todos os símbolos configurados visíveis no *Market Watch* do MetaTrader 5

### 2. Validação Quantitativa (Walk-Forward Backtest)
- [ ] `pytest -v` executando com **100% de aprovação** e zero warnings
- [ ] Backtest Walk-Forward executado (`python backtest.py --bars 8000`) com custos realistas da corretora (`spread_points`, `slippage_points`, `commission_per_lot`, `swap_per_lot_per_day`)
- [ ] *Profit Factor* Out-of-Sample > `1.20` e *Brier Score* calibrado saudável (< `0.25`)
- [ ] *Max Drawdown* histórico dentro da tolerância definida em `max_drawdown_pct`

### 3. Parâmetros de Risco de Portfólio
- [ ] `kelly_fraction` entre `0.10` e `0.25` (Kelly fracionário conservador)
- [ ] `max_risk_per_trade` ≤ `0.02` (1% a 2% por operação)
- [ ] `max_daily_loss_pct` ativo (ex.: `3.0%` a `5.0%`) para acionar o *Daily Loss Circuit Breaker*
- [ ] `max_currency_exposure` ativo (ex.: `1` ou `2`) para evitar concentração cambial em `USD`
- [ ] `max_margin_usage_pct` ≤ `0.50` para preservar margem livre contra picos de volatilidade
- [ ] `breakeven_trigger_r` configurado (ex.: `1.0` R) para proteger ganhos abertos

### 4. Operação e Monitoramento
- [ ] `python diagnostic.py` aprovado sem alertas críticos
- [ ] Modelos `BUY` e `SELL` treinados via `python train_model.py`
- [ ] Bot do Telegram configurado e testado (`/status`, `/saldo`, `/parar`)
- [ ] Estágio mínimo de **2 a 4 semanas em conta DEMO** em tempo real antes de capital real

---

## 🎯 Diretrizes Operacionais

### Gestão de Risco Multi-Camada
1. **Nunca remova o Stop Loss por ATR**: O dimensionamento de Kelly depende diretamente da distância exata do *Stop Loss* para limitar a perda financeira máxima por trade.
2. **Respeite a Exposição por Moeda (`max_currency_exposure`)**: Comprar `EURUSD`, comprar `GBPUSD` e vender `USDCAD` equivale a três apostas vendidas em `USD`. Mantenha o limite em `1` ou `2`.
3. **Não desative o Daily Loss Circuit Breaker**: Dias de eventos macroeconômicos extremos (FOMC, CPI, NFP) podem invalidar correlações intradiárias; o *circuit breaker* protege o capital para o dia seguinte.

### Calibração e Retreinamento de Machine Learning
1. **Acompanhe o Brier Score nos logs**: Probabilidades bem calibradas são essenciais porque alimentam a fração ótima $f^*$ do Critério de Kelly.
2. **Evite hiper-otimização (*overfitting*)**: Ao ajustar `cusum_threshold` (típico em `M15`: `0.0008` a `0.0020`) ou `meta_model_threshold` (`0.53` a `0.62`), valide sempre em janelas *Walk-Forward Out-of-Sample* e nunca no mesmo período usado para escolher parâmetros.
3. **Retreinamento periódico**: O sistema suporta retreinamento automático não bloqueante (`retrain_interval_hours`, padrão semanal `168h`). Revise mensalmente os logs de importância de features e métricas OOS.

### Infraestrutura Recomendada para Produção
- **VPS Windows próxima ao servidor do broker** (latência < 30–50 ms, Londres/NY conforme corretora), 2+ vCPUs e 4+ GB RAM.
- **Reinício automático e supervisão**: Mantenha o terminal MT5 logado com reconexão automática e monitore batimentos via Telegram e `logs/trading_bot.log`.

---

## 🚨 Sinais de Alerta (Quando Pausar com `/parar`)

1. **Acionamentos repetidos do Circuit Breaker Diário** na mesma semana → indique mudança abrupta de regime de volatilidade; revise spreads e recalibre o modelo.
2. **Rejeições frequentes de ordem (retcodes `10014`, `10016`, `10019`)** → verifique margem livre, especificações de lote mínimo/stops da conta ECN ou alavancagem da corretora.
3. **Divergência relevante entre execução Demo/Real e Backtest** → meça o *slippage* e *spread* efetivos nos logs e atualize a seção `"backtest"` de `config/settings.json`.

---

## ⚖️ Aviso Legal

Este software destina-se a pesquisa e automação quantitativa. Operar ativos alavancados envolve risco significativo de perda. Desempenho em *backtest* ou conta Demo não garante rentabilidade futura. Opere apenas capital de risco.
