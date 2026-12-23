# ⚡ Guia de Início Rápido (5 Minutos) — v5.0

## 🎯 Objetivo
Validar o ambiente, executar um *backtest walk-forward* com custos reais e iniciar o robô em conta **DEMO** com total segurança de credenciais.

---

## Passo 1: Pré-requisitos (1 min)

- **Python 3.10+** (recomendado Python 3.12):
  ```bash
  python --version
  ```
- **MetaTrader 5** (necessário no Windows apenas para conexão ao vivo ou download direto do broker; testes e backtests via CSV/sintético rodam em Windows, Linux e macOS):
  - Crie ou conecte uma conta **DEMO**;
  - Em *Ferramentas → Opções → Expert Advisors*, marque **Permitir negociação automatizada (Algo Trading)**.

---

## Passo 2: Instalação (1 min)

```bash
# Crie e ative o ambiente virtual
python -m venv venv

# Windows:
venv\Scripts\activate
# Linux / macOS:
source venv/bin/activate

# Instale as dependências
pip install -r requirements.txt
```

---

## Passo 3: Configurar Credenciais no `.env` (1 min)

> **Importante:** Nunca coloque senhas ou tokens dentro de `config/settings.json`. Todas as credenciais ficam isoladas no arquivo local `.env` (ignorado pelo Git).

```bash
# Windows:
copy .env.example .env

# Linux / macOS:
cp .env.example .env
```

Abra o arquivo `.env` e preencha seus dados:
```dotenv
MT5_LOGIN=12345678
MT5_PASSWORD=SuaSenhaDemo
MT5_SERVER=MetaQuotes-Demo
MT5_PATH=C:\Program Files\MetaTrader 5\terminal64.exe
MT5_TIMEOUT=60000

# Opcional: Painel de controle no Telegram
TELEGRAM_ENABLED=false
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
```

*(Opcional)* Para operar com parâmetros ainda mais defensivos, use o perfil conservador copiando `config/settings_conservative.json` ou passando-o na configuração.

---

## Passo 4: Validação Rápida e Testes (1 min)

1. **Rode a suíte automatizada de testes (`pytest`)**:
   ```bash
   pytest -v
   ```
2. **Teste o motor de Backtesting Walk-Forward**:
   ```bash
   # Modo sintético offline (qualquer SO):
   python backtest.py --synthetic --symbols EURUSD,GBPUSD,USDJPY --bars 3000

   # Ou direto com dados históricos do seu MT5 (Windows):
   python backtest.py --bars 8000 --export-trades logs/backtest_trades.csv
   ```
3. **Valide a conexão com o terminal MetaTrader 5 (Windows)**:
   ```bash
   python diagnostic.py
   ```

---

## Passo 5: Treinar os Meta-Modelos Calibrados (30 seg)

Antes de operar ao vivo, treine os classificadores `BUY` e `SELL` com calibração probabilística sobre todos os símbolos configurados:

```bash
python train_model.py
```

O script baixa o histórico de cada par no timeframe configurado (`M15`), aplica *Purge + Embargo*, calibra as probabilidades (*Brier Score*) e salva o artefato em `models/meta_classifier.pkl`.

---

## Passo 6: Iniciar o Robô em Conta Demo (30 seg)

```bash
python main.py
```

### Comandos Disponíveis no Telegram (se ativado)
- `/saldo` — Exibe balanço, capital líquido (*equity*) e margem livre.
- `/status` — Lista posições abertas, PnL flutuante e estado operacional.
- `/fechar EURUSD` — Encerra imediatamente posições abertas no ativo informado.
- `/fechar_todas` — Botão de emergência: fecha todas as posições do robô.
- `/parar` / `/retomar` — Pausa ou retoma novas entradas mantendo o monitoramento ativo.

---

## ⚠️ Checklist de Segurança Pré-Operação

- [ ] Conta conectada no `.env` é **DEMO**
- [ ] `pytest -v` passou 100% dos testes sem erros
- [ ] `python diagnostic.py` confirmou permissão de Algo Trading e símbolos no *Market Watch*
- [ ] `max_risk_per_trade` ≤ `0.02` (máximo de 2% por operação)
- [ ] `max_daily_loss_pct` e `max_currency_exposure` ativos em `config/settings.json`
- [ ] Pelo menos **2 a 4 semanas** de validação estável em Demo antes de considerar conta Real

---

## 🐛 Solução Rápida de Problemas

- **"Falha ao inicializar MT5"**: Verifique se o terminal MetaTrader 5 está aberto, se `MT5_PATH` aponta para `terminal64.exe` e se login/senha/servidor no `.env` estão corretos.
- **"Símbolo não disponível"**: Adicione os pares (ou ajuste o sufixo da corretora, ex.: `EURUSD.m`) em `config/settings.json` e habilite-os no *Market Watch* do MT5.
- **"Poucos sinais no início"**: Esperado! O robô aguarda o fechamento de cada vela `M15` e só aciona o modelo quando o filtro `CUSUM` detecta mudança estrutural relevante.
