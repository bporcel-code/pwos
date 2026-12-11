"""
PWOS -- Lectura semanal de la valuacion de los ETF desde yfinance (ticket
«Adaptar la solapa Acciones para ETF», Fase 3, v2.76, 2026-12-09).

Universo: toda la watchlist + los CEDEARs con posicion vigente; se guarda solo
lo que Yahoo informa como ETF (`quoteType`). Por cada ETF:
  - `per_etf_lecturas`, fuente 'yfinance': P/E de 12 meses (`trailingPE`) y
    proyectado (`forwardPE`, que hoy Yahoo no da para ETF) si son > 0. Es la
    historia propia del P/E: yfinance no da la historia.
  - `datos_etf_semanal`: costo anual (`netExpenseRatio`, en %), patrimonio
    (`totalAssets`), rendimiento por dividendo informado (`yield`), NAV,
    categoria, familia y fecha de inicio.
Fecha = hoy (Argentina). Correr dos veces el mismo dia reemplaza solo las filas
de yfinance de ese dia; NUNCA toca otros dias ni las cargas manuales.

Sin backup propio: solo agrega filas nuevas (o reemplaza las de hoy de la misma
fuente), dentro de una transaccion por ticker; no hay nada previo que pueda
romperse. Las cargas manuales entran por la API (valuacion_etf.py).

Uso:
    python cargar_valuacion_etf.py --dry-run
    python cargar_valuacion_etf.py --ensayo --db COPIA.db
    python cargar_valuacion_etf.py --estricto            # job semanal de n8n
"""
import argparse
import logging
import sqlite3
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import configuracion

DB_PATH = configuracion.ruta_db()
PAUSA_SEG = 1.0
FUENTE = "yfinance"


def universo(con) -> list[str]:
    lista = [t for (t,) in con.execute("SELECT ticker FROM watchlist_rv ORDER BY ticker;")]
    lista += [t for (t,) in con.execute(
        "SELECT DISTINCT a.ticker FROM vista_posiciones vp JOIN activos a ON a.id = vp.activo_id "
        "WHERE a.tipo = 'cedear' ORDER BY a.ticker;") if t not in lista]
    return lista


def _num(x, minimo_excl: float | None = 0.0) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v or (minimo_excl is not None and v <= minimo_excl):
        return None
    return v


def leer_info(info: dict) -> dict | None:
    """Lo que se guarda, o None si no es un ETF."""
    if (info or {}).get("quoteType") != "ETF":
        return None
    rend = _num(info.get("yield"), None)
    rend_pct = rend * 100 if rend is not None and rend >= 0 else None
    if rend_pct is None:
        rend_pct = _num(info.get("dividendYield"), None)
    inicio = info.get("fundInceptionDate")
    return {
        "per_ttm": _num(info.get("trailingPE")),
        "per_forward": _num(info.get("forwardPE")),
        "expense_ratio_pct": _num(info.get("netExpenseRatio"), None),
        "patrimonio_usd": _num(info.get("totalAssets")),
        "yield_fuente_pct": rend_pct if rend_pct is None or rend_pct >= 0 else None,
        "nav_usd": _num(info.get("navPrice")),
        "categoria": info.get("category"),
        "familia": info.get("fundFamily"),
        "fecha_inicio": datetime.fromtimestamp(inicio, tz=timezone.utc).date().isoformat()
        if isinstance(inicio, (int, float)) and inicio > 0 else None,
    }


def guardar(con, ticker: str, fecha: str, d: dict) -> None:
    with con:
        con.execute("DELETE FROM per_etf_lecturas WHERE ticker = ? AND fecha = ? AND fuente = ?;", (ticker, fecha, FUENTE))
        for base, per in (("ttm", d["per_ttm"]), ("forward", d["per_forward"])):
            if per is not None:
                con.execute("INSERT INTO per_etf_lecturas (ticker, fecha, base, fuente, per) VALUES (?, ?, ?, ?, ?);",
                            (ticker, fecha, base, FUENTE, per))
        con.execute(
            "INSERT OR REPLACE INTO datos_etf_semanal (ticker, fecha, expense_ratio_pct, patrimonio_usd, yield_fuente_pct, "
            "nav_usd, categoria, familia, fecha_inicio, fuente) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (ticker, fecha, d["expense_ratio_pct"], d["patrimonio_usd"], d["yield_fuente_pct"], d["nav_usd"],
             d["categoria"], d["familia"], d["fecha_inicio"], FUENTE))


def _pedir_info(ticker: str) -> dict:
    import yfinance as yf
    return yf.Ticker(ticker).info or {}


def main(argv: list[str] | None = None, pedir_info=_pedir_info, hoy: date | None = None) -> int:
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="PWOS - valuacion semanal de ETF (yfinance)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    ap.add_argument("--dry-run", action="store_true", help="descarga y muestra, NO escribe nada")
    ap.add_argument("--ticker", help="solo este ticker")
    ap.add_argument("--estricto", action="store_true", help="sale con codigo 2 si algun ticker fallo (job de n8n)")
    args = ap.parse_args(argv)
    if args.ensayo:
        configuracion.exigir_copia(args.db)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    fecha = (hoy or configuracion.hoy()).isoformat()
    uri = f"file:{args.db.as_posix()}?mode=ro" if args.dry_run else str(args.db)
    con = sqlite3.connect(uri, uri=args.dry_run)
    lista = universo(con)
    if args.ticker:
        lista = [args.ticker.strip().upper()]
    print(f"Universo: {len(lista)} tickers | fecha {fecha} | {'DRY-RUN (no escribe)' if args.dry_run else 'carga real'} | base: {args.db}")
    etf, no_etf, fallos = 0, [], []
    for i, t in enumerate(lista):
        try:
            d = leer_info(pedir_info(t))
        except Exception as e:  # noqa: BLE001 -- un ticker que falla no frena a los demas
            fallos.append(t)
            print(f"  {t:6} ERROR {type(e).__name__}: {e}")
            continue
        if d is None:
            no_etf.append(t)
        else:
            etf += 1
            print(f"  {t:6} P/E ttm {d['per_ttm']} fwd {d['per_forward']} | costo {d['expense_ratio_pct']} % | "
                  f"patrimonio {d['patrimonio_usd']} | yield {d['yield_fuente_pct']} % | inicio {d['fecha_inicio']}")
            if not args.dry_run:
                guardar(con, t, fecha, d)
        if i < len(lista) - 1:
            time.sleep(PAUSA_SEG)
    print(f"\nETF: {etf} | no son ETF (no se guardan): {len(no_etf)} {no_etf} | fallos: {len(fallos)} {fallos}")
    con.close()
    return 2 if args.estricto and fallos else 0


if __name__ == "__main__":
    sys.exit(main())
