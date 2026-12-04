# Sinal Pré-ONS de Compra e Venda (D+2): Demanda, Renováveis, Bacias e Feriados

Este módulo ([feriados_br.py](../../models/feriados_br.py), [decisao_operador.py](../../models/decisao_operador.py), [baixar_chuva_prevista_bacias.py](../../scripts/baixar_chuva_prevista_bacias.py) e [sinal_compra_venda.py](../../scripts/sinal_compra_venda.py)) testa a hipótese operacional central: **antecipar em D+2 (~19 h antes de a ONS publicar o DESSEM e o CMO do dia-alvo $T$) se o PLD estimado do submercado SE vai subir (`COMPRA`) ou cair (`VENDA`)**, combinando meteorologia de carga, usinas renováveis e bacias hidrográficas, além de tratamento explícito de feriados.

---

## 1. Relógio Operacional e Garantia Contra Vazamento

A decisão para o dia-alvo $T$ é tomada na noite de $D = T - 2$ (após as 20 h de Brasília):

- **Preços conhecidos:** `CMO` e `PLD` até $T - 1$ (publicados pela ONS entre 15 h e 17 h de $T - 2$). Os valores de $T$ ainda **não existem**. Limites regulatórios ANEEL (`pld_min`, `pld_max_estrutural`) do ano já são públicos.
- **Camada física pré-ONS (sem DESSEM):** previsões horárias de `carga`, `eolica` e `solar` geradas em *walk-forward* trimestral apenas com balanço verificado até $T - 3$ (`D - 1`) e previsões meteorológicas arquivadas emitidas até $D - 1$ (`previous_day3` para $T$ e `previous_day2` para $T - 1$, medindo o choque diário previsto $\widehat{\Delta \text{Carga Líquida}}_T$).
- **Hidrologia e chuva nas bacias:** `EAR %`, `ENA % MLT` e chuva observada ponderada por área nos polígonos das bacias (`MERGE/CPTEC`) cortados em $T - 3$ (`D - 1`), somados às previsões arquivadas GFS + ECMWF em 42 pontos internos das 26 bacias mapeadas (`previous_day3` para $[T-2..T]$ e `previous_day5` para $[T+1, T+2]$, todas emitidas $\le D - 1$).
- **Testes automatizados:** [test_decisao_operador.py](../../tests/test_decisao_operador.py) perturba preços futuros ($\ge T$), hidrologia/MERGE ($\ge D$) e previsões de chuva além do horizonte causal, verificando igualdade numérica estrita (`95 passed` na suíte completa).

---

## 2. Efeito dos Feriados Estaduais e de Capitais na Carga D+2

Em [feriados_br.py](../../models/feriados_br.py), codificamos os feriados nacionais, móveis (Carnaval, Quarta de Cinzas, Sexta-Feira Santa, Corpus Christi), recesso de fim de ano (`24/12–02/01`) e **feriados estaduais e municipais das capitais ponderados pela fração da carga de cada subsistema** (ex.: `09/07` e `25/01` em SP, `20/01` e `23/04` no RJ, `20/09` no RS, `24/06` São João e `02/07` no NE, `15/08` no PA).

| Recorte da Carga Horária D+2 (SIN, ML puro sem DESSEM) | Horas | MAE Calendário Base (MW) | MAE c/ Feriados Regionais (MW) | Ganho |
|---|---:|---:|---:|---:|
| **2025–2026 (todos os dias)** | 16.824 | 1.614,2 | **1.594,1** | **+1,25%** |
| **2025–2026 (dias c/ feriado estadual/capital)** | 1.272 | 701,5 | **667,2** | **+4,89%** |
| **2025–2026 (recesso de fim de ano `24/12–02/01`)** | 288 | 3.785,4 | **3.418,0** | **+9,70%** |
| **2026 fora da amostra (todos os dias)** | 8.064 | 1.730,7 | **1.696,3** | **+1,98%** |
| **2026 fora da amostra (dias c/ feriado regional)** | 576 | 791,7 | **738,2** | **+6,76%** |

---

## 3. Ablação no Preço (`PLD` SE D+2) e nos Sinais de Compra/Venda (2026)

A seleção em **2025** congelou o gatilho de convicção em $\tau = 12{,}0\text{ R\$/MWh}$ (só opera quando $|\widehat{\text{PLD}}_T - \text{Referência}| > 12\text{ R\$/MWh}$, com trava física impedindo venda quando o preço já está no piso regulatório `57,31 R$/MWh`).

### 3.1 Escada de Ablação dos Sinais em 2026 (com Filtro *No-Trade* de Feriados)

| Configuração em 2026 (`n = 294–311` dias) | Spot: Acerto % | Spot: R$/MWh por trade | Spot: Acumulado (R$/MWh) | Spot: Sharpe | Alpha vs Mesa: Acerto % | Alpha: R$/MWh por trade | Alpha: Payoff | Alpha: Sharpe |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **1. Régua Sazonal (dia da semana)** | 66,1% | 20,64 | +3.838,8 | 5,21 | — | — | — | — |
| **2. ML só Preço + Calendário** | 69,8% | 23,74 | +4.011,5 | 5,59 | 68,4% | 23,73 | 1,49 | 3,83 |
| **3. ML + Carga, Eólica e Solar (D+2)** | **73,2%** | **23,73** | **+4.247,8** | **6,13** | **65,1%** | **25,57** | **1,95** | **4,45** |
| **4. ML Completo (+ Bacias: EAR, ENA e Chuva)** | 69,5% | 22,07 | +4.127,4 | 5,87 | 63,0% | 19,32 | 1,42 | 3,31 |

### 3.2 O que funcionou de verdade vs. resultados negativos honestos

1. **O ganho diário pré-ONS vem da meteorologia de Carga + Eólica + Solar (`ml_carga_renov`):**
   - No MAE do PLD em 2026, adicionar as previsões D+2 de demanda, vento e sol reduziu o erro de `35,38 R$/MWh` (régua sazonal) para **`33,55 R$/MWh` no GBM**, **`31,39 R$/MWh` no Blend (`−11,3%`)** e **`30,66 R$/MWh` no Ridge (`−13,3%`)**; na janela turbulenta de nov–dez/2026, caiu de `59,67` para **`47,95 R$/MWh` (`−19,6%`)**.
   - No *trading* contra a régua sazonal de mesa (onde o salto de segunda-feira e a queda de sábado já estão precificados, equilibrando `63 compras` e `63 vendas`), `mais_carga_renovaveis` elevou o resultado acumulado de `+2.705` para **`+3.221 R$/MWh`**, o *Payoff Ratio* de `1,49` para **`1,95`** e o Sharpe de `3,83` para **`4,45`**.
2. **Por que adicionar nível de bacias (`ml_completo_gbm`) ajudou em 2025 mas perdeu um pouco em 2026:**
   - Em **2025 (ano seco, `ENA = 77,6% MLT`)**, o modelo completo com bacias venceu (`37,73 vs 38,47 R$/MWh`) e por isso foi selecionado automaticamente.
   - Em **2026 (ano úmido, `ENA = 112,5% MLT`)**, a mudança de regime hidrológico fez a árvore treinada apenas em `2024–2025` subestimar o nível do PLD (`viés = −21,6 R$/MWh`), devolvendo `1,55 R$/MWh` de MAE frente ao `ml_carga_renov_gbm`. Fisicamente, o `CMO` diário do DESSEM reage em 24–48 h à **carga líquida**, enquanto a chuva nas bacias altera o valor da água em degraus **semanais (PMO/DECOMP)** e exige múltiplos ciclos hidrológicos (seco + úmido) no treino.
3. **Meio de semana puro (`Terça a Quinta`) vs. transições semanais:**
   - Isolando apenas `terça, quarta e quinta` (sem o efeito fim de semana/segunda), a régua sazonal perde dinheiro (`41,4%` de acerto, `−326 R$/MWh`). A meteorologia de Carga + Renováveis subiu o acerto em **`+11,2 p.p.` (`52,6%`, `−46 R$/MWh`)**, mostrando que prever ruído intrassemanal puro de `CMO` em D+2 ainda é próximo de *break-even*: o grosso do *edge* direcional vem de dimensionar **o tamanho real das rampas de segunda, sexta e fim de semana** quando entram frentes frias, ondas de calor ou variações de vento no NE.

---

## 4. Comparação das 4 Estratégias de Feriado (2026)

| Estratégia (2026) | Alpha Mesa: Trades | Alpha: Acerto % | Alpha: Max Drawdown (R$/MWh) | Spot: Trades | Spot: Acerto % | Spot: Acumulado (R$/MWh) |
|---|---:|---:|---:|---:|---:|---:|
| **1. ML Base, sem filtro No-Trade** | 138 | 64,5% | 325,2 | 201 | 70,6% | +4.906,6 |
| **2. ML + Feriados Regionais, sem filtro** | 140 | **65,0%** | 334,9 | 200 | 70,5% | +4.756,1 |
| **3. ML Base + Filtro No-Trade** | 126 | 61,9% | 325,2 | 189 | 69,8% | +4.244,6 |
| **4. Ambos (ML Regional + Filtro No-Trade)** | 127 | 63,0% | **307,3** | 187 | 69,5% | +4.127,4 |

- **Interpretação prática para o operador:** no comparativo *spot* bruto (`PLD_T - PLD_{T-1}`), bloquear o próprio feriado nacional abre mão de vendas fáceis (em `15/11` e `20/11` o PLD caiu de `311` e `241` para `57,3 R$/MWh`), mas no **mercado de balcão (Alpha Mesa)** — onde o mercado já precifica que o feriado terá carga menor — combinar **feriados regionais no ML + filtro No-Trade** reduziu o *drawdown* máximo para **`307,3 R$/MWh`** e bloqueou a volta pós-feriado de segunda-feira `16/11` (`57,3 → 290,6 R$/MWh`), onde os lags de D+2 falhariam.

---

## 5. Sinal Operacional Ao Vivo (`Alvo: 2026-12-05`, Sábado)

Executado com corte pré-ONS (`decisao = 2026-12-03`):
- **Último preço publicado (`04/12`):** `PLD = R$ 57,72/MWh` (`CMO = R$ 14,68/MWh`, próximo ao piso `57,31`).
- **Fundamentos previstos pelo modelo para `05/12`:** Carga Líquida SIN = `52,91 GW` (queda de `−10,03 GW`), choque eólico NE = `+4,01 GW`, `EAR SIN = 59,12%`, `ENA = 109,1% MLT`, chuva prevista nas bacias subindo de `6,2` para **`10,87 mm/dia`** em `T+1..T+2`.
- **Previsão D+2 (`05/12`):** **`R$ 57,31/MWh` (piso regulatório)** → **Sinal: `NEUTRO (DENTRO DA BANDA / PISO)`**.
