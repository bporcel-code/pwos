"""Tests del ingreso contra metas (2026-12-08): semaforo, % de metas con y sin
alquileres, factores de CPI y configuracion. Sin la base real."""
import sqlite3

import pytest

import configuracion
import ingreso_metas as im


def test_semaforo_bordes():
    assert im.semaforo(100.0) == "verde"
    assert im.semaforo(99.9) == "amarillo"
    assert im.semaforo(75.0) == "amarillo"
    assert im.semaforo(74.9) == "rojo"
    assert im.semaforo(None) == "gris"


def test_contra_metas_con_y_sin_alquileres():
    metas = [{"id": "m0", "nombre": "Meta A", "usd_mes": 300.0}, {"id": "m1", "nombre": "Meta B", "usd_mes": 600.0}]
    r = im._contra_metas(3600.0, 900.0, metas, "m0")
    assert r[0]["pct"] == 100.0 and r[0]["semaforo"] == "verde" and r[0]["vigente"]
    assert r[0]["pct_sin_alquileres"] == 75.0 and r[0]["semaforo_sin_alquileres"] == "amarillo"
    assert r[1]["pct"] == 50.0 and r[1]["semaforo"] == "rojo" and not r[1]["vigente"]


def test_factores_cpi():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE macro_historico (id INTEGER PRIMARY KEY, clave TEXT, fecha TEXT, valor REAL);")
    con.executemany("INSERT INTO macro_historico (clave, fecha, valor) VALUES ('us_cpi_nivel', ?, ?);",
                    [("2026-01-01", 300.0), ("2026-10-01", 330.0)])
    f, ref = im.factores_cpi(con, ["2026-01", "2026-10", "2026-11"])
    assert f["2026-01"] == pytest.approx(1.1)  # un dolar de enero vale 1,1 de octubre
    assert f["2026-10"] == 1.0
    assert f["2026-11"] == 1.0 and ref == {"mes_cpi": "2026-10", "meses_sin_cpi": ["2026-11"]}
    vacio = sqlite3.connect(":memory:")
    vacio.execute("CREATE TABLE macro_historico (id INTEGER PRIMARY KEY, clave TEXT, fecha TEXT, valor REAL);")
    f, ref = im.factores_cpi(vacio, ["2026-01"])
    assert f == {"2026-01": 1.0} and ref["mes_cpi"] is None


def test_config_metas_vigente_invalida_cae_en_la_primera(monkeypatch):
    monkeypatch.setattr(configuracion, "get", lambda clave, default=None: {
        "metas": [{"id": "a", "nombre": "A", "usd_mes": 100}, {"id": "b", "nombre": "B", "usd_mes": 200}],
        "vigente": "zzz"} if clave == "metas_renta" else default)
    cfg = im.config_metas()
    assert cfg["vigente"] == "a" and cfg["pf_instrumento_por_contenedor"] == {}


def test_sumar_meses():
    assert im._mes_suma("2026-12", 1) == "2027-01"
    assert im._mes_suma("2026-01", -12) == "2025-01"
    from datetime import date
    assert im._sumar_meses_fecha(date(2026, 12, 8), 12) == date(2027, 12, 8)
