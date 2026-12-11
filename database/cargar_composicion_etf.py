"""
PWOS -- Composicion de los componentes del bloque de acciones (ticket «Adaptar la
solapa Acciones para ETF», Fase 4, v2.77, 2026-12-09). Puebla
`composicion_etf_cabecera` y `composicion_etf` (ultima foto por ticker).

Universo: los ETF de la watchlist y de la cartera, y cada accion/CEDEAR con
posicion vigente (para sumar las acciones sueltas al bloque).

Fuentes (archivos de los emisores, decision del usuario del 09-12):
  - iShares (ACWI, EFA, IEMG): la API de datos de la pagina del producto
    (`get-product-data`, component=holdings.all): cada tenencia con peso, sector
    y pais. El CSV publico ya no se sirve a clientes automaticos.
  - Vanguard (VIG, VEA, VT): `investment-retail-webservice/{T}/portfolio-holding/stock`
    (tenencias y peso, mensual) + `/diversification` (sector y pais agregados).
    VIG replica un indice de EE.UU. y Vanguard no publica pais: 100 % EE.UU.
  - State Street (XLV, XLP, SPY): el xlsx diario de tenencias. XLV y XLP son de
    un solo sector (el archivo trae "-"); SPY toma el sector de yfinance.
  - Si el emisor falla: top 10 y sectores de yfinance (`funds_data`), cobertura
    'parcial'. Un resultado parcial NO reemplaza una foto completa de menos de
    MAX_DIAS_COMPLETA dias (se avisa y se conserva la anterior).
  - Oro y bonos (GLD, SHV, IEF, TLT): clase fija, sin tenencias. Un fondo sin emisor ni tenencias en yfinance
    cuya categoria es de cripto o materias primas tambien queda como clase fija (CATEGORIAS_FIJAS).
  - Acciones/CEDEARs: una tenencia propia al 100 %, sector de `fundamentales_rv`
    (o yfinance) y pais de yfinance (las acciones locales: Argentina).

Sectores: todo se lleva a la clasificacion de Yahoo en espanol que ya usa PWOS
(fundamentales_rv.sector), para poder sumar ETF y acciones sueltas.

Sin backup propio: las tablas se rearman desde la fuente; cada ticker se escribe
en su transaccion (borra sus filas y pone las nuevas).

Uso:
    python cargar_composicion_etf.py --dry-run
    python cargar_composicion_etf.py --ensayo --db COPIA.db
    python cargar_composicion_etf.py --estricto            # job semanal de n8n
"""
import argparse
import io
import json
import logging
import sqlite3
import sys
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

import configuracion

DB_PATH = configuracion.ruta_db()
PAUSA_SEG = 1.0
TIMEOUT_SEG = 60
MAX_DIAS_COMPLETA = 35
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

ISHARES = {"ACWI": 239600, "EFA": 239623, "IEMG": 244050}
VANGUARD = {"VIG": "Estados Unidos", "VEA": None, "VT": None}   # pais fijo si Vanguard no lo publica
SSGA = {"XLV": "Salud", "XLP": "Consumo defensivo", "SPY": None}  # sector fijo si el fondo es de un sector
NO_ACCIONES = {  # (sector, pais) de una clase que no es acciones
    "GLD": ("Oro", "Sin país"), "SHV": ("Bonos del Tesoro EE.UU.", "Estados Unidos"),
    "IEF": ("Bonos del Tesoro EE.UU.", "Estados Unidos"), "TLT": ("Bonos del Tesoro EE.UU.", "Estados Unidos"),
}
CATEGORIAS_FIJAS = {  # categoria de yfinance (fondos sin tenencias) -> (sector, pais)
    "digital assets": ("Cripto", "Sin país"),
    "commodities focused": ("Materias primas", "Sin país"),
}

SECTORES = {  # GICS (emisores) y yfinance funds_data -> clasificacion de Yahoo en espanol
    "information technology": "Tecnología", "technology": "Tecnología",
    "health care": "Salud", "healthcare": "Salud",
    "financials": "Servicios financieros", "financial services": "Servicios financieros", "financial_services": "Servicios financieros",
    "consumer discretionary": "Consumo cíclico", "consumer_cyclical": "Consumo cíclico", "consumer cyclical": "Consumo cíclico",
    "consumer staples": "Consumo defensivo", "consumer_defensive": "Consumo defensivo", "consumer defensive": "Consumo defensivo",
    "industrials": "Industriales", "materials": "Materiales básicos", "basic_materials": "Materiales básicos",
    "basic materials": "Materiales básicos", "energy": "Energía", "real estate": "Inmobiliario", "realestate": "Inmobiliario",
    "utilities": "Servicios públicos", "communication": "Servicios de comunicación",
    "communication services": "Servicios de comunicación", "communication_services": "Servicios de comunicación",
    "cash and/or derivatives": "Caja y derivados", "cash": "Caja y derivados", "other": "Otros", "-": "Otros",
}
PAISES = {
    "united states": "Estados Unidos", "japan": "Japón", "united kingdom": "Reino Unido", "canada": "Canadá",
    "france": "Francia", "germany": "Alemania", "switzerland": "Suiza", "australia": "Australia",
    "netherlands": "Países Bajos", "taiwan": "Taiwán", "china": "China", "india": "India", "korea": "Corea del Sur",
    "korea (south)": "Corea del Sur", "south korea": "Corea del Sur", "sweden": "Suecia", "denmark": "Dinamarca",
    "italy": "Italia", "spain": "España", "hong kong": "Hong Kong", "brazil": "Brasil", "singapore": "Singapur",
    "belgium": "Bélgica", "finland": "Finlandia", "norway": "Noruega", "israel": "Israel", "ireland": "Irlanda",
    "south africa": "Sudáfrica", "saudi arabia": "Arabia Saudita", "mexico": "México", "argentina": "Argentina",
    "uruguay": "Uruguay", "luxembourg": "Luxemburgo", "austria": "Austria", "portugal": "Portugal",
    "new zealand": "Nueva Zelanda", "indonesia": "Indonesia", "thailand": "Tailandia", "malaysia": "Malasia",
    "united arab emirates": "Emiratos Árabes Unidos", "poland": "Polonia", "turkey": "Turquía", "chile": "Chile",
    "philippines": "Filipinas", "qatar": "Catar", "kuwait": "Kuwait", "greece": "Grecia", "peru": "Perú",
    "colombia": "Colombia", "hungary": "Hungría", "czech republic": "República Checa", "egypt": "Egipto",
    "european union": "Unión Europea", "cash and/or derivatives": "Caja y derivados", "other": "Otros",
}
ALIAS_TENENCIA = {"GOOG": "GOOGL", "BRK.A": "BRK.B"}   # misma empresa con dos clases de accion


def sector_es(nombre: str | None) -> str:
    if not nombre:
        return "Sin clasificar"
    n = nombre.strip()
    return SECTORES.get(n.lower(), n)


def pais_es(nombre: str | None) -> str:
    if not nombre:
        return "Sin país"
    n = " ".join(nombre.split())
    return PAISES.get(n.lower(), n)


def clave_tenencia(ticker: str | None, pais: str | None, isin: str | None = None) -> str:
    """Clave de empresa para sumar entre vias: ISIN si no es de EE.UU.; si no, el ticker (sin ISIN y fuera de
    EE.UU.: ticker@pais). Un CEDEAR cotiza en EE.UU.: su clave es el ticker."""
    t = (ticker or "").strip().upper().replace(" ", ".").replace("/", ".")
    t = ALIAS_TENENCIA.get(t, t)
    isin = (isin or "").strip().upper()
    if isin and not isin.startswith("US"):
        return isin
    if (isin.startswith("US") or pais in (None, "Estados Unidos")) and t and t != "-":
        return t
    return f"{t}@{pais}"


def _agrupar(pares: list[tuple[str, float]]) -> list[tuple[str, float]]:
    out: dict[str, float] = {}
    for k, w in pares:
        out[k] = out.get(k, 0.0) + w
    return sorted(out.items(), key=lambda kv: -kv[1])


def _resultado(fuente, fecha, cobertura, tenencias, sectores, paises, nota=None) -> dict:
    return {"fuente": fuente, "fecha_dato": fecha, "cobertura": cobertura, "tenencias": tenencias,
            "sectores": _agrupar(sectores), "paises": _agrupar(paises), "nota": nota}


# --- lectores (puros: reciben lo bajado) ------------------------------------------
def leer_ishares(payload: dict) -> dict:
    dp = payload["componentsByNameMap"]["holdings"]["containersByNameMap"]["all"]["dataPointsByNameMap"]
    col = {k: dp[k]["value"] for k in ("ticker", "issueName", "holdingPercent", "sectorName", "countryOfRisk",
                                         "assetClass", "isin") if k in dp}
    fecha_raw = str(dp.get("asOfDate", {}).get("value") or "")
    fecha = f"{fecha_raw[:4]}-{fecha_raw[4:6]}-{fecha_raw[6:8]}" if len(fecha_raw) == 8 else None
    tenencias, sectores, paises = [], [], []
    for i, peso in enumerate(col["holdingPercent"]):
        if peso is None:
            continue
        peso = float(peso)
        clase = (col.get("assetClass") or [None] * (i + 1))[i]
        pais = pais_es(col["countryOfRisk"][i]) if clase in (None, "Equity") else "Caja y derivados"
        sector = sector_es(col["sectorName"][i]) if clase in (None, "Equity") else "Caja y derivados"
        sectores.append((sector, peso))
        paises.append((pais, peso))
        if clase in (None, "Equity"):
            isin = (col.get("isin") or [None] * (i + 1))[i]
            tenencias.append((clave_tenencia(col["ticker"][i], pais, isin), col["issueName"][i], peso))
    return _resultado("iShares (get-product-data)", fecha, "completa", tenencias, sectores, paises)


def leer_vanguard(tenencias_json: dict, diversificacion: dict, pais_fijo: str | None) -> dict:
    fecha = (tenencias_json.get("asOfDate") or "")[:10] or None
    filas = (tenencias_json.get("fund") or {}).get("entity") or []
    tenencias = [(clave_tenencia(e.get("ticker"), "Estados Unidos" if pais_fijo == "Estados Unidos" else None, e.get("isin")),
                  e.get("longName"), float(e["percentWeight"])) for e in filas if e.get("percentWeight") not in (None, "")]
    sec = diversificacion.get("sector") or {}
    items = [it for grupo in (sec.get("long") or []) for it in (grupo.get("item") or [])]
    sectores = [(sector_es(it["name"]), float(it.get("currYrPct") or 0)) for it in items if float(it.get("currYrPct") or 0) > 0]
    pais = diversificacion.get("country") or {}
    paises = [(pais_es(it["name"]), float(it.get("currYrPct") or 0)) for it in (pais.get("item") or [])
              if float(it.get("currYrPct") or 0) > 0]
    nota = None
    if not paises and pais_fijo:
        paises, nota = [(pais_fijo, 100.0)], f"Vanguard no publica el país: índice de {pais_fijo} (100 %)."
    return _resultado("Vanguard (investment-retail-webservice)", fecha, "completa", tenencias, sectores, paises, nota)


def leer_ssga(xlsx: bytes, sector_fijo: str | None) -> dict:
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True).active
    filas = list(ws.iter_rows(values_only=True))
    fecha = None
    for f in filas[:6]:
        if f and isinstance(f[1], str) and f[1].startswith("As of "):
            fecha = datetime.strptime(f[1][6:].strip(), "%d-%b-%Y").date().isoformat()
    i0 = next(i for i, f in enumerate(filas) if f and f[0] == "Name")
    cab = [str(c) for c in filas[i0]]
    ix = {c: cab.index(c) for c in ("Name", "Ticker", "Identifier", "Weight", "Sector")}
    tenencias, sectores = [], []
    for f in filas[i0 + 1:]:
        if not f or f[ix["Name"]] is None or not isinstance(f[ix["Weight"]], (int, float)):
            continue
        nombre, ticker, peso = f[ix["Name"]], f[ix["Ticker"]], float(f[ix["Weight"]])
        es_caja = ticker in (None, "-") or "DOLLAR" in str(nombre).upper()
        if es_caja or str(f[ix["Identifier"]]).startswith("ADI"):     # caja y futuros del indice
            sectores.append(("Caja y derivados", peso))
            continue
        sectores.append((sector_fijo or sector_es(f[ix["Sector"]]), peso))
        tenencias.append((clave_tenencia(ticker, "Estados Unidos"), str(nombre).title(), peso))
    total = sum(w for _, w in sectores)
    paises = [("Estados Unidos", total)]
    return _resultado("State Street (xlsx de tenencias)", fecha, "completa", tenencias, sectores, paises)


def leer_yfinance_fondo(top: list[tuple[str, str, float]], sectores: dict[str, float], pais_fijo: str | None,
                        fecha: str) -> dict:
    tenencias = [(clave_tenencia(t, pais_fijo), n, w * 100) for t, n, w in top]
    sec = [(sector_es(k), v * 100) for k, v in sectores.items() if v and v > 0]
    paises = [(pais_fijo, 100.0)] if pais_fijo else []
    return _resultado("yfinance (top 10)", fecha, "parcial", tenencias, sec, paises,
                      "El emisor no respondió: top 10 y sectores de yfinance" + ("" if pais_fijo else "; sin reparto por país."))


def una_accion(ticker: str, nombre: str | None, sector: str | None, pais: str | None, fecha: str) -> dict:
    p = pais_es(pais) if pais else "Sin país"
    local = p == "Argentina"
    return _resultado("acción (fundamentales_rv / yfinance)", fecha, "completa",
                      [(f"{ticker}@Argentina" if local else clave_tenencia(ticker, "Estados Unidos"), nombre or ticker, 100.0)], [(sector or "Sin clasificar", 100.0)],
                      [(p, 100.0)])


def clase_fija(ticker: str, fecha: str, sector_pais: tuple[str, str] | None = None,
               fuente: str = "clase fija (no es acciones)") -> dict:
    sector, pais = sector_pais or NO_ACCIONES[ticker]
    return _resultado(fuente, fecha, "completa", [], [(sector, 100.0)], [(pais, 100.0)])


# --- red ----------------------------------------------------------------------
def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEG) as r:   # noqa: S310 -- URLs fijas de los emisores
        return r.read()


def bajar_emisor(ticker: str) -> dict:
    if ticker in ISHARES:
        url = ("https://www.ishares.com/varnish-api/blk-one01-product-data/product-data/api/v2/get-product-data?"
               "appSubType=ISHARES&appType=PRODUCT_PAGE&component=holdings.all&locale=en_US&portfolioId="
               f"{ISHARES[ticker]}&targetSite=us-ishares&userType=individual&excludeContent=true&includeConfig=true")
        return leer_ishares(json.loads(_get(url)))
    if ticker in VANGUARD:
        base = f"https://investor.vanguard.com/api/investment-retail-webservice/{ticker}"
        tenencias = json.loads(_get(f"{base}/portfolio-holding/stock?start=1&count=20000"))
        return leer_vanguard(tenencias, json.loads(_get(f"{base}/diversification")), VANGUARD[ticker])
    if ticker in SSGA:
        url = ("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/"
               f"holdings-daily-us-en-{ticker.lower()}.xlsx")
        return leer_ssga(_get(url), SSGA[ticker])
    raise LookupError(f"sin emisor configurado para {ticker}")


SIN_SECTOR_DE_ACCIONES = {"Caja y derivados", "Otros", "Sin clasificar"}


def completar_sectores(r: dict, sectores_yf: dict[str, float]) -> dict:
    """Si el emisor no trae sectores de acciones (SPY en State Street; VEA y VT en Vanguard), usa el reparto
    de yfinance escalado al peso en acciones del archivo, y lo anota."""
    if any(s not in SIN_SECTOR_DE_ACCIONES for s, _ in r["sectores"]):
        return r
    caja = [(s, w) for s, w in r["sectores"] if s == "Caja y derivados"]
    peso_acciones = 100.0 - sum(w for _, w in caja)
    r["sectores"] = _agrupar([(sector_es(k), v * peso_acciones) for k, v in sectores_yf.items() if v and v > 0] + caja)
    r["nota"] = ((r["nota"] + " ") if r["nota"] else "") + "Sectores de yfinance (el archivo del emisor no los trae)."
    return r


def _yf_fondo(ticker: str) -> tuple[list[tuple[str, str, float]], dict[str, float]]:
    import yfinance as yf
    fd = yf.Ticker(ticker).funds_data
    top = fd.top_holdings
    filas = [(str(t), str(r.get("Name")), float(r.get("Holding Percent") or 0)) for t, r in top.iterrows()]
    return filas, dict(fd.sector_weightings or {})


def _yf_info(simbolo: str) -> dict:
    import yfinance as yf
    return yf.Ticker(simbolo).info or {}


# --- universo y escritura -------------------------------------------------------
def universo(con) -> list[tuple[str, str]]:
    """[(ticker, clase)] clase: 'etf' | 'accion'. ETF = lo que PWOS ya sabe que es ETF (valuacion de la Fase 3)."""
    etf = set(t for (t,) in con.execute("SELECT DISTINCT ticker FROM datos_etf_semanal;"))
    etf |= set(t for (t,) in con.execute("SELECT ticker FROM fundamentales_rv WHERE tipo_instrumento = 'etf';"))
    etf |= set(ISHARES) & set(t for (t,) in con.execute("SELECT ticker FROM watchlist_rv;"))
    salida = [(t, "etf") for (t,) in con.execute("SELECT ticker FROM watchlist_rv ORDER BY rol, ticker;") if t in etf]
    vistos = {t for t, _ in salida}
    for t, tipo in con.execute("SELECT DISTINCT a.ticker, a.tipo FROM vista_posiciones vp JOIN activos a ON a.id = vp.activo_id "
                               "WHERE a.tipo IN ('cedear', 'accion') ORDER BY a.ticker;"):
        if t not in vistos:
            salida.append((t, "etf" if t in etf else "accion"))
            vistos.add(t)
    return salida


def foto_actual(con, ticker: str) -> tuple[str, str] | None:
    return con.execute("SELECT cobertura, fecha_dato FROM composicion_etf_cabecera WHERE ticker = ?;", (ticker,)).fetchone()


def reemplaza(actual: tuple[str, str] | None, nuevo: dict, hoy: date) -> bool:
    """Un resultado parcial no pisa una foto completa reciente."""
    if actual is None or nuevo["cobertura"] == "completa":
        return True
    cobertura, fecha = actual
    return not (cobertura == "completa" and (hoy - date.fromisoformat(fecha)).days <= MAX_DIAS_COMPLETA)


def guardar(con, ticker: str, r: dict, hoy: date) -> None:
    peso_ten = round(sum(w for _, _, w in r["tenencias"]), 4) if r["tenencias"] else None
    with con:
        con.execute("DELETE FROM composicion_etf WHERE ticker = ?;", (ticker,))
        con.execute("INSERT OR REPLACE INTO composicion_etf_cabecera (ticker, fecha_dato, fuente, cobertura, n_tenencias, "
                    "peso_tenencias_pct, nota, actualizado_en) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP);",
                    (ticker, r["fecha_dato"] or hoy.isoformat(), r["fuente"], r["cobertura"], len(r["tenencias"]), peso_ten,
                     r["nota"]))
        ten = _agrupar([(k, w) for k, _, w in r["tenencias"]])
        nombres = {}
        for k, n, _ in r["tenencias"]:
            nombres.setdefault(k, n)
        con.executemany("INSERT INTO composicion_etf (ticker, tipo, clave, nombre, peso_pct) VALUES (?, 'tenencia', ?, ?, ?);",
                        [(ticker, k, nombres[k], round(w, 6)) for k, w in ten])
        con.executemany("INSERT INTO composicion_etf (ticker, tipo, clave, peso_pct) VALUES (?, 'sector', ?, ?);",
                        [(ticker, k, round(w, 6)) for k, w in r["sectores"]])
        con.executemany("INSERT INTO composicion_etf (ticker, tipo, clave, peso_pct) VALUES (?, 'pais', ?, ?);",
                        [(ticker, k, round(w, 6)) for k, w in r["paises"]])


def componer(con, ticker: str, clase: str, hoy: date, bajar=bajar_emisor, yf_fondo=_yf_fondo, yf_info=_yf_info) -> dict:
    fecha = hoy.isoformat()
    if ticker in NO_ACCIONES:
        return clase_fija(ticker, fecha)
    if clase == "accion":
        f = con.execute("SELECT simbolo_yahoo, nombre, sector FROM fundamentales_rv WHERE ticker = ?;", (ticker,)).fetchone()
        simbolo, nombre, sector = f if f else (ticker, None, None)
        if simbolo.endswith(".BA"):
            return una_accion(ticker, nombre, sector, "Argentina", fecha)
        info = yf_info(simbolo)
        return una_accion(ticker, nombre or info.get("longName"), sector or sector_es(info.get("sector")),
                          info.get("country"), fecha)
    try:
        r = bajar(ticker)
        if not any(s not in SIN_SECTOR_DE_ACCIONES for s, _ in r["sectores"]):
            r = completar_sectores(r, yf_fondo(ticker)[1])
        return r
    except Exception as e:  # noqa: BLE001 -- se cae a yfinance y se anota el motivo
        motivo = f"{type(e).__name__}: {e}"[:200]
        top, sec = yf_fondo(ticker)
        if not top and not sec:
            categoria = str(yf_info(ticker).get("category") or "")
            if categoria.lower() in CATEGORIAS_FIJAS:
                return clase_fija(ticker, fecha, CATEGORIAS_FIJAS[categoria.lower()],
                                  f"clase fija (categoría de yfinance: {categoria})")
            raise RuntimeError(f"emisor y yfinance sin datos ({motivo})") from e
        pais = VANGUARD.get(ticker) or ("Estados Unidos" if ticker in SSGA else None)
        r = leer_yfinance_fondo(top, sec, pais, fecha)
        r["nota"] += f" Motivo: {motivo}"
        return r


def main(argv: list[str] | None = None, hoy: date | None = None, **fuentes) -> int:
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="PWOS - composicion de ETF y acciones del bloque (emisores / yfinance)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    ap.add_argument("--dry-run", action="store_true", help="descarga y muestra, NO escribe nada")
    ap.add_argument("--ticker", help="solo este ticker")
    ap.add_argument("--estricto", action="store_true", help="sale con codigo 2 si algun ticker fallo (job de n8n)")
    args = ap.parse_args(argv)
    if args.ensayo:
        configuracion.exigir_copia(args.db)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    hoy = hoy or configuracion.hoy()
    uri = f"file:{args.db.as_posix()}?mode=ro" if args.dry_run else str(args.db)
    con = sqlite3.connect(uri, uri=args.dry_run)
    con.execute("PRAGMA foreign_keys = ON;")
    lista = universo(con)
    if args.ticker:
        t = args.ticker.strip().upper()
        lista = [x for x in lista if x[0] == t] or [(t, "etf")]
    print(f"Universo: {len(lista)} | {'DRY-RUN (no escribe)' if args.dry_run else 'carga real'} | base: {args.db}")
    fallos, conservados = [], []
    for i, (t, clase) in enumerate(lista):
        try:
            r = componer(con, t, clase, hoy, **fuentes)
        except Exception as e:  # noqa: BLE001
            fallos.append(t)
            print(f"  {t:6} ERROR {type(e).__name__}: {e}")
            continue
        top3 = sum(w for _, _, w in sorted(r["tenencias"], key=lambda x: -x[2])[:3])
        ee = sum(w for p, w in r["paises"] if p == "Estados Unidos")
        print(f"  {t:6} {r['cobertura']:8} {r['fuente'][:30]:30} {r['fecha_dato']} | {len(r['tenencias']):5} tenencias | "
              f"top3 {top3:5.1f} % | EE.UU. {ee:5.1f} % | {r['sectores'][:2]}")
        if not args.dry_run:
            if reemplaza(foto_actual(con, t), r, hoy):
                guardar(con, t, r, hoy)
            else:
                conservados.append(t)
                print(f"         (se conserva la foto completa anterior: el resultado de hoy es parcial)")
        if clase == "etf" and t not in NO_ACCIONES and i < len(lista) - 1:
            time.sleep(PAUSA_SEG)
    print(f"\nOK: {len(lista) - len(fallos)} | fallos: {len(fallos)} {fallos} | conservados: {conservados}")
    con.close()
    return 2 if args.estricto and fallos else 0


if __name__ == "__main__":
    sys.exit(main())
