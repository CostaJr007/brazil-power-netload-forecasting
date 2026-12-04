"""Download archived basin precipitation forecasts (GFS & ECMWF, 3 and 5 days ahead) via Open-Meteo Previous Runs.

Samples interior representative points inside the 26 ENA-mapped ONS hydro basin polygons (up to 3 interior points
for large basins > 150,000 km², 1 point for smaller basins), preserves raw JSON responses in Bronze via Store(DATA_DIR),
and aggregates daily local-time (UTC-3) rainfall in mm/day per basin to data/gold/previsao_chuva_bacias.parquet.

Run: .\\.venv\\Scripts\\python.exe scripts/baixar_chuva_prevista_bacias.py
"""
import json
import sys
import time
from datetime import date
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import shapely

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from acquire import DATA_DIR, Store, resolve_data_path  # noqa: E402
from basins import load_basins  # noqa: E402
from models.dados import conectar  # noqa: E402

BASE = "https://previous-runs-api.open-meteo.com/v1/forecast?"
DATASET = "previous_runs_chuva_bacias"
INICIO = date(2024, 2, 1)
MODELOS = {"gfs_global": "gfs", "ecmwf_ifs025": "ecmwf"}
VARIAVEIS = ["precipitation_previous_day3", "precipitation_previous_day5"]
LOTE = 6


def pontos_bacias():
    """Interior sampling points for all ONS basins mapped to ENA series."""
    con = conectar()
    m = con.sql(
        "SELECT basin_id, basin_name, ena_nom_bacia FROM basin_ena_mapping WHERE ena_nom_bacia IS NOT NULL"
    ).df()
    con.close()
    bacias = load_basins().merge(m, on=["basin_id", "basin_name"]).sort_values("basin_id")
    linhas = []
    for row in bacias.itertuples():
        geom = row.geometry
        if row.area_km2 > 150_000:
            minx, miny, maxx, maxy = geom.bounds
            cortes = np.linspace(miny, maxy, 4)
            sub_pts = []
            for k in range(3):
                faixa = shapely.intersection(geom, shapely.box(minx, cortes[k], maxx, cortes[k + 1]))
                if not faixa.is_empty and faixa.area > 0:
                    p = faixa.representative_point()
                    sub_pts.append((round(float(p.y), 2), round(float(p.x), 2)))
            if not sub_pts:
                p = geom.representative_point()
                sub_pts = [(round(float(p.y), 2), round(float(p.x), 2))]
        else:
            p = geom.representative_point()
            sub_pts = [(round(float(p.y), 2), round(float(p.x), 2))]
        peso = 1.0 / len(sub_pts)
        for idx, (lat, lon) in enumerate(sub_pts):
            linhas.append(
                {
                    "bacia": row.ena_nom_bacia,
                    "basin_id": int(row.basin_id),
                    "ponto_idx": idx,
                    "lat": lat,
                    "lon": lon,
                    "peso": peso,
                    "area_km2": float(row.area_km2),
                }
            )
    return pd.DataFrame(linhas)


def buscar_lote(store, recurso, url, tentativas=6, espera=35):
    pasta = DATA_DIR / "bronze/open_meteo" / DATASET / recurso
    for caminho in sorted(pasta.glob("*.manifest.json"), reverse=True):
        manifesto = json.loads(caminho.read_text(encoding="utf-8"))
        if manifesto.get("url") == url:
            try:
                corpo = json.loads(Path(resolve_data_path(manifesto["path"])).read_text(encoding="utf-8"))
                return corpo if isinstance(corpo, list) else [corpo], False
            except (json.JSONDecodeError, OSError):
                continue

    limite_429 = 0
    tentativa = 0
    while True:
        tentativa += 1
        try:
            manifesto = store.fetch(
                "open_meteo",
                DATASET,
                recurso,
                url,
                context={"role": "archived_basin_rain_forecast", "licence": "CC-BY-4.0"},
            )
            corpo = json.loads(Path(resolve_data_path(manifesto["path"])).read_text(encoding="utf-8"))
            return corpo if isinstance(corpo, list) else [corpo], True
        except HTTPError as erro:
            if erro.code == 429 and limite_429 < 10:
                limite_429 += 1
                print(f"{recurso}: HTTP 429 (rate limit), aguardando 90 s ({limite_429}/10)", flush=True)
                time.sleep(90)
                continue
            if tentativa >= tentativas:
                raise
            print(f"{recurso}: HTTP {erro.code}, nova tentativa em {espera} s", flush=True)
            time.sleep(espera)
        except (json.JSONDecodeError, OSError) as erro:
            if tentativa >= tentativas:
                raise
            print(f"{recurso}: {type(erro).__name__}, nova tentativa em {espera} s", flush=True)
            time.sleep(espera)


def main():
    pontos = pontos_bacias()
    print(f"Bacias mapeadas: {pontos['bacia'].nunique()} | Pontos internos: {len(pontos)}", flush=True)
    fim_global = date.today()
    por_ponto = {(pt.bacia, pt.ponto_idx): [] for pt in pontos.itertuples()}
    pesos_pt = {(pt.bacia, pt.ponto_idx): pt.peso for pt in pontos.itertuples()}
    store = Store(DATA_DIR)
    try:
        for inicio_idx in range(0, len(pontos), LOTE):
            lote = pontos.iloc[inicio_idx : inicio_idx + LOTE]
            for ano in range(INICIO.year, fim_global.year + 1):
                ini = max(INICIO, date(ano, 1, 1))
                fim = min(fim_global, date(ano, 12, 31))
                url = BASE + urlencode(
                    {
                        "latitude": ",".join(map(str, lote["lat"])),
                        "longitude": ",".join(map(str, lote["lon"])),
                        "hourly": ",".join(VARIAVEIS),
                        "models": ",".join(MODELOS),
                        "start_date": ini.isoformat(),
                        "end_date": fim.isoformat(),
                        "timezone": "UTC",
                    }
                )
                recurso = f"lote_{inicio_idx}_{ano}_{fim.isoformat()}" if ano == fim_global.year else f"lote_{inicio_idx}_{ano}"
                corpos, baixou_rede = buscar_lote(store, recurso, url)
                for pt, corpo in zip(lote.itertuples(), corpos):
                    h = corpo["hourly"]
                    por_ponto[(pt.bacia, pt.ponto_idx)].append(
                        pd.DataFrame(
                            {
                                "valid_utc": pd.to_datetime(h["time"]),
                                "d3_gfs": pd.to_numeric(h.get("precipitation_previous_day3_gfs_global"), errors="coerce"),
                                "d3_ecmwf": pd.to_numeric(h.get("precipitation_previous_day3_ecmwf_ifs025"), errors="coerce"),
                                "d5_gfs": pd.to_numeric(h.get("precipitation_previous_day5_gfs_global"), errors="coerce"),
                                "d5_ecmwf": pd.to_numeric(h.get("precipitation_previous_day5_ecmwf_ifs025"), errors="coerce"),
                            }
                        )
                    )
                if baixou_rede:
                    time.sleep(3.5)
            print(f"Concluido lote {inicio_idx}..{inicio_idx + len(lote) - 1} / {len(pontos)}", flush=True)
    finally:
        store.close()

    partes = []
    for (bacia, pidx), dfs in por_ponto.items():
        df_h = pd.concat(dfs, ignore_index=True).drop_duplicates("valid_utc", keep="last").sort_values("valid_utc")
        df_h["data"] = (df_h["valid_utc"] - pd.Timedelta(hours=3)).dt.normalize()
        diario = df_h.groupby("data").agg(
            n_h=("d3_gfs", "count"),
            d3_gfs=("d3_gfs", lambda s: s.sum(min_count=20)),
            d3_ecmwf=("d3_ecmwf", lambda s: s.sum(min_count=20)),
            d5_gfs=("d5_gfs", lambda s: s.sum(min_count=20)),
            d5_ecmwf=("d5_ecmwf", lambda s: s.sum(min_count=20)),
        ).reset_index()
        diario = diario[diario["n_h"] >= 20].drop(columns=["n_h"])
        partes.append(diario.assign(bacia=bacia, peso=pesos_pt[(bacia, pidx)]))

    bruto = pd.concat(partes, ignore_index=True)
    # Deduplicate per (bacia, peso/implicit point order handled by grouping across points per date)
    cols_num = ["d3_gfs", "d3_ecmwf", "d5_gfs", "d5_ecmwf"]
    for c in cols_num:
        bruto[c] = bruto[c].clip(lower=0.0)
    ponderado = bruto[cols_num].mul(bruto["peso"], axis=0).assign(bacia=bruto["bacia"], data=bruto["data"])
    pesos_validos = bruto[cols_num].notna().mul(bruto["peso"], axis=0).assign(bacia=bruto["bacia"], data=bruto["data"])
    soma_val = ponderado.groupby(["bacia", "data"]).sum(min_count=1)
    soma_pes = pesos_validos.groupby(["bacia", "data"]).sum().replace(0, np.nan)
    bacia_dia = (soma_val / soma_pes).reset_index().rename(
        columns={
            "d3_gfs": "chuva_prev_d3_gfs",
            "d3_ecmwf": "chuva_prev_d3_ecmwf",
            "d5_gfs": "chuva_prev_d5_gfs",
            "d5_ecmwf": "chuva_prev_d5_ecmwf",
        }
    )
    bacia_dia["chuva_prev_d3"] = bacia_dia[["chuva_prev_d3_gfs", "chuva_prev_d3_ecmwf"]].mean(axis=1)
    bacia_dia["chuva_prev_d5"] = bacia_dia[["chuva_prev_d5_gfs", "chuva_prev_d5_ecmwf"]].mean(axis=1)
    bacia_dia = bacia_dia.sort_values(["bacia", "data"], ignore_index=True)
    destino = DATA_DIR / "gold/previsao_chuva_bacias.parquet"
    bacia_dia.to_parquet(destino, index=False)
    print(
        f"Salvo {destino}: {len(bacia_dia)} linhas, bacias={bacia_dia['bacia'].nunique()}, "
        f"periodo=[{bacia_dia['data'].min().date()}, {bacia_dia['data'].max().date()}], "
        f"preenchimento={bacia_dia[['chuva_prev_d3', 'chuva_prev_d5']].notna().mean().round(3).to_dict()}",
        flush=True,
    )


if __name__ == "__main__":
    main()
