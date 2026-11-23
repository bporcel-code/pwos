"""Tests de auditoria_comisiones.py y comisiones_brokers.py sobre una base de
prueba propia (tarifas y costos armados a mano, brokers ficticios)."""
import sqlite3

import pytest

import auditoria_comisiones as aud
import comisiones_brokers as cb
from create_schema import create_schema
from create_views import create_views

CFG = {"categoria_por_ticker": {"T99Z9": "titulo_publico"}, "con_asesor": ["Broker A"],
       "alerta_cobrado_de_mas_usd": 10, "ahorro_minimo_para_cambiar_usd": 20}


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(aud, "_cfg", lambda: CFG)
    monkeypatch.setattr(cb, "_cfg", lambda: CFG)
    db = tmp_path / "prueba.db"
    create_schema(db)
    create_views(db)
    c = sqlite3.connect(db)
    mep = c.execute("INSERT INTO activos (ticker, tipo, moneda_nominal) VALUES ('USD_MEP', 'fx', 'USD')").lastrowid
    c.execute("INSERT INTO precios (activo_id, fecha, precio, moneda) VALUES (?, '2026-06-01', 1000, 'ARS')", (mep,))
    activos = {t: c.execute("INSERT INTO activos (ticker, tipo, moneda_nominal) VALUES (?, ?, 'ARS')", (t, tipo)).lastrowid
               for t, tipo in (("AL30", "bono_soberano"), ("KO", "cedear"), ("T99Z9", "lecap"), ("ONX1D", "on"))}
    cont = {b: c.execute("INSERT INTO contenedores (nombre, tipo) VALUES (?, 'broker')", (b,)).lastrowid for b in ("Broker A", "Broker B")}
    cuentas = {b: c.execute("INSERT INTO cuentas (contenedor_id, moneda) VALUES (?, 'ARS')", (cid,)).lastrowid for b, cid in cont.items()}
    tarifa = ("INSERT INTO aranceles_broker (entidad, concepto, perfil, categoria, operacion, pct, pct_maximo, iva, "
              "vigente_desde, fuente_tipo) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01', 'oficial')")
    for fila in (("Broker A", "comision", "general", "titulo_publico", "secundario", 0.5, None, 0),
                 ("Broker A", "comision", "acordado", "titulo_publico", "secundario", 0.6, None, 0),
                 ("Broker A", "comision", "con_asesor", "titulo_publico", "secundario", None, 1.0, 0),
                 ("Broker A", "comision", "general", "renta_variable", "secundario", 0.5, None, 1),
                 ("Broker A", "comision", "con_asesor", "renta_variable", "secundario", None, 1.0, 1),
                 ("Broker B", "comision", "general", "titulo_publico", "secundario", 0.4, None, 0),
                 ("Broker B", "comision", "general", "on", "licitacion", None, 1.0, 0),
                 ("BYMA", "derecho_mercado", "mercado", "titulo_publico", "secundario", 0.01, None, 0)):
        c.execute(tarifa, fila)

    def op(broker, ticker, bruto, arancel, origen="export", operacion="secundario"):
        mid = c.execute("INSERT INTO movimientos (fecha, tipo, cuenta_origen_id, monto, moneda, descripcion, naturaleza) "
                        "VALUES ('2026-06-01', 'compra_activo', ?, ?, 'ARS', 'x', 'efectivo')",
                        (cuentas[broker], bruto + arancel)).lastrowid
        oid = c.execute("INSERT INTO operaciones_activos (movimiento_id, activo_id, contenedor_id, cantidad, precio_unitario, "
                        "moneda) VALUES (?, ?, ?, 1, ?, 'ARS')", (mid, activos[ticker], cont[broker], bruto)).lastrowid
        c.execute("INSERT INTO costos_operacion (operacion_id, moneda, monto_bruto, costo_total, arancel, iva, derechos_mercado, "
                  "derechos_moneda, origen, operacion) VALUES (?, 'ARS', ?, ?, ?, 0, ?, 'ARS', ?, ?)",
                  (oid, bruto, arancel + bruto * 0.0001, arancel, bruto * 0.0001, origen, operacion))
        return oid

    ids = {"acordado_ok": op("Broker A", "AL30", 1_000_000, 6_000),        # 0,60 % = acordado
           "boncap_b_de_mas": op("Broker B", "T99Z9", 1_000_000, 5_500),   # 0,55 % vs 0,40 % (Boncap -> bono)
           "sobre_tope": op("Broker A", "KO", 1_000_000, 12_000),         # 1,2 % > tope 1 % (sin acordado: general 0,5)
           "licitacion": op("Broker B", "ONX1D", 1_000_000, 9_000, operacion="licitacion"),
           "asumida": op("Broker B", "AL30", 1_000_000, 4_000, origen="tarifa_asumida")}
    c.commit()
    yield c, ids
    c.close()


def test_estados_de_la_auditoria(con):
    c, ids = con
    r = {o["operacion_id"]: o for o in aud.auditar(c)["operaciones"]}
    assert r[ids["acordado_ok"]]["estado"] == "coincide" and r[ids["acordado_ok"]]["perfil_referencia"] == "acordado"
    assert r[ids["acordado_ok"]]["sobre_general_usd"] == pytest.approx(1.0)       # 0,1 % de 1.000.000 / 1000
    b = r[ids["boncap_b_de_mas"]]
    assert b["categoria"] == "titulo_publico" and b["estado"] == "cobrado_de_mas" and b["diferencia"] == pytest.approx(1_500)
    assert r[ids["sobre_tope"]]["estado"] == "sobre_tope"
    assert r[ids["licitacion"]]["estado"] == "dentro_del_tope" and r[ids["licitacion"]]["derechos_estado"] == "no_aplica"
    assert r[ids["asumida"]]["estado"] == "tarifa_asumida"
    assert r[ids["acordado_ok"]]["derechos_estado"] == "coincide"


def test_resumen_y_alerta(con):
    c, _ = con
    res = aud.auditar(c)["resumen"]
    assert res["Broker A"]["sobre_tope"] == 1 and res["Broker A"]["alerta"]
    assert res["Broker B"]["cobrado_de_mas_usd"] == pytest.approx(1.5)
    assert res["Broker B"]["alerta"] is None                                     # USD 1,5 < umbral 10
    assert res["Broker B"]["tarifa_asumida"] == 1


def test_vistas(con):
    c, _ = con
    d = cb.comisiones_brokers(c, 1000, hoy="2026-06-30")
    bonos = next(r for r in d["recomendaciones"] if r["categoria"] == "titulo_publico")
    assert bonos["broker_sugerido"] == "Broker B" and not bonos["recomienda_cambiar"]
    a = next(f for f in d["matriz"] if f["broker"] == "Broker A")["categorias"]["titulo_publico"]
    assert a["perfil"] == "acordado" and a["ida_y_vuelta_usd"] == pytest.approx(2 * (0.6 + 0.01) / 100 * 1000)
    assert a["ida_y_vuelta_sin_asesor_usd"] == pytest.approx(2 * (0.5 + 0.01) / 100 * 1000)
    assert d["pagado"]["Broker A"]["operaciones"] == 2
