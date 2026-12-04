"""Walk-forward backtest (2025 -> 2026) and live operational generator for the Pre-ONS D+2 Buy/Sell Decision Model.

Unites weather-driven Demand + Wind/Solar + Hydrological Basins (EAR, ENA, MERGE rain & Open-Meteo rain forecasts)
and compares the 4-way Holiday matrix (regional holidays in ML x operational No-Trade holiday/bridge filter).

Outputs:
  - docs/inventory/sinal_compra_venda_results.json
  - data/gold/sinal_compra_venda_historico.parquet
Run: .\\.venv\\Scripts\\python.exe scripts/sinal_compra_venda.py [--sem-live]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
import pandas as pd

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from acquire import DATA_DIR, Store, resolve_data_path  # noqa: E402
from baixar_chuva_prevista_bacias import pontos_bacias  # noqa: E402
from baixar_previsao_renovaveis import MODELOS as MODELOS_REN, celulas  # noqa: E402
from models.dados import (  # noqa: E402
    CIDADES_SUBSISTEMA,
    agregar_previsoes,
    carregar_bacias,
    carregar_balanco_horario,
    carregar_previsao_renovaveis,
    carregar_temperatura_prevista,
    conectar,
)
from models.decisao_operador import (  # noqa: E402
    avaliar_sinais_trading,
    intervalo_mae,
    montar_painel_decisao,
    preparar_hidrologia_bacias,
    prever_camada_fisica,
    selecionar_em_2025,
    walk_forward_preco,
)
from models.operacional import estender_balanco  # noqa: E402
from prever_carga_liquida import juntar_previsoes, juntar_temperatura, previsao_atual  # noqa: E402

DIAS_SEMANA = ["seg", "ter", "qua", "qui", "sex", "sab", "dom"]
API_FORECAST = "https://api.open-meteo.com/v1/forecast?"


def carregar_preco_se_diario(con) -> pd.DataFrame:
    """Daily SE CMO and estimated PLD directly from cmo_semi_horario & vw_pld_estimado_diario (reaches D+1)."""
    df = con.sql(
        """
        WITH cmo AS (
            SELECT CAST(_event_time_source AS DATE) AS data,
                   avg(val_cmo) AS cmo,
                   count(*) AS meias_horas
            FROM silver_cmo_semi_horario
            WHERE NOT _is_sin_aggregate AND id_subsistema = 'SE'
            GROUP BY 1
            HAVING count(*) >= 46
        )
        SELECT p.data_referencia AS data, cmo.cmo, p.pld_estimado AS pld
        FROM vw_pld_estimado_diario p
        JOIN cmo ON cmo.data = p.data_referencia
        WHERE p.subsistema = 'SE' AND p.horas = 24
        ORDER BY 1
        """
    ).df()
    df["data"] = pd.to_datetime(df["data"]).dt.normalize()
    return df


def chuva_bacias_ao_vivo(store: Store, decisao_str: str) -> pd.DataFrame:
    """Fetches live 6-day GFS & ECMWF basin precipitation forecast to cover D+2..D+4 in live operation."""
    pontos = pontos_bacias()
    partes = []
    for ini in range(0, len(pontos), 15):
        lote = pontos.iloc[ini : ini + 15]
        url = API_FORECAST + urlencode(
            {
                "latitude": ",".join(map(str, lote["lat"])),
                "longitude": ",".join(map(str, lote["lon"])),
                "hourly": "precipitation",
                "models": ",".join(MODELOS_REN),
                "forecast_days": 6,
                "past_days": 2,
                "timezone": "UTC",
            }
        )
        manifesto = store.fetch(
            "open_meteo",
            "forecast_operacional_bacias",
            f"bacias_{decisao_str}_{ini}",
            url,
            context={"role": "live_basin_rain", "licence": "CC-BY-4.0"},
        )
        corpo = json.loads(Path(resolve_data_path(manifesto["path"])).read_text(encoding="utf-8"))
        corpos = corpo if isinstance(corpo, list) else [corpo]
        for pt, c in zip(lote.itertuples(), corpos):
            h = c["hourly"]
            inst = pd.to_datetime(h["time"]) - pd.Timedelta(hours=3)
            df_h = pd.DataFrame(
                {
                    "data": inst.normalize(),
                    "gfs": pd.to_numeric(h.get("precipitation_gfs_global"), errors="coerce"),
                    "ecmwf": pd.to_numeric(h.get("precipitation_ecmwf_ifs025"), errors="coerce"),
                }
            )
            diario = df_h.groupby("data").agg(
                n=("gfs", "count"),
                gfs=("gfs", lambda s: s.sum(min_count=20)),
                ecmwf=("ecmwf", lambda s: s.sum(min_count=20)),
            ).reset_index()
            diario = diario[diario["n"] >= 20]
            partes.append(diario.assign(bacia=pt.bacia, peso=pt.peso))
        time.sleep(1.0)

    bruto = pd.concat(partes, ignore_index=True)
    for col in ("gfs", "ecmwf"):
        bruto[col] = bruto[col].clip(lower=0.0)
    pond = bruto[["gfs", "ecmwf"]].mul(bruto["peso"], axis=0).assign(bacia=bruto["bacia"], data=bruto["data"])
    pes = bruto[["gfs", "ecmwf"]].notna().mul(bruto["peso"], axis=0).assign(bacia=bruto["bacia"], data=bruto["data"])
    media = (pond.groupby(["bacia", "data"]).sum(min_count=1) / pes.groupby(["bacia", "data"]).sum().replace(0, np.nan)).reset_index()
    chuva_m = media[["gfs", "ecmwf"]].mean(axis=1)
    return pd.DataFrame(
        {
            "bacia": media["bacia"],
            "data": media["data"],
            "chuva_prev_d3_gfs": media["gfs"],
            "chuva_prev_d3_ecmwf": media["ecmwf"],
            "chuva_prev_d5_gfs": media["gfs"],
            "chuva_prev_d5_ecmwf": media["ecmwf"],
            "chuva_prev_d3": chuva_m,
            "chuva_prev_d5": chuva_m,
        }
    )


def mae_resumo(df: pd.DataFrame, colunas: list[str], base: str = "regua_sazonal") -> dict:
    sub = df.dropna(subset=colunas + ["pld_alvo"])
    ref = float((sub[base] - sub["pld_alvo"]).abs().mean())
    out = {}
    for c in colunas:
        m = float((sub[c] - sub["pld_alvo"]).abs().mean())
        vies = float((sub[c] - sub["pld_alvo"]).mean())
        out[c] = {
            "mae_rs_mwh": round(m, 2),
            "vies_rs_mwh": round(vies, 2),
            f"ganho_vs_{base}_pct": round(100.0 * (1.0 - m / ref), 1) if ref > 0 else 0.0,
        }
    return out


def gerar_sinal_live(
    decisao: pd.Timestamp,
    balanco: pd.DataFrame,
    locais: pd.DataFrame,
    preco_se: pd.DataFrame,
    hidro_sub: pd.DataFrame,
    bacias_merge: pd.DataFrame,
    chuva_arq: pd.DataFrame,
    prev_ren_d2: dict,
    prev_ren_d3: dict,
    temp_d2: pd.DataFrame,
    temp_d3: pd.DataFrame,
    familia_escolhida: str,
    tau_escolhido: float,
) -> dict | None:
    """Computes the real operational pre-ONS D+2 signal decided on `decisao` for `alvo = decisao + 2 days`."""
    alvo = decisao + pd.Timedelta(days=2)
    bal_corte = balanco[balanco["instante"] < decisao]
    bal_ext = estender_balanco(bal_corte, alvo + pd.Timedelta(days=1))

    store = Store(DATA_DIR)
    try:
        ren_live, temp_live = previsao_atual(store, locais, decisao.date().isoformat())
        chuva_live = chuva_bacias_ao_vivo(store, decisao.date().isoformat())
    finally:
        store.close()

    atuais_ren = agregar_previsoes(ren_live)
    ren2 = juntar_previsoes(prev_ren_d2, atuais_ren)
    ren3 = juntar_previsoes(prev_ren_d3, atuais_ren)
    t2 = juntar_temperatura(temp_d2, temp_live, "temp_prev_48h")
    t3 = juntar_temperatura(temp_d3, temp_live, "temp_prev")
    chuva_junta = (
        pd.concat([chuva_arq, chuva_live[chuva_live["data"] > chuva_arq["data"].max()]], ignore_index=True)
        .drop_duplicates(["bacia", "data"], keep="last")
        .sort_values(["bacia", "data"], ignore_index=True)
    )

    paineis_fis, _ = prever_camada_fisica(bal_ext, ren2, ren3, t2, t3, operacional=True)
    hidro_b = preparar_hidrologia_bacias(
        hidro_sub[pd.to_datetime(hidro_sub["data_referencia"]) < decisao],
        bacias_merge[bacias_merge["data"] < decisao],
        chuva_junta,
    )
    # Extend price index with empty target row at `alvo` so `pld_t1` / `cmo_t1` (`alvo - 1`) populate
    preco_ate = preco_se[preco_se["data"] <= alvo - pd.Timedelta(days=1)].copy()
    if (alvo - pd.Timedelta(days=1)) not in set(preco_ate["data"]):
        return None
    preco_ext = pd.concat([preco_ate, pd.DataFrame([{"data": alvo, "cmo": np.nan, "pld": np.nan}])], ignore_index=True)
    painel_op = montar_painel_decisao(preco_ext, paineis_fis["reg"], hidro_b)
    wf_op = walk_forward_preco(painel_op, usar_feriados_regionais=True, operacional=True)
    linha = wf_op[wf_op["data"] == alvo]
    if linha.empty:
        return None
    r = linha.iloc[0]
    pld_prev = float(r[familia_escolhida])
    pld_t1 = float(r["pld_t1"])
    regua = float(r["regua_sazonal"])
    bloq = int(r["bloqueio_operacional"]) == 1
    dif_spot = pld_prev - pld_t1
    dif_alpha = pld_prev - regua

    def rotulo(dif, ref_val):
        if bloq:
            return "NEUTRO (BLOQUEIO FERIADO/PONTE)"
        if dif > tau_escolhido:
            return "COMPRA (+1)"
        if dif < -tau_escolhido and ref_val > float(r["pld_min"]) + 0.25:
            return "VENDA (-1)"
        return "NEUTRO (DENTRO DA BANDA / PISO)"

    return {
        "decisao": str(decisao.date()),
        "alvo_d2": str(alvo.date()),
        "dia_semana_alvo": DIAS_SEMANA[alvo.day_of_week],
        "pld_ultimo_conhecido_t1_rs_mwh": round(pld_t1, 2),
        "cmo_ultimo_conhecido_t1_rs_mwh": round(float(r["cmo_t1"]), 2),
        "regua_sazonal_d2_rs_mwh": round(regua, 2),
        "pld_previsto_d2_rs_mwh": round(pld_prev, 2),
        "variacao_esperada_spot_rs_mwh": round(dif_spot, 2),
        "alpha_esperado_vs_sazonal_rs_mwh": round(dif_alpha, 2),
        "bloqueio_feriado": bloq,
        "sinal_spot": rotulo(dif_spot, pld_t1),
        "sinal_alpha_mesa": rotulo(dif_alpha, regua),
        "fundamentos_previstos": {
            "carga_liquida_sin_gw": round(float(r["liq_sin_gw"]), 2),
            "choque_carga_liquida_sin_gw": round(float(r["choque_liq_sin_gw"]), 2),
            "choque_eolica_ne_gw": round(float(r["choque_eolica_ne_gw"]), 2),
            "ear_sin_pct": round(float(r["ear_sin"]), 2),
            "ena_sin_pct_mlt": round(float(r["ena_sin_mlt"]), 1),
            "chuva_prev_bacias_d0_d2_mm_dia": round(float(r["chuva_prev_d0_d2"]), 2),
            "chuva_prev_bacias_t1_t2_mm_dia": round(float(r["chuva_prev_t1_t2"]), 2),
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sem-live", action="store_true", help="Skip live D+2 API call")
    args = parser.parse_args()

    con = conectar()
    balanco = carregar_balanco_horario(con)
    bacias_merge = carregar_bacias(con)
    hidro_sub = con.sql(
        "SELECT subsistema, data_referencia, ear_pct, ena_pct_mlt, ena_mwmed FROM vw_hidro_subsistema_diaria"
    ).df()
    preco_se = carregar_preco_se_diario(con)
    locais = celulas(con)
    con.close()

    prev_ren_d2 = carregar_previsao_renovaveis(2)
    prev_ren_d3 = carregar_previsao_renovaveis(3)
    temp_d2 = carregar_temperatura_prevista(2)
    temp_d3 = carregar_temperatura_prevista(3)
    chuva_bacias = pd.read_parquet(DATA_DIR / "gold/previsao_chuva_bacias.parquet")

    print("1/4 Rodando camada fisica pre-ONS (Carga + Eolica + Solar, base vs feriados regionais)...", flush=True)
    paineis_fis, eval_feriados_carga = prever_camada_fisica(balanco, prev_ren_d2, prev_ren_d3, temp_d2, temp_d3)

    print("2/4 Preparando hidrologia e meteorologia das bacias (EAR, ENA, MERGE, Open-Meteo)...", flush=True)
    hidro_b = preparar_hidrologia_bacias(hidro_sub, bacias_merge, chuva_bacias)

    print("3/4 Rodando walk-forward de preco e sinais Compra/Venda (2025 selecao -> 2026 validacao)...", flush=True)
    painel_base = montar_painel_decisao(preco_se, paineis_fis["base"], hidro_b)
    painel_reg = montar_painel_decisao(preco_se, paineis_fis["reg"], hidro_b)

    wf_base = walk_forward_preco(painel_base, usar_feriados_regionais=False)
    wf_reg = walk_forward_preco(painel_reg, usar_feriados_regionais=True)

    familia_escolhida, tau_escolhido = selecionar_em_2025(wf_reg)
    sufixo = familia_escolhida.removeprefix("ml_completo_")
    col_preco_cal = f"ml_preco_cal_{sufixo}"
    col_carga_ren = f"ml_carga_renov_{sufixo}"
    col_completo = familia_escolhida

    print(f"Escolhido em 2025: modelo={familia_escolhida}, tau={tau_escolhido} R$/MWh", flush=True)

    colunas_ablacao = ["persistencia", "regua_sazonal", col_preco_cal, col_carga_ren, col_completo]
    dev_2025 = wf_reg[(wf_reg["data"] >= "2025-01-01") & (wf_reg["data"] < "2026-01-01")]
    val_2026 = wf_reg[wf_reg["data"] >= "2026-01-01"]
    val_2026_ativo = val_2026[(val_2026["pld_t1"] > val_2026["pld_min"] + 1.0) | (val_2026["pld_alvo"] > val_2026["pld_min"] + 1.0)]
    pos_proj = wf_reg[wf_reg["data"] >= "2026-11-08"]

    # 4-way Holiday comparison on 2026 Validation
    val_base_2026 = wf_base[wf_base["data"] >= "2026-01-01"]
    matriz_feriados_spot = {
        "1_ml_base_sem_filtro": avaliar_sinais_trading(val_base_2026, col_completo, tau_escolhido, "pld_t1", None),
        "2_ml_feriado_regional_sem_filtro": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "pld_t1", None),
        "3_ml_base_com_filtro_notrade": avaliar_sinais_trading(val_base_2026, col_completo, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "4_ml_feriado_regional_com_filtro_notrade": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "5_ml_feriado_regional_com_filtro_amplo": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "pld_t1", "bloqueio_operacional_amplo"),
    }
    matriz_feriados_alpha = {
        "1_ml_base_sem_filtro": avaliar_sinais_trading(val_base_2026, col_completo, tau_escolhido, "regua_sazonal", None),
        "2_ml_feriado_regional_sem_filtro": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "regua_sazonal", None),
        "3_ml_base_com_filtro_notrade": avaliar_sinais_trading(val_base_2026, col_completo, tau_escolhido, "regua_sazonal", "bloqueio_operacional"),
        "4_ml_feriado_regional_com_filtro_notrade": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "regua_sazonal", "bloqueio_operacional"),
        "5_ml_feriado_regional_com_filtro_amplo": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "regua_sazonal", "bloqueio_operacional_amplo"),
    }

    # Ablation of trading alpha on 2026 (with operational No-Trade filter)
    ablacao_trading_alpha_2026 = {
        "so_preco_calendario": avaliar_sinais_trading(val_2026, col_preco_cal, tau_escolhido, "regua_sazonal", "bloqueio_operacional"),
        "mais_carga_renovaveis": avaliar_sinais_trading(val_2026, col_carga_ren, tau_escolhido, "regua_sazonal", "bloqueio_operacional"),
        "completo_com_bacias": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "regua_sazonal", "bloqueio_operacional"),
    }
    ablacao_trading_spot_2026 = {
        "regua_sazonal_mesa": avaliar_sinais_trading(val_2026, "regua_sazonal", tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "so_preco_calendario": avaliar_sinais_trading(val_2026, col_preco_cal, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "mais_carga_renovaveis": avaliar_sinais_trading(val_2026, col_carga_ren, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "completo_com_bacias": avaliar_sinais_trading(val_2026, col_completo, tau_escolhido, "pld_t1", "bloqueio_operacional"),
    }
    meio_semana_2026 = val_2026[val_2026["dia_semana"].isin([1, 2, 3])]
    ablacao_meio_semana_2026 = {
        "regua_sazonal_mesa": avaliar_sinais_trading(meio_semana_2026, "regua_sazonal", tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "so_preco_calendario": avaliar_sinais_trading(meio_semana_2026, col_preco_cal, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "mais_carga_renovaveis": avaliar_sinais_trading(meio_semana_2026, col_carga_ren, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        "completo_com_bacias": avaliar_sinais_trading(meio_semana_2026, col_completo, tau_escolhido, "pld_t1", "bloqueio_operacional"),
    }

    # Day-by-day replay on post-project window (2026-11-11 .. max)
    diario_pos = []
    for row in wf_reg[wf_reg["data"] >= "2026-11-11"].itertuples():
        esp_spot = float(getattr(row, col_completo) - row.pld_t1)
        esp_alpha = float(getattr(row, col_completo) - row.regua_sazonal)
        no_piso = row.pld_t1 <= row.pld_min + 0.25
        s_bruto = 1 if esp_spot > tau_escolhido else (-1 if (esp_spot < -tau_escolhido and not no_piso) else 0)
        s_op = 0 if row.bloqueio_operacional == 1 else s_bruto
        real_spot = float(row.pld_alvo - row.pld_t1)
        diario_pos.append(
            {
                "data": f"{row.data.date()} ({DIAS_SEMANA[row.data.day_of_week]})",
                "feriado_nac": int(row.feriado),
                "bloqueio_notrade": int(row.bloqueio_operacional),
                "liq_prev_sin_gw": round(float(row.liq_sin_gw), 1),
                "ear_sin_pct": round(float(row.ear_sin), 1),
                "ena_mlt_pct": round(float(row.ena_sin_mlt), 1),
                "chuva_prev_bacia_mm": round(float(row.chuva_prev_d0_d2), 1),
                "pld_t1": round(float(row.pld_t1), 1),
                "regua_sazonal": round(float(row.regua_sazonal), 1),
                "pld_previsto": round(float(getattr(row, col_completo)), 1),
                "pld_real": round(float(row.pld_alvo), 1),
                "sinal_sem_filtro": s_bruto,
                "sinal_operacional": s_op,
                "pnl_operacional_rs_mwh": round(s_op * real_spot, 1),
            }
        )

    sinal_live = None
    if not args.sem_live:
        print("4/4 Calculando sinal operacional ao vivo D+2...", flush=True)
        try:
            decisao_live = min(pd.Timestamp(date.today()), preco_se["data"].max() - pd.Timedelta(days=1))
            sinal_live = gerar_sinal_live(
                decisao_live,
                balanco,
                locais,
                preco_se,
                hidro_sub,
                bacias_merge,
                chuva_bacias,
                prev_ren_d2,
                prev_ren_d3,
                temp_d2,
                temp_d3,
                col_completo,
                tau_escolhido,
            )
        except Exception as exc:
            print(f"Aviso: sinal ao vivo nao gerado ({exc})", flush=True)

    # Save history parquet
    wf_reg.to_parquet(DATA_DIR / "gold/sinal_compra_venda_historico.parquet", index=False)

    resultado = {
        "horizonte_decisao": "D+2 pre-ONS (decidido na noite de T-2, ~19h antes do DESSEM/CMO de T)",
        "submercado_alvo": "SE (Sudeste/Centro-Oeste, referencia de liquidez do SIN)",
        "escolhas_congeladas_em_2025": {
            "modelo": col_completo,
            "tau_rs_mwh": tau_escolhido,
        },
        "efeito_feriados_regionais_carga_d2": eval_feriados_carga,
        "ablacao_mae_pld": {
            "selecao_2025": mae_resumo(dev_2025, colunas_ablacao),
            "validacao_2026_todos": mae_resumo(val_2026, colunas_ablacao),
            "validacao_2026_fora_do_piso": mae_resumo(val_2026_ativo, colunas_ablacao),
            "pos_projeto_nov_dez_2026": mae_resumo(pos_proj, colunas_ablacao),
        },
        "testes_bootstrap_2026": [
            intervalo_mae(val_2026, col_completo, "persistencia"),
            intervalo_mae(val_2026, col_completo, "regua_sazonal"),
            intervalo_mae(val_2026, col_completo, col_preco_cal),
            intervalo_mae(val_2026, col_completo, col_carga_ren),
            intervalo_mae(val_2026_ativo, col_completo, "regua_sazonal"),
            intervalo_mae(val_2026_ativo, col_completo, col_carga_ren),
        ],
        "comparacao_feriados_2026_spot": matriz_feriados_spot,
        "comparacao_feriados_2026_alpha_mesa": matriz_feriados_alpha,
        "ablacao_trading_2026_spot": ablacao_trading_spot_2026,
        "ablacao_trading_2026_meio_semana_ter_qui": ablacao_meio_semana_2026,
        "ablacao_trading_2026_alpha_mesa": ablacao_trading_alpha_2026,
        "pos_projeto_trading_spot": {
            "sem_filtro_feriado": avaliar_sinais_trading(wf_reg[wf_reg["data"] >= "2026-11-11"], col_completo, tau_escolhido, "pld_t1", None),
            "com_filtro_feriado": avaliar_sinais_trading(wf_reg[wf_reg["data"] >= "2026-11-11"], col_completo, tau_escolhido, "pld_t1", "bloqueio_operacional"),
        },
        "pos_projeto_diario_1111_1202": diario_pos,
        "sinal_operacional_hoje": sinal_live,
    }

    destino_json = RAIZ / "docs/inventory/sinal_compra_venda_results.json"
    destino_json.write_text(json.dumps(resultado, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nSalvo em {destino_json}")
    print("\n=== Ablacao MAE PLD 2026 (todos os dias) ===")
    print(json.dumps(resultado["ablacao_mae_pld"]["validacao_2026_todos"], indent=2, ensure_ascii=False))
    print("\n=== Ablacao MAE PLD 2026 (fora do piso) ===")
    print(json.dumps(resultado["ablacao_mae_pld"]["validacao_2026_fora_do_piso"], indent=2, ensure_ascii=False))
    print("\n=== Matriz Feriados 2026 (Spot PLD_T - PLD_T-1) ===")
    print(json.dumps(matriz_feriados_spot, indent=2, ensure_ascii=False))
    print("\n=== Matriz Feriados 2026 (Alpha vs Regua Sazonal) ===")
    print(json.dumps(matriz_feriados_alpha, indent=2, ensure_ascii=False))
    if sinal_live:
        print("\n=== Sinal Operacional Ao Vivo ===")
        print(json.dumps(sinal_live, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
