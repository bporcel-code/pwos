"""Ratios historicos de valuacion entre los ETF globales (v2.78, 2026-12-10; dentro de la Fase 3 del ticket de ETF).

Pregunta: la diferencia de P/E entre dos ETF, ¿esta lejos o cerca de lo normal? (EFA con un P/E 24 % mas bajo que el
S&P 500: ¿descuento grande o el de siempre?). Ratio mensual = P/E del ETF / P/E de la referencia, con las dos series
de la misma fuente y metodo (per_etf_historia, que llena cargar_per_historia.py; los puntos descartados no entran).

Para cada ratio: valor de hoy (el ultimo mes en comun), promedio y desvio de 10 y 20 anios (120 / 240 meses que
terminan hoy, inclusive), percentil de hoy en la ventana de 20 anios y z = (hoy - promedio) / desvio.
Semaforo (decision del usuario del 2026-12-10: se mide contra las dos ventanas y el verde sale solo si coinciden):
cada ventana es «grande» si hoy esta mas de 0,5 desvios por debajo de su promedio (descuento mas grande / prima mas
chica que lo normal), «chico» si esta mas de 0,5 por encima y «normal» en el medio.
  - verde: grande contra 20 Y contra 10 anios;
  - rojo: chico en las dos;
  - amarillo: todo lo demas (las ventanas no coinciden, o las dos dan normal).
Sin 20 anios de datos en comun no hay semaforo. Solo informativo: no decide nada.
"""
from __future__ import annotations

import statistics

RATIOS = [("EFA", "SPY"), ("IEMG", "SPY"), ("EFA", "ACWI"), ("IEMG", "ACWI"), ("VIG", "SPY"), ("XLV", "SPY")]
UMBRAL_SIGMA = 0.5
MESES_10, MESES_20 = 120, 240
ESTADO_SEMAFORO = "confirmado 2026-12-10"


def _r(x: float | None, n: int = 3) -> float | None:
    return None if x is None else round(x, n)


def serie(con, ticker: str, base: str = "ttm") -> dict:
    """{"puntos": {mes: per} validos, "serie": que mide, "fuente", "descartados": [(mes, per, motivo)]}."""
    filas = con.execute(
        "SELECT mes, per, descartado, serie, fuente FROM per_etf_historia WHERE ticker = ? AND base = ? ORDER BY mes;",
        (ticker, base)).fetchall()
    return {"puntos": {m: p for m, p, d, _, _ in filas if d is None},
            "descartados": [(m, p, d) for m, p, d, _, _ in filas if d is not None],
            "serie": filas[-1][3] if filas else None, "fuente": filas[-1][4] if filas else None}


def _ventana(valores: list[float], n: int) -> dict | None:
    if len(valores) < n:
        return None
    v = valores[-n:]
    return {"promedio": statistics.mean(v), "desvio": statistics.stdev(v)}


def lectura_ventana(z: float | None) -> str | None:
    """'grande' = descuento mas grande que lo normal; 'chico' = mas chico; 'normal' = dentro de +-0,5 desvios."""
    if z is None:
        return None
    if z < -UMBRAL_SIGMA:
        return "grande"
    if z > UMBRAL_SIGMA:
        return "chico"
    return "normal"


def semaforo(z20: float | None, z10: float | None) -> str | None:
    l20, l10 = lectura_ventana(z20), lectura_ventana(z10)
    if l20 is None or l10 is None:
        return None
    if l20 == l10 == "grande":
        return "verde"
    if l20 == l10 == "chico":
        return "rojo"
    return "amarillo"


def ratio(con, etf: str, ref: str) -> dict:
    a, b = serie(con, etf), serie(con, ref)
    base = {"etf": etf, "referencia": ref, "serie_etf": a["serie"], "serie_referencia": b["serie"],
            "fuente": a["fuente"] or b["fuente"]}
    meses = sorted(set(a["puntos"]) & set(b["puntos"]))
    if not meses:
        falta = [t for t, s in ((etf, a), (ref, b)) if not s["puntos"]]
        return {**base, "estado": "sin_historia",
                "mensaje": f"Sin serie histórica confiable de P/E para {', '.join(falta)}: no hay ratio histórico."}
    pares = [(m, a["puntos"][m] / b["puntos"][m]) for m in meses]
    valores = [x for _, x in pares]
    mes_hoy, hoy = pares[-1]
    v10, v20 = _ventana(valores, MESES_10), _ventana(valores, MESES_20)

    def z(v):
        return (hoy - v["promedio"]) / v["desvio"] if v and v["desvio"] > 0 else None
    z10, z20 = z(v10), z(v20)
    ultimos20 = valores[-MESES_20:]
    avisos = []
    for t, s in ((etf, a), (ref, b)):
        ult = s["descartados"][-1] if s["descartados"] else None
        if ult and ult[0] > mes_hoy:
            avisos.append(f"{t}: el dato de {ult[0]} ({ult[1]:g}) está roto y no se usa; hoy = {mes_hoy}.")
    if v20 is None:
        avisos.append(f"Solo {len(valores)} meses en común: sin promedio de 20 años ni semáforo.")
    return {**base, "estado": "ok", "mes_hoy": mes_hoy, "hoy": _r(hoy),
            "per_etf_hoy": _r(a["puntos"][mes_hoy], 2), "per_referencia_hoy": _r(b["puntos"][mes_hoy], 2),
            "desde": meses[0], "meses": len(meses),
            "promedio_10": _r(v10 and v10["promedio"]), "desvio_10": _r(v10 and v10["desvio"]), "z_10": _r(z10, 2),
            "promedio_20": _r(v20 and v20["promedio"]), "desvio_20": _r(v20 and v20["desvio"]), "z_20": _r(z20, 2),
            "percentil_20": _r(sum(1 for x in ultimos20 if x <= hoy) / len(ultimos20) * 100, 0) if v20 else None,
            "lectura_20": lectura_ventana(z20), "lectura_10": lectura_ventana(z10),
            "semaforo": semaforo(z20, z10), "semaforo_estado": ESTADO_SEMAFORO,
            "avisos": avisos, "serie": [{"mes": m, "ratio": _r(x, 4)} for m, x in pares[-MESES_20:]]}


def resumen_series(con) -> list[dict]:
    """Cobertura de cada serie y su promedio de 20 anios (simple y recortado 10 % por punta, como worldperatio)."""
    out = []
    for (t,) in con.execute("SELECT DISTINCT ticker FROM per_etf_historia ORDER BY ticker;"):
        s = serie(con, t)
        v = list(s["puntos"].values())
        ult = v[-MESES_20:]
        rec = sorted(ult)[len(ult) // 10: len(ult) - len(ult) // 10] if len(ult) >= MESES_20 else []
        out.append({"ticker": t, "serie": s["serie"], "fuente": s["fuente"],
                    "desde": min(s["puntos"]) if v else None, "hasta": max(s["puntos"]) if v else None,
                    "meses": len(v), "descartados": [{"mes": m, "per": p, "motivo": d} for m, p, d in s["descartados"]],
                    "promedio_20": _r(statistics.mean(ult), 2) if len(ult) >= MESES_20 else None,
                    "promedio_20_recortado": _r(statistics.mean(rec), 2) if rec else None})
    return out


def ratios_valuacion(con) -> dict:
    return {"ratios": [ratio(con, e, r) for e, r in RATIOS], "series": resumen_series(con),
            "parametros": {"umbral_sigma": UMBRAL_SIGMA, "meses_10": MESES_10, "meses_20": MESES_20,
                           "semaforo_estado": ESTADO_SEMAFORO}}
