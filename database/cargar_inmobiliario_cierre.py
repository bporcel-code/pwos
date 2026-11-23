"""
PWOS -- precios inmobiliarios de CIERRE en CABA (precios inmobiliarios, etapa 2;
decisiones del usuario del 2026-11-20). Dos fuentes, toda la historia en cada
corrida (las dos revisan meses anteriores y cada edicion trae la serie entera):

1. Colegio de Escribanos de la Ciudad de Buenos Aires -- un post mensual
   (~dia 22 del mes siguiente) con Excel:
   - "<Mes>-<Anio>-Cotizacion-escrituracion-promedio.xls": por mes desde
     2016-01, el dolar usado y el monto medio por escritura de compraventa en
     USD. El Colegio convierte con el DOLAR OFICIAL promedio: en el cepo
     (2019-2023) sobreestima el valor en dolares. Se guardan las dos cifras tal
     cual (`escribanos_caba_monto_medio_usd_oficial`, `escribanos_caba_dolar_
     oficial`, componentes) y la serie que se mira es el derivado al vuelo
     `escribanos_caba_monto_medio_usd` (monto en pesos / MEP promedio del mes;
     ADR-001). Es POR ESCRITURA, no por m2: le afecta que se vende cada mes.
   - "<Mes>-<Anio>-Comparativo-anual-por-mes.xls": la cantidad de escrituras de
     ESE mes calendario en cada anio desde 2016. Con las 12 ediciones mas
     recientes (una por mes) sale la serie mensual completa
     (`escribanos_caba_escrituras`).
   Los posts se descubren en la categoria "estadisticas-de-escrituras" (2
   paginas = mas de 12 meses); los Excel, por los enlaces de cada post.

2. UCEMA / RE/MAX / Reporte Inmobiliario, "Indice M2 Real" -- PDF mensual
   (~mitad del mes siguiente) con, por mes desde 2020-01, el precio de CIERRE
   promedio en USD/m2 de departamentos en CABA y el "precio de venta vs.
   publicado" (%) = descuento de negociacion (`ucema_caba_cierre_usd_m2`,
   `ucema_caba_descuento_pct`, indice general; los de 1/2/3 ambientes no se
   cargan, decision del usuario). La ultima edicion se descubre en el listado de
   ucema.edu.ar/indices-y-bases-de-datos (m2-MMAAAA) y su PDF por el enlace.
   Lectura: las paginas "PRECIOS GENERALIZADOS" tienen la tabla del anio de la
   edicion (una columna) y despues dos anios por pagina; el texto de corrido
   sale corrido un renglon (las cifras estan 3,3 pt arriba del nombre del mes),
   asi que cada cifra se asigna al nombre de mes verticalmente mas cercano
   (control: |dy| < 10 pt). Los anios salen del orden de las paginas (edicion,
   edicion-1/-2, ...) y se verifican contra el encabezado (que a veces viene
   con los glifos duplicados: "22002255" = 2025). "N/A" = sin dato.

Uso:
    python cargar_inmobiliario_cierre.py [--db RUTA] [--ensayo]
"""
import io
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pdfplumber
import requests
import xlrd

import cargas_macro as cm
import configuracion
import indicadores_macro as im
from backup_sqlite import backup_consistente

DB_PATH = configuracion.ruta_db()
ORIGEN = "inmobiliario"
_UA = {"User-Agent": "Mozilla/5.0 (PWOS inmobiliario)"}

CLAVE_USD_OFICIAL = "escribanos_caba_monto_medio_usd_oficial"
CLAVE_DOLAR_OFICIAL = "escribanos_caba_dolar_oficial"
CLAVE_ESCRITURAS = "escribanos_caba_escrituras"
CLAVE_CIERRE = "ucema_caba_cierre_usd_m2"
CLAVE_DESCUENTO = "ucema_caba_descuento_pct"
CLAVES = (CLAVE_USD_OFICIAL, CLAVE_DOLAR_OFICIAL, CLAVE_ESCRITURAS, CLAVE_CIERRE, CLAVE_DESCUENTO)

MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre")
MESES_CORTOS = {m[:3]: i + 1 for i, m in enumerate(MESES)}

ESCRIBANOS_CATEGORIA = "https://www.colegio-escribanos.org.ar/category/estadisticas-de-escrituras/"
RE_POST = re.compile(r"https://www\.colegio-escribanos\.org\.ar/\d{4}/\d{2}/\d{2}/"
                     r"cantidad-de-escrituras-de-compraventa-realizadas-en-([a-z]+)-(\d{4})/")
UCEMA_LISTADO = "https://ucema.edu.ar/indices-y-bases-de-datos"
RE_UCEMA_EDICION = re.compile(r'href="(/indices-y-bases-de-datos/m2-(\d{2})(\d{4}))"')


def _get(url: str, timeout: int = 60) -> requests.Response:
    r = requests.get(url, headers=_UA, timeout=timeout)
    r.raise_for_status()
    return r


# ---------------------------------------------------------------- Escribanos
def posts_escribanos(paginas: int = 2) -> dict[str, str]:
    """{'AAAA-MM': url del post}, de las primeras `paginas` de la categoria."""
    out = {}
    for n in range(1, paginas + 1):
        html = _get(ESCRIBANOS_CATEGORIA + (f"page/{n}/" if n > 1 else "")).text
        for m in RE_POST.finditer(html):
            if m.group(1) in MESES:
                out[f"{m.group(2)}-{MESES.index(m.group(1)) + 1:02d}"] = m.group(0)
    return out


def excel_del_post(url: str, sufijo: str) -> str | None:
    m = re.search(r'href="(https://www\.colegio-escribanos\.org\.ar/noticias/[^"]*-' + re.escape(sufijo) + r'\.xls)"',
                  _get(url).text)
    return m.group(1) if m else None


def _mes_de_celda(valor, datemode: int) -> str | None:
    """Fecha de Excel (numero) o texto tipo 'jun_26' -> 'AAAA-MM'."""
    if isinstance(valor, float) and valor > 0:
        y, mth, *_ = xlrd.xldate_as_tuple(valor, datemode)
        return f"{y:04d}-{mth:02d}"
    m = re.fullmatch(r"([a-z]{3})[_\- ]?(\d{2})", str(valor).strip().lower())
    if m and m.group(1) in MESES_CORTOS:
        return f"20{m.group(2)}-{MESES_CORTOS[m.group(1)]:02d}"
    return None


def parsear_cotizacion(contenido: bytes) -> list[tuple[str, float, float]]:
    """[(AAAA-MM, dolar oficial, monto medio USD)] del Excel 'Cotizacion-
    escrituracion-promedio' (Mes | Dolar | Mes | Promedio compraventa). Toma la
    hoja con mas filas validas (no siempre es la primera)."""
    wb = xlrd.open_workbook(file_contents=contenido)
    mejor = []
    for sh in wb.sheets():
        out = []
        for r in range(sh.nrows):
            fila = [sh.cell_value(r, c) for c in range(min(sh.ncols, 4))]
            if len(fila) < 4:
                continue
            mes, mes2 = _mes_de_celda(fila[0], wb.datemode), _mes_de_celda(fila[2], wb.datemode)
            if mes and mes == mes2 and isinstance(fila[1], float) and isinstance(fila[3], float) and fila[1] > 0:
                out.append((mes, fila[1], fila[3]))
        mejor = out if len(out) > len(mejor) else mejor
    return mejor


def parsear_comparativo(contenido: bytes, mes_calendario: int) -> list[tuple[str, float]]:
    """[(AAAA-MM, cantidad)] del Excel 'Comparativo-anual-por-mes': filas
    'Anio AAAA' con la cantidad de actos de ese mes calendario. Toma la hoja con
    mas filas validas (en la edicion de oct-2025 la primera es una 'Hoja4' vacia)
    y, en cada fila, la cantidad a la derecha del primer 'Anio AAAA' de las 3
    primeras columnas (en la de dic-2025 la tabla empieza en la columna B)."""
    mejor = []
    for sh in xlrd.open_workbook(file_contents=contenido).sheets():
        out = []
        for r in range(sh.nrows):
            for c in range(min(3, sh.ncols - 1)):
                m = re.fullmatch(r"A\S{1,2}o (\d{4})", str(sh.cell_value(r, c)).strip())
                if m:
                    if isinstance(sh.cell_value(r, c + 1), float):
                        out.append((f"{m.group(1)}-{mes_calendario:02d}", sh.cell_value(r, c + 1)))
                    break
        mejor = out if len(out) > len(mejor) else mejor
    return mejor


def datos_escribanos() -> dict[str, list[tuple[str, float]]]:
    posts = posts_escribanos()
    if not posts:
        raise RuntimeError("no se encontraron posts de estadisticas de escrituras")
    ultimos = sorted(posts)[-12:]
    url_cot = excel_del_post(posts[ultimos[-1]], "Cotizacion-escrituracion-promedio")
    if not url_cot:
        raise RuntimeError(f"el post de {ultimos[-1]} no trae el Excel de escrituracion promedio")
    cot = parsear_cotizacion(_get(url_cot).content)
    escrituras = {}
    for mes in ultimos:                      # el mas nuevo de cada mes calendario manda
        url = excel_del_post(posts[mes], "Comparativo-anual-por-mes")
        if url:
            for f, v in parsear_comparativo(_get(url).content, int(mes[5:])):
                escrituras[f] = v
    return {
        CLAVE_DOLAR_OFICIAL: [(f"{m}-01", d) for m, d, _ in cot],
        CLAVE_USD_OFICIAL: [(f"{m}-01", u) for m, _, u in cot],
        CLAVE_ESCRITURAS: [(f"{m}-01", v) for m, v in sorted(escrituras.items())],
    }


# ---------------------------------------------------------------- UCEMA
RE_VAL = re.compile(r"^\d{3,5}$")
RE_PCT = re.compile(r"^-?\d+,\d+$")
MESES_MAY = tuple(m.upper() for m in MESES)
DY_MAXIMO = 10


def edicion_ucema() -> tuple[str, str]:
    """('AAAA-MM' de la edicion mas nueva, url del PDF)."""
    ediciones = {f"{a}-{m}": ruta for ruta, m, a in RE_UCEMA_EDICION.findall(_get(UCEMA_LISTADO).text)}
    if not ediciones:
        raise RuntimeError("no se encontraron ediciones del Indice M2 Real en el listado de UCEMA")
    mes = max(ediciones)
    m = re.search(r'href="([^"]*Informe_M2_Real[^"]*\.pdf)"', _get("https://ucema.edu.ar" + ediciones[mes]).text)
    if not m:
        raise RuntimeError(f"la pagina de la edicion {mes} no tiene el PDF")
    return mes, m.group(1)


def _anio_de_encabezado(region) -> int | None:
    """El anio del encabezado de la tabla; con glifos duplicados ('22002255'),
    se toma una de cada dos cifras."""
    for w in region.extract_words():
        t = w["text"]
        if re.fullmatch(r"20[12]\d", t):
            return int(t)
        if re.fullmatch(r"\d{8}", t) and t[0::2].startswith("20"):
            return int(t[0::2])
    return None


def _tabla_meses(region) -> dict[int, tuple[float | None, float | None]]:
    """{mes: (valor USD/m2, % venta vs publicado)}, cada cifra al nombre de mes
    verticalmente mas cercano (|dy| < DY_MAXIMO); 'N/A' -> None."""
    ws = region.extract_words()
    centro = lambda w: (w["top"] + w["bottom"]) / 2
    meses = [w for w in ws if w["text"] in MESES_MAY]
    out = {MESES_MAY.index(m["text"]) + 1: [None, None] for m in meses}
    for w in ws:
        es_val, es_pct = RE_VAL.match(w["text"]), RE_PCT.match(w["text"])
        if not (es_val or es_pct) or not meses:
            continue
        m = min(meses, key=lambda m: abs(centro(m) - centro(w)))
        if abs(centro(m) - centro(w)) >= DY_MAXIMO:
            continue                            # anio del encabezado, numero de pagina
        par = out[MESES_MAY.index(m["text"]) + 1]
        if es_val:
            if par[0] is not None:
                raise RuntimeError(f"dos valores para {m['text']}")
            par[0] = float(w["text"])
        else:
            if par[1] is not None:
                raise RuntimeError(f"dos porcentajes para {m['text']}")
            par[1] = float(w["text"].replace(",", "."))
    return {k: tuple(v) for k, v in out.items()}


def parsear_ucema(contenido: bytes, anio_edicion: int) -> list[tuple[str, float | None, float | None]]:
    """[(AAAA-MM, cierre USD/m2, descuento %)] del indice general."""
    out = []
    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        paginas = [p for p in pdf.pages
                   if "PRECIOS GENERALIZADOS" in (p.extract_text() or "").upper()
                   and "Valor M2" in (p.extract_text() or "")]
        if not paginas:
            raise RuntimeError("el PDF no tiene las tablas de PRECIOS GENERALIZADOS")
        esperado = anio_edicion
        for i, p in enumerate(paginas):
            x0, top, x1, bottom = p.bbox
            regiones = [p] if i == 0 else [p.crop((x0, top, (x0 + x1) / 2, bottom)),
                                           p.crop(((x0 + x1) / 2, top, x1, bottom))]
            for reg in regiones:
                anio = esperado
                leido = _anio_de_encabezado(reg)
                if leido is not None and leido != anio:
                    raise RuntimeError(f"pagina {p.page_number}: encabezado {leido}, se esperaba {anio}")
                for mes, (val, pct) in sorted(_tabla_meses(reg).items()):
                    out.append((f"{anio}-{mes:02d}", val, pct))
                esperado -= 1
    return sorted(out)


def datos_ucema() -> tuple[str, dict[str, list[tuple[str, float]]]]:
    mes, url = edicion_ucema()
    filas = parsear_ucema(_get(url, timeout=90).content, int(mes[:4]))
    return mes, {
        CLAVE_CIERRE: [(f"{m}-01", v) for m, v, _ in filas if v is not None],
        CLAVE_DESCUENTO: [(f"{m}-01", d) for m, _, d in filas if d is not None],
    }


# ---------------------------------------------------------------- carga
def cargar(db_path: Path = DB_PATH, ensayo: bool = False) -> dict:
    lotes, fallas = {}, {}
    for nombre, fuente, claves in (("Escribanos CABA", datos_escribanos, (CLAVE_USD_OFICIAL, CLAVE_DOLAR_OFICIAL,
                                                                            CLAVE_ESCRITURAS)),
                                   ("UCEMA M2 Real", lambda: datos_ucema()[1], (CLAVE_CIERRE, CLAVE_DESCUENTO))):
        try:
            lotes.update(fuente())
        except Exception as e:
            fallas[nombre] = (claves, f"{type(e).__name__}: {e}")
            print(f"  FALLO {nombre}: {e}")
    if not ensayo:
        destino = db_path.parent / "backups" / f"pwos_backup_pre-inmobiliario_{datetime.now():%Y-%m-%d_%H%M%S}.db"
        destino.parent.mkdir(parents=True, exist_ok=True)
        backup_consistente(db_path, destino)
        print(f"Backup OK: {destino.name} (integrity_check=ok)")
    con = sqlite3.connect(db_path, isolation_level=None)
    resumen = {}
    try:
        con.execute("BEGIN;")
        for clave, serie in lotes.items():
            r = im.upsert_serie(con, clave, serie, origen=ORIGEN)
            resumen[clave] = r
            print(f"  {clave}: {len(serie)} puntos {serie[0][0][:7]}..{serie[-1][0][:7]} -> nuevas "
                  f"{r['filas_nuevas']}, actualizadas {r['filas_actualizadas']}, sin cambio {r['sin_cambio']}")
        for nombre, (claves, error) in fallas.items():
            cm.registrar_error(con, list(claves), ORIGEN, error)
        con.execute("ROLLBACK;" if ensayo else "COMMIT;")
        print("\nENSAYO: rollback, no se escribio nada." if ensayo else "\nCarga OK.")
    except Exception as e:
        con.execute("ROLLBACK;")
        print(f"\nCARGA ABORTADA, rollback aplicado. Motivo: {e}")
        raise
    finally:
        con.close()
    return resumen


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="todo en una transaccion y ROLLBACK")
    a = ap.parse_args()
    cargar(a.db, ensayo=a.ensayo)
