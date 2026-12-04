"""Brazilian national, state (Lei 9.093/1995) and high-load capital municipal holiday calendar.

Provides two operational capabilities without external dependencies:
  1. Load-weighted regional holiday intensity (`fracao_feriado_<submarket>` in [0, 1]) for ML load forecasting;
  2. Operational "No-Trade" holiday/bridge/recess filter (`bloqueio_operacional`) to silence pre-ONS Buy/Sell
     signals on days where industrial/commercial shutdowns or post-holiday snapbacks distort pure-weather forecasts.
"""
from datetime import date, timedelta

import numpy as np
import pandas as pd
from dateutil.easter import easter

# Approximate share of each subsystem in national load (used only to aggregate regional holiday weights to SIN).
PESOS_SIN = {"SE": 0.59, "S": 0.17, "NE": 0.16, "N": 0.08}


def feriados_nacionais_br(ano: int) -> set[date]:
    """Statutory national holidays plus major national optional shutdown days (Carnival Mon/Tue, Corpus Christi)."""
    pascoa = easter(ano)
    fixos = [(1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (12, 25)]
    if ano >= 2024:
        fixos.append((11, 20))  # Dia Nacional de Zumbi e da Consciência Negra (Lei 14.759/2023)
    moveis = [
        pascoa - timedelta(days=48),  # Segunda de Carnaval
        pascoa - timedelta(days=47),  # Terça de Carnaval
        pascoa - timedelta(days=2),   # Sexta-Feira Santa
        pascoa + timedelta(days=60),  # Corpus Christi
    ]
    return {date(ano, m, d) for m, d in fixos} | set(moveis)


def _cirio_pos_segunda(ano: int) -> date:
    """Recesso do Círio de Nazaré (Belém/PA): Monday after the second Sunday of October."""
    d1 = date(ano, 10, 1)
    dias_ate_dom = (6 - d1.weekday()) % 7
    segundo_domingo = d1 + timedelta(days=dias_ate_dom + 7)
    return segundo_domingo + timedelta(days=1)


def feriados_regionais_ano(ano: int) -> dict[str, dict[date, float]]:
    """Returns {subsystem: {date: load_fraction_affected}} for state & major capital holidays.

    Weights reflect the approximate share of subsystem electricity demand affected by each regional holiday
    (e.g. São Paulo state = 0.52 of SE/CO; São Paulo capital Jan 25 affects ~half of SP's industrial/commercial load = 0.26).
    """
    reg: dict[str, dict[date, float]] = {"SE": {}, "S": {}, "NE": {}, "N": {}}

    def add(sub: str, dt: date, peso: float):
        reg[sub][dt] = min(1.0, reg[sub].get(dt, 0.0) + peso)

    # --- SE / Centro-Oeste ---
    add("SE", date(ano, 1, 25), 0.26)   # Aniversário da Cidade de São Paulo (SP capital + RMSP parcial)
    add("SE", date(ano, 7, 9), 0.52)    # Revolução Constitucionalista (Estado de SP inteiro)
    add("SE", date(ano, 1, 20), 0.10)   # São Sebastião (RJ capital + região metropolitana)
    add("SE", date(ano, 4, 23), 0.16)   # São Jorge (Estado do RJ)
    add("SE", date(ano, 8, 15), 0.08)   # Assunção de N. Sra. (Belo Horizonte / cidades MG)
    add("SE", date(ano, 12, 8), 0.10)   # Imaculada Conceição (BH e diversas cidades MG/SP)
    add("SE", date(ano, 11, 30), 0.04)  # Dia do Evangélico (DF)
    add("SE", date(ano, 10, 24), 0.03)  # Aniversário de Goiânia / Manaus (GO parte SECO)
    if ano < 2024:
        # Before becoming national in 2024, Nov 20 was already municipal/state holiday in SP capital, RJ, MT.
        add("SE", date(ano, 11, 20), 0.45)

    # --- Sul ---
    add("S", date(ano, 9, 20), 0.36)    # Revolução Farroupilha (Estado do RS)
    add("S", date(ano, 2, 2), 0.10)     # N. Sra. dos Navegantes (Porto Alegre)
    add("S", date(ano, 9, 8), 0.12)     # N. Sra. da Luz dos Pinhais (Curitiba)
    add("S", date(ano, 12, 19), 0.15)   # Emancipação do Paraná (efeito parcial)
    add("S", date(ano, 3, 23), 0.06)    # Aniversário de Florianópolis
    add("S", date(ano, 8, 11), 0.10)    # Data Magna de SC

    # --- Nordeste ---
    add("NE", date(ano, 6, 24), 0.65)   # São João (feriado forte em BA, PE, PB, AL, SE, RN, MA)
    add("NE", date(ano, 7, 2), 0.36)    # Independência da Bahia (Estado da BA)
    add("NE", date(ano, 3, 6), 0.24)    # Data Magna de Pernambuco (Estado de PE)
    add("NE", date(ano, 7, 16), 0.10)   # N. Sra. do Carmo (Recife)
    add("NE", date(ano, 3, 19), 0.22)   # São José (Estado do CE)
    add("NE", date(ano, 3, 25), 0.22)   # Data Magna do Ceará (Estado do CE)
    add("NE", date(ano, 8, 15), 0.10)   # N. Sra. da Assunção (Fortaleza)
    add("NE", date(ano, 12, 8), 0.25)   # N. Sra. da Conceição (Salvador, Recife, Aracaju, Teresina, João Pessoa)

    # --- Norte ---
    add("N", date(ano, 8, 15), 0.52)    # Adesão do Pará (Estado do PA)
    add("N", _cirio_pos_segunda(ano), 0.18)  # Pós-Círio em Belém/PA
    add("N", date(ano, 7, 28), 0.25)    # Adesão do Maranhão (Estado do MA)
    add("N", date(ano, 9, 5), 0.23)     # Elevação do Amazonas (Estado do AM)
    add("N", date(ano, 10, 24), 0.15)   # Aniversário de Manaus
    add("N", date(ano, 12, 8), 0.35)    # N. Sra. da Conceição (Belém e Manaus)
    if ano < 2024:
        add("N", date(ano, 11, 20), 0.23)

    return reg


def calendario_feriados_completo(datas) -> pd.DataFrame:
    """Builds national + load-weighted regional holiday features and operational No-Trade masks.

    Indexed by normalized `pd.DatetimeIndex(datas)`. Every column is deterministic calendar knowledge
    known years in advance (zero look-ahead leakage).
    """
    indice = pd.DatetimeIndex(pd.to_datetime(datas)).normalize()
    anos = range(int(indice.year.min()) - 1, int(indice.year.max()) + 2)

    nacionais = set()
    quarta_cinzas = set()
    regionais = {"SE": {}, "S": {}, "NE": {}, "N": {}}
    for a in anos:
        nacionais |= feriados_nacionais_br(a)
        quarta_cinzas.add(easter(a) - timedelta(days=46))
        reg_a = feriados_regionais_ano(a)
        for sub in regionais:
            regionais[sub].update(reg_a[sub])

    datas_py = [d.date() for d in indice]
    dow = indice.day_of_week.to_numpy()

    fer_nac = np.array([int(d in nacionais) for d in datas_py], dtype=int)
    vespera = np.array([int((d + timedelta(days=1)) in nacionais) for d in datas_py], dtype=int)
    pos_fer = np.array([int((d - timedelta(days=1)) in nacionais) for d in datas_py], dtype=int)
    # Bridge day: Monday before Tuesday national holiday OR Friday after Thursday national holiday
    ponte = (((dow == 0) & (vespera == 1)) | ((dow == 4) & (pos_fer == 1))).astype(int)
    cinzas = np.array([int(d in quarta_cinzas) for d in datas_py], dtype=int)
    recesso = np.array([int((d.month == 12 and d.day >= 24) or (d.month == 1 and d.day <= 2)) for d in datas_py], dtype=int)

    t = 2 * np.pi * indice.day_of_year.to_numpy() / 365.25
    out = pd.DataFrame(
        {
            "dia_semana": dow,
            "mes": indice.month.to_numpy(),
            "sen": np.sin(t),
            "cos": np.cos(t),
            "feriado": fer_nac,
            "vespera": vespera,
            "pos_feriado": pos_fer,
            "ponte": ponte,
            "quarta_cinzas": cinzas,
            "recesso_fim_ano": recesso,
        },
        index=indice,
    )

    for sub in ("SE", "S", "NE", "N"):
        mapa = regionais[sub]
        # On a national holiday, regional fraction is set to 0 so national and regional effects stay orthogonal
        vals = np.array([0.0 if d in nacionais else mapa.get(d, 0.0) for d in datas_py], dtype=float)
        if sub == "SE":
            vals = np.maximum(vals, cinzas * 0.35)
        out[f"feriado_reg_{sub}"] = np.round(vals, 4)

    out["feriado_reg_SIN"] = np.round(
        sum(PESOS_SIN[s] * out[f"feriado_reg_{s}"] for s in ("SE", "S", "NE", "N")),
        4,
    )

    # Day-level abnormal holiday regime (national holiday, bridge, Ash Wednesday, or Dec 24-Jan 2 recess)
    dia_atipico = (fer_nac == 1) | (ponte == 1) | (cinzas == 1) | (recesso == 1)
    prev_atipico = np.array(
        [
            ((d - timedelta(days=1)) in nacionais)
            or ((d - timedelta(days=1)) in quarta_cinzas)
            or ((d - timedelta(days=1)).month == 12 and (d - timedelta(days=1)).day >= 24)
            or ((d - timedelta(days=1)).month == 1 and (d - timedelta(days=1)).day <= 2)
            or ((d.weekday() == 5) and ((d - timedelta(days=2)) in nacionais))  # Saturday after Friday bridge
            for d in datas_py
        ],
        dtype=bool,
    )

    out["bloqueio_feriado_dia"] = dia_atipico.astype(int)
    # Transition block: blocks trading PLD_T vs PLD_{T-1} when either T is an abnormal holiday/bridge/recess
    # OR T-1 was a holiday (post-holiday snapback already priced in by desks, high D+2 ML lag noise).
    out["bloqueio_operacional"] = (dia_atipico | prev_atipico).astype(int)
    out["bloqueio_operacional_amplo"] = (
        dia_atipico | prev_atipico | (out["feriado_reg_SIN"].to_numpy() >= 0.20)
    ).astype(int)
    return out
