"""
Casos de prueba de la Fase 2 del ticket de ETF (2026-12-09): metricas
mensuales contra ACWI, caida maxima y recuperacion, caidas en crisis con la
marca `parcial`, simulador de mezclas con rebalanceo mensual, parser de pesos
y el parametro `extra` de la frontera. Series sinteticas, sin red.

Uso:
    python -m pytest test_riesgo_etf.py
"""
import sqlite3
from datetime import date

import numpy as np
import pandas as pd
import pytest

import riesgo_etf as r
from create_schema import create_schema
from create_views import create_views
from frontera_rv import analisis_frontera_rv

HOY = date(2026, 12, 9)


def _diaria(desde, valores):
    return pd.Series(valores, index=pd.bdate_range(desde, periods=len(valores)), dtype=float)


def _mensuales(retornos, desde="2015-01-31"):
    return pd.Series(retornos, index=pd.date_range(desde, periods=len(retornos), freq="ME"), dtype=float)


def test_retornos_mensuales_sin_el_mes_en_curso():
    s = _diaria("2026-09-01", np.linspace(100, 120, 70))   # llega a diciembre
    m = r.retornos_mensuales(s, HOY)
    assert m.index[-1] == pd.Timestamp("2026-11-30")
    assert len(m) == 2                                      # oct y nov (sep es la base)


def test_caida_maxima_y_meses_hasta_recuperar():
    idx = pd.to_datetime(["2020-01-01", "2020-03-01", "2021-01-01", "2022-01-01", "2022-06-01"])
    s = pd.Series([100, 120, 60, 119, 125], index=idx)
    cm = r.caida_maxima(s)
    assert cm["caida_max_pct"] == -50.0
    assert (cm["pico"], cm["piso"]) == ("2020-03-01", "2021-01-01")
    assert cm["recuperado"] and cm["meses_hasta_recuperar"] == 27   # 03-2020 -> 06-2022
    sin_volver = r.caida_maxima(s.iloc[:4])
    assert not sin_volver["recuperado"]


def test_contra_benchmark_beta_correlacion_y_capturas():
    rng = np.random.default_rng(1)
    rb = _mensuales(rng.normal(0.005, 0.045, 120))
    ra = rb * 0.5
    cb = r.contra_benchmark(ra, rb)
    assert cb["beta"] == 0.5 and cb["correlacion"] == 1.0
    assert cb["captura_baja_pct"] == 50 and cb["captura_alza_pct"] == 50
    assert cb["meses"] == 120 and cb["meses_baja"] == int((rb < -0.03).sum())
    # solo la ventana comun: el activo empieza 60 meses despues
    cb2 = r.contra_benchmark(ra.iloc[60:], rb)
    assert cb2["meses"] == 60 and cb2["desde"] == ra.index[60].strftime("%Y-%m")


def test_crisis_parcial_y_sin_cobertura():
    s = _diaria("2008-03-28", np.r_[np.linspace(100, 50, 200), np.linspace(50, 100, 4550)])
    c = r.caidas_en_crisis(s, HOY)
    assert c["puntocom"] is None                        # empieza despues de 2002
    assert c["credito_2008"]["parcial"] is True         # empieza despues del pico 09-10-2007
    assert c["credito_2008"]["caida_pct"] == -50.0
    assert c["covid_2020"]["parcial"] is False


def test_mezcla_un_activo_y_rebalanceo():
    a = _diaria("2020-01-01", np.linspace(100, 200, 800))
    b = _diaria("2020-01-01", np.full(800, 50.0))
    solo = r.simular_mezcla({"A": a}, {"A": 100}, hoy=HOY)
    assert solo["retorno_anual_pct"] == pytest.approx(
        ((200 / 100) ** (365.25 / (a.index[-1] - a.index[0]).days) - 1) * 100, abs=0.01)
    mitad = r.simular_mezcla({"A": a, "B": b}, {"A": 50, "B": 50}, hoy=HOY)
    # con rebalanceo mensual la mezcla queda entre B (0 %) y A, y por debajo de comprar y mantener (1,5x)
    assert 0 < mitad["retorno_anual_pct"] < solo["retorno_anual_pct"]
    fin_sin_rebalanceo = 0.5 * 2 + 0.5
    final = (1 + mitad["retorno_anual_pct"] / 100) ** ((a.index[-1] - a.index[0]).days / 365.25)
    assert final < fin_sin_rebalanceo


def test_mezcla_ventana_comun_y_errores():
    a = _diaria("2010-01-01", np.linspace(100, 300, 4000))
    b = _diaria("2018-01-01", np.linspace(100, 150, 1500))
    m = r.simular_mezcla({"A": a, "B": b}, {"A": 70, "B": 30}, hoy=HOY)
    assert m["desde"] == "2018-01-01" and m["limitada_por"] == "B"
    with pytest.raises(ValueError, match="suman 90"):
        r.simular_mezcla({"A": a}, {"A": 90}, hoy=HOY)
    with pytest.raises(ValueError, match="negativos"):
        r.simular_mezcla({"A": a, "B": b}, {"A": 110, "B": -10}, hoy=HOY)
    with pytest.raises(ValueError, match="ZZZ"):
        r.simular_mezcla({"A": a}, {"A": 50, "ZZZ": 50}, hoy=HOY)


def test_mezcla_medida_mensual():
    # Caida dentro de un mes que se recupera antes del cierre: la diaria la ve, la mensual no.
    idx = pd.bdate_range("2021-01-01", "2021-12-31")
    v = np.full(len(idx), 100.0)
    v[(idx >= "2021-03-08") & (idx <= "2021-03-19")] = 70.0
    m = r.simular_mezcla({"A": pd.Series(v, index=idx)}, {"A": 100}, hoy=HOY)
    assert m["caida_max_pct"] == pytest.approx(-30.0, abs=0.01)
    assert m["mensual"]["caida_max_pct"] == pytest.approx(0.0, abs=0.01)
    assert m["mensual"]["volatilidad_pct"] == pytest.approx(0.0, abs=0.01)
    # Volatilidad mensual = desvio de los retornos de fin de mes x raiz(12); el mes en curso no entra.
    idx = pd.bdate_range("2020-01-01", "2026-12-08")
    rng = np.random.default_rng(7)
    precios = pd.Series(100 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(idx))), index=idx)
    m = r.simular_mezcla({"A": precios}, {"A": 100}, hoy=HOY)
    fin_mes = precios.resample("ME").last()
    fin_mes = fin_mes[fin_mes.index <= "2026-11-30"]
    esperado = fin_mes.pct_change().dropna().std() * np.sqrt(12) * 100
    assert m["mensual"]["volatilidad_pct"] == pytest.approx(esperado, abs=0.01)
    assert m["mensual"]["hasta"] == "2026-11"
    assert m["mensual"]["meses"] == len(fin_mes) - 1


def test_parsear_pesos():
    assert r.parsear_pesos("acwi:50, VIG:25,EFA:15%,XLV:10") == {"ACWI": 50, "VIG": 25, "EFA": 15, "XLV": 10}
    for malo, msg in (("ACWI50", "formato"), ("ACWI:x", "inválido"), ("ACWI:50,acwi:50", "dos veces")):
        with pytest.raises(ValueError, match=msg):
            r.parsear_pesos(malo)


def _base(tmp_path):
    db = tmp_path / "t.db"
    create_schema(db)
    create_views(db)
    return sqlite3.connect(db)


def test_analisis_etf_con_base(tmp_path):
    con = _base(tmp_path)
    con.executemany("INSERT INTO watchlist_rv (ticker, nombre, cubeta_sugerida, rol) VALUES (?, ?, 'calidad', ?);",
                    [("ACWI", "ACWI", "candidata"), ("XLV", "XLV", "candidata"), ("NUEVO", "Sin precios", "referencia")])
    rng = np.random.default_rng(7)
    fechas = pd.bdate_range("2015-01-01", "2026-12-08")
    acwi = 100 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(fechas)))
    xlv = 100 * np.cumprod(np.r_[1, 1 + 0.6 * (acwi[1:] / acwi[:-1] - 1)])
    filas = [(t, f.strftime("%Y-%m-%d"), float(v)) for t, serie in (("ACWI", acwi), ("XLV", xlv))
             for f, v in zip(fechas, serie)]
    con.executemany("INSERT INTO precios_candidatas (ticker, fecha, cierre_usd) VALUES (?, ?, ?);", filas)
    a = r.analisis_etf(con, HOY)
    por = {x["ticker"]: x for x in a["activos"]}
    assert por["NUEVO"]["sin_datos"] is True
    assert por["XLV"]["contra_acwi"]["beta"] == pytest.approx(0.6, abs=0.03)
    assert por["XLV"]["contra_acwi"]["hasta"] == "2026-11"
    assert a["matriz_correlacion"]["tickers"] == ["ACWI", "XLV"]
    assert not por["ACWI"]["confianza_baja"]


def test_frontera_extra_fuera_de_la_watchlist(tmp_path):
    con = _base(tmp_path)
    with pytest.raises(ValueError, match="No están en la watchlist: ZZZ"):
        analisis_frontera_rv(con, {}, extra=["ZZZ"], hasta=HOY)
