"""
PWOS -- Carga del precio historico en USD para el calculo de retornos de
Renta Variable (Epica 19, Fase 4, 2026-09-22). Puebla `precios_candidatas`
(v2.33, reutilizada -- ver su docstring en create_schema.py) y, desde la
v2.75 (ticket de ETF, 2026-12-09), `dividendos_rv`.

Universo (mas chico que el de cargar_fundamentales_rv.py): SOLO lo que no
esta ya disponible en `precios`.
  - CEDEARs de la cartera ABIERTA: `precios` tiene su precio en pesos de
    BYMA (via .BA), no el del SUBYACENTE en USD -- hay que traerlo.
  - Toda la `watchlist_rv` (candidatas y referencias, v2.75): nunca se
    compraron, no tienen ninguna fila en `precios`.
  Las ACCIONES LOCALES de cartera NO entran aca: su historial en ARS ya esta
  en `precios` desde 2023 y se convierte a USD con el MEP historico al vuelo
  en retornos_rv.py (y sus dividendos en pesos son otro tema: decision del
  usuario del 09-12).

Precio AJUSTADO por dividendos (yfinance `auto_adjust=True`), a proposito
DISTINTO del precio crudo que usa el resto del proyecto para valorizar
posiciones: aca se calculan RETORNOS -- un precio sin ajustar mostraria una
caida falsa cada fecha ex-dividendo. Los dividendos pagados (en USD por cuota,
sin ajustar) van aparte, a `dividendos_rv`.

Historia COMPLETA desde el inicio de cada ticker (v2.75; antes 5 anios). El
precio ajustado se REESCALA hacia atras con cada dividendo nuevo, asi que cada
corrida baja la serie entera y escribe solo lo que cambio (`plan_escritura`):
  - fechas nuevas o con otro valor -> se escriben;
  - fechas guardadas que la descarga ya no trae -> se borran (si quedaran,
    mezclarian dos escalas de ajuste);
  - si la descarga viene MAS CORTA que lo guardado (empieza mas de
    TOLERANCIA_INICIO_DIAS despues, o trae menos del FRACCION_MINIMA de las
    filas), ese ticker NO se toca y se informa: un Yahoo a medias nunca
    borra historia.
  - el dia de hoy solo entra con la rueda de NY cerrada (ADR-033: la
    historia se escribe con cierres).

Sin backup propio (decision del 09-12): `precios_candidatas` y `dividendos_rv`
son tablas de referencia que se rearman enteras desde la fuente con este mismo
script; el job diario (POST /api/refrescar-series-rv, 18:30) corre despues del
backup del dia (precios, 18:05).

Acciones LOCALES candidatas (ticker con sufijo ".BA", ej. YPFD.BA): precio en
ARS convertido a USD con el MEP HISTORICO de la fecha EXACTA -- una fecha sin
MEP exacto se descarta, no se inventa. No se guardan sus dividendos.

REGLA DE ORO: nada se inventa. Un ticker sin cobertura de Yahoo, o sin MEP
para convertir, queda simplemente sin filas -- retornos_rv.py lo trata
igual que "historial insuficiente".

Uso:
    python cargar_precios_rv.py --dry-run                # descarga y resume, NO escribe
    python cargar_precios_rv.py --dry-run --extra BKNG ZTS YPFD.BA
    python cargar_precios_rv.py --ensayo --db COPIA.db   # carga sobre una copia
    python cargar_precios_rv.py                          # carga real
    python cargar_precios_rv.py --ticker BKNG             # solo uno
    python cargar_precios_rv.py --estricto                # codigo 2 si algun ticker fallo (job diario)
"""
import argparse
import logging
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yfinance as yf

from dashboard import calcular_ganancia_por_activo, obtener_precio_fx
import configuracion

logger = logging.getLogger(__name__)

DB_PATH = configuracion.ruta_db()

FUENTE_DIVIDENDOS = "yfinance"
PERIODO_DESCARGA = "max"
PAUSA_ENTRE_TICKERS_SEG = 1.0
TOLERANCIA_INICIO_DIAS = 10     # la descarga puede empezar hasta 10 dias despues de lo guardado
FRACCION_MINIMA = 0.9           # y tiene que traer al menos el 90 % de las filas guardadas
TOLERANCIA_RELATIVA = 1e-5      # ruido de Yahoo entre dos llamadas <= 2e-6 (medido 09-12); un dividendo reescala ~0,3-1 %
TOLERANCIA_ABSOLUTA = 1e-5      # USD: piso para los cierres ajustados de centavos (decadas atras), donde
                                # el redondeo de Yahoo a 6 decimales pasa la tolerancia relativa
NY = ZoneInfo("America/New_York")
CIERRE_NY = (16, 15)            # 16:00 de NY + margen para que Yahoo publique el cierre


def es_accion_local(ticker: str) -> bool:
    return ticker.endswith(".BA")


def universo(con, mep: float, ccl: float, extra: list[str] | None = None) -> list[tuple[str, str]]:
    """[(ticker, origen)], origen 'cartera' | 'watchlist' | 'extra'. `ticker` ES el
    simbolo de Yahoo a pedir (para 'cartera' coincide con el ticker de `activos`:
    los CEDEARs ya usan el ticker canonico del subyacente, sin sufijo -- ver
    clasificar_yfinance.simbolo_yfinance)."""
    salida: list[tuple[str, str]] = []
    vistos: set[str] = set()
    for p in sorted(calcular_ganancia_por_activo(con, mep, ccl), key=lambda x: x["ticker"]):
        if p["tipo"] == "cedear" and p["posicion_abierta"]:
            salida.append((p["ticker"], "cartera"))
            vistos.add(p["ticker"])
    for (t,) in con.execute("SELECT ticker FROM watchlist_rv ORDER BY ticker;"):
        if t not in vistos:
            salida.append((t, "watchlist"))
            vistos.add(t)
    for t in extra or []:
        t = t.strip().upper()
        if t not in vistos:
            salida.append((t, "extra"))
            vistos.add(t)
    return salida


def _mep_por_fecha(con) -> dict[str, float]:
    return {
        fecha: precio
        for fecha, precio in con.execute(
            "SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id WHERE a.ticker = 'USD_MEP';"
        )
    }


def rueda_ny_cerrada(ahora_ny: datetime) -> bool:
    return (ahora_ny.hour, ahora_ny.minute) >= CIERRE_NY


def descargar_serie(ticker: str, mep_por_fecha: dict[str, float] | None = None,
                    ahora_ny: datetime | None = None) -> tuple[list[tuple[str, float]], list[tuple[str, float]], str | None]:
    """(precios [(fecha, cierre_usd)], dividendos [(fecha_ex, monto_usd)], motivo
    si no hay ningun precio). Para un ticker ".BA" convierte con `mep_por_fecha`
    (fechas sin MEP exacto se descartan) y no devuelve dividendos; para el
    resto, Yahoo YA esta en USD. La fila de hoy se descarta si la rueda de NY
    no cerro."""
    ahora_ny = ahora_ny or datetime.now(NY)
    try:
        hist = yf.Ticker(ticker).history(period=PERIODO_DESCARGA, auto_adjust=True)
    except Exception as e:
        return [], [], f"error de red/parseo: {str(e)[:120]}"
    if hist is None or hist.empty or "Close" not in hist.columns:
        return [], [], "Yahoo no devolvió historial (sin cobertura)"

    hoy_ny = ahora_ny.strftime("%Y-%m-%d")
    excluir_hoy = not rueda_ny_cerrada(ahora_ny)
    filas, dividendos, sin_mep = [], [], 0
    for fecha_ts, fila in hist.iterrows():
        fecha = fecha_ts.strftime("%Y-%m-%d")
        if excluir_hoy and fecha >= hoy_ny:
            continue
        cierre = float(fila["Close"])
        if not cierre > 0:
            continue
        if es_accion_local(ticker):
            mep = (mep_por_fecha or {}).get(fecha)
            if mep is None:
                sin_mep += 1
                continue
            filas.append((fecha, cierre / mep))
        else:
            filas.append((fecha, cierre))
            div = float(fila.get("Dividends", 0) or 0)
            if div > 0:
                dividendos.append((fecha, div))
    if not filas:
        return [], [], (f"sin MEP exacto para ninguna de sus {sin_mep} fechas" if sin_mep
                        else "Yahoo no devolvió ningún cierre utilizable")
    return filas, dividendos, None


def _distinto(a: float, b: float) -> bool:
    return abs(a - b) > max(TOLERANCIA_RELATIVA * max(abs(a), abs(b)), TOLERANCIA_ABSOLUTA)


def plan_escritura(guardadas: dict[str, float], nuevas: list[tuple[str, float]]) -> dict:
    """Funcion pura. {'escribir': [(fecha, valor)], 'borrar': [fecha], 'motivo': str|None}.
    Con `motivo` no se escribe ni se borra nada (descarga mas corta que lo guardado)."""
    plan = {"escribir": [], "borrar": [], "motivo": None}
    if not nuevas:
        plan["motivo"] = "descarga vacía"
        return plan
    if guardadas:
        ini_g = datetime.strptime(min(guardadas), "%Y-%m-%d")
        ini_n = datetime.strptime(min(f for f, _ in nuevas), "%Y-%m-%d")
        if ini_n - ini_g > timedelta(days=TOLERANCIA_INICIO_DIAS):
            plan["motivo"] = (f"la descarga empieza el {ini_n:%Y-%m-%d} y lo guardado el {ini_g:%Y-%m-%d}: "
                              "no se toca (Yahoo a medias)")
            return plan
        if len(nuevas) < FRACCION_MINIMA * len(guardadas):
            plan["motivo"] = f"la descarga trae {len(nuevas)} filas y hay {len(guardadas)} guardadas: no se toca"
            return plan
    fechas_nuevas = {f for f, _ in nuevas}
    plan["escribir"] = [(f, v) for f, v in nuevas if f not in guardadas or _distinto(guardadas[f], v)]
    plan["borrar"] = sorted(f for f in guardadas if f not in fechas_nuevas)
    return plan


def plan_dividendos(guardados: dict[str, float], nuevos: list[tuple[str, float]]) -> dict:
    """Mismo criterio, sin compuerta propia: solo se llama si el plan de precios paso."""
    fechas = {f for f, _ in nuevos}
    return {"escribir": [(f, v) for f, v in nuevos if f not in guardados or _distinto(guardados[f], v)],
            "borrar": sorted(f for f in guardados if f not in fechas)}


def guardar(con, ticker: str, plan: dict, plan_div: dict | None) -> None:
    """Una transaccion por ticker."""
    with con:
        con.executemany(
            """
            INSERT INTO precios_candidatas (ticker, fecha, cierre_usd) VALUES (?, ?, ?)
            ON CONFLICT (ticker, fecha) DO UPDATE SET cierre_usd = excluded.cierre_usd, actualizado_en = CURRENT_TIMESTAMP;
            """,
            [(ticker, f, v) for f, v in plan["escribir"]],
        )
        con.executemany("DELETE FROM precios_candidatas WHERE ticker = ? AND fecha = ?;",
                        [(ticker, f) for f in plan["borrar"]])
        if plan_div is not None:
            con.executemany(
                """
                INSERT INTO dividendos_rv (ticker, fecha_ex, monto_usd, fuente) VALUES (?, ?, ?, ?)
                ON CONFLICT (ticker, fecha_ex) DO UPDATE SET monto_usd = excluded.monto_usd,
                    fuente = excluded.fuente, actualizado_en = CURRENT_TIMESTAMP;
                """,
                [(ticker, f, v, FUENTE_DIVIDENDOS) for f, v in plan_div["escribir"]],
            )
            con.executemany("DELETE FROM dividendos_rv WHERE ticker = ? AND fecha_ex = ?;",
                            [(ticker, f) for f in plan_div["borrar"]])


def _guardadas(con, sql: str, ticker: str) -> dict[str, float]:
    return dict(con.execute(sql, (ticker,)).fetchall())


def procesar(con, ticker: str, origen: str, mep_por_fecha: dict, escribir: bool) -> tuple[str, str | None]:
    """(linea de resumen, motivo si no se escribio)."""
    filas, dividendos, motivo = descargar_serie(ticker, mep_por_fecha)
    if motivo:
        return f"{ticker:10} {origen:9} SIN DATOS -- {motivo}", motivo
    plan = plan_escritura(_guardadas(con, "SELECT fecha, cierre_usd FROM precios_candidatas WHERE ticker = ?;", ticker),
                          filas)
    if plan["motivo"]:
        return f"{ticker:10} {origen:9} NO SE TOCA -- {plan['motivo']}", plan["motivo"]
    plan_div = None
    if not es_accion_local(ticker):
        plan_div = plan_dividendos(_guardadas(con, "SELECT fecha_ex, monto_usd FROM dividendos_rv WHERE ticker = ?;",
                                              ticker), dividendos)
    if escribir:
        guardar(con, ticker, plan, plan_div)
    fechas = [f for f, _ in filas]
    linea = (f"{ticker:10} {origen:9} {len(filas):5} precios {fechas[0]} -> {fechas[-1]} | "
             f"escribe {len(plan['escribir'])}, borra {len(plan['borrar'])}")
    if plan_div is not None:
        linea += f" | dividendos {len(dividendos)} (escribe {len(plan_div['escribir'])}, borra {len(plan_div['borrar'])})"
    return linea, None


def main(argv: list[str] | None = None) -> int:
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="PWOS - precios historicos en USD y dividendos de RV (yfinance)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    ap.add_argument("--dry-run", action="store_true", help="descarga y muestra, NO escribe nada")
    ap.add_argument("--ticker", help="cargar solo este ticker (simbolo de Yahoo -- no hace falta que ya este en la cartera ni en la watchlist, ver simulador_rv.py)")
    ap.add_argument("--extra", nargs="*", default=[], help="simbolos de Yahoo extra (solo con --dry-run)")
    ap.add_argument("--estricto", action="store_true",
                    help="sale con codigo 2 si algun ticker quedo sin datos o sin tocar (job de n8n: manda el mail)")
    args = ap.parse_args(argv)
    if args.extra and not args.dry_run:
        ap.error("--extra solo se puede usar con --dry-run (las candidatas reales van a la watchlist)")
    if args.ensayo:
        configuracion.exigir_copia(args.db)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    uri = f"file:{args.db.as_posix()}?mode=ro" if args.dry_run else str(args.db)
    con = sqlite3.connect(uri, uri=args.dry_run)
    mep, ccl = obtener_precio_fx(con, "USD_MEP"), obtener_precio_fx(con, "USD_CCL")
    lista = universo(con, mep, ccl, args.extra)
    if args.ticker:
        t = args.ticker.strip().upper()
        # Ad-hoc, mismo criterio que cargar_fundamentales_rv.py --ticker: si
        # ya esta en la cartera/watchlist se reusa su entrada, si no se
        # procesa igual (lo necesita el Simulador de compra).
        lista = [x for x in lista if x[0] == t] or [(t, "ticker")]
    print(f"Universo: {len(lista)} tickers | {'DRY-RUN (no escribe)' if args.dry_run else 'carga real'} | base: {args.db}")

    mep_por_fecha = _mep_por_fecha(con)
    ok, problemas = 0, []
    for i, (ticker, origen) in enumerate(lista):
        linea, motivo = procesar(con, ticker, origen, mep_por_fecha, escribir=not args.dry_run)
        print(linea)
        if motivo:
            problemas.append((ticker, motivo))
        else:
            ok += 1
        if i < len(lista) - 1:
            time.sleep(PAUSA_ENTRE_TICKERS_SEG)

    print(f"\nOK: {ok} | sin datos o sin tocar: {len(problemas)}"
          + ("" if args.dry_run else f" | escritos: {ok}"))
    con.close()
    if not lista:
        return 1
    if args.estricto and problemas:
        print("ESTRICTO: " + "; ".join(f"{t}: {m}" for t, m in problemas), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
