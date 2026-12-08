"""
Casos de prueba del calculo de las series mensuales por clase de activo (v2.61,
2026-11-21): calendario de fin de mes, cierre con tolerancia (sin rellenar),
bono sintetico de plazo constante (y cupon 0 en default), encadenamiento del
S&P Merval al MSCI Merval, alquiler arrastrado del real estate, retorno real
con el CPI, indice y confianza. v2.68: dolar por tramos (1 a 1, CCL implicito
en GGAL, CCL de PWOS), Merval desde 1999, carry en pesos, Tesoro de EE.UU.
sintetico, clases anuales y trimestrales, validacion contra el ETF y
rentabilidad de CABA. Sin red y sin base: `leer_serie` y el CCL de `precios`
se reemplazan por series en memoria.

Uso:
    python test_series_clases_activo.py      (o pytest)
"""
from contextlib import contextmanager
from datetime import date

import series_clases_activo as sca


@contextmanager
def series_falsas(datos: dict):
    """Reemplaza indicadores_macro.leer_serie por series en memoria."""
    original = sca.im.leer_serie

    def leer(con, clave, desde=None, hasta=None):
        return [(f, v) for f, v in datos.get(clave, [])
                if (desde is None or f >= desde) and (hasta is None or f <= hasta)]
    original_ccl = sca._ccl_diario
    sca.im.leer_serie = leer
    sca._ccl_diario = lambda con: list(datos.get("USD_CCL", []))
    try:
        yield
    finally:
        sca.im.leer_serie = original
        sca._ccl_diario = original_ccl


def test_calendario():
    assert sca.fin_de_mes("2024-02") == date(2024, 2, 29)
    assert sca.mes_siguiente("2025-12") == "2026-01" and sca.mes_anterior("2026-01") == "2025-12"
    assert sca.meses_entre("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]
    assert sca.ultimo_mes_cerrado(date(2026, 11, 21)) == "2026-10"
    assert sca.ultimo_mes_cerrado(date(2026, 12, 1)) == "2026-11"     # el 30-11 ya paso
    assert sca.meses_de_diferencia("2025-11", "2026-02") == 3


def test_cierre_mensual_no_rellena():
    serie = [("2026-01-15", 1.0), ("2026-01-30", 2.0),      # cierre: 30-01 (dentro de los ultimos 7 dias)
             ("2026-02-10", 3.0),                            # febrero: el ultimo dato es del 10 -> sin cierre
             ("2026-03-25", 4.0)]                            # 25-03: el limite es el 25 -> entra
    assert sca.cierre_mensual(serie) == {"2026-01": 2.0, "2026-03": 4.0}


def test_bono_constante():
    # Sin cambio de rendimiento: el retorno es el devengamiento de un mes, (1+y)^(1/12) - 1.
    r = sca.retorno_bono_constante(0.10, 0.10, 7)
    assert abs(r - (1.10 ** (1 / 12) - 1)) < 1e-12
    # Una suba fuerte pega mas en el de 7 anios que en el de 2, y menos que la duration lineal (convexidad).
    r7, r2 = sca.retorno_bono_constante(0.10, 0.27, 7), sca.retorno_bono_constante(0.10, 0.27, 2)
    assert -0.55 < r7 < -0.45 and r2 > r7
    assert r7 > 0.10 / 12 - 4.6 * 0.17
    # En default (cupon 0) solo el cambio de precio: sin cambio de rendimiento, 0.
    assert abs(sca.retorno_bono_constante(0.30, 0.30, 7, en_default=True)) < 1e-12
    assert sca.retorno_bono_constante(0.30, 0.40, 7, True) < sca.retorno_bono_constante(0.30, 0.40, 7) < 0


def test_ventanas_de_default():
    assert sca.en_ventana_default("2001-12") and sca.en_ventana_default("2005-06")
    assert sca.en_ventana_default("2020-04") and sca.en_ventana_default("2020-08")
    assert not sca.en_ventana_default("2001-11") and not sca.en_ventana_default("2005-07")
    assert not sca.en_ventana_default("2020-03") and not sca.en_ventana_default("2020-09")


def test_rf_sintetica_marca_default_y_faltante():
    datos = {"ust_10y_pct": [("2020-02-28", 1.5), ("2020-03-31", 0.7), ("2020-04-30", 0.6), ("2020-06-30", 0.7)],
             "riesgo_pais": [("2020-02-28", 2283), ("2020-03-31", 3803), ("2020-04-30", 3900), ("2020-06-30", 2500)]}
    with series_falsas(datos):
        r = sca._retornos_rf(None, 7)
    assert r["2020-03"][1] == [] and r["2020-03"][0] < -0.25
    assert r["2020-04"][1] == ["default"]
    assert r["2020-05"] == (None, ["faltante"])                     # mayo sin cierre: no se inventa
    assert r["2020-06"] == (None, ["faltante"])                     # el mes anterior falta


def test_tasa_del_mes_anterior():
    r = sca._retornos_tasa({"2026-01": 12.0, "2026-03": 6.0})
    assert abs(r["2026-02"][0] - 0.01) < 1e-12
    assert r["2026-03"] == (None, ["faltante"])
    assert abs(r["2026-04"][0] - 0.005) < 1e-12


def test_merval_encadena_retornos_en_el_cambio_de_indice():
    datos = {
        # S&P Merval en USD (derivado) y en pesos: CCL del 16-10 = 2.200.000 / 1.100 = 2.000.
        "merval_usd_ccl": [("2026-08-31", 900.0), ("2026-09-30", 1000.0), ("2026-10-16", 1100.0)],
        "merval": [("2026-10-16", 2_200_000.0)],
        # MSCI Merval en USD: base 100.000 / 2.000 = 50 el 16-10; 55 a fin de octubre, 60.5 a fin de noviembre.
        "msci_merval_usd_ccl": [("2026-10-19", 51.0), ("2026-10-30", 55.0), ("2026-11-30", 60.5)],
    }
    with series_falsas(datos):
        r = sca._retornos_merval(None)
    assert abs(r["2026-09"][0] - (1000 / 900 - 1)) < 1e-12
    assert r["2026-10"][1] == ["cambio_de_indice"]
    assert abs(r["2026-10"][0] - (1.1 * 1.1 - 1)) < 1e-12         # +10 % S&P y +10 % MSCI desde su base
    assert abs(r["2026-11"][0] - 0.10) < 1e-12


def test_real_estate_alquiler_arrastrado():
    precio = [(f"{m}-01", 2000.0) for m in sca.meses_entre("2024-01", "2024-10")]
    rent = [("2024-01-01", 6.0), ("2024-08-01", 4.8)]
    with series_falsas({"ucema_caba_cierre_usd_m2": precio, "zpindex_caba_rentabilidad_pct": rent}):
        r = sca._retornos_real_estate(None)
    assert r["2024-02"][1] == [] and abs(r["2024-02"][0] - 0.005) < 1e-12   # 6 % / 12, del mes de referencia
    assert r["2024-07"][1] == ["alquiler_arrastrado_5m"] and abs(r["2024-07"][0] - 0.005) < 1e-12
    assert r["2024-08"][1] == ["alquiler_arrastrado_6m"]
    assert r["2024-09"][1] == [] and abs(r["2024-09"][0] - 0.004) < 1e-12   # el de agosto (4,8 %)
    precio_largo = [(f"{m}-01", 2000.0) for m in sca.meses_entre("2024-01", "2024-09")]
    with series_falsas({"ucema_caba_cierre_usd_m2": precio_largo, "zpindex_caba_rentabilidad_pct": rent[:1]}):
        r = sca._retornos_real_estate(None)
    assert r["2024-09"] == (None, ["faltante", "sin_alquiler"])        # 7 meses de antiguedad: no


def test_armar_clase_indice_real_y_confianza():
    retornos = {"2026-01": (0.10, []), "2026-02": (None, ["faltante"]), "2026-03": (-0.05, []),
                "2026-04": (0.02, []), "2026-05": (0.01, [])}
    infl = {"2026-01": 0.01, "2026-03": 0.0, "2026-05": 0.0}
    c = sca.armar_clase("rv_global_sp500", retornos, infl, hasta="2026-04")
    assert [m["mes"] for m in c["meses"]] == ["2026-01", "2026-02", "2026-03", "2026-04"]   # mayo: no cerro
    assert c["meses_faltantes"] == ["2026-02"] and c["indice_con_huecos"]
    assert abs(c["meses"][0]["indice"] - 110) < 1e-9 and c["meses"][1]["indice"] is None
    assert abs(c["meses"][2]["indice"] - 104.5) < 1e-9
    assert abs(c["meses"][0]["retorno_real"] - (1.10 / 1.01 - 1)) < 1e-12
    assert c["meses"][3]["retorno_real"] is None and "sin_cpi" in c["meses"][3]["marcas"]
    assert c["meses_con_dato"] == 3 and c["confianza"] == "baja"
    assert sca.confianza(120) == "alta" and sca.confianza(119) == "media" and sca.confianza(36) == "media"
    assert sca.confianza(35) == "baja"


def test_real_estate_confianza_forzada():
    retornos = {m: (0.01, []) for m in sca.meses_entre("2018-01", "2026-10")}   # 106 meses: seria media
    c = sca.armar_clase("real_estate_caba", retornos, {}, hasta="2026-10", incluir_meses=False)
    assert c["confianza"] == "baja" and "sería media" in c["confianza_motivo"] and "meses" not in c


def test_dolar_largo_por_tramos():
    datos = {"ggal_ba_ars": [("2001-12-28", 14.5), ("2012-12-28", 7.0)],
             "ggal_adr_usd": [("2001-12-28", 100.0), ("2012-12-28", 10.0)],      # 14,5 x 10 / 100 = 1,45
             "USD_CCL": [("2012-12-28", 6.9), ("2013-01-31", 7.68)]}
    with series_falsas(datos):
        d = sca.dolar_largo(None)
    assert d["1998-12"] == (1.0, "dolar_1a1") and d["2001-11"] == (1.0, "dolar_1a1")
    assert d["2001-12"] == (1.45, "dolar_ccl_implicito")
    assert d["2012-12"] == (7.0, "dolar_ccl_implicito")         # el CCL de PWOS de 2012 no se usa
    assert d["2013-01"] == (7.68, "dolar_ccl")
    assert "2002-01" not in d                                    # sin cierre de GGAL: sin dato, no se rellena
    assert sca._marcas_dolar(d, "2001-12") == ["dolar_ccl_implicito", "cambio_de_dolar"]
    assert sca._marcas_dolar(d, "2013-01") == ["cambio_de_dolar"]
    assert sca._marcas_dolar(d, "2001-11") == ["dolar_1a1"]


def test_merval_desde_1999_con_el_dolar_de_cada_tramo():
    datos = {"merval": [("2001-10-31", 200.0), ("2001-11-30", 220.0), ("2001-12-28", 290.0)],
             "ggal_ba_ars": [("2001-12-28", 14.5)], "ggal_adr_usd": [("2001-12-28", 100.0)]}
    with series_falsas(datos):
        r = sca._retornos_merval(None)
    assert abs(r["2001-11"][0] - 0.10) < 1e-12 and r["2001-11"][1] == ["dolar_1a1"]
    assert abs(r["2001-12"][0] - (290 / 1.45 / 220 - 1)) < 1e-12
    assert r["2001-12"][1] == ["dolar_ccl_implicito", "cambio_de_dolar"]


def test_carry_en_pesos():
    datos = {"tasa_depositos_30d_pct": [("2001-11-01", 10.0), ("2001-11-30", 14.0), ("2001-12-03", 30.0)],
             "ggal_ba_ars": [("2001-12-28", 15.0)], "ggal_adr_usd": [("2001-12-28", 100.0)]}
    with series_falsas(datos):
        r = sca._retornos_carry(None)
    assert abs(r["2001-12"][0] - (1.01 / 1.5 - 1)) < 1e-12       # 12 % promedio de nov / 12, dolar 1 -> 1,5
    assert r["2001-12"][1] == ["dolar_ccl_implicito", "cambio_de_dolar", "corralito"]
    assert "2002-01" not in r                                      # despues del ultimo dolar: no hay mes
    datos["ggal_ba_ars"].append(("2002-02-28", 20.0))
    datos["ggal_adr_usd"].append(("2002-02-28", 100.0))
    with series_falsas(datos):
        r = sca._retornos_carry(None)
    assert r["2002-01"] == (None, ["faltante"])                    # sin dolar ni tasa de enero: no se rellena
    assert r["2002-02"] == (None, ["faltante"])                    # el mes anterior falta


def test_tesoro_sintetico():
    datos = {"dgs10_pct": [("1999-01-29", 4.0), ("1999-02-26", 4.0), ("1999-03-31", 5.0)]}
    with series_falsas(datos):
        r = sca._retornos_ust(None, "dgs10_pct", 10)
    efectivo = 1.02 ** 2 - 1                                       # 4 % semestral -> efectivo anual
    assert abs(r["1999-02"][0] - ((1 + efectivo) ** (1 / 12) - 1)) < 1e-12
    assert r["1999-03"][0] < -0.06                                 # +1 punto en 10 anios: cae ~7 %


def test_retornos_periodicos_anual_y_trimestral():
    anual = sca.retornos_periodicos({"2001-12": 891.0, "2002-12": 505.0, "2004-12": 813.0}, 12)
    assert abs(anual["2002-12"][0] - (505 / 891 - 1)) < 1e-12
    assert anual["2003-12"] == (None, ["faltante"]) and anual["2004-12"] == (None, ["faltante"])
    trim = sca.retornos_periodicos({"2016-06": 2393.0, "2016-09": 2433.0}, 3)
    assert list(trim) == ["2016-09"] and abs(trim["2016-09"][0] - (2433 / 2393 - 1)) < 1e-12


def test_armar_clase_periodica():
    retornos = {"2002-12": (-0.4, []), "2003-12": (None, ["faltante"]), "2004-12": (0.35, [])}
    infl = {sca.sumar_meses("2002-12", -k): 0.001 for k in range(12)}
    c = sca.armar_clase_periodica("real_estate_caba_gcba", retornos, infl, hasta="2026-10")
    assert c["frecuencia"] == "anual" and c["desde"] == "2002" and c["hasta"] == "2004"
    assert c["periodos_faltantes"] == ["2003"] and c["confianza"] == "media"
    f = c["meses"]
    assert f[0]["periodo"] == "2002" and f[0]["fecha"] == "2002-12-31"
    assert abs(f[0]["retorno_real"] - (0.6 / 1.001 ** 12 - 1)) < 1e-12
    assert f[2]["retorno_real"] is None and "sin_cpi" in f[2]["marcas"]
    assert abs(f[2]["indice"] - 60 * 1.35) < 1e-9
    assert sca.etiqueta_periodo("2018-09", "trimestral") == "2018-T3"


def test_validacion_contra_etf():
    meses = sca.meses_entre("2003-01", "2005-12")
    sint = {m: (0.01 if i % 2 else -0.005, []) for i, m in enumerate(meses)}
    v = sca.validacion_contra_etf(sint, dict(sint), "IEF", hasta="2026-10")
    assert v["correlacion_mensual"] == 1.0 and v["diferencia_anual_media_pp"] == 0 and v["anios_completos"] == 3
    corto = sca.validacion_contra_etf({"2003-01": (0.01, [])}, {"2003-01": (0.01, [])}, "TLT", hasta="2026-10")
    assert "sin dato suficiente" in corto["estado"]


def test_rentabilidad_caba_por_tramos():
    datos = {"idecba_caba_alquiler_2amb_ars": [("2010-12-01", 2000.0), ("2018-07-01", 13000.0),
                                                ("2018-08-01", 13000.0), ("2018-09-01", 13000.0)],
             "gcba_caba_2amb_unidad_usd": [("2010-12-01", 80000.0)],
             "idecba_caba_usados_2amb_unidad_usd": [("2018-09-01", 120000.0), ("2020-09-01", 115000.0)],
             "zpindex_caba_rentabilidad_pct": [("2020-06-01", 9.9), ("2020-07-01", 2.1)],
             "ggal_ba_ars": [("2010-12-31", 40.0), ("2018-07-31", 280.0), ("2018-08-31", 370.0),
                             ("2018-09-28", 400.0)],
             "ggal_adr_usd": [("2010-12-31", 100.0), ("2018-07-31", 100.0), ("2018-08-31", 100.0),
                              ("2018-09-28", 100.0)]}
    datos["USD_CCL"] = [("2018-07-31", 28.0), ("2018-08-31", 37.0), ("2018-09-28", 40.0)]
    with series_falsas(datos):
        r = sca.rentabilidad_caba(None, hasta="2026-10")
    p = {x["periodo"]: x for x in r["periodos"]}
    assert abs(p["2010"]["rentabilidad_bruta_pct"] - round(2000 * 12 / (80000 * 4.0) * 100, 2)) < 1e-9
    assert abs(p["2018-T3"]["rentabilidad_bruta_pct"] - round(13000 * 12 / (120000 * 35.0) * 100, 2)) < 1e-9
    assert "2020-T3" not in p                       # desde 2020-07 manda Zonaprop (sin superponer tramos)
    assert "2020-06" not in p and p["2020-07"]["tramo"] == "zonaprop"
    assert r["confianza"] == "baja" and "contexto" in r["uso"]


def test_peor_12m():
    meses = [{"mes": f"m{i}", "retorno_nominal": r} for i, r in enumerate([0.0] * 3 + [-0.1] * 12 + [0.05] * 3)]
    mes, r = sca.peor_12m(meses)
    assert mes == "m14" and abs(r - (0.9 ** 12 - 1)) < 1e-12


def main():
    pruebas = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    for p in pruebas:
        p()
        print(f"  OK  {p.__name__}")
    print(f"\nOK -- {len(pruebas)} casos de prueba de las series por clase de activo (v2.61 + v2.68)")


if __name__ == "__main__":
    main()
