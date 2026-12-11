"""
PWOS -- registra la foto diaria de liquidez de los CEDEARs de la watchlist y
de la cartera (ticket ETF, Fase 6a, v2.79). Ver liquidez_cedear.py.

Job DIARIO de n8n en horario de rueda (POST /api/registrar-liquidez-cedear,
p. ej. 15:30). Fuera de la rueda de BYMA (11 a 17 h, lunes a viernes) o si
ninguna especie opero (feriado) NO registra y sale con codigo 0: las puntas
que quedan en el libro fuera de hora son ordenes viejas (cedear_moneda).

Uso:
    python registrar_liquidez_cedear.py                         # base real (config)
    python registrar_liquidez_cedear.py --ensayo --db COPIA.db
    python registrar_liquidez_cedear.py --dry-run               # muestra, no escribe
    python registrar_liquidez_cedear.py --forzar ...            # registra aunque este fuera de hora (pruebas)
"""
import argparse
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cedear_moneda
import configuracion
import liquidez_cedear
import watchlist_rv
from dashboard import calcular_ganancia_por_activo, obtener_precio_fx
from dry_run_precios import obtener_ccl, obtener_mep
from parametros_rv import leer_parametros

DB_PATH = configuracion.ruta_db()


def origen_cedears(con) -> dict[str, set[str]]:
    """{ticker BYMA: {"cartera", "watchlist"}}: mismo criterio que /api/cedear-moneda."""
    mep_db, ccl_db = obtener_precio_fx(con, "USD_MEP"), obtener_precio_fx(con, "USD_CCL")
    cartera = {p["ticker"] for p in calcular_ganancia_por_activo(con, mep_db, ccl_db)
               if p["tipo"] == "cedear" and p["posicion_abierta"]}
    watchlist = {w["ticker"] for w in watchlist_rv.listar_watchlist(con) if not w["ticker"].endswith(".BA")}
    origen: dict[str, set[str]] = {}
    for t, o in [(t, "cartera") for t in cartera] + [(t, "watchlist") for t in watchlist]:
        origen.setdefault(cedear_moneda.ticker_byma(t), set()).add(o)
    return origen


def bajar_mercado():
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_panel = pool.submit(cedear_moneda.obtener_panel_puntas)
        f_mep = pool.submit(obtener_mep)
        f_ccl = pool.submit(obtener_ccl)
        f_ny = pool.submit(cedear_moneda.obtener_precios_ny)
    panel, fecha_dato = f_panel.result()
    return {"panel": panel, "fecha_dato": fecha_dato, "mep": f_mep.result()["venta"],
            "ccl": f_ccl.result()["venta"], "precios_ny": f_ny.result()}


def main(argv: list[str] | None = None, mercado=bajar_mercado) -> int:
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="PWOS - registro diario de liquidez de los CEDEARs")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    ap.add_argument("--dry-run", action="store_true", help="baja y muestra, NO escribe nada")
    ap.add_argument("--forzar", action="store_true", help="registra aunque este fuera de la rueda (solo pruebas)")
    ap.add_argument("--estricto", action="store_true", help="sale con codigo 2 si fallo la bajada (job de n8n)")
    args = ap.parse_args(argv)
    if args.ensayo:
        configuracion.exigir_copia(args.db)
    con = sqlite3.connect(args.db)
    try:
        origen = origen_cedears(con)
        umbral = leer_parametros(con)["umbral_cedear_solo_usd_pct"]
        ratios = cedear_moneda.leer_ratios(con)
        try:
            m = mercado()
        except Exception as e:  # noqa: BLE001
            print(f"ERROR al bajar data912/dolarapi: {type(e).__name__}: {e}")
            return 2 if args.estricto else 0
        hora = m["fecha_dato"] or cedear_moneda.ahora_ar()
        fecha = hora[:10]
        if cedear_moneda.fuera_de_horario(hora) and not args.forzar:
            print(f"Fuera de la rueda ({hora}): no se registra (las puntas fuera de hora son ordenes viejas).")
            return 0
        filas = []
        for t in sorted(origen):
            ev = cedear_moneda.evaluar_ticker(t, m["panel"], m["mep"], umbral, ratios=ratios, precios_ny=m["precios_ny"],
                                              ccl=m["ccl"], precio_etf=cedear_moneda.precio_etf_yfinance)
            filas += liquidez_cedear.filas_de_evaluacion(ev, fecha, hora, m["mep"], m["ccl"])
        if liquidez_cedear.panel_sin_operaciones(filas) and not args.forzar:
            print(f"Ninguna especie opero hoy ({hora}): feriado o dato viejo, no se registra.")
            return 0
        print(f"Liquidez de CEDEARs | {'DRY-RUN (no escribe)' if args.dry_run else 'carga real'} | {hora} | "
              f"MEP {m['mep']:g} CCL {m['ccl']:g} | base: {args.db}")
        for f in filas:
            sp = "  —  " if f["spread_pct"] is None else f"{f['spread_pct']:5.2f}"
            mu = "—" if f["monto_usd"] is None else f"{f['monto_usd']:,.0f}"
            pr = "—" if f["prima_pct"] is None else f"{f['prima_pct']:+.2f}"
            print(f"  {f['ticker']:6} {f['segmento']} {f['especie']:7} spread {sp} % | USD {mu:>10} | prima {pr} % | {f['estado']}")
        if not args.dry_run:
            n = liquidez_cedear.guardar(con, filas)
            print(f"\nOK: {n} filas ({len(origen)} CEDEARs) del {fecha}")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
