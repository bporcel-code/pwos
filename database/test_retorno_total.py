"""
Tests de cobros_especie.py y retorno_total.py (ticket "Retorno total de bonos y
CEDEARs", 2026-11-30), todos sobre bases de PRUEBA (create_schema +
create_views) con datos ficticios en USD; no tocan ninguna base real.

Bono BX30 (USD, VN100): cupon de 2 el 30/03/2026, cupon 2 + amortizacion 50 el
30/09/2026 y cupon 1 + amortizacion 50 el 30/03/2027 (vencimiento). El broker
de prueba usa el formato de renta "generico" ("Renta BX30", "Dividendo CDXY").

Uso:  python -m pytest test_retorno_total.py -q
"""
from datetime import date

import pytest

import cobros_especie as ce
import renta_dividendos as rd
import retorno_total as rt
from create_schema import create_schema
from create_views import create_views
from valorizacion import solo_cierre

import sqlite3

HOY = date(2026, 10, 15)
BROKER = "BROKER PRUEBA"


def _activo(c, ticker, tipo):
    return c.execute("INSERT INTO activos (ticker, tipo, moneda_nominal) VALUES (?, ?, 'USD');",
                     (ticker, tipo)).lastrowid


def _operacion(c, cuenta, contenedor, activo, fecha, tipo, cantidad, monto, naturaleza="efectivo"):
    origen, destino = (cuenta, None) if tipo == "compra_activo" else (None, cuenta)
    if naturaleza == "en_especie":
        origen = destino = None
    mov = c.execute("INSERT INTO movimientos (fecha, tipo, cuenta_origen_id, cuenta_destino_id, monto, moneda, "
                    "descripcion, naturaleza) VALUES (?, ?, ?, ?, ?, 'USD', 'op', ?);",
                    (fecha, tipo, origen, destino, monto, naturaleza)).lastrowid
    c.execute("INSERT INTO operaciones_activos (movimiento_id, activo_id, contenedor_id, cantidad, precio_unitario, moneda) "
              "VALUES (?, ?, ?, ?, ?, 'USD');", (mov, activo, contenedor, cantidad, max(monto, 1.0) / cantidad))


def _renta(c, cuenta, fecha, monto, desc):
    return c.execute("INSERT INTO movimientos (fecha, tipo, cuenta_destino_id, monto, moneda, descripcion) "
                     "VALUES (?, 'renta', ?, ?, 'USD', ?);", (fecha, cuenta, monto, desc)).lastrowid


def _precio(c, activo, precio, fecha="2026-10-14"):
    c.execute("INSERT INTO precios (activo_id, fecha, precio, moneda, fuente) VALUES (?, ?, ?, 'USD', 'prueba');",
              (activo, fecha, precio))


def _bono(c, ticker):
    bono = _activo(c, ticker, "bono_soberano")
    c.execute("INSERT INTO bonos_referencia (activo_id, moneda_pago) VALUES (?, 'USD');", (bono,))
    for fecha, tipo, monto in (("2026-03-30", "interes", 2.0), ("2026-09-30", "interes", 2.0),
                               ("2026-09-30", "amortizacion", 50.0), ("2027-03-30", "interes", 1.0),
                               ("2027-03-30", "amortizacion", 50.0)):
        c.execute("INSERT INTO cronograma_pagos_bonos (activo_id, fecha_pago, tipo_pago, monto_por_vn) "
                  "VALUES (?, ?, ?, ?);", (bono, fecha, tipo, monto))
    return bono


@pytest.fixture
def base(tmp_path, monkeypatch):
    db = tmp_path / "prueba.db"
    create_schema(db)
    create_views(db)
    c = sqlite3.connect(db)
    broker = c.execute("INSERT INTO contenedores (nombre, tipo) VALUES (?, 'broker');", (BROKER,)).lastrowid
    usd = c.execute("INSERT INTO cuentas (contenedor_id, moneda, estado) VALUES (?, 'USD', 'disponible');",
                    (broker,)).lastrowid
    monkeypatch.setitem(rd._BROKERS, BROKER, {"formato_renta": "generico", "patrones_caucion": ["caucion"]})
    monkeypatch.setattr(ce, "_cobros_manuales", lambda: {})
    monkeypatch.setattr(ce, "_textos_sin_especie", lambda: ("interes saldo",))
    monkeypatch.setattr(ce.dashboard, "AMORTIZACIONES_CONFIRMADAS_MANUAL", {})
    monkeypatch.setattr(rt, "COSTO_ORIGEN_CANJE", {})
    monkeypatch.setattr(rt, "DIVIDENDOS_EN_ESPECIE_CONFIRMADOS", set())
    yield c, broker, usd
    c.close()


def _retorno(c, hoy=HOY):
    with solo_cierre():
        return rt.retorno_por_ticker(c, 1500.0, 1600.0, hoy)


def test_cobro_real_por_texto_y_teorico_sin_verificar(base):
    c, broker, usd = base
    bono = _bono(c, "BX30")
    _operacion(c, usd, broker, bono, "2026-01-10", "compra_activo", 1000, 600.0)
    _renta(c, usd, "2026-03-31", 20.0, "Renta BX30")   # real, con ticker
    _precio(c, bono, 55.0)                             # el 30/09 no llego ningun movimiento

    cobros = ce.cobros_por_especie(c, HOY)["cobros"]
    reales = [x for x in cobros if x["verificado"]]
    teoricos = [x for x in cobros if not x["verificado"]]
    assert [(x["fecha"], x["tipo"], x["monto"], x["metodo"]) for x in reales] == [("2026-03-31", "cupon", 20.0, "texto")]
    assert sorted((x["tipo"], round(x["monto"], 2)) for x in teoricos) == [("amortizacion", 500.0), ("cupon", 20.0)]

    f = _retorno(c)["BX30"]
    assert f["invertido_ciclo_usd"] == 600.0 and f["valor_hoy_usd"] == 550.0
    assert f["cobros_acumulados_usd"] == 540.0 and f["cobros_sin_verificar_usd"] == 520.0
    assert f["cobros_sin_verificar"] is True
    assert f["retorno_precio_pct"] == round((550 - 600) / 600 * 100, 2)
    assert f["retorno_total_pct"] == round((550 + 540 - 600) / 600 * 100, 2)
    assert f["tir_tenencia_pct"] is not None and f["tir_tenencia_pct"] > 0


def test_renta_sin_ticker_se_atribuye_por_cronograma_y_reparte(base):
    c, broker, usd = base
    bono = _bono(c, "BX30")
    _operacion(c, usd, broker, bono, "2026-01-10", "compra_activo", 1000, 600.0)
    m1 = _renta(c, usd, "2026-04-01", 19.5, "Renta")   # sin ticker, ~ cupon de 20
    m2 = _renta(c, usd, "2026-10-01", 515.0, "Renta")  # sin ticker, ~ 20 + 500
    r = ce.cobros_por_especie(c, HOY)
    assert r["a_confirmar"] == [] and r["sin_atribuir"] == []
    por_mov = {}
    for x in r["cobros"]:
        assert x["verificado"] and x["metodo"] == "cronograma_monto"
        por_mov.setdefault(x["movimiento_id"], []).append(x)
    assert [(x["tipo"], x["reparto"]) for x in por_mov[m1]] == [("cupon", False)]
    partes = {x["tipo"]: x for x in por_mov[m2]}
    assert partes["cupon"]["reparto"] and partes["amortizacion"]["reparto"]
    assert round(partes["cupon"]["monto"], 4) == round(515 * 20 / 520, 4)
    assert round(partes["cupon"]["monto"] + partes["amortizacion"]["monto"], 6) == 515.0


def test_empate_entre_dos_bonos_queda_a_confirmar(base):
    c, broker, usd = base
    for t in ("BX30", "BY30"):
        _operacion(c, usd, broker, _bono(c, t), "2026-01-10", "compra_activo", 1000, 600.0)
    mov = _renta(c, usd, "2026-04-01", 20.0, "Renta")
    r = ce.cobros_por_especie(c, HOY)
    assert [x["movimiento_id"] for x in r["a_confirmar"]] == [mov]
    assert r["a_confirmar"][0]["candidatos"] == ["BX30", "BY30"]
    # nadie se lo queda: los dos pagos del 30/03 siguen como teoricos
    assert not any(x["movimiento_id"] == mov for x in r["cobros"])
    assert sum(1 for x in r["cobros"] if x["fecha"] == "2026-03-30" and not x["verificado"]) == 2


def test_manual_y_texto_sin_especie_despues_del_vinculo(base, monkeypatch):
    c, broker, usd = base
    cedear = _activo(c, "CDXY", "cedear")
    _operacion(c, usd, broker, cedear, "2026-01-10", "compra_activo", 10, 1000.0)
    _precio(c, cedear, 100.0)
    vinculado = _renta(c, usd, "2026-05-02", 1.5, "Interes saldo")   # mismo texto que el interes...
    c.execute("INSERT INTO flujos_esperados (activo_id, contenedor_id, tipo_flujo, fecha_estimada, monto_estimado, "
              "moneda, origen_estimado, estado, movimiento_id) VALUES (?, ?, 'dividendo', '2026-05-01', 1.4, 'USD', "
              "'yfinance', 'cobrado', ?);", (cedear, broker, vinculado))
    _renta(c, usd, "2026-06-01", 0.3, "Interes saldo")               # ...pero este es interes de verdad
    manual = _renta(c, usd, "2026-07-01", 2.0, "Dividendo")          # sin ticker: lo decide el usuario
    monkeypatch.setattr(ce, "_cobros_manuales", lambda: {manual: "CDXY"})
    r = ce.cobros_por_especie(c, HOY)
    assert sorted((x["movimiento_id"], x["metodo"]) for x in r["cobros"]) == sorted(
        [(vinculado, "conciliacion"), (manual, "manual")])
    assert r["sin_atribuir"] == []
    assert _retorno(c)["CDXY"]["cobros_dividendo_usd"] == 3.5


def test_ciclo_vigente_y_venta_parcial(base):
    c, broker, usd = base
    cedear = _activo(c, "CDXY", "cedear")
    _operacion(c, usd, broker, cedear, "2025-01-10", "compra_activo", 10, 1000.0)
    _renta(c, usd, "2025-03-01", 5.0, "Dividendo CDXY")      # ciclo anterior: no cuenta
    _operacion(c, usd, broker, cedear, "2025-06-01", "venta_activo", 10, 1200.0)
    _operacion(c, usd, broker, cedear, "2026-01-10", "compra_activo", 8, 800.0)
    _renta(c, usd, "2026-03-01", 2.0, "Dividendo CDXY")
    _operacion(c, usd, broker, cedear, "2026-05-01", "venta_activo", 4, 440.0)
    _precio(c, cedear, 105.0)
    f = _retorno(c)["CDXY"]
    assert f["fecha_inicio_ciclo"] == "2026-01-10"
    assert (f["invertido_ciclo_usd"], f["ventas_ciclo_usd"], f["valor_hoy_usd"]) == (800.0, 440.0, 420.0)
    assert f["cobros_acumulados_usd"] == 2.0 and not f["cobros_sin_verificar"]
    assert f["retorno_precio_pct"] == round((420 + 440 - 800) / 800 * 100, 2)
    assert f["retorno_total_pct"] == round((420 + 440 + 2 - 800) / 800 * 100, 2)


def test_vencido_sin_ronda_no_se_cuenta_dos_veces(base):
    c, broker, usd = base
    bono = _bono(c, "BX30")
    _operacion(c, usd, broker, bono, "2026-01-10", "compra_activo", 1000, 600.0)
    _renta(c, usd, "2026-03-31", 20.0, "Renta BX30")
    _renta(c, usd, "2026-09-30", 520.0, "Renta BX30")
    _precio(c, bono, 51.0)
    f = _retorno(c, hoy=date(2027, 3, 31))["BX30"]   # vencio ayer; la ronda no cerro la posicion
    assert f["cobros_acumulados_usd"] == 540.0 and f["cobros_sin_verificar_usd"] == 0.0
    assert any("vencido" in n for n in f["notas_retorno"])


def test_compra_en_especie_no_confirmada_no_es_verificable(base):
    c, broker, usd = base
    cedear = _activo(c, "CDXY", "cedear")
    _operacion(c, usd, broker, cedear, "2026-01-10", "compra_activo", 10, 1000.0)
    _operacion(c, usd, broker, cedear, "2026-02-10", "compra_activo", 2, 0.0, naturaleza="en_especie")
    _precio(c, cedear, 100.0)
    f = _retorno(c)["CDXY"]
    assert f["verificable"] is False and "en especie" in f["motivo_retorno"]
    assert f["retorno_total_pct"] is None
    api = rt.campos_api(f)
    assert api["retorno_verificable"] is False and api["retorno_total_pct"] is None


def test_tir_con_ciclo_corto_queda_vacia(base):
    c, broker, usd = base
    cedear = _activo(c, "CDXY", "cedear")
    _operacion(c, usd, broker, cedear, "2026-09-01", "compra_activo", 10, 1000.0)
    _precio(c, cedear, 110.0)
    f = _retorno(c)["CDXY"]
    assert f["retorno_total_pct"] == 10.0 and f["tir_tenencia_pct"] is None
    assert "90" in f["motivo_tir"]
