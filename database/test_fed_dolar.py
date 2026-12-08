"""
Casos de prueba del ticket «Trayectoria esperada de la Fed y diferencial de
tasas» (v2.72, 2026-12-04): calendario oficial del FOMC, FedWatch de 6 meses
(cadena y árbol de CME), dot plot por edición de ALFRED, diferencial con los
pesos del DXY, régimen de lo que descuenta el mercado y la tabla del FedWatch.
Sin red ni base real.

Uso:
    python -m pytest test_fed_dolar.py
"""
import math
import sqlite3
from datetime import date

import cargar_indicadores_macro as cim
import fedwatch as fw
import indicadores_macro as im
from create_schema import TABLES

HTML_FOMC = """
<h4>2026 FOMC Meetings</h4>
<div class="fomc-meeting__month"><strong>October</strong></div><div class="fomc-meeting__date">27-28</div>
<div class="fomc-meeting__month"><strong>December</strong></div><div class="fomc-meeting__date">8-9*</div>
<div class="fomc-meeting__month"><strong>Apr/May</strong></div><div class="fomc-meeting__date">30-1</div>
<div class="fomc-meeting__month"><strong>August</strong></div><div class="fomc-meeting__date">(notation vote)</div>
<h4>2027 FOMC Meetings</h4>
<div class="fomc-meeting__month"><strong>January</strong></div><div class="fomc-meeting__date">26-27</div>
<div class="fomc-meeting__month"><strong>November</strong></div><div class="fomc-meeting__date">16-17</div>
"""

# Precios de liquidacion reales de CME de la rueda del 2026-12-03.
SETTLE = {"DEC 26": 95.9275, "JAN 27": 95.825, "FEB 27": 95.665, "MAR 27": 95.58, "APR 27": 95.475,
          "MAY 27": 95.395, "JUN 27": 95.325}
REUNIONES = [date(2026, 12, 9), date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28)]


def test_calendario_oficial():
    cal = fw.parsear_calendario(HTML_FOMC)
    assert [(r["fecha"].isoformat(), r["sep"]) for r in cal] == [
        ("2026-05-01", False), ("2026-10-28", False), ("2026-12-09", True),
        ("2027-01-27", None), ("2027-11-17", None)]          # 2027 sin «*»: proyecciones sin marcar


def test_cadena_rueda_real_del_03_12():
    filas = fw.cadena(SETTLE, REUNIONES, 3.89, 3.75)
    assert [f["reunion"] for f in filas] == [r.isoformat() for r in REUNIONES]
    dic = filas[0]
    # 9 dias a la EFFR (el dia de la reunion va con la tasa previa) y 22 a la posterior.
    assert math.isclose(dic["tasa_implicita_post"], (4.0725 * 31 - 3.89 * 9) / 22, abs_tol=1e-4)
    assert dic["probabilidades"] == {"4.00%-4.25%": 97.1, "4.25%-4.50%": 2.9}
    assert dic["prob_suba"] == 100.0 and dic["prob_baja"] == 0.0
    # Marzo: febrero no tiene reunion y es posterior a la de enero -> previa = futuro de febrero.
    assert filas[2]["origen_previa"] == "futuro FEB 27"
    # Abril (28/30): quedan 2 dias -> la posterior es el futuro de mayo entero.
    assert filas[3]["origen_post"] == "futuro MAY 27" and math.isclose(filas[3]["tasa_implicita_post"], 4.605)
    assert math.isclose(fw.subas_esperadas(filas, 3.89), (4.605 - 3.89) / 0.25)
    for f in filas:
        assert math.isclose(f["prob_baja"] + f["prob_sin_cambio"] + f["prob_suba"], 100.0, abs_tol=0.15)


def test_arbol_combina_las_reuniones():
    # Dos reuniones con medio escalon cada una: 25 % sin cambio, 50 % una suba, 25 % dos.
    settle = {"JAN 27": 100 - (4.0 * 27 + 4.125 * 4) / 31, "FEB 27": 100 - 4.125, "MAR 27": 100 - (4.125 * 17 + 4.25 * 14) / 31}
    filas = fw.cadena(settle, [date(2027, 1, 27), date(2027, 3, 17)], 4.0, 3.875)
    assert math.isclose(filas[0]["movimientos"], 0.5, abs_tol=1e-6)
    assert filas[1]["origen_previa"] == "futuro FEB 27"
    assert filas[1]["probabilidades"] == {"3.88%-4.13%": 25.0, "4.13%-4.38%": 50.0, "4.38%-4.63%": 25.0}


def test_cadena_corta_sin_futuro():
    assert fw.cadena({"DEC 26": 95.9}, REUNIONES, 3.89, 3.75)[-1]["reunion"] == "2026-12-09"
    assert fw.cadena({}, REUNIONES, 3.89, 3.75) == []


def test_sumar_meses():
    assert fw.sumar_meses(date(2026, 12, 3), 6) == date(2027, 6, 3)
    assert fw.sumar_meses(date(2026, 8, 31), 6) == date(2027, 2, 28)


def test_dot_plot_por_edicion():
    obs = [  # observaciones de ALFRED con su periodo de vigencia
        {"date": "2025-01-01", "value": "3.6", "realtime_start": "2025-09-17", "realtime_end": "2026-03-17"},
        {"date": "2026-01-01", "value": "3.4", "realtime_start": "2025-09-17", "realtime_end": "2026-06-16"},
        {"date": "2026-01-01", "value": "3.8", "realtime_start": "2026-06-17", "realtime_end": "2026-09-15"},
        {"date": "2026-01-01", "value": "4.1", "realtime_start": "2026-09-16", "realtime_end": "9999-12-31"},
        {"date": "2027-01-01", "value": "4.1", "realtime_start": "2026-09-16", "realtime_end": "9999-12-31"},
        {"date": "2025-01-01", "value": ".", "realtime_start": "2026-03-18", "realtime_end": "9999-12-31"},
    ]
    r = cim.ediciones_dot_plot(obs, ["2025-09-17", "2026-03-18", "2026-09-16"])
    assert r["fed_dot_fin_anio"] == [("2025-09-17", 3.6), ("2026-03-18", 3.4), ("2026-09-16", 4.1)]
    assert r["fed_dot_anio_sig"] == [("2025-09-17", 3.4), ("2026-09-16", 4.1)]


def test_fed_tasa_politica_meta_y_banda(monkeypatch):
    series = {"DFEDTARU": [("2008-12-16", 0.25), ("2026-12-04", 4.0)],
              "DFEDTARL": [("2008-12-16", 0.0), ("2026-12-04", 3.75)],
              "DFEDTAR": [("2008-12-15", 1.0), ("2008-12-16", 1.0)]}
    monkeypatch.setattr(cim, "fred_serie", lambda s, desde: series[s])
    assert cim.fed_tasa_politica(None) == [("2008-12-15", 1.0), ("2008-12-16", 0.125), ("2026-12-04", 3.875)]


def test_diferencial_con_pesos_del_dxy():
    comp = {"tasa_bce": [("2026-12-01", 2.5)], "tasa_boj": [("2026-12-01", 1.25)], "tasa_boe": [("2026-12-01", 4.0)],
            "tasa_boc": [("2026-12-01", 2.5)], "tasa_riksbank": [("2026-12-01", 2.0)],
            "tasa_snb": [("2026-12-01", 0.0), ("2026-12-02", 0.0)]}
    out = im.diferencial_tasas([("2026-12-01", 3.875), ("2026-12-02", 3.875)], comp)
    resto = 0.576 * 2.5 + 0.136 * 1.25 + 0.119 * 4 + 0.091 * 2.5 + 0.042 * 2
    assert len(out) == 1 and math.isclose(out[0][1], 3.875 - resto)      # el 02-12 le faltan tasas
    assert math.isclose(sum(im.PESOS_DXY.values()), 1.0)


def test_regimen_descuento():
    assert [im.regimen_descuento(v) for v in (0.97, 0.75, 0.25, 0.1, 0.0, -0.2, None)] == [
        "descuenta subas", "neutral", "neutral", "entre neutral y bajas", "entre neutral y bajas",
        "descuenta bajas", None]


def _fila(fecha, reunion, prob_suba=100.0):
    return {"fecha_dato": fecha, "reunion": reunion, "contrato": "DEC 26", "tasa_previa": 3.89,
            "origen_previa": "EFFR vigente", "tasa_implicita_post": 4.1472, "origen_post": "futuro DEC 26",
            "movimientos": 1.03, "prob_baja": 0.0, "prob_sin_cambio": 100.0 - prob_suba, "prob_suba": prob_suba,
            "probabilidades": {"4.00%-4.25%": 97.1}, "mas_probable": "4.00%-4.25%", "effr": 3.89,
            "target_low": 3.75, "calendario": "oficial", "reporte_cme": "Final"}


def test_guardar_fedwatch_no_pisa_otras_ruedas():
    con = sqlite3.connect(":memory:")
    con.execute(next(s for n, s, _ in TABLES if n == "fedwatch_reuniones"))
    assert cim.guardar_fedwatch(con, {"fedwatch_reuniones": [_fila("2026-12-03", "2026-12-09")]}) == \
        "fedwatch_reuniones: 1 nuevas, 0 actualizadas"
    assert cim.guardar_fedwatch(con, {"fedwatch_reuniones": [_fila("2026-12-03", "2026-12-09")]}) == \
        "fedwatch_reuniones: 0 nuevas, 0 actualizadas"
    assert cim.guardar_fedwatch(con, {"fedwatch_reuniones": [_fila("2026-12-04", "2026-12-09", 90.0)]}) == \
        "fedwatch_reuniones: 1 nuevas, 0 actualizadas"
    assert con.execute("SELECT fecha_dato, prob_suba FROM fedwatch_reuniones ORDER BY fecha_dato;").fetchall() == \
        [("2026-12-03", 100.0), ("2026-12-04", 90.0)]
