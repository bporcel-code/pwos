"""Tests de las alarmas de la tesis de cartera (2026-12-08): trayectoria,
cierres de trimestre, ventana movil, fuente del interes y validaciones de
proxima_revision y de los umbrales de cartera. Sin la base real."""
import sqlite3
from datetime import date

import pytest

import alarmas_cartera as ac
import ingreso_cartera as ic
import tesis_cartera
import tesis_umbrales


TR = {"base_fecha": date(2026, 1, 1), "base_usd_anio": 4000.0, "aporte_usd_anio": 6000.0, "tasa_anual": 0.05,
      "meta_nombre": "Meta X", "meta_usd_anio": 6000.0}


def test_trayectoria_base_y_crecimiento():
    assert ac.trayectoria(date(2026, 1, 1), TR) == 4000.0
    assert ac.trayectoria(date(2025, 6, 1), TR) == 4000.0  # antes de la base, la base
    un_anio = 4000 + 0.05 * (6000 + 4000)
    assert ac.trayectoria(date(2027, 1, 1), TR) == pytest.approx(un_anio, abs=2)
    medio = ac.trayectoria(date(2026, 7, 2), TR)            # lineal dentro del año
    assert 4000 < medio < un_anio
    # La meta (6.000/año) se cruza en el cuarto año: 4.500, 5.025, 5.576, 6.155.
    assert ac.trayectoria(date(2029, 1, 1), TR) < TR["meta_usd_anio"] < ac.trayectoria(date(2030, 1, 1), TR)


def test_config_trayectoria(monkeypatch):
    cfg = {"metas": [{"id": "m1", "nombre": "Meta 1", "usd_mes": 500}],
           "trayectoria": {"base_fecha": "2026-01-01", "base_usd_anio": 4000, "aporte_usd_anio": 6000,
                           "tasa_anual": 0.05, "meta": "m1"}}
    monkeypatch.setattr(ac.configuracion, "get", lambda clave, default=None: cfg if clave == "metas_renta" else default)
    tr = ac.config_trayectoria()
    assert tr["base_fecha"] == date(2026, 1, 1) and tr["meta_nombre"] == "Meta 1" and tr["meta_usd_anio"] == 6000.0
    del cfg["trayectoria"]["tasa_anual"]                    # incompleta: no se adivina
    assert ac.config_trayectoria() is None


def test_ritmo_sin_trayectoria_queda_sin_dato(monkeypatch):
    monkeypatch.setattr(ac, "config_trayectoria", lambda: None)
    r = ac.ritmo(None, date(2026, 12, 8))
    assert r["valor"] is None and r["detalle"].startswith("sin dato")


def test_cierres_trimestre():
    assert ac._cierres_trimestre(date(2026, 12, 8), date(2026, 12, 30)) == []
    assert ac._cierres_trimestre(date(2026, 12, 8), date(2027, 7, 1)) == [
        date(2026, 12, 31), date(2027, 3, 31), date(2027, 6, 30)]


def test_ventana_movil():
    assert ic.desde_meses_antes(date(2026, 12, 8), 12) == date(2025, 12, 9)
    assert ic.desde_meses_antes(date(2026, 12, 31), 3) == date(2026, 10, 1)
    assert ic.desde_meses_antes(date(2027, 5, 31), 3) == date(2027, 3, 1)  # 28-02 + 1


def test_fuente_interes():
    assert ic._fuente_interes("Crédito por intereses de Plazo Fijo", "USD") == "interes_plazo_fijo"
    assert ic._fuente_interes("Interes por capitalización", "USD") == "interes_cuenta"
    assert ic._fuente_interes("Crédito por intereses de Plazo Fijo", "ARS") == "interes_pesos"
    assert "interes_pesos" not in ic.FUENTES


def _con():
    con = sqlite3.connect(":memory:")
    con.execute("""CREATE TABLE tesis_cartera (id INTEGER PRIMARY KEY AUTOINCREMENT, fecha DATE NOT NULL,
        tesis TEXT NOT NULL, riesgos TEXT, conviccion TEXT, estado TEXT NOT NULL DEFAULT 'vigente',
        reflexion_final TEXT, fecha_reflexion DATE, creado_en TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        actualizado_en TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, proxima_revision DATE);""")
    con.execute("""CREATE TABLE tesis_bonos (id INTEGER PRIMARY KEY AUTOINCREMENT);""")
    con.execute("""CREATE TABLE tesis_umbrales (id INTEGER PRIMARY KEY AUTOINCREMENT, tesis_tabla TEXT NOT NULL,
        tesis_id INTEGER NOT NULL, indicador TEXT NOT NULL, operador TEXT NOT NULL, valor REAL NOT NULL,
        accion TEXT NOT NULL, creado_en TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP);""")
    return con


def test_proxima_revision_crear_editar_borrar():
    con = _con()
    tid = tesis_cartera.crear_tesis(con, fecha="2026-12-08", tesis="t", proxima_revision="2026-12-29")
    assert tesis_cartera.listar_tesis(con)[0]["proxima_revision"] == "2026-12-29"
    tesis_cartera.actualizar_tesis(con, tid, riesgos="r")  # sin la clave: no se toca
    assert tesis_cartera.listar_tesis(con)[0]["proxima_revision"] == "2026-12-29"
    tesis_cartera.actualizar_tesis(con, tid, proxima_revision="")  # "" borra
    assert tesis_cartera.listar_tesis(con)[0]["proxima_revision"] is None
    with pytest.raises(ValueError):
        tesis_cartera.actualizar_tesis(con, tid, proxima_revision="29/12/2026")


def test_umbral_de_cartera_solo_en_tesis_de_cartera():
    con = _con()
    tid = tesis_cartera.crear_tesis(con, fecha="2026-12-08", tesis="t")
    con.execute("INSERT INTO tesis_bonos DEFAULT VALUES;")
    assert tesis_umbrales.crear_umbral(con, tesis_tabla="cartera", tesis_id=tid, indicador="cartera_custodio_max_pct",
                                       operador="mayor_que", valor=50, accion="repartir")
    with pytest.raises(ValueError, match="indicador de cartera"):
        tesis_umbrales.crear_umbral(con, tesis_tabla="bonos", tesis_id=1, indicador="cartera_custodio_max_pct",
                                    operador="mayor_que", valor=50, accion="repartir")
