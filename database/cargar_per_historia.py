"""
P/E mensual historico de los ETF globales (v2.78, ticket «Ratios historicos de
valuacion entre los ETF globales», 2026-12-10). Llena per_etf_historia.

Fuente: worldperatio.com. Cada pagina trae en el HTML la serie mensual completa
del P/E de 12 meses (`detailPE_data`, desde 1995; el S&P 500 desde 1871) que
dibuja su grafico. Es la misma fuente de los promedios de 20 anios de las fichas
(ACWI 15,2 y EFA 13,9), y mide numerador y denominador de cada ratio con el
mismo metodo. Lo que mide cada serie (columna `serie`):
  - ACWI -> VT (FTSE Global All Cap): worldperatio no tiene MSCI ACWI.
  - EFA  -> EFA (MSCI EAFE).
  - IEMG -> EEM (MSCI Emerging Markets; IEMG replica el MSCI EM IMI).
  - SPY  -> indice S&P 500.
  - XLV  -> sector salud del S&P 500 (XLV).
  VIG no tiene serie con historia en ninguna fuente gratuita: no se carga.

El ultimo mes es el valor del dia (worldperatio lo toma de Yahoo). Un punto con
P/E <= 0, o fuera de la mitad / el doble de la mediana de los 12 meses validos
anteriores, se guarda con `descartado` = motivo y no entra en los calculos (en
dic-2026 Yahoo da P/E 4,2 para EEM). Cada corrida reemplaza la serie de esa
fuente para el ticker (los meses se revisan). Sin backup propio.

Uso:
    python cargar_per_historia.py --dry-run
    python cargar_per_historia.py --ensayo --db COPIA.db [--ticker EFA] [--estricto]
"""
import argparse
import re
import sqlite3
import statistics
import sys
import urllib.request
from pathlib import Path

import configuracion

DB_PATH = configuracion.ruta_db()
FUENTE = "worldperatio"
URL = "https://worldperatio.com/{}/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
TIMEOUT_SEG = 60
SERIES = {  # ticker de PWOS -> (pagina, lo que mide la serie)
    "ACWI": ("area/all-world", "VT (FTSE Global All Cap); aproxima MSCI ACWI"),
    "EFA": ("area/developed-ex-us", "EFA (MSCI EAFE)"),
    "IEMG": ("area/emerging-markets", "EEM (MSCI Emerging Markets); aproxima IEMG (MSCI EM IMI)"),
    "SPY": ("index/sp-500", "Índice S&P 500"),
    "XLV": ("sector/sp-500-health-care", "Sector salud del S&P 500 (XLV)"),
}
VENTANA_CONTROL = 12
FACTOR_ROTO = 2.0


def leer_worldperatio(html: str) -> list[tuple[str, float]]:
    """[(YYYY-MM, per)] de `detailPE_data` (Date.UTC con mes base 0). ValueError si no esta."""
    m = re.search(r"detailPE_data\s*=\s*\[(.*?)\];", html, re.S)
    if not m:
        raise ValueError("la pagina no trae detailPE_data (cambio el sitio?)")
    puntos = [(f"{int(y):04d}-{int(mo) + 1:02d}", float(v))
              for y, mo, v in re.findall(r"Date\.UTC\((\d+),\s*(\d+),\s*1\)\s*,\s*([-\d.]+)\]", m.group(1))]
    if not puntos:
        raise ValueError("detailPE_data vacio")
    return puntos


def marcar_rotos(puntos: list[tuple[str, float]]) -> list[tuple[str, float, str | None]]:
    """Agrega el motivo de descarte a cada punto (None = valido)."""
    out, validos = [], []
    for mes, per in puntos:
        motivo = None
        if per <= 0:
            motivo = "P/E no positivo"
        elif len(validos) >= VENTANA_CONTROL:
            med = statistics.median(validos[-VENTANA_CONTROL:])
            if per < med / FACTOR_ROTO or per > med * FACTOR_ROTO:
                motivo = f"fuera de rango: {per:g} contra mediana de 12 meses {med:.2f}"
        out.append((mes, per, motivo))
        if motivo is None:
            validos.append(per)
    return out


def bajar(ticker: str) -> str:
    req = urllib.request.Request(URL.format(SERIES[ticker][0]), headers={"User-Agent": UA, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEG) as r:  # noqa: S310 -- URL fija
        return r.read().decode("utf-8", "replace")


def guardar(con, ticker: str, puntos: list[tuple[str, float, str | None]]) -> None:
    with con:
        con.execute("DELETE FROM per_etf_historia WHERE ticker = ? AND base = 'ttm' AND fuente = ?;", (ticker, FUENTE))
        con.executemany("INSERT INTO per_etf_historia (ticker, mes, base, fuente, serie, per, descartado) "
                        "VALUES (?, ?, 'ttm', ?, ?, ?, ?);",
                        [(ticker, m, FUENTE, SERIES[ticker][1], round(p, 4), d) for m, p, d in puntos])


def main(argv: list[str] | None = None, bajar_html=bajar) -> int:
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="PWOS - P/E mensual historico de los ETF globales (worldperatio)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    ap.add_argument("--dry-run", action="store_true", help="descarga y muestra, NO escribe nada")
    ap.add_argument("--ticker", help="solo este ticker")
    ap.add_argument("--estricto", action="store_true", help="sale con codigo 2 si algun ticker fallo (job de n8n)")
    args = ap.parse_args(argv)
    if args.ensayo:
        configuracion.exigir_copia(args.db)
    tickers = list(SERIES)
    if args.ticker:
        t = args.ticker.strip().upper()
        if t not in SERIES:
            print(f"{t}: sin serie configurada ({', '.join(SERIES)})")
            return 2
        tickers = [t]
    con = None if args.dry_run else sqlite3.connect(args.db)
    print(f"P/E historico ({FUENTE}) | {'DRY-RUN (no escribe)' if args.dry_run else 'carga real'} | base: {args.db}")
    fallos = []
    for t in tickers:
        try:
            puntos = marcar_rotos(leer_worldperatio(bajar_html(t)))
        except Exception as e:  # noqa: BLE001
            fallos.append(t)
            print(f"  {t:5} ERROR {type(e).__name__}: {e}")
            continue
        rotos = [(m, p, d) for m, p, d in puntos if d]
        print(f"  {t:5} {puntos[0][0]} -> {puntos[-1][0]} | {len(puntos):4} meses | ultimo {puntos[-1][1]:g} | "
              f"descartados {len(rotos)}" + (f" {[(m, p) for m, p, _ in rotos[-3:]]}" if rotos else ""))
        if con is not None:
            guardar(con, t, puntos)
    print(f"\nOK: {len(tickers) - len(fallos)} | fallos: {len(fallos)} {fallos}")
    return 2 if (args.estricto and fallos) else 0


if __name__ == "__main__":
    sys.exit(main())
