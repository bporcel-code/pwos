"""
PWOS -- registro de liquidez de los CEDEARs (ticket ETF, Fase 6a, v2.79).

Una foto por dia, en horario de rueda, de cada CEDEAR de la watchlist y de la
cartera, en sus dos segmentos (pesos y la especie D en dolares MEP): puntas,
spread, volumen en USD y prima contra Nueva York. Sale de la MISMA evaluacion
que "¿CEDEAR en pesos o en dolares?" (cedear_moneda.evaluar_ticker), asi que
los numeros coinciden con ese panel.

    spread_pct = (ask - bid) / ((ask + bid) / 2) * 100      # None si falta una punta
    monto_usd  = volumen (nominales) x ultimo operado, en USD (pesos / MEP)
    prima_pct  = prima del segmento contra NY (cedear_moneda: prima_ars_pct /
                 prima_usd_pct, ambas al dolar cable, sin la brecha CCL/MEP)

El volumen de data912 es el acumulado del dia hasta la hora del dato: a media
rueda es media rueda (la medicion de referencia del 09-12 fue a las 15:50).

Una fila por (fecha, ticker, segmento): registrar dos veces el mismo dia
reemplaza la foto anterior. Los promedios de 20 ruedas toman las ultimas 20
fechas con dato de cada ticker y segmento.

Solo funciones puras + escritura; la red la hace registrar_liquidez_cedear.py.
"""
import sqlite3
from statistics import mean

RUEDAS_PROMEDIO = 20

SQL_TABLA = """
CREATE TABLE liquidez_cedear (
    fecha              DATE NOT NULL,
    ticker             TEXT NOT NULL CHECK (length(trim(ticker)) > 0),
    segmento           TEXT NOT NULL CHECK (segmento IN ('ARS', 'USD')),
    especie            TEXT NOT NULL CHECK (length(trim(especie)) > 0),
    hora_dato          TEXT NOT NULL,
    bid                REAL,
    ask                REAL,
    ultimo             REAL,
    spread_pct         REAL,
    volumen_nominales  REAL,
    monto_usd          REAL,
    prima_pct          REAL,
    mep                REAL NOT NULL CHECK (mep > 0),
    ccl                REAL,
    estado             TEXT NOT NULL,
    actualizado_en     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (fecha, ticker, segmento)
);
"""


def spread_pct(bid: float | None, ask: float | None) -> float | None:
    if not bid or not ask or bid <= 0 or ask <= 0 or ask < bid:
        return None
    return (ask - bid) / ((ask + bid) / 2) * 100


def filas_de_evaluacion(ev: dict, fecha: str, hora_dato: str, mep: float, ccl: float | None) -> list[dict]:
    """Filas (una por segmento con especie) de una evaluacion de cedear_moneda."""
    ny = ev.get("ny") or {}
    filas = []
    for segmento, clave, prima in (("ARS", "ars", ny.get("prima_ars_pct")), ("USD", "usd", ny.get("prima_usd_pct"))):
        p = ev.get(clave)
        if not p:
            continue
        ultimo, vol = p.get("ultimo"), p.get("volumen")
        monto = None
        if ultimo and vol is not None:
            monto = vol * ultimo / mep if segmento == "ARS" else vol * ultimo
        filas.append({
            "fecha": fecha, "ticker": ev["ticker"], "segmento": segmento, "especie": p["symbol"], "hora_dato": hora_dato,
            "bid": p.get("bid"), "ask": p.get("ask"), "ultimo": ultimo, "spread_pct": spread_pct(p.get("bid"), p.get("ask")),
            "volumen_nominales": vol, "monto_usd": monto,
            "prima_pct": prima if ny.get("estado_ny") == "ok" else None,
            "mep": mep, "ccl": ccl, "estado": ev.get("estado") or "sin_estado",
        })
    return filas


def panel_sin_operaciones(filas: list[dict]) -> bool:
    """True si ninguna especie opero (feriado o dato viejo): no se registra."""
    return bool(filas) and all(not f["volumen_nominales"] for f in filas)


def guardar(con: sqlite3.Connection, filas: list[dict]) -> int:
    columnas = ["fecha", "ticker", "segmento", "especie", "hora_dato", "bid", "ask", "ultimo", "spread_pct",
                "volumen_nominales", "monto_usd", "prima_pct", "mep", "ccl", "estado"]
    with con:
        con.executemany(
            f"INSERT INTO liquidez_cedear ({', '.join(columnas)}) VALUES ({', '.join('?' * len(columnas))}) "
            "ON CONFLICT (fecha, ticker, segmento) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in columnas[3:]) + ", actualizado_en = CURRENT_TIMESTAMP",
            [[f[c] for c in columnas] for f in filas])
    return len(filas)


def promedios(con: sqlite3.Connection, tickers: list[str] | None = None, ruedas: int = RUEDAS_PROMEDIO) -> dict:
    """{ticker: {segmento: {...}}} con el promedio de las ultimas `ruedas`
    fechas registradas (spread, monto en USD y prima; cada uno sobre las
    ruedas en que tuvo dato) y la ultima foto."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'liquidez_cedear'").fetchone() is None:
        return {}
    sql = "SELECT ticker, segmento, fecha, spread_pct, monto_usd, prima_pct, hora_dato FROM liquidez_cedear"
    params: list = []
    if tickers:
        sql += f" WHERE ticker IN ({','.join('?' * len(tickers))})"
        params = list(tickers)
    sql += " ORDER BY ticker, segmento, fecha DESC"
    grupos: dict = {}
    for t, seg, fecha, spread, monto, prima, hora in con.execute(sql, params):
        grupos.setdefault(t, {}).setdefault(seg, []).append((fecha, spread, monto, prima, hora))
    salida: dict = {}
    for t, segs in grupos.items():
        for seg, filas in segs.items():
            ult = filas[:ruedas]

            def prom(i):
                vals = [f[i] for f in ult if f[i] is not None]
                return round(mean(vals), 4) if vals else None

            salida.setdefault(t, {})[seg] = {
                "ruedas": len(ult), "desde": ult[-1][0], "hasta": ult[0][0], "ruedas_objetivo": ruedas,
                "spread_pct": prom(1), "monto_usd": prom(2), "prima_pct": prom(3),
                "ultima": {"fecha": ult[0][0], "hora_dato": ult[0][4], "spread_pct": ult[0][1],
                           "monto_usd": ult[0][2], "prima_pct": ult[0][3]},
            }
    return salida
