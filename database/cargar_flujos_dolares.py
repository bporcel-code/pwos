"""
PWOS -- Flujos de dolares de Argentina (v2.70, 2026-11-26; ticket «Indicadores
de flujos de dólares de Argentina (convicción A1)»).

Fuentes (decision del usuario: los Excel primarios, no datos.gob.ar, que viene atrasado
y no toma las revisiones; datos.gob.ar solo para la historia del ICA anterior a
lo que traen los cuadros del INDEC):

1. BCRA, «Anexo estadístico del mercado de cambios y balance cambiario» (XLSX,
   URL fija, ~19 MB, ~5 semanas despues del mes):
   - cc_cambiaria_musd: hoja «Balance Cambiario», columna `bal001` (millones de
     USD). Los encabezados de texto estan corridos respecto de los datos: la
     columna se identifica por su codigo y se valida en cada mes que
     bal001 = bal002 (bienes) + bal005 (servicios) + bal008 (ingreso primario)
     + bal019 (ingreso secundario); si no cierra, aborta.
   - personas_compras_netas_musd: hoja «Datos Mercado de Cambios» (una fila por
     anexo x mes x sector x concepto, en USD): sector «Personas Humanas» y
     concepto B «03- Compra-venta de billetes y transferencia de divisas sin
     fines específicos», suma con signo cambiado (+ = compras netas) / 1e6.
     Validado contra el informe de julio de 2025: 5.806,6 vs «USD 5.807 millones».
2. INDEC, Intercambio comercial argentino, cuadros `ica_cuadros_DD_MM_AA.xls`
   (DD_MM_AA = fecha de publicacion, ~19 dias despues del mes; trae ~22 meses):
   cuadro 1 (exportaciones e importaciones), 3 (exportaciones CyE) y 4
   (importaciones CyL). OJO: el servidor del INDEC responde HTTP 200 con una
   pagina de error de ~7 KB para cualquier nombre: un archivo vale solo si
   empieza con la firma OLE de un .xls y pesa mas de 50 KB. Columnas por su
   rotulo, no por posicion; se valida que los rubros sumen el total y que los
   totales de los tres cuadros coincidan.
   Historia (solo con --backfill): datos.gob.ar, serie mensual desde 1992; los
   meses que traen los cuadros los pisan (revisiones del INDEC).

Refresco semanal (job de n8n de los lunes, POST /api/refrescar-flujos-dolares):
el anexo solo se baja si cambio su Last-Modified y el ICA solo si hay un
archivo de publicacion nuevo (estado en <carpeta de la base>/backups/estado_flujos_dolares.json;
--forzar lo ignora). Una fuente que falla no corta la otra: queda anotada
(cargas_macro.registrar_error) y el script termina con error como aviso.

Uso (parado en database/):
    python cargar_flujos_dolares.py --db COPIA.db --backfill   # toda la historia
    python cargar_flujos_dolares.py --db COPIA.db              # refresco
    python cargar_flujos_dolares.py --ensayo                   # transaccion + ROLLBACK
"""
import argparse
import io
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

import cargas_macro as cm
import configuracion
import indicadores_macro as im
from backup_sqlite import backup_consistente

DB_PATH = configuracion.ruta_db()
ORIGEN = "flujos_dolares"
_UA = {"User-Agent": "Mozilla/5.0 (PWOS indicadores macro)"}

CLAVE_CC = "cc_cambiaria_musd"
CLAVE_PH = "personas_compras_netas_musd"
CLAVE_EXP = "ica_exportaciones_musd"
CLAVE_IMP = "ica_importaciones_musd"
CLAVE_EXP_CYE = "ica_exp_cye_musd"
CLAVE_IMP_CYL = "ica_imp_cyl_musd"
CLAVES_BCRA = (CLAVE_CC, CLAVE_PH)
CLAVES_ICA = (CLAVE_EXP, CLAVE_IMP, CLAVE_EXP_CYE, CLAVE_IMP_CYL)
CLAVES = CLAVES_BCRA + CLAVES_ICA

ANEXO_URL = ("https://www.bcra.gob.ar/archivos/Pdfs/PublicacionesEstadisticas/informes/"
             "anexo-estadistico-mercado-cambios-balance-cambiario.xlsx")
ICA_URL = "https://www.indec.gob.ar/ftp/cuadros/economia/ica_cuadros_{:%d_%m_%y}.xls"
ICA_DIAS_ATRAS = 60
ICA_TAMANIO_MINIMO = 50_000
FIRMA_OLE = b"\xd0\xcf\x11\xe0"
DATOS_GOB_URL = "https://apis.datos.gob.ar/series/api/series/"
DATOS_GOB_IDS = {CLAVE_EXP: "74.3_IET_0_M_16", CLAVE_IMP: "74.3_IIT_0_M_25",
                 CLAVE_EXP_CYE: "74.3_IECE_0_M_35", CLAVE_IMP_CYL: "74.3_IICL_0_M_42"}
SECTOR_PH = "Personas Humanas"
CONCEPTO_PH = "03- Compra-venta de billetes y transferencia de divisas sin fines específicos"
COLS_CC = ("bal001", "bal002", "bal005", "bal008", "bal019")   # total = bienes + servicios + primario + secundario
TOLERANCIA_SUMA = 1.0   # millones de USD (redondeos)
MESES = {m: i for i, m in enumerate(("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                                     "septiembre", "octubre", "noviembre", "diciembre"), 1)}


def _estado_ruta(db_path: Path) -> Path:
    """Junto a la base (su carpeta de backups, que en Docker es V:): un ensayo sobre una copia no
    puede hacerle creer a la base real que ya cargo un archivo."""
    return Path(db_path).parent / "backups" / "estado_flujos_dolares.json"


def leer_estado(db_path: Path) -> dict:
    try:
        return json.loads(_estado_ruta(db_path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def guardar_estado(db_path: Path, estado: dict) -> None:
    ruta = _estado_ruta(db_path)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- BCRA
def parsear_anexo(contenido: bytes) -> dict[str, list[tuple[str, float]]]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(contenido), read_only=True, data_only=True)
    try:
        # Cuenta corriente: columna por codigo + validacion de la suma.
        ws = wb["Balance Cambiario"]
        idx = None
        cc = []
        for fila in ws.iter_rows(values_only=True):
            if idx is None:
                if fila and fila[0] == "bal000":
                    faltan = [c for c in COLS_CC if c not in fila]
                    if faltan:
                        raise RuntimeError(f"hoja «Balance Cambiario» sin las columnas {faltan}")
                    idx = [fila.index(c) for c in COLS_CC]
                continue
            if not hasattr(fila[0], "strftime"):
                continue
            vals = [fila[i] for i in idx]
            if any(not isinstance(v, (int, float)) for v in vals):
                continue
            total, *partes = vals
            if abs(total - sum(partes)) > TOLERANCIA_SUMA:
                raise RuntimeError(f"{fila[0]:%Y-%m}: bal001 {total:.1f} != suma de componentes {sum(partes):.1f} "
                                   "(cambio la estructura del anexo?)")
            cc.append((f"{fila[0]:%Y-%m}-01", round(total, 4)))
        if idx is None:
            raise RuntimeError("hoja «Balance Cambiario» sin la fila de codigos bal000...")

        # Personas humanas: cubo del mercado de cambios.
        ws = wb["Datos Mercado de Cambios"]
        filas = ws.iter_rows(values_only=True)
        enc = next(filas)
        if tuple(enc[:6]) != ("Anexo", "Mes", "Sector", "Monto", "A", "B"):
            raise RuntimeError(f"hoja «Datos Mercado de Cambios» con encabezado inesperado: {enc}")
        ph = defaultdict(float)
        vistos_sector = False
        for _, mes, sector, monto, _a, b, *_ in filas:
            if sector == SECTOR_PH:
                vistos_sector = True
                if b == CONCEPTO_PH and mes is not None and monto is not None:
                    ph[f"{mes:%Y-%m}-01"] += monto
        if not vistos_sector or not ph:
            raise RuntimeError(f"el cubo no tiene el sector {SECTOR_PH!r} con el concepto {CONCEPTO_PH!r}")
    finally:
        wb.close()
    return {CLAVE_CC: cc, CLAVE_PH: [(f, round(-v / 1e6, 4)) for f, v in sorted(ph.items())]}


def datos_bcra(estado: dict, forzar: bool) -> dict[str, list[tuple[str, float]]] | None:
    """None si el anexo no cambio desde la ultima carga."""
    cab = requests.head(ANEXO_URL, headers=_UA, timeout=60, allow_redirects=True)
    cab.raise_for_status()
    modificado = cab.headers.get("Last-Modified")
    if not forzar and modificado and modificado == estado.get("anexo_last_modified"):
        print(f"  BCRA: el anexo no cambio (Last-Modified {modificado}), no se baja")
        return None
    r = requests.get(ANEXO_URL, headers=_UA, timeout=300)
    r.raise_for_status()
    datos = parsear_anexo(r.content)
    estado["_anexo_nuevo"] = r.headers.get("Last-Modified") or modificado
    return datos


# ---------------------------------------------------------------- INDEC
def es_xls(contenido: bytes) -> bool:
    return len(contenido) > ICA_TAMANIO_MINIMO and contenido[:4] == FIRMA_OLE


def buscar_ica(hoy: date) -> tuple[date, bytes]:
    """El ultimo `ica_cuadros` publicado (de hoy hacia atras, ICA_DIAS_ATRAS dias)."""
    for i in range(ICA_DIAS_ATRAS + 1):
        d = hoy - timedelta(days=i)
        url = ICA_URL.format(d)
        cab = requests.head(url, headers=_UA, timeout=30)
        if cab.status_code != 200 or int(cab.headers.get("Content-Length") or 0) <= ICA_TAMANIO_MINIMO:
            continue
        r = requests.get(url, headers=_UA, timeout=120)
        if r.status_code == 200 and es_xls(r.content):
            return d, r.content
    raise RuntimeError(f"no hay ica_cuadros publicado en los ultimos {ICA_DIAS_ATRAS} dias (desde {hoy})")


def _serie_cuadro(sh, rotulo: str, nombre_cuadro: str) -> dict[str, float]:
    """{AAAA-MM-01: valor} de la PRIMERA columna cuyo encabezado es `rotulo`."""
    col = fila_enc = None
    for r in range(min(sh.nrows, 8)):
        for c in range(sh.ncols):
            if str(sh.cell_value(r, c)).strip() == rotulo:
                col, fila_enc = c, r
                break
        if col is not None:
            break
    if col is None:
        raise RuntimeError(f"{nombre_cuadro}: no se encontro la columna {rotulo!r}")
    out, anio = {}, None
    for r in range(fila_enc + 1, sh.nrows):
        a, mes = str(sh.cell_value(r, 0)).strip(), str(sh.cell_value(r, 1)).strip().lower()
        if re.match(r"^\d{4}", a):
            anio = int(a[:4])
        v = sh.cell_value(r, col)
        if anio and mes in MESES and v not in ("", None):
            out[f"{anio}-{MESES[mes]:02d}-01"] = float(v)
    if not out:
        raise RuntimeError(f"{nombre_cuadro}: la columna {rotulo!r} no tiene meses")
    return out


def parsear_ica(contenido: bytes) -> dict[str, list[tuple[str, float]]]:
    import xlrd
    bk = xlrd.open_workbook(file_contents=contenido)
    titulo = str(bk.sheet_by_name("Índice").cell_value(0, 0))
    if "Intercambio comercial argentino" not in titulo:
        raise RuntimeError(f"el archivo no es el ICA: {titulo[:80]!r}")
    c1, c3, c4 = (bk.sheet_by_name(h) for h in ("c1", "c3", "c4"))
    exp, imp = _serie_cuadro(c1, "Exportaciones", "c1"), _serie_cuadro(c1, "Importaciones", "c1")
    exp3 = _serie_cuadro(c3, "Total", "c3")
    rubros = [_serie_cuadro(c3, r, "c3") for r in ("PP", "MOA", "MOI", "CyE")]
    imp4 = _serie_cuadro(c4, "Total", "c4")
    cyl = _serie_cuadro(c4, "CyL", "c4")
    for m in exp:
        if abs(exp[m] - exp3.get(m, float("nan"))) > TOLERANCIA_SUMA or \
                abs(exp3[m] - sum(r[m] for r in rubros)) > TOLERANCIA_SUMA:
            raise RuntimeError(f"ICA {m}: exportaciones del cuadro 1, del 3 y la suma de rubros no cierran")
        if abs(imp[m] - imp4.get(m, float("nan"))) > TOLERANCIA_SUMA:
            raise RuntimeError(f"ICA {m}: importaciones del cuadro 1 y del 4 no cierran")
    redondo = lambda d: [(f, round(v, 4)) for f, v in sorted(d.items())]
    return {CLAVE_EXP: redondo(exp), CLAVE_IMP: redondo(imp), CLAVE_EXP_CYE: redondo(rubros[3]),
            CLAVE_IMP_CYL: redondo(cyl)}


def historia_datos_gob() -> dict[str, list[tuple[str, float]]]:
    ids = list(DATOS_GOB_IDS.values())
    r = requests.get(DATOS_GOB_URL, params={"ids": ",".join(ids), "limit": 1000, "format": "json"}, timeout=120)
    r.raise_for_status()
    out = {c: [] for c in DATOS_GOB_IDS}
    for fila in r.json()["data"]:
        for clave, v in zip(DATOS_GOB_IDS, fila[1:]):
            if v is not None:
                out[clave].append((fila[0][:7] + "-01", round(float(v), 4)))
    return out


def datos_ica(estado: dict, forzar: bool, backfill: bool) -> dict[str, list[tuple[str, float]]] | None:
    publicado, contenido = buscar_ica(configuracion.hoy())
    if not forzar and not backfill and estado.get("ica_publicado") == publicado.isoformat():
        print(f"  INDEC: sin ICA nuevo (ultimo publicado {publicado:%d-%m-%Y}), no se procesa")
        return None
    datos = parsear_ica(contenido)
    print(f"  INDEC: ica_cuadros del {publicado:%d-%m-%Y}, {datos[CLAVE_EXP][0][0][:7]}..{datos[CLAVE_EXP][-1][0][:7]}")
    if backfill:
        hist = historia_datos_gob()
        for clave in CLAVES_ICA:
            desde = datos[clave][0][0]
            datos[clave] = [p for p in hist[clave] if p[0] < desde] + datos[clave]
    estado["_ica_nuevo"] = publicado.isoformat()
    return datos


# ---------------------------------------------------------------- carga
def cargar(db_path: Path = DB_PATH, backfill: bool = False, forzar: bool = False, ensayo: bool = False) -> dict:
    estado = leer_estado(db_path)
    lotes, fallas = {}, {}
    for nombre, fuente, claves in (("BCRA anexo del balance cambiario", lambda: datos_bcra(estado, forzar or backfill),
                                    CLAVES_BCRA),
                                   ("INDEC ICA", lambda: datos_ica(estado, forzar, backfill), CLAVES_ICA)):
        try:
            d = fuente()
            if d:
                lotes.update(d)
        except Exception as e:
            fallas[nombre] = (claves, f"{type(e).__name__}: {e}")
            print(f"  FALLO {nombre}: {e}")
    resumen = {}
    if lotes and not ensayo:
        destino = db_path.parent / "backups" / f"pwos_backup_pre-flujos-dolares_{datetime.now():%Y-%m-%d_%H%M%S}.db"
        destino.parent.mkdir(parents=True, exist_ok=True)
        backup_consistente(db_path, destino)
        print(f"Backup OK: {destino.name} (integrity_check=ok)")
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        con.execute("BEGIN;")
        for clave, serie in lotes.items():
            r = im.upsert_serie(con, clave, serie, origen=ORIGEN)
            resumen[clave] = r
            print(f"  {clave}: {len(serie)} meses {serie[0][0][:7]}..{serie[-1][0][:7]} -> nuevas "
                  f"{r['filas_nuevas']}, actualizadas {r['filas_actualizadas']}, sin cambio {r['sin_cambio']}")
        for nombre, (claves, error) in fallas.items():
            cm.registrar_error(con, list(claves), ORIGEN, error)
        con.execute("ROLLBACK;" if ensayo else "COMMIT;")
    except Exception as e:
        con.execute("ROLLBACK;")
        print(f"\nCARGA ABORTADA, rollback aplicado. Motivo: {e}")
        raise
    finally:
        con.close()
    if ensayo:
        print("\nENSAYO: rollback, no se escribio nada.")
    else:
        if "_anexo_nuevo" in estado:
            estado["anexo_last_modified"] = estado.pop("_anexo_nuevo")
        if "_ica_nuevo" in estado:
            estado["ica_publicado"] = estado.pop("_ica_nuevo")
        guardar_estado(db_path, {k: v for k, v in estado.items() if not k.startswith("_")})
        print("\nCarga OK." if not fallas else "\nCarga con fallas (ver arriba).")
    resumen["_fallas"] = {k: v[1] for k, v in fallas.items()}
    return resumen


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--backfill", action="store_true", help="toda la historia (ICA desde 1992 por datos.gob.ar)")
    ap.add_argument("--forzar", action="store_true", help="procesa aunque los archivos no hayan cambiado")
    ap.add_argument("--ensayo", action="store_true", help="todo en una transaccion y ROLLBACK")
    a = ap.parse_args()
    res = cargar(a.db, backfill=a.backfill, forzar=a.forzar, ensayo=a.ensayo)
    if res["_fallas"]:
        sys.exit(1)
