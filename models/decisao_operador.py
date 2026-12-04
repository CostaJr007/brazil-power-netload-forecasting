"""Pre-ONS Buy/Sell operator decision engine (D+2, ~19 hours before ONS publishes DESSEM/CMO).

Equalizes three physical drivers known on decision evening D = T − 2 (after 8 pm Brasília time):
  1. Weather-driven Demand (`Carga`), using capital city temperature forecasts + national/regional holiday calendar;
  2. Weather-driven Wind & Solar (`Eólica`, `Solar`), using capacity-weighted plant weather forecasts;
  3. Hydrological Basins (`EAR %`, `ENA % MLT`, observed polygon-weighted MERGE rain, and archived Open-Meteo
     3-day & 5-day basin precipitation forecasts), plus non-linear scarcity interactions (`Net Load × Empty Storage`).

Predicts unconstrained log-CMO changes for target day T relative to the last published ONS price (T − 1),
clips to ANEEL regulatory floor/cap (`pld_min`, `pld_max_estrutural`), and emits actionable `COMPRA (+1)`,
`VENDA (-1)`, or `NEUTRO (0)` signals, optionally guarded by the operational Holiday/Bridge No-Trade filter.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from models.carga_d1 import CAL, LAGS, TEMP, _gbm, _ridge_por_hora, preparar_d1
from models.feriados_br import PESOS_SIN, calendario_feriados_completo
from models.renovaveis import folds_trimestrais, preparar_fonte
from models.validation import block_bootstrap_diff, train_cutoff

RAIZ = Path(__file__).resolve().parents[1]
CMO_MIN_CLIP = 5.0

BACIAS_SUDESTE_SUL = {
    "GRANDE",
    "PARANAIBA",
    "PARANA",
    "PARANAPANEMA",
    "TIETE",
    "PARAIBA DO SUL",
    "DOCE",
    "JEQUITINHONHA",
    "IGUACU",
    "URUGUAI",
    "JACUI",
    "ITAJAI",
    "CAPIVARI",
}

COLUNAS_PRECO_BASE = [
    "z_lag1",
    "z_lag2",
    "z_sem1",
    "z_sem_m4",
    "log_cmo_t1",
    "folga_piso_cmo",
    "no_piso_t1",
    "feriado",
    "vespera",
    "pos_feriado",
    "ponte",
    "sen",
    "cos",
] + [f"dia_{i}" for i in range(6)]

COLUNAS_FERIADO_EXTRA = ["feriado_reg_SIN", "feriado_reg_SE", "quarta_cinzas", "recesso_fim_ano"]

COLUNAS_FISICO = [
    "liq_sin_gw",
    "choque_liq_sin_gw",
    "choque_liq_se_gw",
    "choque_pico_sin_gw",
    "choque_carga_sin_gw",
    "choque_eolica_ne_gw",
    "choque_solar_sin_gw",
]

COLUNAS_BACIAS = [
    "ear_sin",
    "ear_se",
    "delta_ear_7d",
    "ena_sin_mlt",
    "delta_ena_7d",
    "chuva_merge_7d",
    "chuva_merge_15d",
    "chuva_prev_d0_d2",
    "chuva_prev_t1_t2",
    "chuva_prev_ses_d0_d2",
    "anom_chuva_prev",
    "escassez_sin",
    "choque_escassez",
]


def limites_pld() -> pd.DataFrame:
    dados = json.loads((RAIZ / "configs/pld_limits.json").read_text(encoding="utf-8"))["limits"]
    return pd.DataFrame(dados).set_index("ano")


def _prever_horizonte_puro(balanco, previsoes, temperatura, folds, horizonte: int, operacional: bool = False) -> pd.DataFrame:
    """Pure weather + balance forecast (no DESSEM dependency) for horizon h (gap = h + 1).

    Computes BOTH baseline calendar load (`carga_base`) and regional-holiday-aware load (`carga_reg`),
    plus `eolica` (`gbm`) and `solar` (`media_ridge_gbm`).
    """
    gap = horizonte + 1
    col_temp = "temp_prev_48h" if "temp_prev_48h" in temperatura.columns else "temp_prev"
    datas_unicas = pd.DatetimeIndex(balanco["instante"].dt.normalize().unique())
    cal_full = calendario_feriados_completo(datas_unicas)

    saidas = []
    for subsistema, bal in balanco.groupby("subsistema"):
        bal = bal.set_index("instante").sort_index()
        # 1. Wind and Solar
        pecas_ren = {"eolica": ("eolica", ["eolica"]), "solar": ("solar", ["solar", "cidade"])}
        for peca, (coluna, grupos) in pecas_ren.items():
            prev = pd.DataFrame(index=pd.DatetimeIndex([]))
            for grupo in grupos:
                rec = previsoes.get((subsistema, grupo))
                if rec is not None:
                    prev = prev.join(rec.add_prefix(f"{grupo}_"), how="outer")
            if peca == "eolica":
                prev = prev[[c for c in prev.columns if "vento100" in c]]
            else:
                prev = prev[[c for c in prev.columns if ("radiacao" in c or "nuvens" in c)]]
            x = preparar_fonte(bal[coluna], prev, gap=gap)
            cols_prev = [f"{c}{s}" for c in prev.columns if prev[c].notna().mean() > 0.4 for s in ("", "_a", "_a2")]
            for inicio, fim in folds:
                treino = x[(x.index < train_cutoff(inicio, gap)) & x["alvo"].notna()]
                eh_noite = x["nivel"].fillna(0) <= 1.0
                periodo = (x.index >= inicio) & (x.index < fim) & (x["persistencia"].notna() | eh_noite)
                teste = x[periodo if operacional else (periodo & (x["y"].notna() | eh_noite))].copy()
                if teste.empty or len(treino) < 500:
                    continue
                n = teste["nivel"].fillna(0).to_numpy()
                teste[["r2", "r7", "tend"]] = teste[["r2", "r7", "tend"]].fillna(0.0)

                def voltar(razao):
                    return np.where(n > 1.0, np.clip(razao, 0, None) * n, 0.0)

                cols_r = ["r2", "r7", "tend"] + cols_prev
                r_pred = voltar(_ridge_por_hora(treino, teste, cols_r, "alvo"))
                cols_g = cols_r + ["hora"]
                g_pred = voltar(_gbm(treino, teste, cols_g, "alvo")) if len(treino) >= 2000 else r_pred
                escolhido = g_pred if peca == "eolica" else 0.5 * (r_pred + g_pred)
                out = pd.DataFrame(
                    {
                        "data": teste.index,
                        "hora": teste["hora"].to_numpy(),
                        "subsistema": subsistema,
                        "peca": peca,
                        "real": teste["y"].to_numpy(),
                        "prev_base": escolhido,
                        "prev_reg": escolhido,
                    }
                )
                saidas.append(out)

        # 2. Load (baseline calendar vs regional-holiday calendar)
        sub_temp_key = "SECO" if subsistema == "SE" else subsistema
        temp = (
            temperatura[temperatura["subsistema"] == sub_temp_key]
            .groupby("instante")[[col_temp, "temp_analise"]]
            .mean()
            .rename(columns={col_temp: "temp_prev"})
        )
        x = preparar_d1(bal[["carga"]].assign(programada=np.nan), temp, gap=gap)
        extra_cols = [f"feriado_reg_{subsistema}", "quarta_cinzas", "recesso_fim_ano"]
        x = x.join(cal_full[extra_cols], on="data")

        cols_base = LAGS + CAL + TEMP
        cols_reg = LAGS + CAL + extra_cols + TEMP
        for inicio, fim in folds:
            treino = x[(x.index < train_cutoff(inicio, gap)) & x["alvo_nivel"].notna()]
            exigidas = ["nivel"] + cols_reg if operacional else ["carga", "nivel"] + cols_reg
            teste = x[(x.index >= inicio) & (x.index < fim) & x[exigidas].notna().all(axis=1)].copy()
            if teste.empty or len(treino) < 500:
                continue
            n = teste["nivel"].to_numpy()
            rb = n * np.exp(_ridge_por_hora(treino, teste, cols_base, "alvo_nivel"))
            gb = n * np.exp(_gbm(treino, teste, cols_base + ["hora"], "alvo_nivel"))
            rr = n * np.exp(_ridge_por_hora(treino, teste, cols_reg, "alvo_nivel"))
            gr = n * np.exp(_gbm(treino, teste, cols_reg + ["hora"], "alvo_nivel"))
            saidas.append(
                pd.DataFrame(
                    {
                        "data": teste.index,
                        "hora": teste["hora"].to_numpy(),
                        "subsistema": subsistema,
                        "peca": "carga",
                        "real": teste["carga"].to_numpy(),
                        "prev_base": 0.5 * (rb + gb),
                        "prev_reg": 0.5 * (rr + gr),
                    }
                )
            )
    return pd.concat(saidas, ignore_index=True)


def _agregar_fisico_diario(pecas_horarias: pd.DataFrame, col_valor: str) -> pd.DataFrame:
    """Aggregates hourly subsystem × component predictions to daily mean & peak net-load features."""
    piv = pecas_horarias.pivot_table(
        index=["data", "hora", "subsistema"], columns="peca", values=col_valor, dropna=False
    ).reset_index()
    for c in ("carga", "eolica", "solar"):
        if c not in piv.columns:
            piv[c] = np.nan
    piv["liquida"] = piv["carga"] - piv["eolica"] - piv["solar"]

    # Subsystems with >= 20 valid hours (prevents 1 masked frozen/night hour from dropping a whole day)
    validos = piv.dropna(subset=["liquida"])
    contagem = validos.groupby(["data", "subsistema"])["hora"].transform("size")
    comp = validos[contagem >= 20]
    medias = comp.groupby(["data", "subsistema"])[["carga", "eolica", "solar", "liquida"]].mean()
    picos = (
        comp[comp["hora"].between(18, 21)]
        .groupby(["data", "subsistema"])["liquida"]
        .mean()
        .rename("pico_liquida")
    )
    sub_d = medias.join(picos).unstack("subsistema")
    sub_d.columns = [f"{metric}_{sub.lower()}" for metric, sub in sub_d.columns]
    need_4 = [f"liquida_{s}" for s in ("se", "s", "ne", "n")]
    sub_d = sub_d.dropna(subset=need_4).copy()
    for metric in ("carga", "eolica", "solar", "liquida", "pico_liquida"):
        sub_d[f"{metric}_sin"] = sum(sub_d[f"{metric}_{s}"] for s in ("se", "s", "ne", "n"))
    return sub_d.reset_index()


def prever_camada_fisica(
    balanco: pd.DataFrame,
    prev_ren_d2: dict,
    prev_ren_d3: dict,
    temp_d2: pd.DataFrame,
    temp_d3: pd.DataFrame,
    inicio_ano: int = 2024,
    inicio_mes: int = 7,
    operacional: bool = False,
) -> tuple[pd.DataFrame, dict]:
    """Generates strictly causal physical forecasts from evening D = T − 2:
      - target T forecast at h=2 (gap=3, weather d3);
      - reference T−1 forecast at h=1 (gap=2, weather d2) using the SAME < D balance cutoff!
    Also returns an evaluation summary comparing baseline vs regional-holiday D+2 load MAE.
    """
    ultimo = balanco["instante"].max().normalize()
    folds_t = [
        (ini, fim)
        for ini, fim in folds_trimestrais(inicio_ano, ultimo)
        if fim > pd.Timestamp(inicio_ano, inicio_mes, 1)
    ]
    folds_t = [(max(ini, pd.Timestamp(inicio_ano, inicio_mes, 1)), fim) for ini, fim in folds_t]
    # For T-1 evaluated from evening D = T-2, fold boundaries shift back 1 day so train_cutoff(ini-1, gap=2) == train_cutoff(ini, gap=3) == ini-2!
    folds_t1 = [(ini - pd.Timedelta(days=1), fim - pd.Timedelta(days=1)) for ini, fim in folds_t]

    pecas_t = _prever_horizonte_puro(balanco, prev_ren_d3, temp_d3, folds_t, horizonte=2, operacional=operacional)
    pecas_t1 = _prever_horizonte_puro(balanco, prev_ren_d2, temp_d2, folds_t1, horizonte=1, operacional=operacional)

    # Evaluate regional holiday impact on D+2 hourly load
    carga_h = pecas_t[pecas_t["peca"] == "carga"].dropna(subset=["real", "prev_base", "prev_reg"]).copy()
    cal_eval = calendario_feriados_completo(carga_h["data"].unique())
    carga_h = carga_h.merge(
        cal_eval[["feriado", "feriado_reg_SE", "feriado_reg_S", "feriado_reg_NE", "feriado_reg_N", "recesso_fim_ano"]],
        left_on="data",
        right_index=True,
        how="left",
    )
    carga_h["tem_feriado_reg"] = 0.0
    for s in ("SE", "S", "NE", "N"):
        m_s = carga_h["subsistema"] == s
        carga_h.loc[m_s, "tem_feriado_reg"] = carga_h.loc[m_s, f"feriado_reg_{s}"]

    avaliacao_feriados_carga = {}
    for nome_corte, mask in [
        ("2025_2026_todos", carga_h["data"] >= "2025-01-01"),
        ("2025_2026_dias_feriado_regional", (carga_h["data"] >= "2025-01-01") & (carga_h["tem_feriado_reg"] > 0)),
        ("2025_2026_recesso_fim_ano", (carga_h["data"] >= "2025-01-01") & (carga_h["recesso_fim_ano"] == 1)),
        ("2026_validacao_todos", carga_h["data"] >= "2026-01-01"),
        ("2026_dias_feriado_regional", (carga_h["data"] >= "2026-01-01") & (carga_h["tem_feriado_reg"] > 0)),
    ]:
        sub = carga_h[mask]
        if len(sub):
            sin_s = sub.groupby(["data", "hora"]).filter(lambda g: len(g) == 4).groupby(["data", "hora"])[["real", "prev_base", "prev_reg"]].sum()
            ref = sin_s if len(sin_s) else sub
            mae_b = float((ref["prev_base"] - ref["real"]).abs().mean())
            mae_r = float((ref["prev_reg"] - ref["real"]).abs().mean())
            avaliacao_feriados_carga[nome_corte] = {
                "n_horas": int(len(ref)),
                "mae_base_mw": round(mae_b, 1),
                "mae_com_feriado_regional_mw": round(mae_r, 1),
                "ganho_pct": round(100 * (1 - mae_r / mae_b), 2) if mae_b > 0 else 0.0,
            }

    paineis = {}
    for variante, col in (("base", "prev_base"), ("reg", "prev_reg")):
        d_t = _agregar_fisico_diario(pecas_t, col)
        d_t1 = _agregar_fisico_diario(pecas_t1, col)
        # Shift d_t1's date forward by +1 day so row at date T holds the T-1 prediction made on evening T-2!
        d_t1_aligned = d_t1.copy()
        d_t1_aligned["data"] = d_t1_aligned["data"] + pd.Timedelta(days=1)
        m = d_t.merge(d_t1_aligned, on="data", suffixes=("", "_t1"), how="inner")
        m["liq_sin_gw"] = m["liquida_sin"] / 1000.0
        m["choque_liq_sin_gw"] = (m["liquida_sin"] - m["liquida_sin_t1"]) / 1000.0
        m["choque_liq_se_gw"] = (m["liquida_se"] - m["liquida_se_t1"]) / 1000.0
        m["choque_pico_sin_gw"] = (m["pico_liquida_sin"] - m["pico_liquida_sin_t1"]) / 1000.0
        m["choque_carga_sin_gw"] = (m["carga_sin"] - m["carga_sin_t1"]) / 1000.0
        m["choque_eolica_ne_gw"] = (m["eolica_ne"] - m["eolica_ne_t1"]) / 1000.0
        m["choque_solar_sin_gw"] = (m["solar_sin"] - m["solar_sin_t1"]) / 1000.0
        paineis[variante] = m

    return paineis, avaliacao_feriados_carga


def preparar_hidrologia_bacias(
    hidro_sub: pd.DataFrame,
    bacias_merge: pd.DataFrame,
    chuva_prev_bacias: pd.DataFrame,
    corte_pesos: str = "2024-07-01",
) -> pd.DataFrame:
    """Builds strictly causal basin & hydrology features indexed by target date T (decision at D = T − 2).

    - Verified EAR, ENA and MERGE rain use only dates <= T − 3 (D − 1).
    - Forecast rain `chuva_prev_d3` up to T uses runs issued <= T − 3 (D − 1).
    - Forecast rain `chuva_prev_d5` at T+1, T+2 uses runs issued at T − 4, T − 3 (<= D − 1).
    """
    h = hidro_sub.copy()
    h["data"] = pd.to_datetime(h["data_referencia"]).dt.normalize()
    ear_p = h.pivot_table(index="data", columns="subsistema", values="ear_pct").asfreq("D")
    ena_p = h.pivot_table(index="data", columns="subsistema", values="ena_pct_mlt").asfreq("D")

    # ENA weights per basin strictly from pre-cutoff history
    bm = bacias_merge.copy()
    bm["data"] = pd.to_datetime(bm["data"]).dt.normalize()
    treino_b = bm[bm["data"] < pd.Timestamp(corte_pesos)]
    pesos_ena = treino_b.groupby("bacia")["ena"].mean().clip(lower=1.0)
    pesos_norm = pesos_ena / pesos_ena.sum()
    pesos_ses = pesos_ena[pesos_ena.index.isin(BACIAS_SUDESTE_SUL)]
    pesos_ses = pesos_ses / pesos_ses.sum()

    # Observed MERGE weighted rain
    piv_m = bm.pivot_table(index="data", columns="bacia", values="chuva").asfreq("D")
    cols_m = [c for c in pesos_norm.index if c in piv_m.columns]
    w_m = pesos_norm.loc[cols_m] / pesos_norm.loc[cols_m].sum()
    chuva_obs_sin = (piv_m[cols_m].mul(w_m, axis=1)).sum(axis=1, min_count=5)

    # Forecast Open-Meteo weighted rain
    cp = chuva_prev_bacias.copy()
    cp["data"] = pd.to_datetime(cp["data"]).dt.normalize()
    piv_d3 = cp.pivot_table(index="data", columns="bacia", values="chuva_prev_d3").asfreq("D")
    piv_d5 = cp.pivot_table(index="data", columns="bacia", values="chuva_prev_d5").asfreq("D")
    cols_p = [c for c in pesos_norm.index if c in piv_d3.columns]
    w_p = pesos_norm.loc[cols_p] / pesos_norm.loc[cols_p].sum()
    d3_sin = piv_d3[cols_p].mul(w_p, axis=1).sum(axis=1, min_count=5)
    d5_sin = piv_d5[cols_p].mul(w_p, axis=1).sum(axis=1, min_count=5)

    cols_ses = [c for c in pesos_ses.index if c in piv_d3.columns]
    w_ses = pesos_ses.loc[cols_ses] / pesos_ses.loc[cols_ses].sum()
    d3_ses = piv_d3[cols_ses].mul(w_ses, axis=1).sum(axis=1, min_count=3)

    idx = pd.date_range(
        min(ear_p.index.min(), d3_sin.index.min()),
        max(ear_p.index.max(), d3_sin.index.max()) + pd.Timedelta(days=5),
        freq="D",
    )
    ear_p = ear_p.reindex(idx)
    ena_p = ena_p.reindex(idx)
    chuva_obs_sin = chuva_obs_sin.reindex(idx)
    d3_sin = d3_sin.reindex(idx)
    d5_sin = d5_sin.reindex(idx)
    d3_ses = d3_ses.reindex(idx)

    # Strict lag = 3 days from T (i.e. D - 1 when D = T - 2) for all observed hydrology & MERGE!
    ear_sin_k = ear_p["SIN"].shift(3)
    ear_se_k = ear_p["SE"].shift(3)
    ena_sin_k = ena_p["SIN"].shift(3)
    merge_7d = chuva_obs_sin.shift(3).rolling(7, min_periods=4).mean()
    merge_15d = chuva_obs_sin.shift(3).rolling(15, min_periods=8).mean()

    # Forecast rain strictly from runs issued <= T - 3 (D - 1):
    # d3 at [T-2, T-1, T] -> runs from [T-5, T-4, T-3] <= D - 1
    prev_d0_d2 = d3_sin.rolling(3, min_periods=2).mean()
    prev_ses_d0_d2 = d3_ses.rolling(3, min_periods=2).mean()
    # d5 at [T+1, T+2] -> runs from [T-4, T-3] <= D - 1
    prev_t1_t2 = 0.5 * (d5_sin.shift(-1) + d5_sin.shift(-2))
    media_30d_prev = d3_sin.shift(1).rolling(30, min_periods=15).mean()

    out = pd.DataFrame(
        {
            "data": idx,
            "ear_sin": ear_sin_k.to_numpy(),
            "ear_se": ear_se_k.to_numpy(),
            "delta_ear_7d": (ear_sin_k - ear_p["SIN"].shift(10)).to_numpy(),
            "ena_sin_mlt": ena_sin_k.to_numpy(),
            "delta_ena_7d": (ena_sin_k - ena_p["SIN"].shift(10)).to_numpy(),
            "chuva_merge_7d": merge_7d.to_numpy(),
            "chuva_merge_15d": merge_15d.to_numpy(),
            "chuva_prev_d0_d2": prev_d0_d2.to_numpy(),
            "chuva_prev_t1_t2": prev_t1_t2.to_numpy(),
            "chuva_prev_ses_d0_d2": prev_ses_d0_d2.to_numpy(),
            "anom_chuva_prev": (prev_d0_d2 - media_30d_prev).to_numpy(),
        }
    )
    return out


def montar_painel_decisao(
    painel_preco_se: pd.DataFrame,
    fisico_diario: pd.DataFrame,
    hidro_bacias: pd.DataFrame,
) -> pd.DataFrame:
    """Joins SE price/CMO series with physical D+2 forecasts, basin hydrology/rain, and calendar."""
    lim = limites_pld()
    p = painel_preco_se.copy()
    p["data"] = pd.to_datetime(p["data"]).dt.normalize()
    p = p.set_index("data").sort_index().asfreq("D")
    anos = p.index.year
    p["pld_min"] = lim.reindex(anos)["pld_min"].to_numpy()
    p["pld_max_estrutural"] = lim.reindex(anos)["pld_max_estrutural"].to_numpy()

    cmo_clip = p["cmo"].clip(lower=CMO_MIN_CLIP)
    log_cmo = np.log(cmo_clip)
    z = log_cmo - log_cmo.shift(1)  # z_T = log(CMO_T) - log(CMO_{T-1})

    # Known at evening D = T - 2: CMO and PLD up to T - 1!
    p["pld_alvo"] = p["pld"]
    p["cmo_alvo"] = p["cmo"]
    p["pld_t1"] = p["pld"].shift(1)
    p["cmo_t1"] = p["cmo"].shift(1)
    p["log_cmo_t1"] = log_cmo.shift(1)
    p["z_alvo"] = z
    p["z_lag1"] = z.shift(1)  # uses T-1 and T-2 (both known at D = T-2!)
    p["z_lag2"] = z.shift(2)  # uses T-2 and T-3
    p["z_sem1"] = z.shift(7)  # same weekday transition 1 week ago

    # Seasonal weekday benchmark: trailing 8-week mean of z on the same weekday (strictly <= T-7)
    z_sem_m4 = pd.Series(np.nan, index=p.index)
    z_sem_m8 = pd.Series(np.nan, index=p.index)
    for _, grp in z.groupby(p.index.day_of_week):
        s7 = grp.asfreq("7D")
        z_sem_m4.loc[grp.index] = s7.shift(1).rolling(4, min_periods=2).mean().reindex(grp.index)
        z_sem_m8.loc[grp.index] = s7.shift(1).rolling(8, min_periods=3).median().reindex(grp.index)
    p["z_sem_m4"] = z_sem_m4
    cmo_saz = np.maximum(p["cmo_t1"], CMO_MIN_CLIP) * np.exp(z_sem_m8.fillna(0.0))
    p["regua_sazonal"] = np.clip(cmo_saz, p["pld_min"], p["pld_max_estrutural"])
    p["persistencia"] = p["pld_t1"]

    p["folga_piso_cmo"] = p["cmo_t1"] - p["pld_min"]
    p["no_piso_t1"] = (p["pld_t1"] <= p["pld_min"] + 0.5).astype(int)

    cal = calendario_feriados_completo(p.index)
    for i in range(6):
        cal[f"dia_{i}"] = (cal["dia_semana"] == i).astype(int)

    base = (
        p.reset_index()
        .merge(cal.reset_index().rename(columns={"index": "data"}), on="data", how="left")
        .merge(fisico_diario, on="data", how="inner")
        .merge(hidro_bacias, on="data", how="left")
    )
    base["escassez_sin"] = base["liq_sin_gw"] * (1.0 - base["ear_sin"] / 100.0)
    base["choque_escassez"] = base["choque_liq_sin_gw"] * (1.0 - base["ear_sin"] / 100.0)
    return base.sort_values("data", ignore_index=True)


def _ajustar_prever_preco(treino: pd.DataFrame, teste: pd.DataFrame, colunas: list[str]) -> dict[str, np.ndarray]:
    ok = treino[colunas + ["z_alvo"]].notna().all(axis=1)
    tr = treino.loc[ok]
    ok_te = teste[colunas].notna().all(axis=1).to_numpy()
    n_te = len(teste)
    out_r = np.full(n_te, np.nan)
    out_g = np.full(n_te, np.nan)
    if len(tr) >= 90 and ok_te.any():
        mod_r = make_pipeline(StandardScaler(), Ridge(alpha=30.0)).fit(tr[colunas], tr["z_alvo"])
        out_r[ok_te] = mod_r.predict(teste.loc[ok_te, colunas])
        mod_g = HistGradientBoostingRegressor(
            max_iter=160,
            learning_rate=0.04,
            max_leaf_nodes=12,
            min_samples_leaf=22,
            l2_regularization=3.0,
            random_state=0,
        ).fit(tr[colunas], tr["z_alvo"])
        out_g[ok_te] = mod_g.predict(teste.loc[ok_te, colunas])

    def para_pld(z_hat):
        cmo_hat = np.maximum(teste["cmo_t1"].to_numpy(), CMO_MIN_CLIP) * np.exp(z_hat)
        return np.clip(cmo_hat, teste["pld_min"].to_numpy(), teste["pld_max_estrutural"].to_numpy())

    pld_r = para_pld(out_r)
    pld_g = para_pld(out_g)
    pld_m = para_pld(0.5 * (out_r + out_g))
    return {"ridge": pld_r, "gbm": pld_g, "blend": pld_m}


def walk_forward_preco(painel: pd.DataFrame, usar_feriados_regionais: bool = True, operacional: bool = False) -> pd.DataFrame:
    """Quarterly walk-forward from 2025-01-01 onwards (first fold trained on 2024-07..2024-12).

    Strict training cutoff: target date `data < inicio - 1 day` (`<= inicio - 2`), so on evening `inicio - 2`
    every training target was already published!
    """
    extra = COLUNAS_FERIADO_EXTRA if usar_feriados_regionais else []
    conjuntos = {
        "ml_preco_cal": COLUNAS_PRECO_BASE + extra,
        "ml_carga_renov": COLUNAS_PRECO_BASE + extra + COLUNAS_FISICO,
        "ml_completo": COLUNAS_PRECO_BASE + extra + COLUNAS_FISICO + COLUNAS_BACIAS,
    }
    ultimo = painel["data"].max()
    folds = folds_trimestrais(2025, ultimo)
    partes = []
    for inicio, fim in folds:
        # Target T in training must be <= inicio - 2 (already published by afternoon of inicio - 3 / evening inicio - 2)
        corte_treino = inicio - pd.Timedelta(days=1)
        treino = painel[painel["data"] < corte_treino]
        cond_te = (painel["data"] >= inicio) & (painel["data"] < fim)
        if not operacional:
            cond_te &= painel["pld_alvo"].notna()
        teste = painel[cond_te].copy()
        if teste.empty or len(treino) < 90:
            continue
        for nome_conj, cols in conjuntos.items():
            preds = _ajustar_prever_preco(treino, teste, cols)
            for familia, valores in preds.items():
                teste[f"{nome_conj}_{familia}"] = valores
        partes.append(teste)
    return pd.concat(partes, ignore_index=True)


def avaliar_sinais_trading(
    df: pd.DataFrame,
    col_prev: str,
    tau: float,
    referencia: str = "pld_t1",
    coluna_bloqueio: str | None = None,
) -> dict:
    """Evaluates Buy (+1) / Sell (-1) / Neutral (0) operator signals on out-of-sample rows.

    - `referencia='pld_t1'`: raw pre-ONS spot spread (`PLD_T - PLD_{T-1}`).
    - `referencia='regua_sazonal'`: alpha spread over the weekday-adjusted desk benchmark (`PLD_T - Regua_T`).
    """
    sub = df.dropna(subset=[col_prev, "pld_alvo", referencia]).copy()
    esperado = sub[col_prev] - sub[referencia]
    realizado = sub["pld_alvo"] - sub[referencia]

    sinal = np.where(esperado > tau, 1, np.where(esperado < -tau, -1, 0))
    # Physical floor guard: never short when reference is already pinned at regulatory floor
    no_piso_ref = sub[referencia] <= sub["pld_min"] + 0.25
    sinal = np.where((sinal == -1) & no_piso_ref, 0, sinal)

    if coluna_bloqueio is not None and coluna_bloqueio in sub.columns:
        sinal = np.where(sub[coluna_bloqueio].to_numpy() == 1, 0, sinal)

    pnl = sinal * realizado.to_numpy()
    ativos = sinal != 0
    n_total = len(sub)
    n_trades = int(ativos.sum())
    if n_trades == 0:
        return {
            "dias_totais": n_total,
            "dias_operados": 0,
            "pct_dias_operados": 0.0,
            "compras": 0,
            "vendas": 0,
            "acerto_direcional_pct": None,
            "ganho_medio_por_trade_rs_mwh": 0.0,
            "ganho_acumulado_rs_mwh": 0.0,
            "payoff_ratio": None,
            "sharpe_anualizado": 0.0,
            "max_drawdown_rs_mwh": 0.0,
        }

    pnl_ativos = pnl[ativos]
    real_ativos = realizado.to_numpy()[ativos]
    sinal_ativos = sinal[ativos]
    # Strict directional hit: pnl > 0 (a flat 0 move when taking a directional bet counts as non-win)
    acertos = pnl_ativos > 0
    ganhos = pnl_ativos[pnl_ativos > 0]
    perdas = -pnl_ativos[pnl_ativos < 0]
    payoff = float(ganhos.mean() / perdas.mean()) if len(ganhos) and len(perdas) else None

    std_all = float(np.std(pnl, ddof=1))
    sharpe = float((np.mean(pnl) / std_all) * np.sqrt(365.0)) if std_all > 1e-9 else 0.0
    acum = np.cumsum(pnl)
    dd = float(np.max(np.maximum.accumulate(np.insert(acum, 0, 0.0)) - np.insert(acum, 0, 0.0)))

    return {
        "dias_totais": n_total,
        "dias_operados": n_trades,
        "pct_dias_operados": round(100.0 * n_trades / n_total, 1),
        "compras": int((sinal_ativos == 1).sum()),
        "vendas": int((sinal_ativos == -1).sum()),
        "acerto_direcional_pct": round(100.0 * float(acertos.mean()), 1),
        "ganho_medio_por_trade_rs_mwh": round(float(pnl_ativos.mean()), 2),
        "ganho_acumulado_rs_mwh": round(float(pnl.sum()), 1),
        "payoff_ratio": round(payoff, 2) if payoff is not None else None,
        "sharpe_anualizado": round(sharpe, 2),
        "max_drawdown_rs_mwh": round(dd, 1),
    }


def selecionar_em_2025(wf_df: pd.DataFrame) -> tuple[str, float]:
    """Chooses the model family (`ridge`, `gbm`, `blend`) and threshold tau strictly on 2025."""
    dev = wf_df[(wf_df["data"] >= "2025-01-01") & (wf_df["data"] < "2026-01-01")].dropna(subset=["pld_alvo"])
    candidatos = ["ml_completo_ridge", "ml_completo_gbm", "ml_completo_blend"]
    melhor_mod = min(candidatos, key=lambda c: float((dev[c] - dev["pld_alvo"]).abs().mean()))

    # Choose tau in {3, 5, 8, 12, 15} maximizing risk-adjusted alpha Sharpe on 2025 (with min 40 trades)
    melhor_tau = 5.0
    melhor_score = -1e9
    for tau in (3.0, 5.0, 8.0, 12.0, 15.0):
        m = avaliar_sinais_trading(dev, melhor_mod, tau, referencia="regua_sazonal", coluna_bloqueio="bloqueio_operacional")
        if m["dias_operados"] >= 35 and m["sharpe_anualizado"] > melhor_score:
            melhor_score = m["sharpe_anualizado"]
            melhor_tau = tau
    return melhor_mod, melhor_tau


def intervalo_mae(df: pd.DataFrame, col_a: str, col_b: str, block_days: int = 14) -> dict:
    sub = df.dropna(subset=[col_a, col_b, "pld_alvo"])
    m, lo, hi = block_bootstrap_diff(
        sub["data"],
        (sub[col_a] - sub["pld_alvo"]).abs(),
        (sub[col_b] - sub["pld_alvo"]).abs(),
        block_days=block_days,
    )
    return {"comparacao": f"{col_a} - {col_b}", "dif_mae": round(m, 2), "ic95": [round(lo, 2), round(hi, 2)]}
