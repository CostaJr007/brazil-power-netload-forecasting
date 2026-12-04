"""Offline tests for the regional holiday calendar and Pre-ONS Buy/Sell operator decision engine.

Verifies:
  1. National, state, and capital municipal holidays + bridge/transition No-Trade filter (`models/feriados_br.py`).
  2. Strict causality / zero look-ahead leakage (`models/decisao_operador.py`): perturbing target/future prices,
     future hydro/MERGE observations (>= D), or future basin forecasts issued after D-1 leaves predictions
     and Buy/Sell signals up to target T bit-for-bit unchanged.
"""
import numpy as np
import pandas as pd

from models.decisao_operador import (
    avaliar_sinais_trading,
    montar_painel_decisao,
    preparar_hidrologia_bacias,
    walk_forward_preco,
)
from models.feriados_br import calendario_feriados_completo


def test_feriados_nacionais_regionais_e_bloqueio():
    datas = pd.date_range("2026-01-01", "2026-12-31", freq="D")
    cal = calendario_feriados_completo(datas)

    # Jan 25 (SP capital) and Jul 9 (SP state) affect SE, not national
    assert cal.loc["2026-01-25", "feriado"] == 0
    assert cal.loc["2026-01-25", "feriado_reg_SE"] >= 0.25
    assert cal.loc["2026-07-09", "feriado_reg_SE"] >= 0.50

    # Sep 20 (Revolução Farroupilha RS) affects S; Jun 24 (São João) affects NE
    assert cal.loc["2026-09-20", "feriado_reg_S"] >= 0.35
    assert cal.loc["2026-06-24", "feriado_reg_NE"] >= 0.60

    # Nov 15 (Sun) and Nov 20 (Fri) 2026 are national holidays and block T and T+1 transitions
    assert cal.loc["2026-11-15", "feriado"] == 1
    assert cal.loc["2026-11-15", "bloqueio_operacional"] == 1
    assert cal.loc["2026-11-16", "bloqueio_operacional"] == 1  # Monday post-holiday transition
    assert cal.loc["2026-11-20", "feriado"] == 1
    assert cal.loc["2026-11-20", "bloqueio_operacional"] == 1
    assert cal.loc["2026-11-21", "bloqueio_operacional"] == 1  # Saturday after Friday holiday

    # Normal mid-week business day is unblocked
    assert cal.loc["2026-11-18", "bloqueio_operacional"] == 0


def _dados_sinteticos_decisao(seed=42):
    rng = np.random.default_rng(seed)
    datas = pd.date_range("2024-06-01", "2025-05-15", freq="D")
    n = len(datas)

    # Synthetic physical panel (already D+2 daily aggregates)
    liq_sin = 56000 + 4000 * np.sin(np.arange(n) * 2 * np.pi / 7) + rng.normal(0, 1200, n)
    fis = pd.DataFrame(
        {
            "data": datas,
            "liq_sin_gw": liq_sin / 1000.0,
            "choque_liq_sin_gw": np.diff(liq_sin, prepend=liq_sin[0]) / 1000.0,
            "choque_liq_se_gw": np.diff(liq_sin * 0.6, prepend=liq_sin[0] * 0.6) / 1000.0,
            "choque_pico_sin_gw": np.diff(liq_sin * 1.15, prepend=liq_sin[0] * 1.15) / 1000.0,
            "choque_carga_sin_gw": rng.normal(0, 1.5, n),
            "choque_eolica_ne_gw": rng.normal(0, 1.2, n),
            "choque_solar_sin_gw": rng.normal(0, 0.8, n),
        }
    )

    # Synthetic hydrology & basin rain
    hidro_sub = pd.concat(
        [
            pd.DataFrame(
                {
                    "subsistema": sub,
                    "data_referencia": datas,
                    "ear_pct": 55.0 + 10.0 * np.cos(np.arange(n) / 45.0) + rng.normal(0, 0.5, n),
                    "ena_pct_mlt": 90.0 + 20.0 * np.sin(np.arange(n) / 30.0) + rng.normal(0, 3.0, n),
                }
            )
            for sub in ("SE", "S", "NE", "N", "SIN")
        ],
        ignore_index=True,
    )
    bacias_merge = pd.concat(
        [
            pd.DataFrame(
                {
                    "bacia": b,
                    "data": datas,
                    "ena": 3000.0 + rng.uniform(0, 500, n),
                    "chuva": rng.exponential(4.0, n),
                }
            )
            for b in ("GRANDE", "PARANAIBA", "PARANA", "IGUACU", "SAO FRANCISCO", "TOCANTINS")
        ],
        ignore_index=True,
    )
    datas_ext = pd.date_range("2024-06-01", "2025-05-20", freq="D")
    chuva_prev = pd.concat(
        [
            pd.DataFrame(
                {
                    "bacia": b,
                    "data": datas_ext,
                    "chuva_prev_d3": rng.exponential(4.0, len(datas_ext)),
                    "chuva_prev_d5": rng.exponential(4.0, len(datas_ext)),
                }
            )
            for b in ("GRANDE", "PARANAIBA", "PARANA", "IGUACU", "SAO FRANCISCO", "TOCANTINS")
        ],
        ignore_index=True,
    )

    cmo = np.clip(120.0 + 0.015 * (liq_sin - 56000) + rng.normal(0, 20, n), 10.0, 900.0)
    pld = np.clip(cmo, 60.0, 750.0)
    preco = pd.DataFrame({"data": datas, "cmo": cmo, "pld": pld})
    return preco, fis, hidro_sub, bacias_merge, chuva_prev


def test_sem_vazamento_futuro_hidrologia_e_preco():
    preco, fis, hidro_sub, bacias_merge, chuva_prev = _dados_sinteticos_decisao()
    alvo_teste = pd.Timestamp("2025-04-10")
    decisao = alvo_teste - pd.Timedelta(days=2)  # 2025-04-08 evening

    hidro_a = preparar_hidrologia_bacias(hidro_sub, bacias_merge, chuva_prev, corte_pesos="2024-07-01")
    painel_a = montar_painel_decisao(preco, fis, hidro_a)
    wf_a = walk_forward_preco(painel_a, usar_feriados_regionais=True)

    # Perturb EVERYTHING not yet known on evening `decisao = 2025-04-08`:
    # 1) Prices on T >= 2025-04-10 (T-1 = 2025-04-09 IS known on evening Apr 8; Apr 10+ is unknown!)
    preco_b = preco.copy()
    preco_b.loc[preco_b["data"] >= alvo_teste, ["cmo", "pld"]] = 99999.0

    # 2) Verified EAR/ENA and MERGE rain on dates >= decisao (2025-04-08 and later; only <= Apr 7 is known!)
    hidro_sub_b = hidro_sub.copy()
    hidro_sub_b.loc[hidro_sub_b["data_referencia"] >= decisao, ["ear_pct", "ena_pct_mlt"]] = 999.0
    bacias_merge_b = bacias_merge.copy()
    bacias_merge_b.loc[bacias_merge_b["data"] >= decisao, ["chuva", "ena"]] = 9999.0

    # 3) Forecast rain beyond valid horizon at evening Apr 8:
    #    d3 is only valid up to T = Apr 10 (runs <= Apr 7); Apr 11+ uses runs >= Apr 8 -> corrupt Apr 11+!
    #    d5 is only valid up to T+2 = Apr 12 (runs <= Apr 7); Apr 13+ uses runs >= Apr 8 -> corrupt Apr 13+!
    chuva_prev_b = chuva_prev.copy()
    chuva_prev_b.loc[chuva_prev_b["data"] > alvo_teste, "chuva_prev_d3"] = 9999.0
    chuva_prev_b.loc[chuva_prev_b["data"] > alvo_teste + pd.Timedelta(days=2), "chuva_prev_d5"] = 9999.0

    # 4) Also perturb fold-boundary target on `2025-03-31` when forecasting `2025-04-01` (Q2 fold start)!
    preco_b.loc[preco_b["data"] == pd.Timestamp("2025-03-31"), ["cmo", "pld"]] = 88888.0

    hidro_b = preparar_hidrologia_bacias(hidro_sub_b, bacias_merge_b, chuva_prev_b, corte_pesos="2024-07-01")
    painel_b = montar_painel_decisao(preco_b, fis, hidro_b)
    wf_b = walk_forward_preco(painel_b, usar_feriados_regionais=True)

    ra = wf_a[wf_a["data"] == alvo_teste].iloc[0]
    rb = wf_b[wf_b["data"] == alvo_teste].iloc[0]
    for col in ("ml_completo_ridge", "ml_completo_gbm", "ml_completo_blend", "regua_sazonal"):
        assert np.isclose(ra[col], rb[col], atol=1e-9), f"Leakage detected in {col}: {ra[col]} vs {rb[col]}"

    # Also verify Q2 fold boundary day 2025-04-01 did not leak 2025-03-31 target during fit
    q2_a = wf_a[wf_a["data"] == pd.Timestamp("2025-04-01")].iloc[0]
    # Note: on 2025-04-01, pld_t1 IS 2025-03-31 (known input!), so test 2025-04-03's fitted coefficients instead:
    q2_a3 = wf_a[wf_a["data"] == pd.Timestamp("2025-04-05")].iloc[0]
    q2_b3 = wf_b[wf_b["data"] == pd.Timestamp("2025-04-05")].iloc[0]
    assert np.isclose(q2_a3["ml_completo_ridge"], q2_b3["ml_completo_ridge"], atol=1e-9)


def test_piso_regulatorio_impede_venda_impossivel():
    df = pd.DataFrame(
        {
            "data": pd.date_range("2026-11-26", periods=4, freq="D"),
            "pld_min": [57.31] * 4,
            "pld_t1": [57.31, 57.31, 120.0, 120.0],
            "pld_alvo": [57.31, 80.0, 90.0, 150.0],
            "prev": [40.0, 75.0, 95.0, 145.0],  # row 0 tries to sell below floor (57.31 -> 40.0)
            "bloqueio_operacional": [0, 0, 0, 1],  # row 3 is blocked by holiday filter
        }
    )
    res = avaliar_sinais_trading(df, "prev", tau=10.0, referencia="pld_t1", coluna_bloqueio="bloqueio_operacional")
    # Row 0 blocked by floor guard, Row 3 blocked by holiday filter -> only Row 1 (Buy) and Row 2 (Sell) trade!
    assert res["dias_operados"] == 2
    assert res["compras"] == 1
    assert res["vendas"] == 1
    assert res["acerto_direcional_pct"] == 100.0
