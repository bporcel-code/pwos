"""
Casos de prueba de las brechas cambiarias (v2.69, 2026-11-26) y del desfase de
argentinadatos que usa puesta_al_dia. Sin red ni V:.

Uso:
    python -m pytest test_brechas_cambiarias.py
"""
import sqlite3

import brecha_cambiaria as bc
import fx_argentinadatos as fxad
import indicadores_macro as im

# 2026-11: vie 20, sab 21, dom 22, lun 23 (feriado: sin A3500), mar 24, mie 25, jue 26 (despues del ultimo A3500)
MEP = {"2026-11-20": 1743.1, "2026-11-21": 1743.1, "2026-11-22": 1743.1, "2026-11-23": 1743.1,
       "2026-11-24": 1695.1, "2026-11-25": 1688.7, "2026-11-26": 1666.4}
CCL = {"2026-11-20": 1806.2, "2026-11-21": 1806.2, "2026-11-22": 1806.2, "2026-11-23": 1806.2,
       "2026-11-24": 1797.1, "2026-11-25": 1767.9, "2026-11-26": 1767.9}
A3500 = {"2026-11-20": 1575.9572, "2026-11-24": 1592.0227, "2026-11-25": 1608.6204}
MINORISTA = {"2026-11-20": 1601.32, "2026-11-24": 1619.1}   # el 25 todavia no publicado


def _con():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE activos (id INTEGER PRIMARY KEY, ticker TEXT);")
    con.execute("CREATE TABLE precios (activo_id INTEGER, fecha DATE, precio REAL, fuente TEXT);")
    con.execute("CREATE TABLE macro_historico (clave TEXT, fecha DATE, valor REAL);")
    con.execute("INSERT INTO activos VALUES (1, 'USD_MEP'), (2, 'USD_CCL'), (3, 'USD_A3500');")
    for aid, serie in ((1, MEP), (2, CCL), (3, A3500)):
        con.executemany("INSERT INTO precios VALUES (?, ?, ?, 'x');", [(aid, f, v) for f, v in serie.items()])
    con.executemany("INSERT INTO macro_historico VALUES ('usd_oficial_minorista', ?, ?);", MINORISTA.items())
    return con


def test_dias_habiles_sin_fin_de_semana_ni_feriado_y_con_hoy():
    con = _con()
    fechas = [r["fecha"] for r in bc.brecha_ccl_mep_historico(con)]
    # sab/dom fuera; el lunes 23 (sin A3500 y con dias posteriores publicados) fuera; el 26, posterior al
    # ultimo A3500, adentro (el BCRA lo publica manana).
    assert fechas == ["2026-11-20", "2026-11-24", "2026-11-25", "2026-11-26"]


def test_brecha_ccl_mep_valor():
    r = bc.brecha_ccl_mep_historico(_con(), desde="2026-11-25", hasta="2026-11-25")
    assert r == [{"fecha": "2026-11-25", "mep": 1688.7, "ccl": 1767.9, "brecha_pct": round((1767.9 / 1688.7 - 1) * 100, 3)}]


def test_brecha_minorista_sin_interpolar():
    filas = bc.brecha_oficial_mep_historico(_con(), "minorista")
    assert [r["fecha"] for r in filas] == ["2026-11-20", "2026-11-24"]   # el 25 sin minorista: sin dato
    assert filas[-1]["brecha_pct"] == round((1695.1 / 1619.1 - 1) * 100, 3)
    assert filas[-1]["brecha_pct"] > 0                                      # MEP mas caro -> positiva


def test_brecha_mayorista_mismo_mep():
    con = _con()
    may = {r["fecha"]: r for r in bc.brecha_oficial_mep_historico(con, "mayorista")}
    ccl = {r["fecha"]: r for r in bc.brecha_ccl_mep_historico(con)}
    assert list(may) == ["2026-11-20", "2026-11-24", "2026-11-25"]
    assert all(may[f]["mep"] == ccl[f]["mep"] for f in may)              # el mismo MEP en las dos brechas
    assert may["2026-11-25"]["brecha_pct"] == round((1688.7 / 1608.6204 - 1) * 100, 3)


def test_oficial_invalido():
    try:
        bc.brecha_oficial_mep_historico(_con(), "blue")
    except ValueError:
        return
    raise AssertionError("tenia que rechazar un oficial desconocido")


def test_derivados_en_indicadores_macro():
    con = _con()
    assert im.leer_serie(con, "usd_oficial_mayorista") == list(A3500.items())
    assert [f for f, _ in im.leer_serie(con, "brecha_minorista_mep_pct")] == ["2026-11-20", "2026-11-24"]
    assert im.leer_serie(con, "brecha_mayorista_mep_pct")[-1][0] == "2026-11-25"


def test_sin_a3500_solo_filtra_fin_de_semana():
    con = _con()
    con.execute("DELETE FROM precios WHERE activo_id = 3;")
    fechas = [r["fecha"] for r in bc.brecha_ccl_mep_historico(con)]
    assert fechas == ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"]


def _con_marcas():
    from create_schema import TABLES
    con = _con()
    con.execute(next(sql for n, sql, _ in TABLES if n == "precios_marcas"))
    con.execute("INSERT INTO precios_marcas (activo_id, fecha, marca, detalle) VALUES "
                "(1, '2026-11-20', 'reemplazado', 'AL30/AL30D'), (2, '2026-11-24', 'copia_cierre_anterior', 'x'), "
                "(1, '2026-11-21', 'reemplazado', 'sabado');")
    return con


def test_marcas_en_las_filas_de_las_brechas():
    con = _con_marcas()
    ccl = {r["fecha"]: r for r in bc.brecha_ccl_mep_historico(con)}
    assert [m["ticker"] for m in ccl["2026-11-20"]["marcas"]] == ["USD_MEP"]
    assert ccl["2026-11-24"]["marcas"][0]["marca"] == "copia_cierre_anterior"
    assert "marcas" not in ccl["2026-11-25"]
    mino = {r["fecha"]: r for r in bc.brecha_oficial_mep_historico(con, "minorista")}
    assert "marcas" in mino["2026-11-20"] and "marcas" not in mino["2026-11-24"]   # el CCL no entra en esta
    # el sabado marcado no es dia habil: no aparece en la brecha, pero si en las marcas del indicador
    assert "2026-11-21" in bc.marcas_de_indicador(con, "brecha_minorista_mep_pct")
    assert bc.marcas_de_indicador(con, "usd_oficial_minorista") == {}


def test_marcas_sin_tabla_no_rompe():
    assert bc.marcas_precios(_con(), ("USD_MEP",)) == {}


# ---------------------------------------------------------------- desfase de argentinadatos
CAPTURAS = [("2026-11-16", 1588.9), ("2026-11-17", 1603.3), ("2026-11-18", 1628.8), ("2026-11-20", 1743.1),
            ("2026-11-24", 1695.1), ("2026-11-25", 1688.7)]
# argentinadatos real del 26-11: cada cierre con fecha del dia siguiente
AD_CORRIDO = {"2026-11-17": 1588.9, "2026-11-18": 1603.3, "2026-11-19": 1628.8, "2026-11-20": 1628.8,
              "2026-11-21": 1743.1, "2026-11-22": 1743.1, "2026-11-23": 1743.1, "2026-11-24": 1743.1,
              "2026-11-25": 1695.1, "2026-11-26": 1688.7}


def test_detecta_desfase_de_un_dia():
    desfase, conteo = fxad.detectar_desfase(AD_CORRIDO, CAPTURAS)
    assert desfase == 1 and conteo["dia_siguiente"] == conteo["comparaciones"] >= 5


def test_detecta_sin_desfase():
    # como estaba hasta agosto: cada cierre con su fecha (el viernes 20 repetido el sabado no informa)
    ad = {"2026-11-16": 1588.9, "2026-11-17": 1603.3, "2026-11-18": 1628.8, "2026-11-19": 1642.0,
          "2026-11-20": 1743.1, "2026-11-21": 1743.1, "2026-11-24": 1695.1, "2026-11-25": 1688.7,
          "2026-11-26": 1666.4}
    desfase, conteo = fxad.detectar_desfase(ad, CAPTURAS)
    assert desfase == 0 and conteo == {"comparaciones": 5, "mismo_dia": 5, "dia_siguiente": 0}


def test_ambiguo_o_poca_evidencia_no_rellena():
    assert fxad.detectar_desfase(AD_CORRIDO, CAPTURAS[:3])[0] is None          # menos de 5 comparaciones
    mitad = {"2026-11-16": 1588.9, "2026-11-17": 1603.3, "2026-11-18": 1600.0, "2026-11-19": 1628.8,
             "2026-11-20": 1650.0, "2026-11-21": 1743.1, "2026-11-24": 1695.1, "2026-11-25": 1690.0,
             "2026-11-26": 1688.7}
    desfase, conteo = fxad.detectar_desfase(mitad, CAPTURAS)
    assert desfase is None and conteo == {"comparaciones": 6, "mismo_dia": 3, "dia_siguiente": 3}


def test_valor_en_fin_de_semana_toma_el_viernes():
    assert fxad.valor_en(AD_CORRIDO, "2026-11-21", 1) == 1743.1      # sabado -> cierre del viernes 20
    assert fxad.valor_en(AD_CORRIDO, "2026-11-24", 1) == 1695.1      # martes -> su propio cierre
    assert fxad.valor_en(AD_CORRIDO, "2026-11-26", 1) is None        # todavia no publicado: sin dato


def _ctx_puesta_al_dia(tmp_path, ad: dict[str, float]):
    """Base chica en archivo con capturas de dolarapi y un hueco el 19 al 23; la red, simulada."""
    from datetime import datetime
    import puesta_al_dia as pad
    db = tmp_path / "pad.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE activos (id INTEGER PRIMARY KEY, ticker TEXT);")
    con.execute("CREATE TABLE precios (activo_id INTEGER, fecha DATE, precio REAL, moneda TEXT, fuente TEXT);")
    con.execute("CREATE TABLE puesta_al_dia_log (fecha_dato DATE, tarea TEXT, accion TEXT, detalle TEXT);")
    con.execute("INSERT INTO activos VALUES (1, 'USD_MEP');")
    con.executemany("INSERT INTO precios VALUES (1, ?, ?, 'ARS', 'dolarapi');", CAPTURAS)
    con.commit()
    ro = sqlite3.connect(db)
    ctx = pad.Contexto(ro, datetime(2026, 11, 26, 20, 0, tzinfo=pad.ART), db, dry_run=True)
    ctx.inicio = datetime(2026, 11, 16).date()

    class Resp:
        def raise_for_status(self): pass
        def json(self): return [{"fecha": f, "venta": v} for f, v in ad.items()]
    return pad, ctx, Resp


def test_puesta_al_dia_rellena_con_el_desfase(tmp_path, monkeypatch):
    pad, ctx, Resp = _ctx_puesta_al_dia(tmp_path, AD_CORRIDO)
    monkeypatch.setattr(pad.requests, "get", lambda *a, **k: Resp())
    insertadas = []
    monkeypatch.setattr(pad, "_insertar_precios", lambda c, filas: insertadas.extend(filas) or len(filas))
    pad.tarea_precios_fx(ctx)
    por_fecha = {f: v for _, f, v, _, _ in insertadas}
    # el 19 es el cierre del 19 (AD del 20), no el del 18; sab/dom/lun feriado con el viernes; el 26 sin dato
    assert por_fecha == {"2026-11-19": 1628.8, "2026-11-21": 1743.1, "2026-11-22": 1743.1, "2026-11-23": 1743.1}
    assert ctx.pendientes["precios_fx"] == ["2026-11-26"]


def test_puesta_al_dia_no_rellena_si_el_desfase_es_ambiguo(tmp_path, monkeypatch):
    mitad = {"2026-11-16": 1588.9, "2026-11-17": 1603.3, "2026-11-18": 1600.0, "2026-11-19": 1628.8,
             "2026-11-20": 1650.0, "2026-11-21": 1743.1, "2026-11-24": 1695.1, "2026-11-25": 1690.0,
             "2026-11-26": 1688.7}
    pad, ctx, Resp = _ctx_puesta_al_dia(tmp_path, mitad)
    monkeypatch.setattr(pad.requests, "get", lambda *a, **k: Resp())
    pad.tarea_precios_fx(ctx)
    assert ctx.rellenos == []
    assert any(r["accion"] == "alerta" and "sin confirmar" in r["detalle"] for r in ctx.log_mem)
    assert "2026-11-19" in ctx.pendientes["precios_fx"]


def test_capturas_propias_solo_dolarapi_dias_de_semana():
    from datetime import date
    con = _con()
    con.execute("UPDATE precios SET fuente = 'dolarapi' WHERE activo_id = 1 AND fecha IN "
                "('2026-11-21', '2026-11-24', '2026-11-25');")
    assert fxad.capturas_propias(con, "USD_MEP", date(2026, 11, 26)) == [("2026-11-24", 1695.1),
                                                                         ("2026-11-25", 1688.7)]
