"""
PWOS -- Valuacion de ETF en lugar de Graham (ticket «Adaptar la solapa
Acciones para ETF», Fase 3, 2026-12-09). Modulo PURO: lee `per_etf_lecturas`,
`per_etf_promedios`, `datos_etf_semanal`, `dividendos_rv` y `precios_candidatas`.

Semaforo del P/E (regla del usuario del 09-12, Graham-Plus): P/E de hoy contra su
promedio de 20 ANIOS de la MISMA base; los de 10 y 5 anios son solo referencia.
    <= 110 %  verde
    110-130 % amarillo  (se compra por tramos, sin adelantar)
    >  130 %  rojo      (no se compra; se espera -- no se vende por precio)

Que P/E se usa:
  - Base: 'forward' (proyectado) si hay promedio de 20 anios Y lectura
    proyectados; si no, 'ttm' (12 meses). El proyectado gana porque es el que
    eligio el usuario donde el de 12 meses esta distorsionado (XLV: cargos de una
    sola vez).
  - Lectura: la mas reciente de la MISMA FUENTE que el promedio (comparar
    worldperatio contra worldperatio); si no hay, la mas reciente de cualquier
    fuente, con el aviso `fuentes_distintas` (ACWI: Yahoo 19,0 contra
    worldperatio 20,4 -- cambia el color).
  - Una lectura con mas de LECTURA_VIEJA_DIAS dias sale con el aviso `vieja`.

Dividendo: rendimiento de los ultimos 12 meses = dividendos con fecha ex en los
ultimos 365 dias / ultimo cierre (el cierre ajustado de hoy es el cierre real).
Dividendo por cuota por anio calendario con su crecimiento; el anio en curso
sale `parcial` y no entra en los crecimientos compuestos.
"""
from datetime import date, timedelta

import configuracion

VERDE_HASTA = 1.10
AMARILLO_HASTA = 1.30
ANIOS_SEMAFORO = 20
ANIOS_REFERENCIA = (10, 5)    # se muestran como referencia, sin color
LECTURA_VIEJA_DIAS = 45
ANIOS_HISTORIA_PROPIA = 5     # recien con 5 anios de lecturas propias tiene sentido un promedio propio
ROTULOS = {"verde": "Verde: P/E dentro del 110 % de su promedio de 20 años.",
           "amarillo": "Amarillo: se compra por tramos, sin adelantar.",
           "rojo": "Rojo: no se compra; se espera (no se vende por precio).",
           "sin_dato": "Sin semáforo: falta el promedio de 20 años o una lectura del P/E en la misma base."}


def color(ratio: float | None) -> str:
    if ratio is None:
        return "sin_dato"
    return "verde" if ratio <= VERDE_HASTA + 1e-9 else "amarillo" if ratio <= AMARILLO_HASTA + 1e-9 else "rojo"


def es_etf(con, ticker: str) -> bool:
    if con.execute("SELECT 1 FROM fundamentales_rv WHERE ticker = ? AND tipo_instrumento = 'etf';", (ticker,)).fetchone():
        return True
    for tabla in ("datos_etf_semanal", "per_etf_lecturas", "per_etf_promedios"):
        if con.execute(f"SELECT 1 FROM {tabla} WHERE ticker = ? LIMIT 1;", (ticker,)).fetchone():
            return True
    return False


def tickers_etf(con) -> list[str]:
    """ETF de la watchlist (candidatas primero) y de la cartera, segun lo que se sabe de cada uno."""
    orden = [t for (t,) in con.execute("SELECT ticker FROM watchlist_rv ORDER BY rol, ticker;")]
    orden += [t for (t,) in con.execute(
        "SELECT DISTINCT a.ticker FROM vista_posiciones vp JOIN activos a ON a.id = vp.activo_id "
        "WHERE a.tipo = 'cedear' ORDER BY a.ticker;") if t not in orden]
    return [t for t in orden if es_etf(con, t)]


# --- P/E ---------------------------------------------------------------------
def _promedios(con, ticker: str) -> dict[tuple[int, str], dict]:
    """{(anios, base): fila mas reciente}."""
    out = {}
    for anios, base, fuente, fecha, per, nota in con.execute(
            "SELECT anios, base, fuente, fecha_dato, per_promedio, nota FROM per_etf_promedios WHERE ticker = ? "
            "ORDER BY fecha_dato, cargado_en;", (ticker,)):
        out[(anios, base)] = {"anios": anios, "base": base, "fuente": fuente, "fecha_dato": fecha,
                              "per_promedio": per, "nota": nota}
    return out


def _lecturas(con, ticker: str) -> list[dict]:
    return [{"fecha": f, "base": b, "fuente": fu, "per": p, "nota": n} for f, b, fu, p, n in con.execute(
        "SELECT fecha, base, fuente, per, nota FROM per_etf_lecturas WHERE ticker = ? ORDER BY fecha DESC, cargado_en DESC;",
        (ticker,))]


def elegir_lectura(lecturas: list[dict], base: str, fuente_preferida: str | None) -> tuple[dict | None, bool]:
    """(lectura, fuentes_distintas). `lecturas` ordenadas de la mas nueva a la mas vieja."""
    de_base = [x for x in lecturas if x["base"] == base]
    misma = [x for x in de_base if fuente_preferida and x["fuente"].lower() == fuente_preferida.lower()]
    if misma:
        return misma[0], False
    if de_base:
        return de_base[0], fuente_preferida is not None
    return None, False


def semaforo_per(con, ticker: str, hoy: date) -> dict:
    prom = _promedios(con, ticker)
    lect = _lecturas(con, ticker)
    base = "forward" if (ANIOS_SEMAFORO, "forward") in prom and any(x["base"] == "forward" for x in lect) else "ttm"
    p20 = prom.get((ANIOS_SEMAFORO, base))
    lectura, distintas = elegir_lectura(lect, base, p20["fuente"] if p20 else None)
    ratio = lectura["per"] / p20["per_promedio"] if lectura and p20 else None
    avisos = []
    if distintas:
        avisos.append({"tipo": "fuentes_distintas",
                       "mensaje": f"El P/E ({lectura['fuente']}) y el promedio de 20 años ({p20['fuente']}) son de fuentes "
                                  "distintas: el cociente puede cambiar de color con la fuente."})
    if lectura and (hoy - date.fromisoformat(lectura["fecha"])).days > LECTURA_VIEJA_DIAS:
        avisos.append({"tipo": "vieja", "mensaje": f"La lectura del P/E es del {lectura['fecha']} (más de {LECTURA_VIEJA_DIAS} días)."})
    if not lect:
        avisos.append({"tipo": "sin_per", "mensaje": "Sin P/E: no aplica (bonos, oro, cripto) o la fuente no lo informa."})
    elif p20 is None:
        avisos.append({"tipo": "sin_promedio_20",
                       "mensaje": "Falta el promedio de 20 años: cargalo a mano con fuente y fecha."})
    # Referencia: todo promedio que no es el del semaforo (10 y 5 anios, u otra base), cada uno con su lectura.
    referencias = []
    for (anios, b), p in sorted(prom.items(), key=lambda kv: (kv[0][1] != base, -kv[0][0])):
        if (anios, b) == (ANIOS_SEMAFORO, base):
            continue
        lr, dist = elegir_lectura(lect, b, p["fuente"])
        referencias.append({**p, "per": lr["per"] if lr else None, "fuente_per": lr["fuente"] if lr else None,
                            "fecha_per": lr["fecha"] if lr else None,
                            "ratio_pct": round(lr["per"] / p["per_promedio"] * 100, 1) if lr else None,
                            "fuentes_distintas": dist})
    c = color(ratio)
    propias = [x for x in lect if x["fuente"] == "yfinance"]
    return {
        "base": base,
        "per": lectura,
        "promedio_20": p20,
        "ratio_pct": round(ratio * 100, 1) if ratio is not None else None,
        "color": c, "rotulo": ROTULOS[c],
        # P/E que deja el cociente en el limite de cada color, con el mismo promedio
        "per_limite_verde": round(p20["per_promedio"] * VERDE_HASTA, 2) if p20 else None,
        "per_limite_rojo": round(p20["per_promedio"] * AMARILLO_HASTA, 2) if p20 else None,
        "referencias": referencias,
        "avisos": avisos,
        "historia_propia": {"lecturas": len(propias), "desde": propias[-1]["fecha"] if propias else None,
                            "anios_para_promedio_propio": ANIOS_HISTORIA_PROPIA},
        "lecturas_recientes": lect[:8],
    }


# --- dividendo ---------------------------------------------------------------
def dividendos(con, ticker: str, hoy: date) -> dict:
    filas = con.execute("SELECT fecha_ex, monto_usd FROM dividendos_rv WHERE ticker = ? AND fecha_ex <= ? ORDER BY fecha_ex;",
                        (ticker, hoy.isoformat())).fetchall()
    cierre = con.execute("SELECT fecha, cierre_usd FROM precios_candidatas WHERE ticker = ? AND fecha <= ? "
                         "ORDER BY fecha DESC LIMIT 1;", (ticker, hoy.isoformat())).fetchone()
    desde12 = (hoy - timedelta(days=365)).isoformat()
    suma12 = sum(m for f, m in filas if f > desde12)
    por_anio: dict[int, float] = {}
    for f, m in filas:
        por_anio[int(f[:4])] = por_anio.get(int(f[:4]), 0.0) + m
    anios = []
    previo = None
    for a in sorted(por_anio):
        parcial = a == hoy.year
        crec = None if previo is None or parcial or previo <= 0 else round((por_anio[a] / previo - 1) * 100, 1)
        anios.append({"anio": a, "dividendo_usd": round(por_anio[a], 4), "crecimiento_pct": crec, "parcial": parcial})
        if not parcial:
            previo = por_anio[a]
    completos = [x for x in anios if not x["parcial"]]

    def compuesto(n):
        if len(completos) <= n:
            return None
        ini, fin = completos[-1 - n]["dividendo_usd"], completos[-1]["dividendo_usd"]
        return round(((fin / ini) ** (1 / n) - 1) * 100, 1) if ini > 0 and fin > 0 else None

    return {
        "rendimiento_12m_pct": round(suma12 / cierre[1] * 100, 2) if cierre and suma12 else (0.0 if cierre else None),
        "dividendos_12m_usd": round(suma12, 4),
        "pagos_12m": sum(1 for f, _ in filas if f > desde12),
        "cierre_usd": cierre[1] if cierre else None, "fecha_cierre": cierre[0] if cierre else None,
        "crecimiento_compuesto_5a_pct": compuesto(5), "crecimiento_compuesto_10a_pct": compuesto(10),
        "por_anio": anios[-15:],
    }


def datos_fondo(con, ticker: str) -> dict | None:
    fila = con.execute("SELECT fecha, expense_ratio_pct, patrimonio_usd, yield_fuente_pct, nav_usd, categoria, familia, "
                       "fecha_inicio, fuente FROM datos_etf_semanal WHERE ticker = ? ORDER BY fecha DESC LIMIT 1;",
                       (ticker,)).fetchone()
    if fila is None:
        return None
    claves = ("fecha", "expense_ratio_pct", "patrimonio_usd", "yield_fuente_pct", "nav_usd", "categoria", "familia",
              "fecha_inicio", "fuente")
    return dict(zip(claves, fila))


def valuacion_etf(con, ticker: str, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    ticker = ticker.strip().upper()
    nombre = con.execute("SELECT nombre FROM watchlist_rv WHERE ticker = ?;", (ticker,)).fetchone() or \
        con.execute("SELECT nombre FROM fundamentales_rv WHERE ticker = ?;", (ticker,)).fetchone()
    rol = con.execute("SELECT rol FROM watchlist_rv WHERE ticker = ?;", (ticker,)).fetchone()
    return {"ticker": ticker, "nombre": nombre[0] if nombre else None, "rol": rol[0] if rol else "cartera",
            "per": semaforo_per(con, ticker, hoy), "dividendo": dividendos(con, ticker, hoy),
            "fondo": datos_fondo(con, ticker)}


def resumen_etf(con, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    return {
        "reglas": {"anios_semaforo": ANIOS_SEMAFORO, "verde_hasta_pct": VERDE_HASTA * 100,
                   "amarillo_hasta_pct": AMARILLO_HASTA * 100, "anios_referencia": list(ANIOS_REFERENCIA),
                   "lectura_vieja_dias": LECTURA_VIEJA_DIAS, "rotulos": ROTULOS},
        "etf": [valuacion_etf(con, t, hoy) for t in tickers_etf(con)],
    }


# --- carga manual (la usa la API) ----------------------------------------------
def _validar_ticker(con, ticker: str) -> str:
    t = (ticker or "").strip().upper()
    if not t:
        raise ValueError("Falta el ticker.")
    if not (con.execute("SELECT 1 FROM watchlist_rv WHERE ticker = ?;", (t,)).fetchone()
            or con.execute("SELECT 1 FROM activos WHERE ticker = ? AND tipo = 'cedear';", (t,)).fetchone()):
        raise ValueError(f"{t} no está en la watchlist ni es un CEDEAR de tus activos.")
    return t


def _validar_comun(base: str, fuente: str, fecha: str, valor: float, hoy: date) -> str:
    if base not in ("ttm", "forward"):
        raise ValueError("La base tiene que ser 'ttm' (12 meses) o 'forward' (proyectado).")
    if not (fuente or "").strip():
        raise ValueError("Falta la fuente.")
    try:
        d = date.fromisoformat(fecha)
    except (TypeError, ValueError):
        raise ValueError(f"Fecha inválida: {fecha!r} (formato AAAA-MM-DD).") from None
    if d > hoy:
        raise ValueError("La fecha no puede ser futura.")
    if not (valor and 0 < valor < 200):
        raise ValueError(f"P/E fuera de rango: {valor!r}.")
    return fuente.strip()


def cargar_promedio(con, ticker: str, anios: int, base: str, per_promedio: float, fuente: str, fecha_dato: str,
                    nota: str | None = None, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    t = _validar_ticker(con, ticker)
    if anios not in (5, 10, 20):
        raise ValueError("Los promedios son de 5, 10 o 20 años.")
    fuente = _validar_comun(base, fuente, fecha_dato, per_promedio, hoy)
    with con:
        con.execute("INSERT OR REPLACE INTO per_etf_promedios (ticker, anios, base, fuente, fecha_dato, per_promedio, nota) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?);", (t, anios, base, fuente, fecha_dato, per_promedio, nota))
    return valuacion_etf(con, t, hoy)


def cargar_lectura(con, ticker: str, base: str, per: float, fuente: str, fecha: str, nota: str | None = None,
                   hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    t = _validar_ticker(con, ticker)
    fuente = _validar_comun(base, fuente, fecha, per, hoy)
    if fuente.lower() == "yfinance":
        raise ValueError("Las lecturas de yfinance las carga el job semanal; a mano va otra fuente.")
    with con:
        con.execute("INSERT OR REPLACE INTO per_etf_lecturas (ticker, fecha, base, fuente, per, nota) VALUES (?, ?, ?, ?, ?, ?);",
                    (t, fecha, base, fuente, per, nota))
    return valuacion_etf(con, t, hoy)


def borrar(con, tabla: str, clave: dict) -> int:
    """Borra UNA fila manual por su clave completa. LookupError si no existe."""
    if tabla == "promedio":
        sql = "DELETE FROM per_etf_promedios WHERE ticker = ? AND anios = ? AND base = ? AND fuente = ? AND fecha_dato = ?;"
        args = (clave["ticker"].upper(), clave["anios"], clave["base"], clave["fuente"], clave["fecha_dato"])
    elif tabla == "lectura":
        if (clave.get("fuente") or "").lower() == "yfinance":
            raise ValueError("Las lecturas de yfinance son la historia propia: no se borran a mano.")
        sql = "DELETE FROM per_etf_lecturas WHERE ticker = ? AND fecha = ? AND base = ? AND fuente = ?;"
        args = (clave["ticker"].upper(), clave["fecha"], clave["base"], clave["fuente"])
    else:
        raise ValueError(f"tabla desconocida: {tabla}")
    with con:
        n = con.execute(sql, args).rowcount
    if n == 0:
        raise LookupError("No existe esa fila.")
    return n
