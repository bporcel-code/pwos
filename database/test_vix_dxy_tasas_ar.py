"""
Casos de prueba del ticket «VIX, DXY y tasas en pesos» (v2.71, 2026-12-04):
DXY recalculado con la formula de ICE, control Yahoo vs. H.10, tasa real ex
ante mensual y el grupo de tasas del BCRA. Sin red ni base real.

Uso:
    python -m pytest test_vix_dxy_tasas_ar.py
"""
import math

import cargar_indicadores_macro as cim
import indicadores_macro as im


def test_dxy_formula_de_ice():
    # Cotizaciones de la H.10 del 2026-11-23 (FRED).
    cot = {"DEXUSEU": {"2026-11-23": 1.0894}, "DEXJPUS": {"2026-11-23": 159.28},
           "DEXUSUK": {"2026-11-23": 1.3023}, "DEXCAUS": {"2026-11-23": 1.4367},
           "DEXSDUS": {"2026-11-23": 10.2961}, "DEXSZUS": {"2026-11-23": 0.8426}}
    [(f, v)] = cim.dxy_formula(cot)
    esperado = (50.14348112 * 1.0894 ** -0.576 * 159.28 ** 0.136 * 1.3023 ** -0.119 * 1.4367 ** 0.091
                * 10.2961 ** 0.042 * 0.8426 ** 0.036)
    assert f == "2026-11-23" and math.isclose(v, esperado)
    assert 95 < v < 115     # orden de magnitud del DXY


def test_dxy_formula_solo_fechas_con_las_6():
    base = {s: {"2026-11-20": 1.0, "2026-11-23": 1.0} for s in cim.DXY_H10}
    del base["DEXSZUS"]["2026-11-20"]           # falta el franco suizo ese dia
    assert [f for f, _ in cim.dxy_formula(base)] == ["2026-11-23"]
    assert cim.dxy_formula({s: {} for s in cim.DXY_H10}) == []


def test_pesos_del_dxy_suman_1():
    assert math.isclose(sum(abs(e) for e in cim.DXY_H10.values()), 1.0)


def test_control_dxy():
    dxy = [("2026-11-20", 104.0), ("2026-11-23", 104.3), ("2026-12-04", 104.9)]
    h10 = [("2026-11-20", 103.9), ("2026-11-23", 104.0)]
    c = im.control_dxy(dxy, h10)
    assert c["control_fecha"] == "2026-11-23" and c["dxy_yahoo"] == 104.3 and c["dxy_h10"] == 104.0
    assert math.isclose(c["desvio_pct"], (104.3 / 104.0 - 1) * 100) and c["aviso"] is False
    c = im.control_dxy(dxy, [("2026-11-23", 103.5)])
    assert c["aviso"] is True                    # 0,77 % > 0,5 %
    assert im.control_dxy(dxy, []) is None


def test_tasa_real_mensual_ars():
    tea = [("2026-10-01", 27.0), ("2026-10-02", 29.0), ("2026-11-03", 26.96)]
    rem = [("2026-08-31", 21.0), ("2026-10-31", 21.8), ("2026-11-30", 23.5)]
    serie = dict(im.tasa_real_mensual_ars(tea, rem))
    assert set(serie) == {"2026-10-01", "2026-11-01"}       # agosto sin TAMAR: sin punto
    oct_ = ((1.28) ** (1 / 12) / (1.218) ** (1 / 12) - 1) * 100
    assert math.isclose(serie["2026-10-01"], oct_)
    assert serie["2026-11-01"] < 0.3 and serie["2026-10-01"] > 0.4


def test_tasa_real_sin_rem_no_hay_punto():
    # Septiembre con TAMAR y sin REM (el REM de sep-26 falta en la base): nada interpolado.
    assert im.tasa_real_mensual_ars([("2026-09-15", 27.0)], [("2026-10-31", 21.8)]) == []


def test_grupo_tasas_ars_pide_las_variables_correctas(monkeypatch):
    pedidas = []
    monkeypatch.setattr(cim, "bcra_serie", lambda v, desde: pedidas.append(v) or [("2026-12-02", float(v))])
    out = cim._grupo_tasas_ars("2026-11-01")
    assert pedidas == [44, 45, 7, 150]
    assert {k: v[0][1] for k, v in out.items()} == {"tamar_tna": 44.0, "tamar_tea": 45.0, "badlar_tna": 7.0,
                                                    "pases_terceros_1d_tna": 150.0}


def test_grupo_dxy_h10_usa_las_6_series(monkeypatch):
    pedidas = []
    monkeypatch.setattr(cim, "fred_serie", lambda s, desde: pedidas.append(s) or [("2026-11-23", 1.0)])
    out = cim._grupo_dxy_h10(None)
    assert sorted(pedidas) == sorted(cim.DXY_H10)
    assert out["dxy_h10"] == [("2026-11-23", cim.DXY_CONSTANTE)]
