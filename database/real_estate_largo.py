"""
PWOS -- real estate de CABA con historia larga (v2.68, 2026-11-25; ticket
«Series de clases de activo v2», punto 5; decisiones del usuario del 25-11).

Tres fuentes oficiales del Gobierno de la Ciudad, que NO se empalman entre si
(cada una es su propia serie, con su universo de avisos):

1. GCBA, Secretaria de Planeamiento, «Departamentos en venta» (datos abiertos,
   https://data.buenosaires.gob.ar/dataset/departamentos-venta): relevamiento
   ANUAL, en diciembre, de los avisos de departamentos en venta (clasificados de
   Clarin y La Nacion, portales e inmobiliarias). Un CSV por anio, aviso por
   aviso. La serie es el promedio simple de U_S_M2, que reproduce EXACTO la
   serie oficial publicada 2001-2011 (informe «2001-2012 Relevamiento de mercado
   inmobiliario», p. 39: `OFICIAL_2001_2011`; la carga aborta si no coincide).
   Se usa 2001-2015: en 2016 la fuente pasa a ser solo Zonaprop y el promedio
   salta 25 % (cambio de metodo: corte en 2015, decision del usuario).
   Para la rentabilidad (contexto) tambien la MEDIANA del precio total (DOLARES)
   de los avisos de 2 ambientes, 2010-2015 (la mediana y no el promedio: hay
   avisos atipicos, p. ej. 2008 promedio USD 145.659).
2. IDECBA, «Dinamica del mercado de venta de departamentos» (informe trimestral
   en PDF, avisos de Argenprop): USD/m2 promedio de publicacion de departamentos
   USADOS de 2 AMBIENTES, total de la Ciudad (los usados son ~75 % de la oferta y
   2 ambientes el tamanio mas publicado), desde 2016-T1. El trimestre se lee de
   la portada: tres publicaciones tienen el trimestre mal en la URL. El dato
   aparece dos veces en cada informe (cuadro de 2 ambientes y cuadro resumen);
   si no coinciden, ese trimestre queda sin dato. Hasta 2020-T2 los informes
   tambien dan el precio medio de una unidad usada de 2 ambientes (en el texto):
   se toma solo si el m2 implicito (precio / USD por m2) es razonable (35-60 m2).
3. IDECBA, precio de alquiler (datos abiertos, dataset «alquileres»): precio
   promedio mensual de publicacion, en pesos, de departamentos de 2 ambientes
   (usados y a estrenar juntos), desde 2010-03.

Nada se estima ni se interpola: lo que no esta queda sin dato.
"""
from __future__ import annotations

import csv
import io
import re
import statistics

import requests

UA = {"User-Agent": "Mozilla/5.0 (PWOS series clases de activo)"}
TIMEOUT = 90

# ------------------------------------------------------------------ 1. GCBA anual
URL_GCBA_CSV = "https://cdn.buenosaires.gob.ar/datosabiertos/datasets/departamentos-en-venta/departamentos-en-venta-{anio}.csv"
ANIOS_GCBA = range(2001, 2016)           # 2016: cambio de metodo (solo Zonaprop), fuera
ANIOS_GCBA_2AMB = range(2010, 2016)      # rentabilidad: desde que hay alquiler de IDECBA
# Serie oficial publicada (USD/m2, promedio de la Ciudad, diciembre de cada anio).
OFICIAL_2001_2011 = {2001: 891, 2002: 505, 2003: 602, 2004: 813, 2005: 915, 2006: 1117, 2007: 1300,
                     2008: 1599, 2009: 1692, 2010: 1784, 2011: 2168}


def _decodificar(contenido: bytes) -> str:
    try:
        texto = contenido.decode("utf-8")
    except UnicodeDecodeError:
        texto = contenido.decode("latin-1")
    return texto.lstrip("﻿")


def _numero(crudo) -> float | None:
    try:
        v = float(str(crudo).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def resumen_gcba(contenido: bytes) -> dict:
    """Del CSV de un anio: {'usd_m2': promedio de U_S_M2, 'avisos': n,
    'unidad_2amb': mediana de DOLARES de los avisos de 2 ambientes o None,
    'avisos_2amb': n}."""
    filas = list(csv.DictReader(io.StringIO(_decodificar(contenido)), delimiter=";"))
    if not filas or "U_S_M2" not in filas[0]:
        raise ValueError("el CSV no tiene la columna U_S_M2")
    usd_m2 = [v for v in (_numero(f.get("U_S_M2")) for f in filas) if v]
    dos = [v for v in (_numero(f.get("DOLARES")) for f in filas
                       if (f.get("AMBIENTES") or "").strip() in ("2", "2.0")) if v]
    return {"usd_m2": statistics.mean(usd_m2), "avisos": len(usd_m2),
            "unidad_2amb": statistics.median(dos) if dos else None, "avisos_2amb": len(dos)}


def descargar_gcba(anios=ANIOS_GCBA, obtener=None) -> dict[int, dict]:
    """{anio: resumen_gcba}. Verifica contra la serie oficial publicada."""
    obtener = obtener or (lambda url: requests.get(url, headers=UA, timeout=TIMEOUT))
    out = {}
    for anio in anios:
        r = obtener(URL_GCBA_CSV.format(anio=anio))
        r.raise_for_status()
        out[anio] = resumen_gcba(r.content)
    verificar_oficial(out)
    return out


TOLERANCIA_OFICIAL = 0.005   # 0,5 %: 2008 da 1.594,6 contra 1.599 publicado (el resto, dentro de ±1)


def verificar_oficial(resumenes: dict[int, dict]) -> None:
    """Los avisos tienen que reproducir la serie oficial publicada (hasta 0,5 %:
    el dataset de 2008 parece depurado despues del informe). Se carga el valor
    de los avisos, el mismo metodo para 2001-2015."""
    for anio, oficial in OFICIAL_2001_2011.items():
        if anio in resumenes and abs(resumenes[anio]["usd_m2"] / oficial - 1) > TOLERANCIA_OFICIAL:
            raise ValueError(f"GCBA {anio}: promedio {resumenes[anio]['usd_m2']:.1f} no coincide con la serie "
                             f"oficial publicada ({oficial}); no se carga")


def puntos_gcba(resumenes: dict[int, dict]) -> dict[str, list[tuple[str, float]]]:
    """Fechados el 1 de diciembre (el relevamiento es de diciembre)."""
    return {
        "gcba_caba_oferta_usd_m2": [(f"{a}-12-01", round(r["usd_m2"], 2)) for a, r in sorted(resumenes.items())],
        "gcba_caba_2amb_unidad_usd": [(f"{a}-12-01", r["unidad_2amb"]) for a, r in sorted(resumenes.items())
                                      if a in ANIOS_GCBA_2AMB and r["unidad_2amb"]],
    }


# ------------------------------------------------------------------ 2. IDECBA trimestral
URL_BUSQUEDA_IDECBA = ("https://www.estadisticaciudad.gob.ar/eyc/?jsf=epro-loop-builder&pagenum={pagina}"
                       "&s=din%C3%A1mica%20del%20mercado%20de%20venta%20de%20departamentos")
PAGINAS_BUSQUEDA = range(1, 9)
RE_PUBLICACION = re.compile(r"https://www\.estadisticaciudad\.gob\.ar/eyc/publicaciones/"
                            r"(dinamica-del-mercado-de-venta-de-departamentos-[^\"/]+)/")
RE_PDF = re.compile(r"https://www\.estadisticaciudad\.gob\.ar/eyc/wp-content/uploads/[^\"]+\.pdf", re.I)
RE_SLUG_TRIMESTRE = re.compile(r"(\d)(?:er|do|to)-trimestre-(?:ano-|de-)(\d{4})(-\d+)?$")
PRIMER_TRIMESTRE = "2016-06"   # 2016-T1: el informe no trae cuadros validables (sin dato)
RE_PORTADA = re.compile(r"(\d)\s*(?:er|do|ro|to)?\.?\s*trimestre[\s.]*(?:de\s+|a\S{1,2}o\s+)?(\d{4})", re.I)
MIL = r"\d\.\d{3}"
# Fila de la Ciudad en el cuadro de cada tamanio: a estrenar, usados, variacion interanual.
RE_FILA_AMBIENTE = re.compile(rf"(?:Promedio Ciudad|Total) ({MIL}|///) ({MIL}) (-?\d+,\d)")
# Cuadro resumen de los informes desde 2020-T2: a estrenar 1-2-3 amb y usados 1-2-3 amb.
RE_RESUMEN_6 = re.compile(rf"(?:Promedio Ciudad|Total) ({MIL}) ({MIL}) ({MIL}) ({MIL}) ({MIL}) ({MIL})(?! ?-?\d+,\d)")
# Cuadro con etiqueta de los informes 2016 a 2020-T1 (miles separados por espacio, a veces " ."):
# "2 ambientes usados 2 841 14,4 44 30 124 055" = USD/m2, variacion, m2, antiguedad, precio de la unidad.
_MIL_ESP = r"(\d) ?\.?(\d{3})"
RE_ETIQUETA = {
    estado: re.compile(rf"2 ambientes {estado} {_MIL_ESP} (-?\d+,\d) (\d{{2}}) (?:\d+|///|-) (\d{{2,3}}) ?\.?(\d{{3}})")
    for estado in ("usados", "a estrenar")
}
M2_RAZONABLE = (35.0, 60.0)


def _mil(x: str) -> float:
    return float(x.replace(".", ""))


def mes_de_trimestre(trimestre: int, anio: int) -> str:
    """'AAAA-MM' del ultimo mes del trimestre."""
    return f"{anio}-{trimestre * 3:02d}"


def trimestre_de_portada(texto_portada: str) -> str | None:
    m = RE_PORTADA.search(" ".join(texto_portada.split()))
    return mes_de_trimestre(int(m.group(1)), int(m.group(2))) if m and 1 <= int(m.group(1)) <= 4 else None


def cifras_idecba(texto: str) -> dict:
    """Del texto completo de un informe: {'usados_2amb_usd_m2', 'unidad_2amb_usd'}
    (None lo que no se pudo validar) y 'problema' si algo no cerro.

    El ORDEN de los cuadros cambia entre informes (en 2019-T2 el de 2 ambientes
    va tercero; el resumen a veces lista primero los usados): nada se toma por
    posicion. Se busca el par (a estrenar, usados) de 2 ambientes en una fuente
    con etiqueta y se exige que el MISMO par aparezca como fila de la Ciudad en
    un cuadro por tamanio.
      - 2016 a 2020-T1: el cuadro con etiqueta («2 ambientes a estrenar ...» y
        «2 ambientes usados ...»), que ademas trae el precio de la unidad.
      - desde 2020-T2: el resumen de 6 cifras (a estrenar 1-2-3, usados 1-2-3).
    Los informes de 2016 comparan cada segmento con el anio anterior (fila de la
    Ciudad = anio anterior, actual, variacion): ahi se exige la fila con el valor
    usado actual Y la misma variacion interanual que el cuadro con etiqueta.
    """
    plano = " ".join(texto.split())
    filas = RE_FILA_AMBIENTE.findall(plano)
    pares = {(e, u) for e, u, _v in filas}
    out = {"usados_2amb_usd_m2": None, "unidad_2amb_usd": None, "problema": None}
    usado = {k: p.search(plano) for k, p in RE_ETIQUETA.items()}
    if usado["usados"] and usado["a estrenar"]:
        g_u, g_e = usado["usados"].groups(), usado["a estrenar"].groups()
        par = (f"{g_e[0]}.{g_e[1]}", f"{g_u[0]}.{g_u[1]}")
        unidad = float(g_u[4] + g_u[5])
        origen = "cuadro con etiqueta"
        if par not in pares and any(u == par[1] and v == g_u[2] for _e, u, v in filas):
            pares.add(par)       # formato 2016: misma cifra y misma variacion interanual
    else:
        seis = RE_RESUMEN_6.findall(plano)
        if not seis:
            out["problema"] = "no se encontro el cuadro con etiqueta ni el resumen de 6 cifras"
            return out
        par, unidad, origen = (seis[0][1], seis[0][4]), None, "resumen de 6 cifras"
    if par not in pares:
        out["problema"] = (f"el par de 2 ambientes del {origen} (a estrenar {par[0]}, usados {par[1]}) no aparece "
                           "como fila de la Ciudad en ningun cuadro por tamanio")
        return out
    out["usados_2amb_usd_m2"] = _mil(par[1])
    if unidad and M2_RAZONABLE[0] <= unidad / out["usados_2amb_usd_m2"] <= M2_RAZONABLE[1]:
        out["unidad_2amb_usd"] = unidad
    return out


def leer_pdf(contenido: bytes) -> tuple[str, str]:
    """(texto de la portada, texto completo)."""
    import pdfplumber
    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        paginas = [p.extract_text() or "" for p in pdf.pages]
    return paginas[0] if paginas else "", "\n".join(paginas)


ESPERAS_BUSCADOR_SEG = (20, 60)   # el buscador del sitio a veces devuelve 500 (paso en la 1ra carga en V:)


def publicaciones_idecba(obtener=None, dormir=None) -> list[str]:
    """URLs de las paginas de cada informe (buscador del sitio). Cada pagina del
    buscador se reintenta; si sigue fallando, se propaga (queda como falla)."""
    import time
    obtener = obtener or (lambda url: requests.get(url, headers=UA, timeout=TIMEOUT))
    dormir = dormir or time.sleep
    encontradas = set()
    for pagina in PAGINAS_BUSQUEDA:
        for espera in (*ESPERAS_BUSCADOR_SEG, None):
            try:
                r = obtener(URL_BUSQUEDA_IDECBA.format(pagina=pagina))
                r.raise_for_status()
                break
            except requests.RequestException:
                if espera is None:
                    raise
                dormir(espera)
        encontradas |= {m.group(0) for m in RE_PUBLICACION.finditer(r.text)}
    return sorted(encontradas)


def hay_que_bajar(url_publicacion: str, ya_cargados: set[str]) -> bool:
    """Se baja si el trimestre de la URL no esta cargado, o si la URL no es
    confiable (sufijo -2: el trimestre real se lee de la portada)."""
    m = RE_SLUG_TRIMESTRE.search(url_publicacion.rstrip("/"))
    if not m or m.group(3):
        return True
    mes = mes_de_trimestre(int(m.group(1)), int(m.group(2)))
    return mes >= PRIMER_TRIMESTRE and mes not in ya_cargados


def descargar_idecba(ya_cargados: set[str] = frozenset(), obtener=None) -> dict:
    """{'puntos': {mes: cifras}, 'problemas': [..]} de los informes que hay que
    bajar. `ya_cargados`: meses 'AAAA-MM' que ya estan en la base."""
    obtener = obtener or (lambda url: requests.get(url, headers=UA, timeout=TIMEOUT))
    puntos, problemas = {}, []
    for url in publicaciones_idecba(obtener):
        if not hay_que_bajar(url, set(ya_cargados)):
            continue
        r = obtener(url)
        r.raise_for_status()
        pdfs = sorted(set(RE_PDF.findall(r.text)))
        if len(pdfs) != 1:
            problemas.append(f"{url}: {len(pdfs)} PDF en la pagina")
            continue
        p = obtener(pdfs[0])
        p.raise_for_status()
        portada, texto = leer_pdf(p.content)
        mes = trimestre_de_portada(portada)
        if mes is None:
            problemas.append(f"{pdfs[0]}: no se leyo el trimestre de la portada")
            continue
        cifras = cifras_idecba(texto)
        if cifras["problema"]:
            problemas.append(f"{mes} ({pdfs[0]}): {cifras['problema']}")
            continue
        if mes in puntos and puntos[mes]["usados_2amb_usd_m2"] != cifras["usados_2amb_usd_m2"]:
            problemas.append(f"{mes}: dos informes con cifras distintas")
            continue
        puntos[mes] = {**cifras, "pdf": pdfs[0]}
    return {"puntos": puntos, "problemas": problemas}


def puntos_idecba(puntos: dict) -> dict[str, list[tuple[str, float]]]:
    return {
        "idecba_caba_usados_2amb_usd_m2": [(f"{m}-01", c["usados_2amb_usd_m2"]) for m, c in sorted(puntos.items())],
        "idecba_caba_usados_2amb_unidad_usd": [(f"{m}-01", c["unidad_2amb_usd"]) for m, c in sorted(puntos.items())
                                               if c.get("unidad_2amb_usd")],
    }


# ------------------------------------------------------------------ 3. alquiler IDECBA
URL_ALQUILER = ("https://cdn.buenosaires.gob.ar/datosabiertos/datasets/direccion-general-de-estadisticas-y-censos/"
                "alquileres/precios_alquileres.csv")


def alquiler_2amb(contenido: bytes) -> list[tuple[str, float]]:
    """[(AAAA-MM-01, pesos)] de los departamentos de 2 ambientes."""
    out = []
    for f in csv.DictReader(io.StringIO(_decodificar(contenido)), delimiter=";"):
        if (f.get("ambientes") or "").strip() == "2" and _numero(f.get("precio")):
            out.append((f"{int(f['anio']):04d}-{int(f['mes']):02d}-01", _numero(f["precio"])))
    if not out:
        raise ValueError("el CSV de alquileres no trae filas de 2 ambientes")
    return sorted(out)


def descargar_alquiler(obtener=None) -> list[tuple[str, float]]:
    obtener = obtener or (lambda url: requests.get(url, headers=UA, timeout=TIMEOUT))
    r = obtener(URL_ALQUILER)
    r.raise_for_status()
    return alquiler_2amb(r.content)
