"""
inventario_zpindex.py -- PWOS, precios inmobiliarios etapa 1, paso 1.1 (2026-11-19)

Inventario EXACTO de los informes mensuales de Zonaprop (Index de Venta &
Alquiler) que se pueden conseguir, por region y mes, y que trae cada uno como
TEXTO (venta USD/m2, alquiler, rentabilidad bruta). No escribe en la base:
descarga cada PDF (y su texto extraido, .txt) a una cache local
(`database/descargas/zonaprop/`, ignorada por git) que despues usa la carga.

De donde salen los PDF (verificado 2026-11-19):
  1. Zonaprop en vivo, /blog/wp-content/uploads/AAAA/MM/: solo quedan los
     informes desde ~2025. La carpeta de subida es la del mes del dato o hasta
     2 despues, y a veces el archivo lleva sufijo ("-1", "-2").
  2. Los anteriores vivian en /noticias/wp-content/uploads/...: hoy esa ruta
     redirige a /blog/uploads/... y da 404 (borrados). Copias en el Internet
     Archive (Wayback Machine): su API CDX lista todas las capturas por
     prefijo de URL, asi que el inventario es exacto, sin sondear a ciegas.
  El listado de WordPress (wp-json/wp/v2/media) esta detras de un desafio de
  Cloudflare: no se usa.

Uso:
    python inventario_zpindex.py                 # CBA y CABA
    python inventario_zpindex.py --regiones CBA
    python inventario_zpindex.py --rehacer       # ignora el inventario guardado

Retomable: lo resuelto queda en descargas/zonaprop/inventario.json.
"""
import argparse
import io
import json
import re
import time
from datetime import date
from pathlib import Path

import pdfplumber
import requests

# La lectura de la pagina de resumen y la URL viva son las del cargador (una sola version).
from cargar_zpindex import ARCHIVO_INVENTARIO as ARCHIVO_INV, DIR_CACHE, cifras_de_pdf, url_zpindex_mes

_UA = {"User-Agent": "Mozilla/5.0 (PWOS zpindex inventario)"}
CDX = "https://web.archive.org/cdx/search/cdx"
PREFIJOS_CDX = ("zonaprop.com.ar/noticias/wp-content/uploads/", "zonaprop.com.ar/blog/wp-content/uploads/")
VIVO_DESDE = (2025, 1)   # antes de esto Zonaprop ya no tiene los archivos
PAUSA_WAYBACK = 4        # segundos entre descargas del archivo (corta si se le pide rapido)

RE_NOMBRE = re.compile(r"INDEX_(CBA|CABA)_REPORTE_(\d{4})-(\d{2})")


def _get(url: str, intentos: int = 4, timeout: int = 120, **kw) -> requests.Response | None:
    for i in range(intentos):
        try:
            r = requests.get(url, headers=_UA, timeout=timeout, **kw)
            if r.status_code in (429, 503):
                raise requests.RequestException(f"HTTP {r.status_code}")
            return r
        except requests.RequestException:
            time.sleep(15 * (i + 1))
    return None


def capturas_wayback(regiones: list[str]) -> dict[str, list[tuple[str, str]]]:
    """{"CBA_2023-10": [(timestamp, url_original), ...]} -- todas las capturas
    con 200, la mas nueva primero (si una vino cortada se prueba la siguiente)."""
    out: dict[str, list[tuple[str, str]]] = {}
    for prefijo in PREFIJOS_CDX:
        # La API CDX tarda 30-60 s por consulta y a veces da 503: mas margen.
        r = _get(CDX, intentos=6, timeout=240, params={"url": prefijo, "matchType": "prefix", "filter": ["statuscode:200",
                 "original:.*INDEX_(" + "|".join(regiones) + ")_REPORTE.*"], "fl": "timestamp,original"})
        if r is None or not r.ok:
            raise SystemExit(f"no respondio la API CDX del Wayback para {prefijo}")
        for linea in r.text.splitlines():
            ts, original = linea.split()
            m = RE_NOMBRE.search(original)
            if m and m.group(1) in regiones:
                out.setdefault(f"{m.group(1)}_{m.group(2)}-{m.group(3)}", []).append((ts, original))
    for v in out.values():
        v.sort(reverse=True)
    return out


def texto_pdf(contenido: bytes) -> tuple[int, str]:
    """(paginas, texto). Lanza excepcion si el PDF esta roto/cortado."""
    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        paginas = [(p.extract_text() or "") for p in pdf.pages]
    return len(paginas), "\n\f\n".join(paginas)


def clasificar(texto: str, contenido: bytes) -> dict:
    c = cifras_de_pdf(contenido)
    return {"caracteres_texto": len(texto.strip()), "pagina_resumen": c["pagina_resumen"],
            "venta": c["venta"], "alquiler": c["alquiler"], "rentabilidad": c["rentabilidad_publicada"],
            "unidad_alquiler": c["unidad_alquiler"]}


def descargar(clave: str, fuentes: list[tuple[str, str]]) -> dict:
    """Prueba cada fuente (origen, url) hasta tener un PDF que abra."""
    pdf_path, txt_path = DIR_CACHE / f"{clave}.pdf", DIR_CACHE / f"{clave}.txt"
    fallos = []
    for origen, url in fuentes:
        if origen == "wayback":
            time.sleep(PAUSA_WAYBACK)
        r = _get(url)
        if r is None or not r.ok or r.content[:4] != b"%PDF":
            fallos.append(f"{origen}: {'sin respuesta' if r is None else r.status_code}")
            continue
        try:
            paginas, texto = texto_pdf(r.content)
        except Exception as e:
            fallos.append(f"{origen}: PDF roto ({type(e).__name__})")
            continue
        pdf_path.write_bytes(r.content)
        txt_path.write_text(texto, encoding="utf-8")
        info = {"estado": "ok", "origen": origen, "url": url, "paginas": paginas, **clasificar(texto, r.content)}
        if fallos:
            info["fallos_previos"] = fallos
        return info
    return {"estado": "error", "fallos": fallos}


def main():
    hoy = date.today()
    ap = argparse.ArgumentParser()
    ap.add_argument("--regiones", nargs="+", default=["CBA", "CABA"])
    ap.add_argument("--rehacer", action="store_true")
    ap.add_argument("--reclasificar", action="store_true",
                    help="sin red: vuelve a clasificar los PDF ya descargados y muestra la tabla")
    a = ap.parse_args()

    DIR_CACHE.mkdir(parents=True, exist_ok=True)
    if a.reclasificar:
        inv = json.loads(ARCHIVO_INV.read_text(encoding="utf-8"))
        print(f"{'edicion':<14}{'origen':<9}{'venta USD/m2':>13}{'alquiler $/mes':>16}{'rent. %':>9}  unidad alquiler")
        for k in sorted(inv, key=lambda k: (k.split("_")[0] != "CBA", k)):
            v = inv[k]
            if v.get("estado") != "ok" or k.split("_")[0] not in a.regiones:
                continue
            contenido = (DIR_CACHE / f"{k}.pdf").read_bytes()
            v.update(clasificar((DIR_CACHE / f"{k}.txt").read_text(encoding="utf-8"), contenido))
            nada = "imagen" if v["pagina_resumen"] is None else "-"
            print(f"{k:<14}{v['origen']:<9}{v['venta'] or nada:>13}{v['alquiler'] or nada:>16}"
                  f"{v['rentabilidad'] or nada:>9}  {v['unidad_alquiler'] or ''}")
        ARCHIVO_INV.write_text(json.dumps(inv, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        return
    inv = {}
    if ARCHIVO_INV.exists() and not a.rehacer:
        inv = {k: v for k, v in json.loads(ARCHIVO_INV.read_text(encoding="utf-8")).items()
               if v.get("estado") == "ok" and "origen" in v}  # descarta el formato de la 1ra version

    print("Consultando el indice del Wayback...", flush=True)
    wb = capturas_wayback(a.regiones)
    print(f"  {sum(len(v) for v in wb.values())} capturas, {len(wb)} region-mes", flush=True)

    claves = set(wb)
    print("Buscando ediciones en vivo (desde 2025-01)...", flush=True)
    vivos = {}
    for r in a.regiones:
        y, m = VIVO_DESDE
        while (y, m) < (hoy.year, hoy.month):
            k = f"{r}_{y:04d}-{m:02d}"
            if k not in inv:
                u = url_zpindex_mes(r, y, m)
                if u:
                    vivos[k] = u
                    claves.add(k)
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    print(f"  {len(vivos)} ediciones en vivo", flush=True)

    for k in sorted(claves):
        if k in inv:
            continue
        fuentes = ([("vivo", vivos[k])] if k in vivos else []) + \
                  [("wayback", f"https://web.archive.org/web/{ts}id_/{orig}") for ts, orig in wb.get(k, [])]
        inv[k] = descargar(k, fuentes)
        i = inv[k]
        print(f"  {k}: {i['estado']} {i.get('origen', '')} venta={i.get('venta')} alq={i.get('alquiler')} "
              f"renta={i.get('rentabilidad')} {i.get('fallos', '')}", flush=True)
        ARCHIVO_INV.write_text(json.dumps(inv, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    for r in a.regiones:
        filas = {k.split("_", 1)[1]: v for k, v in sorted(inv.items()) if k.startswith(r + "_")}
        ok = [m for m, v in filas.items() if v["estado"] == "ok"]
        print(f"\n== {r}: {len(ok)} informes; venta en texto (frase actual): "
              f"{sum(1 for m in ok if filas[m].get('venta'))}")
        print("   " + " ".join(f"{m}{'' if filas[m].get('venta') else '*'}" for m in ok))
        err = [m for m, v in filas.items() if v["estado"] != "ok"]
        if err:
            print(f"   sin PDF utilizable: {err}")
    print("\n(* = la frase de venta actual no aparece: formato viejo o imagen -- ver el .txt)")


if __name__ == "__main__":
    main()
