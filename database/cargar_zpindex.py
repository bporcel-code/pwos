"""
PWOS -- Epica 16, Real Estate (m2): zpindex de Zonaprop (2026-09-15,
pedido del usuario). Informe mensual en PDF por region: precio de venta
USD/m2 de departamentos, alquiler y rentabilidad. Epica 21 (2026-09-29): la
serie se acumula en `macro_historico` (via `upsert_benchmark`, clave mapeada
en `indicadores_catalogo`).

v2.59 (2026-11-19, precios inmobiliarios etapa 1, decisiones del usuario):
  - Ademas de la venta, el ALQUILER publicado (ARS/mes de la unidad media de
    50 m2: "2 ambientes" / "un dormitorio") de Cordoba y CABA. El alquiler en
    USD/m2 y la rentabilidad bruta NO se guardan: son derivados al vuelo
    (indicadores_macro), con el MEP promedio del mes. La rentabilidad que
    publica Zonaprop no se usa como serie (en 2022-2024 la calculo con el
    dolar oficial; va solo en la nota).
  - Cordoba es la serie principal (reactivada), CABA la referencia. Rosario
    sigue como estaba (solo venta, inactivo).
  - SI hay historia: el comentario anterior ("no se puede reconstruir el
    pasado") era falso. Zonaprop borro los informes viejos (/noticias/ da
    404), pero hay copias en el Internet Archive. `inventario_zpindex.py`
    arma el inventario exacto y deja los PDF en una cache local;
    `cargar_historia` los carga (origen 'backfill'). Los 4 informes de
    Cordoba con las cifras en imagen (2023-04 a 2024-08) se cargan a mano,
    verificados por el usuario (MANUALES, origen 'manual'): nunca OCR.

Extraccion (v2.59): la pagina "Resumen ejecutivo" tiene 3 columnas (Venta |
Alquiler | Rentabilidad). Extraida de corrido, pdfplumber intercala las
columnas renglon por renglon y las frases se cortan; recortando la pagina en
tercios cada columna sale limpia con la misma frase en todos los formatos
2020-2026 (verificado sobre las 42 ediciones con texto). La version anterior
buscaba "se ubica en USD ... por m" en todo el PDF: no anda en los formatos
viejos ("2.655 usd/m2") ni sirve para el alquiler.

URL de la edicion vigente: /blog/wp-content/uploads/{anio_pub}/{mes_pub}/
INDEX_{codigo}_REPORTE_{anio_dato}-{mes_dato}.pdf, con la carpeta de subida
del mes del dato o hasta 2 despues y a veces un sufijo ("-1"). Cordoba (CBA)
y Rosario (RSA) NO publican todos los meses, por eso se busca hacia atras
hasta 12 meses.
"""
import io
import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pdfplumber
import requests

from cargar_benchmarks_macro import indicadores_de_claves, upsert_benchmark
import cargas_macro as cm
import indicadores_macro as im
from backup_sqlite import backup_consistente
import configuracion

DB_PATH = configuracion.ruta_db()

_UA = {"User-Agent": "Mozilla/5.0 (PWOS zpindex fetch)"}

# clave de venta -> (nombre legible, codigo de region en la URL)
ZPINDEX_REGIONES = {
    "zpindex_caba_venta_usd_m2": ("CABA", "CABA"),
    "zpindex_cordoba_venta_usd_m2": ("Córdoba", "CBA"),
    "zpindex_rosario_venta_usd_m2": ("Rosario", "RSA"),
}
# v2.59: clave de alquiler (ARS/mes) por codigo de region. Rosario no (sin tocar).
ZPINDEX_ALQUILER = {
    "CABA": "zpindex_caba_alquiler_ars_mes",
    "CBA": "zpindex_cordoba_alquiler_ars_mes",
}
CLAVE_VENTA = {codigo: clave for clave, (_n, codigo) in ZPINDEX_REGIONES.items()}

DIR_CACHE = Path(__file__).parent / "descargas" / "zonaprop"
ARCHIVO_INVENTARIO = DIR_CACHE / "inventario.json"

# Informes de Cordoba con las cifras en imagen (sin texto extraible): leidos de
# la pagina "Resumen ejecutivo" y verificados por el usuario el 2026-11-19. Fuente:
# copias del Internet Archive de /noticias/wp-content/uploads/.../
# INDEX_CBA_REPORTE_AAAA-MM.pdf. La rentabilidad publicada (5.42, 5.68, 6.0 y
# 5.31 %) no se carga: la serie se calcula con el MEP (ver la nota).
MANUALES = {
    "2023-04": {"venta": 1121, "alquiler": 65780},
    "2023-07": {"venta": 1137, "alquiler": 78193},
    "2023-10": {"venta": 1166, "alquiler": 109325},
    "2024-08": {"venta": 1252, "alquiler": 303780},
}

# --- Extraccion de la pagina de resumen ------------------------------------
# Formato 2020: "2.655 usd/m2" y "cuesta $ 24.549 por mes"; desde 2021:
# "USD 2.436 por m2" y "se ubica en $ 40.364 por mes". Rentabilidad: "2.94%
# bruto anual" / "5.42% anual" (el titular a veces redondea: se toma la cifra
# con mas decimales de la columna).
RE_VENTA = re.compile(r"USD\s*([\d.,]+)\s*por\s*m|([\d.,]+)\s*usd\s*/\s*m", re.I)
RE_ALQUILER = re.compile(r"\$\s*([\d.,]+)\s*por mes", re.I)
RE_RENTA = re.compile(r"(\d+[.,]\d+)\s*%\s*(?:bruto\s*)?anual", re.I)
RE_UNIDAD_ALQ = re.compile(r"(2 ambientes|dos ambientes|un dormitorio)", re.I)


def _entero(crudo: str | None) -> float | None:
    """'1.284' / '1,546' / '445.796' -> 1284.0 / 1546.0 / 445796.0 (separador de
    miles; venta y alquiler nunca traen decimales)."""
    if not crudo:
        return None
    digitos = crudo.replace(".", "").replace(",", "")
    return float(digitos) if digitos.isdigit() else None


def columnas_resumen(contenido: bytes) -> tuple[int | None, list[str]]:
    """(pagina 1-based, [venta, alquiler, rentabilidad]) de la pagina de resumen,
    o (None, []) si no hay pagina con las 3 palabras y cifras en texto (informe
    en imagen: nunca se adivina por OCR)."""
    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        for n, p in enumerate(pdf.pages[:5]):
            t = (p.extract_text() or "").lower()
            if "venta" in t and "alquiler" in t and "rentabilidad" in t:
                x0, top, x1, bottom = p.bbox
                w = x1 - x0
                cols = [re.sub(r"\s+", " ", p.crop((x0 + w * i / 3, top, min(x1, x0 + w * (i + 1) / 3),
                                                    bottom)).extract_text() or "") for i in range(3)]
                if not any(re.search(r"\d", c) for c in cols):
                    return None, []  # solo los titulos en texto, las cifras en imagen
                return n + 1, cols
    return None, []


def cifras_de_pdf(contenido: bytes) -> dict:
    """{venta, alquiler, rentabilidad_publicada, unidad_alquiler, pagina_resumen};
    cada cifra None si no aparece (nunca se adivina)."""
    pagina, cols = columnas_resumen(contenido)
    return {**cifras_de_columnas(cols), "pagina_resumen": pagina}


def cifras_de_columnas(cols: list[str]) -> dict:
    """Las cifras de las 3 columnas de texto [venta, alquiler, rentabilidad]
    (funcion pura: la prueban los tests sin PDF)."""
    if not cols:
        return {"venta": None, "alquiler": None, "rentabilidad_publicada": None, "unidad_alquiler": None}
    m_venta = RE_VENTA.search(cols[0])
    m_alq = RE_ALQUILER.search(cols[1])
    m_uni = RE_UNIDAD_ALQ.search(cols[1])
    rentas = RE_RENTA.findall(cols[2])
    renta = max(rentas, key=lambda s: len(re.split(r"[.,]", s)[1])) if rentas else None
    return {
        "venta": _entero(next((g for g in m_venta.groups() if g), None)) if m_venta else None,
        "alquiler": _entero(m_alq.group(1)) if m_alq else None,
        "rentabilidad_publicada": float(renta.replace(",", ".")) if renta else None,
        "unidad_alquiler": m_uni.group(1).lower() if m_uni else None,
    }


def _precio_venta_m2_de_pdf(contenido_pdf: bytes) -> float | None:
    """Compatibilidad (backfill / generar_demo.py): la venta del PDF."""
    return cifras_de_pdf(contenido_pdf)["venta"]


# --- URLs ---------------------------------------------------------------------
def url_zpindex_mes(codigo_region: str, anio: int, mes: int, solo_habitual: bool = False) -> str | None:
    """URL viva del informe de ese mes de datos, o None. La carpeta de subida es
    la del mes del dato o hasta 2 despues, y a veces el archivo lleva sufijo.
    `solo_habitual`: solo la variante de casi todos los meses (carpeta del mes
    siguiente, sin sufijo): 1 HEAD en vez de 9."""
    variantes = [(1, "")] if solo_habitual else [(d, s) for d in (1, 0, 2) for s in ("", "-1", "-2")]
    for desfase, sufijo in variantes:
        total = anio * 12 + (mes - 1) + desfase
        anio_pub, mes_pub = total // 12, total % 12 + 1
        url = (f"https://www.zonaprop.com.ar/blog/wp-content/uploads/{anio_pub:04d}/{mes_pub:02d}/"
               f"INDEX_{codigo_region}_REPORTE_{anio:04d}-{mes:02d}{sufijo}.pdf")
        try:
            if requests.head(url, headers=_UA, timeout=15, allow_redirects=True).status_code == 200:
                return url
        except requests.RequestException:
            pass
    return None


MESES_VARIANTES_VIGENTE = 3   # la 2da pasada (todas las variantes) solo para los meses mas recientes


def _url_zpindex_vigente(codigo_region: str, meses_atras: int = 12) -> str | None:
    """La edicion mas nueva, hacia atras desde el mes pasado (Cordoba/Rosario no
    publican todos los meses). 1ra pasada: la variante habitual, 1 HEAD por mes
    hasta `meses_atras` (como antes de la v2.59). 2da pasada, solo si la 1ra no
    encontro nada: todas las variantes en los ultimos MESES_VARIANTES_VIGENTE.
    Probar las 9 variantes en los 12 meses tardaba mas que el timeout de la API
    (90 s) con Cordoba sin publicar desde 2026-03 (corrida del 2026-11-19)."""
    hoy = date.today()
    meses = [(t // 12, t % 12 + 1) for t in (hoy.year * 12 + (hoy.month - 1) - a for a in range(1, meses_atras + 1))]
    for anio, mes in meses:
        url = url_zpindex_mes(codigo_region, anio, mes, solo_habitual=True)
        if url:
            return url
    for anio, mes in meses[:MESES_VARIANTES_VIGENTE]:
        url = url_zpindex_mes(codigo_region, anio, mes)
        if url:
            return url
    return None


def obtener_edicion(codigo_region: str) -> dict | None:
    """La edicion vigente de una region: {mes 'AAAA-MM', url, cifras...}, o None
    si no hay edicion en los ultimos 12 meses."""
    url = _url_zpindex_vigente(codigo_region)
    if url is None:
        return None
    r = requests.get(url, headers=_UA, timeout=60)
    r.raise_for_status()
    m = re.search(r"REPORTE_(\d{4})-(\d{2})", url)
    return {"mes": f"{m.group(1)}-{m.group(2)}", "url": url, **cifras_de_pdf(r.content)}


def _dato(ed: dict, cifra: str, descripcion: str) -> dict | None:
    """El dato de una cifra de la edicion en el formato de upsert_benchmark."""
    if ed.get(cifra) is None:
        return None
    return {"valor_pct": ed[cifra], "fecha_dato": f"{ed['mes']}-01", "fuente": f"{descripcion} ({ed['url']})"}


def obtener_zpindex(clave: str) -> dict | None:
    """Compatibilidad: el dato de VENTA de la edicion vigente."""
    if clave not in ZPINDEX_REGIONES:
        raise ValueError(f"clave zpindex invalida: {clave!r} (validas: {tuple(ZPINDEX_REGIONES)})")
    nombre, codigo = ZPINDEX_REGIONES[clave]
    ed = obtener_edicion(codigo)
    return _dato(ed, "venta", f"Zonaprop zpindex {nombre}, venta USD/m2") if ed else None


def claves_del_camino() -> list[str]:
    """Todas las series que escribe la carga mensual (para cargas_macro)."""
    return list(ZPINDEX_REGIONES) + list(ZPINDEX_ALQUILER.values())


# --- Carga mensual (n8n, dia 5) ---------------------------------------------
def hacer_backup(db_path: Path) -> None:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"pwos_backup_pre-zpindex_{datetime.now():%Y-%m-%d_%H%M%S}.db"
    # API de backup de SQLite, no copia del archivo: consistente aunque otro proceso escriba (2026-11-06).
    backup_consistente(db_path, backup_path)
    print(f"Backup OK: {backup_path.name} (integrity_check=ok)")


ORIGEN = "zpindex"   # camino en indicadores_cargas (v2.52)


def cargar(db_path: Path = DB_PATH) -> None:
    hacer_backup(db_path)

    con = sqlite3.connect(db_path, isolation_level=None)
    con.execute("PRAGMA foreign_keys = ON;")
    ahora = datetime.now().isoformat()

    try:
        con.execute("BEGIN;")
        for clave, (nombre, codigo) in ZPINDEX_REGIONES.items():
            print(f"=== zpindex {nombre} ===")
            clave_alq = ZPINDEX_ALQUILER.get(codigo)
            claves = [clave] + ([clave_alq] if clave_alq else [])
            try:
                ed = obtener_edicion(codigo)  # una sola descarga por region
                if ed is None:
                    print("  SIN DATO (no se encontro edicion en los ultimos 12 meses)")
                upsert_benchmark(con, clave, _dato(ed, "venta", f"Zonaprop zpindex {nombre}, venta USD/m2")
                                 if ed else None, ahora, origen=ORIGEN)
                if clave_alq:
                    desc = f"Zonaprop zpindex {nombre}, alquiler ARS/mes ({(ed or {}).get('unidad_alquiler')})"
                    upsert_benchmark(con, clave_alq, _dato(ed, "alquiler", desc) if ed else None, ahora,
                                     origen=ORIGEN)
            except Exception as e:
                print(f"  FALLO: {e}")
                cm.registrar_error(con, indicadores_de_claves(con, claves), ORIGEN, f"{type(e).__name__}: {e}")

        rotos = con.execute("PRAGMA foreign_key_check;").fetchall()
        if rotos:
            raise RuntimeError(f"foreign_key_check encontro filas rotas: {rotos}")

        con.execute("COMMIT;")
        print("\nCarga OK.")
    except Exception as e:
        con.execute("ROLLBACK;")
        print(f"\nCARGA ABORTADA, rollback aplicado. Motivo: {e}")
        raise
    finally:
        con.close()


# --- Historia (v2.59) ---------------------------------------------------------
def puntos_inventario(regiones: tuple[str, ...] = ("CBA", "CABA")) -> dict[str, list[tuple[str, float]]]:
    """{clave: [(fecha, valor), ...]} desde los PDF de la cache del inventario
    (inventario_zpindex.py). Vuelve a extraer cada PDF (no confia en las cifras
    guardadas en el JSON)."""
    if not ARCHIVO_INVENTARIO.exists():
        raise SystemExit(f"falta {ARCHIVO_INVENTARIO}: correr antes inventario_zpindex.py")
    inv = json.loads(ARCHIVO_INVENTARIO.read_text(encoding="utf-8"))
    out: dict[str, list[tuple[str, float]]] = {}
    for k in sorted(inv):
        codigo, mes = k.split("_", 1)
        if codigo not in regiones or inv[k].get("estado") != "ok":
            continue
        c = cifras_de_pdf((DIR_CACHE / f"{k}.pdf").read_bytes())
        if c["venta"] is not None:
            out.setdefault(CLAVE_VENTA[codigo], []).append((f"{mes}-01", c["venta"]))
        if c["alquiler"] is not None and codigo in ZPINDEX_ALQUILER:
            out.setdefault(ZPINDEX_ALQUILER[codigo], []).append((f"{mes}-01", c["alquiler"]))
    return out


def puntos_manuales() -> dict[str, list[tuple[str, float]]]:
    return {
        CLAVE_VENTA["CBA"]: [(f"{m}-01", float(v["venta"])) for m, v in MANUALES.items()],
        ZPINDEX_ALQUILER["CBA"]: [(f"{m}-01", float(v["alquiler"])) for m, v in MANUALES.items()],
    }


def cargar_historia(db_path: Path, ensayo: bool = False) -> dict:
    """Carga la historia (inventario -> 'backfill', MANUALES -> 'manual') en una
    transaccion. Con `ensayo` hace todo y al final ROLLBACK (no queda nada
    escrito). Devuelve el resumen de upsert_serie por clave y origen."""
    lotes = [("backfill", puntos_inventario()), ("manual", puntos_manuales())]
    if not ensayo:
        hacer_backup(db_path)
    con = sqlite3.connect(db_path, isolation_level=None)
    resumen = {}
    try:
        con.execute("BEGIN;")
        sql_fuera = "SELECT COUNT(*), TOTAL(valor) FROM macro_historico WHERE clave NOT LIKE 'zpindex%';"
        fuera = con.execute(sql_fuera).fetchone()
        for origen, puntos in lotes:
            for clave, serie in puntos.items():
                r = im.upsert_serie(con, clave, serie, origen=origen)
                resumen[f"{clave} [{origen}]"] = r
                print(f"  {clave} [{origen}]: {len(serie)} puntos {serie[0][0][:7]}..{serie[-1][0][:7]} -> {r}")
        if con.execute(sql_fuera).fetchone() != fuera:
            raise RuntimeError("cambio macro_historico fuera de las claves zpindex")
        rotos = con.execute("PRAGMA foreign_key_check;").fetchall()
        if rotos:
            raise RuntimeError(f"foreign_key_check encontro filas rotas: {rotos}")
        con.execute("ROLLBACK;" if ensayo else "COMMIT;")
        print("\nENSAYO: rollback, no se escribio nada." if ensayo else "\nHistoria cargada.")
    except Exception as e:
        con.execute("ROLLBACK;")
        print(f"\nCARGA ABORTADA, rollback aplicado. Motivo: {e}")
        raise
    finally:
        con.close()
    return resumen


def backfill(db_path: Path, clave: str, desde: str, hasta: str) -> dict:
    """Compatibilidad (generar_demo.py): carga en `macro_historico` la VENTA de
    cada mes AAAA-MM entre `desde` y `hasta` que tenga informe VIVO con precio
    extraible y, del mismo PDF, el ALQUILER de la region (si tiene clave de
    alquiler y la cifra aparece; nunca se adivina). Devuelve {mes: precio o motivo}."""
    _nombre, codigo = ZPINDEX_REGIONES[clave]
    clave_alq = ZPINDEX_ALQUILER.get(codigo)
    a, m = map(int, desde.split("-"))
    fin = tuple(map(int, hasta.split("-")))
    puntos, alquileres, detalle = [], [], {}
    while (a, m) <= fin:
        url = url_zpindex_mes(codigo, a, m)
        cifras = {}
        if url:
            r = requests.get(url, headers=_UA, timeout=60)
            cifras = cifras_de_pdf(r.content) if r.ok else {}
        precio = cifras.get("venta")
        detalle[f"{a}-{m:02d}"] = precio if precio is not None else ("sin precio extraible" if url else "sin informe")
        if precio is not None:
            puntos.append((f"{a}-{m:02d}-01", precio))
        if clave_alq and cifras.get("alquiler") is not None:
            alquileres.append((f"{a}-{m:02d}-01", cifras["alquiler"]))
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    if puntos or alquileres:
        con = sqlite3.connect(db_path)
        with con:
            if puntos:
                im.upsert_serie(con, clave, puntos, origen="backfill")
            if alquileres:
                im.upsert_serie(con, clave_alq, alquileres, origen="backfill")
        con.close()
    return detalle


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--historia", action="store_true",
                    help="carga la historia del inventario + los manuales de Cordoba (v2.59)")
    ap.add_argument("--ensayo", action="store_true", help="con --historia: todo en una transaccion y ROLLBACK")
    ap.add_argument("--backfill", nargs=3, metavar=("CLAVE", "DESDE", "HASTA"),
                    help="ej.: zpindex_caba_venta_usd_m2 2025-09 2026-09 (solo informes vivos)")
    args = ap.parse_args()
    if args.historia:
        cargar_historia(args.db, ensayo=args.ensayo)
    elif args.backfill:
        print(json.dumps(backfill(args.db, *args.backfill), ensure_ascii=False, indent=1))
    else:
        cargar(args.db)
