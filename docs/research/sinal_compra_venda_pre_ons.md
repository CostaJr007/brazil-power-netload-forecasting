# Pre-ONS D+2 Buy/Sell Signal: Demand, Renewables, Basins and Regional Holidays

This module ([feriados_br.py](../../models/feriados_br.py), [decisao_operador.py](../../models/decisao_operador.py), [baixar_chuva_prevista_bacias.py](../../scripts/baixar_chuva_prevista_bacias.py) and [sinal_compra_venda.py](../../scripts/sinal_compra_venda.py)) tests the core operational hypothesis: **anticipating at D+2 (~19 h before ONS publishes DESSEM and CMO for target day T) whether the estimated Southeast (`SE`) spot price (`PLD`) will rise (`COMPRA` / Buy) or fall (`VENDA` / Sell)**, combining weather forecasts for load, renewables, and hydro basins with explicit holiday handling.

Command: `scripts/sinal_compra_venda.py`. Results: [sinal_compra_venda_results.json](../inventory/sinal_compra_venda_results.json).
Row-level backtest panel: `data/gold/sinal_compra_venda_historico.parquet`.

---

## 1. Operational Clock and Anti-Leakage Guarantees

The decision for target day `T` runs on the evening of `D = T − 2` (after 8 pm Brasília time):

- **Known prices:** `CMO` and `PLD` up to `T − 1` (published by ONS between 15:00 and 17:00 on `T − 2`). Values for `T` do **not exist yet**. Annual ANEEL regulatory bounds (`pld_min`, `pld_max_estrutural`) are public at the start of each year.
- **Pre-ONS physical layer (no DESSEM):** hourly forecasts of `carga` (load), `eolica` (wind) and `solar` generated in strict quarterly walk-forward using only verified energy balance up to `T − 3` (`D − 1`) and archived weather forecasts issued up to `D − 1` (`previous_day3` for `T` and `previous_day2` for `T − 1`, measuring the expected daily net-load shock `Δ Net Load(T)`).
- **Basin hydrology and rain:** `EAR %`, `ENA % MLT`, and area-weighted observed basin rainfall (`MERGE/CPTEC` across ONS polygons) cut at `T − 3` (`D − 1`), combined with archived GFS + ECMWF rainfall forecasts at 42 interior points across the 26 mapped ENA basins (`previous_day3` for `[T−2..T]` and `previous_day5` for `[T+1, T+2]`, all issued `≤ D − 1`).
- **Automated leakage tests:** [test_decisao_operador.py](../../tests/test_decisao_operador.py) perturbs future prices (`≥ T`), future hydrology/MERGE (`≥ D`), and future weather runs beyond the causal cutoff, asserting bit-identical outputs (`95 passed` across the full suite).

---

## 2. Effect of State and Capital Holidays on D+2 Load

In [feriados_br.py](../../models/feriados_br.py), we encode national holidays, movable dates (Carnival, Ash Wednesday, Good Friday, Corpus Christi), year-end recess (`24/12–02/01`), and **state (`Lei 9.093/95`) and major capital municipal holidays weighted by each subsystem's load share** (e.g. `25/01` and `09/07` in SP, `20/01` and `23/04` in RJ, `20/09` in RS, `24/06` São João and `02/07` in NE, `15/08` in PA).

| SIN Hourly D+2 Load Slice (Pure ML, no DESSEM) | Hours | Base Calendar MAE (MW) | MAE w/ Regional Holidays (MW) | Gain |
|---|---:|---:|---:|---:|
| **2025–2026 (all days)** | 16,824 | 1,614.2 | **1,594.1** | **+1.25%** |
| **2025–2026 (regional/capital holiday days)** | 1,272 | 701.5 | **667.2** | **+4.89%** |
| **2025–2026 (year-end recess `24/12–02/01`)** | 288 | 3,785.4 | **3,418.0** | **+9.70%** |
| **2026 out-of-sample (all days)** | 8,064 | 1,730.7 | **1,696.3** | **+1.98%** |
| **2026 out-of-sample (regional holiday days)** | 576 | 791.7 | **738.2** | **+6.76%** |

---

## 3. Price (`PLD SE D+2`) and Buy/Sell Signal Ablation (2026)

Selection on **2025** froze the conviction threshold at `τ = 12.0 R$/MWh` (a trade triggers only when `|PLD_predicted(T) − Reference| > 12 R$/MWh`, with a physical floor guard blocking Sell signals when the last known price is already at the ANEEL regulatory floor `57.31 R$/MWh`).

### 3.1 Information-Layer Ablation in 2026 (Holiday No-Trade Filter Active)

| 2026 Configuration (`n = 294–311` days) | Spot: Hit % | Spot: `R$/MWh` per trade | Spot: Total (`R$/MWh`) | Spot: Sharpe | Alpha vs Desk Curve: Hit % | Alpha: `R$/MWh` per trade | Alpha: Payoff | Alpha: Sharpe |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **1. Seasonal Rule (weekday curve)** | 66.1% | 20.64 | +3,838.8 | 5.21 | — | — | — | — |
| **2. ML Price + Calendar only** | 69.8% | 23.74 | +4,011.5 | 5.59 | 68.4% | 23.73 | 1.49 | 3.83 |
| **3. ML + D+2 Load, Wind & Solar** | **73.2%** | **23.73** | **+4,247.8** | **6.13** | **65.1%** | **25.57** | **1.95** | **4.45** |
| **4. Full ML (+ Basins: EAR, ENA & Rain)** | 69.5% | 22.07 | +4,127.4 | 5.87 | 63.0% | 19.32 | 1.42 | 3.31 |

### 3.2 What Actually Works vs. Honest Negative Results

1. **The daily pre-ONS edge comes from Load + Wind + Solar weather (`ml_carga_renov`):**
   - On 2026 `PLD` MAE, adding D+2 forecasts for demand, wind, and solar reduced error from `35.38 R$/MWh` (seasonal weekday benchmark) to **`33.55 R$/MWh` (GBM)**, **`31.39 R$/MWh` (Blend, −11.3%)**, and **`30.66 R$/MWh` (Ridge, −13.3%)**; in the turbulent Nov–Dec 2026 window, GBM MAE dropped from `59.67` to **`47.95 R$/MWh` (−19.6%)**.
   - Trading against the seasonal desk benchmark (where standard Monday jumps and Saturday drops are already priced in, yielding an even split of `63 Buys` and `63 Sells`), `mais_carga_renovaveis` lifted cumulative P&L from `+2,705` to **`+3,221.2 R$/MWh`**, Payoff Ratio from `1.49` to **`1.95`**, and annualized Sharpe from `3.83` to **`4.45`**.
2. **Why adding raw basin levels (`ml_completo_gbm`) helped in 2025 but underperformed in 2026:**
   - In **2025 (dry year, `ENA = 77.6% MLT`)**, the full model with basin features won (`37.73` vs `38.47 R$/MWh`) and was therefore auto-selected for 2026.
   - In **2026 (wetter year, `ENA = 112.5% MLT`)**, the hydrological regime shift caused a tree trained only on `2024–2025` to under-predict price levels (`bias = −21.58 R$/MWh`), giving back `1.55 R$/MWh` MAE vs `ml_carga_renov_gbm`. Physically, DESSEM daily `CMO` reacts within 24–48 h to **net load**, whereas basin rain shifts water value (`FCF`) on **weekly PMO/DECOMP** revisions and requires multi-cycle (dry + wet) training history.
3. **Pure mid-week days (`Tue–Thu`) vs. weekly transitions:**
   - Isolating `Tuesday–Thursday` only (removing weekend/Monday transitions), the seasonal benchmark loses money (`41.4%` hit rate, `−326.1 R$/MWh`). Load + Renewables lifted accuracy by **`+11.2 pp` (`52.6%`, `−46.1 R$/MWh`)**, showing that daily mid-week `CMO` noise remains near break-even at D+2: practical P&L comes from sizing **Monday, Friday, and weekend ramps** ahead of ONS when cold fronts, heat waves, or NE wind shifts hit.

---

## 4. Comparison of the 4 Holiday Strategies (2026)

| 2026 Strategy | Desk Alpha: Trades | Alpha: Hit % | Alpha: Max DD (`R$/MWh`) | Spot: Trades | Spot: Hit % | Spot: Total (`R$/MWh`) |
|---|---:|---:|---:|---:|---:|---:|
| **1. Base ML, no filter** | 138 | 64.5% | 325.2 | 201 | 70.6% | +4,906.6 |
| **2. Regional Holiday ML, no filter** | 140 | **65.0%** | 334.9 | 200 | 70.5% | +4,756.1 |
| **3. Base ML + No-Trade Filter** | 126 | 61.9% | 325.2 | 189 | 69.8% | +4,244.6 |
| **4. Both (Regional ML + No-Trade Filter)** | 127 | 63.0% | **307.3** | 187 | 69.5% | +4,127.4 |

- **Operational takeaway:** in raw spot returns (`PLD_T − PLD_{T−1}`), blocking the holiday *itself* forgoes predictable holiday shorts (on `15/11` and `20/11`, `PLD` dropped from `311.4` and `241.4` to `57.3 R$/MWh`), whereas against an **OTC desk benchmark (Alpha)** — which already prices the holiday load drop — combining **regional holidays in ML + the No-Trade filter** achieved the lowest max drawdown (**`307.3 R$/MWh`**) and blocked the post-holiday Monday rebound on `16/11` (`57.3 → 290.6 R$/MWh`), where D+2 lag features fail.

---

## 5. Live Operational Signal (`Target: Saturday, 2026-12-05`)

Executed with strict pre-ONS cutoff (`decision = 2026-12-03`):
- **Last published price (`04/12`):** `PLD = 57.72 R$/MWh` (`CMO = 14.68 R$/MWh`, near the `57.31` floor).
- **Predicted fundamentals (`05/12`):** SIN Net Load = `52.91 GW` (`−10.03 GW` shock), NE wind shock = `+4.01 GW`, `EAR SIN = 59.12%`, `ENA = 109.1% MLT`, basin forecast rain rising from `6.2` to **`10.87 mm/day`** (`T+1..T+2`).
- **D+2 Forecast (`05/12`):** **`57.31 R$/MWh` (ANEEL floor)** → **Signal: `NEUTRO (IN BAND / FLOOR)`**.
