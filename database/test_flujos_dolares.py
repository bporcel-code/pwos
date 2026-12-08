"""
Casos de prueba de los flujos de dolares (v2.70, 2026-11-26) y del control del
MEP contra AL30/AL30D. Sin red ni V:.

Uso:
    python -m pytest test_flujos_dolares.py
"""
import io
import sqlite3
from datetime import date, datetime

import openpyxl
import pytest

import cargar_flujos_dolares as cfd
import control_mep as cmep
import indicadores_macro as im


# ---------------------------------------------------------------- anexo del BCRA
def _anexo(romper_suma=False, sin_personas=False) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Balance Cambiario"
    ws.append(["INFORMACION MENSUAL DEL BALANCE CAMBIARIO"])
    ws.append(["Mes", "Total", "CUENTA CORRIENTE CAMBIARIA"])          # rotulos corridos, como el real
    codigos = [f"bal{i:03d}" for i in range(21)]
    ws.append(codigos)
    for mes, (bienes, serv, prim, sec) in ((datetime(2026, 8, 1), (3176.4, -1000.0, -1300.0, -70.0)),
                                           (datetime(2026, 9, 1), (3317.4, -1061.0, -722.0, -13.5))):
        fila = [0.0] * 21
        fila[0] = mes
        fila[2], fila[5], fila[8], fila[19] = bienes, serv, prim, sec
        fila[1] = bienes + serv + prim + sec + (50 if romper_suma else 0)
        ws.append(fila)
    cubo = wb.create_sheet("Datos Mercado de Cambios")
    cubo.append(["Anexo", "Mes", "Sector", "Monto", "A", "B", "C", "D"])
    sector = "Otro" if sin_personas else cfd.SECTOR_PH
    for mes, monto in ((datetime(2026, 8, 1), -2853e6), (datetime(2026, 8, 1), -80e6), (datetime(2026, 9, 1), -2896.5e6)):
        cubo.append([1, mes, sector, monto, "03- Cuenta Financiera", cfd.CONCEPTO_PH, "x", "Billetes - Egresos"])
    cubo.append([1, datetime(2026, 9, 1), cfd.SECTOR_PH, 999e6, "01- Cuenta Corriente", "01- Bienes", "x", "y"])
    cubo.append([1, datetime(2026, 9, 1), "Petróleo", -5e6, "03- Cuenta Financiera", cfd.CONCEPTO_PH, "x", "y"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_anexo_cuenta_corriente_y_personas():
    d = cfd.parsear_anexo(_anexo())
    assert d[cfd.CLAVE_CC] == [("2026-08-01", 806.4), ("2026-09-01", 1520.9)]
    # solo Personas Humanas x concepto 03; signo cambiado (+ = compras), en millones
    assert d[cfd.CLAVE_PH] == [("2026-08-01", 2933.0), ("2026-09-01", 2896.5)]


def test_anexo_suma_que_no_cierra_aborta():
    with pytest.raises(RuntimeError, match="suma de componentes"):
        cfd.parsear_anexo(_anexo(romper_suma=True))


def test_anexo_sin_personas_humanas_aborta():
    with pytest.raises(RuntimeError, match="Personas Humanas"):
        cfd.parsear_anexo(_anexo(sin_personas=True))


# ---------------------------------------------------------------- ICA del INDEC
class _Hoja:
    def __init__(self, filas):
        self.filas = filas
        self.nrows = len(filas)
        self.ncols = max(len(f) for f in filas)

    def cell_value(self, r, c):
        return self.filas[r][c] if c < len(self.filas[r]) else ""


class _Libro:
    def __init__(self, hojas):
        self.hojas = hojas

    def sheet_by_name(self, n):
        return self.hojas[n]


def _ica(rompe=False):
    enc = ["Período", ""]
    c1 = _Hoja([["Cuadro 1"], enc + ["Exportaciones", "", "Importaciones", "", "Saldo", "Exportaciones"],
                ["", "", "Millones de USD"],
                ["2026*", "Septiembre", 10035.6, 23.4, 7083.2, -1.5, 2952.4, 77266.7],
                ["", "Octubre", 10061.3, 26.3, 6667.8, -6.7, 3393.5, 87328.0]])
    c3 = _Hoja([["Cuadro 3"], enc + ["Total", "PP", "MOA", "MOI", "CyE", "", "Total"], ["", "", "Millones de USD"],
                ["2026*", "Septiembre", 10035.6, 2240.2, 3520.9, 2534.8, 1739.7, "", 23.4],
                ["", "Octubre", 10061.3, 2328.4, 3314.1, 2685.1 + (40 if rompe else 0), 1733.7, "", 26.3]])
    c4 = _Hoja([["Cuadro 4"], enc + ["Total", "BK", "BI", "CyL"], ["", "", "Millones de USD"],
                ["2026*", "Septiembre", 7083.2, 1412.9, 2521.0, 205.1],
                ["", "Octubre", 6667.8, 1378.3, 2416.4, 134.2]])
    return _Libro({"Índice": _Hoja([["Intercambio comercial argentino. Bienes - Octubre de 2026"]]),
                   "c1": c1, "c3": c3, "c4": c4})


def test_ica_columnas_por_rotulo(monkeypatch):
    import xlrd
    monkeypatch.setattr(xlrd, "open_workbook", lambda file_contents: _ica())
    d = cfd.parsear_ica(b"")
    assert d[cfd.CLAVE_EXP] == [("2026-09-01", 10035.6), ("2026-10-01", 10061.3)]
    assert d[cfd.CLAVE_IMP][-1] == ("2026-10-01", 6667.8)
    assert d[cfd.CLAVE_EXP_CYE][-1] == ("2026-10-01", 1733.7)
    assert d[cfd.CLAVE_IMP_CYL][-1] == ("2026-10-01", 134.2)


def test_ica_rubros_que_no_suman_abortan(monkeypatch):
    import xlrd
    monkeypatch.setattr(xlrd, "open_workbook", lambda file_contents: _ica(rompe=True))
    with pytest.raises(RuntimeError, match="no cierran"):
        cfd.parsear_ica(b"")


def test_buscar_ica_saltea_la_pagina_de_error_con_200(monkeypatch):
    real = cfd.FIRMA_OLE + b"x" * 60_000

    class R:
        def __init__(self, contenido):
            self.status_code, self.content = 200, contenido
            self.headers = {"Content-Length": str(len(contenido))}

    def respuesta(url, **k):
        return R(real if "19_11_26" in url else b"<html>error</html>" * 400)   # ~7 KB con 200, como el INDEC
    monkeypatch.setattr(cfd.requests, "head", respuesta)
    monkeypatch.setattr(cfd.requests, "get", respuesta)
    fecha, contenido = cfd.buscar_ica(date(2026, 11, 26))
    assert fecha == date(2026, 11, 19) and contenido == real
    assert not cfd.es_xls(b"<html>" * 20_000) and cfd.es_xls(real)


# ---------------------------------------------------------------- derivados
def _con_macro(series: dict):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE macro_historico (clave TEXT, fecha DATE, valor REAL);")
    for clave, puntos in series.items():
        con.executemany("INSERT INTO macro_historico VALUES (?, ?, ?);", [(clave, f, v) for f, v in puntos])
    return con


def test_promedio_3m_sin_huecos_ni_interpolacion():
    meses = ["2026-05-01", "2026-06-01", "2026-07-01", "2026-09-01", "2026-10-01", "2026-11-01"]   # falta agosto
    con = _con_macro({"cc_cambiaria_musd": list(zip(meses, [100.0, 200.0, 300.0, 400.0, 500.0, 600.0]))})
    s = im.leer_serie(con, "cc_cambiaria_prom3m_musd")
    assert s == [("2026-07-01", 200.0), ("2026-11-01", 500.0)]       # sep y oct no tienen 3 meses seguidos
    assert im.leer_serie(con, "cc_cambiaria_prom3m_musd", desde="2026-08-01") == [("2026-11-01", 500.0)]


def test_balanza_y_saldo_12m():
    meses = [f"{2025 + (m - 1) // 12}-{(m - 1) % 12 + 1:02d}-01" for m in range(11, 24)]   # nov-25 .. nov-26
    con = _con_macro({"ica_exp_cye_musd": [(f, 1500.0) for f in meses],
                      "ica_imp_cyl_musd": [(f, 300.0) for f in meses[1:]]})          # sin impo de nov-25
    bal = im.leer_serie(con, "balanza_energetica_musd")
    assert bal[0] == ("2025-12-01", 1200.0) and len(bal) == 12
    assert im.leer_serie(con, "balanza_energetica_12m_musd") == [("2026-11-01", 14400.0)]


# ---------------------------------------------------------------- control del MEP
def _con_mep():
    from create_schema import TABLES
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE activos (id INTEGER PRIMARY KEY, ticker TEXT);")
    con.execute("CREATE TABLE precios (activo_id INTEGER, fecha DATE, precio REAL, fuente TEXT);")
    con.execute(next(sql for n, sql, _ in TABLES if n == "precios_marcas"))
    con.execute("INSERT INTO activos VALUES (1, 'USD_MEP');")
    con.executemany("INSERT INTO precios VALUES (1, ?, ?, ?);",
                    [("2026-11-19", 1650.0, "dolarapi"), ("2026-11-20", 1743.1, "dolarapi"),
                     ("2026-11-21", 1743.1, "dolarapi"), ("2026-11-24", 1695.1, "dolarapi"),
                     ("2026-11-25", 1700.0, "argentinadatos_historico_diario")])
    return con


IMPL = {"2026-11-19": (81840.0, 49.84, 81840 / 49.84), "2026-11-20": (81340.0, 48.324, 81340 / 48.324),
        "2026-11-24": (80440.0, 47.6, 80440 / 47.6), "2026-11-25": (80000.0, 48.0, 80000 / 48.0)}


def test_control_mep_marca_solo_lo_que_pasa_el_2_pct():
    con = _con_mep()
    filas = cmep.evaluar(cmep.capturas(con, "2026-11-01"), IMPL)
    # el sabado (sin rueda) y la fila de argentinadatos no se controlan
    assert [r["fecha"] for r in filas] == ["2026-11-19", "2026-11-20", "2026-11-24"]
    assert [r["dudosa"] for r in filas] == [False, True, False]
    assert filas[1]["desvio_pct"] == 3.56
    assert cmep.marcar(con, filas) == 1 and cmep.marcar(con, filas) == 0          # re-ejecutable
    det = con.execute("SELECT detalle FROM precios_marcas WHERE marca = 'captura_dudosa';").fetchone()[0]
    assert "1.743,1" in det and "+3.56 %" in det


def test_avisos_recientes_sin_los_reemplazados():
    con = _con_mep()
    cmep.marcar(con, cmep.evaluar(cmep.capturas(con, "2026-11-01"), IMPL))
    assert [a["fecha"] for a in cmep.avisos(con, hoy=date(2026, 11, 26))] == ["2026-11-20"]
    assert cmep.avisos(con, hoy=date(2026, 12, 15)) == []                             # mas de 10 dias
    con.execute("INSERT INTO precios_marcas (activo_id, fecha, marca, detalle) VALUES (1, '2026-11-20', "
                "'reemplazado', 'AL30/AL30D');")
    assert cmep.avisos(con, hoy=date(2026, 11, 26)) == []
    assert [f for f, _ in cmep.capturas(con, "2026-11-01")] == ["2026-11-19", "2026-11-21", "2026-11-24"]
