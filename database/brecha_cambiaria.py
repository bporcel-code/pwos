"""
PWOS -- Brechas cambiarias (Epica 12 Parte 4, 2026-09-12; ampliado en la
v2.69, 2026-11-26, ticket «Brechas cambiarias»).

Tres brechas, todas contra el MISMO MEP (`USD_MEP` de `precios`, la unidad de
cuenta de PWOS, ADR-001: dolarapi `venta` capturado por el job de precios de
las 18:05, ~cierre de las 17 h; los huecos los rellena puesta_al_dia):
- CCL/MEP              = USD_CCL / USD_MEP - 1
- oficial minorista/MEP = USD_MEP / minorista - 1  (BCRA, variable 4: promedio
  vendedor de los bancos, Com. «B» 9791; `macro_historico`, clave
  `usd_oficial_minorista`)
- mayorista/MEP         = USD_MEP / USD_A3500 - 1  (BCRA, variable 5, Com. «A» 3500;
  `precios`, lo carga cargar_usd_a3500.py)

Positiva = el MEP (o el CCL) es mas caro. Nada se guarda: se calcula al vuelo
(join por fecha), sin interpolar ni tomar el dato de otro dia.

SOLO DIAS HABILES (v2.69, decision del usuario del 26-11): `precios` tiene MEP/CCL
en todos los dias corridos (la valuacion pide el MEP de la fecha exacta, tambien
sabados y domingos, con el cierre del viernes), y esas filas son copias. Un dia
es habil si es de lunes a viernes y el BCRA publico el A3500 ese dia, o si es
posterior al ultimo A3500 publicado (el BCRA lo publica el dia habil siguiente:
sin esta regla la brecha CCL/MEP de hoy desapareceria hasta manana). Un feriado
en dia de semana se cae solo cuando el BCRA publica el dia habil siguiente.
"""
from datetime import date

TICKER_MEP = "USD_MEP"
TICKER_CCL = "USD_CCL"
TICKER_A3500 = "USD_A3500"
CLAVE_MINORISTA = "usd_oficial_minorista"


def _serie_precios(con, ticker: str, desde: str | None = None, hasta: str | None = None) -> dict[str, float]:
    condiciones, params = ["a.ticker = ?", "p.precio IS NOT NULL", "p.precio != 0"], [ticker]
    if desde:
        condiciones.append("p.fecha >= ?")
        params.append(desde)
    if hasta:
        condiciones.append("p.fecha <= ?")
        params.append(hasta)
    return dict(con.execute(
        f"SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id "
        f"WHERE {' AND '.join(condiciones)} ORDER BY p.fecha;", params).fetchall())


def serie_minorista(con, desde: str | None = None, hasta: str | None = None) -> dict[str, float]:
    condiciones, params = ["clave = ?", "valor IS NOT NULL"], [CLAVE_MINORISTA]
    if desde:
        condiciones.append("fecha >= ?")
        params.append(desde)
    if hasta:
        condiciones.append("fecha <= ?")
        params.append(hasta)
    return dict(con.execute(
        f"SELECT fecha, valor FROM macro_historico WHERE {' AND '.join(condiciones)} ORDER BY fecha;",
        params).fetchall())


def serie_mayorista(con, desde: str | None = None, hasta: str | None = None) -> dict[str, float]:
    return _serie_precios(con, TICKER_A3500, desde, hasta)


def marcas_precios(con, tickers: tuple[str, ...], desde: str | None = None,
                   hasta: str | None = None) -> dict[str, list[dict]]:
    """{fecha: [{ticker, marca, detalle}]} de `precios_marcas` (v2.69). Sin la tabla
    (base anterior a la v2.69), vacio."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'precios_marcas';").fetchone():
        return {}
    marcas_sql = ", ".join("?" * len(tickers))
    condiciones, params = [f"a.ticker IN ({marcas_sql})"], list(tickers)
    if desde:
        condiciones.append("m.fecha >= ?")
        params.append(desde)
    if hasta:
        condiciones.append("m.fecha <= ?")
        params.append(hasta)
    out: dict[str, list[dict]] = {}
    for fecha, ticker, marca, detalle in con.execute(
            f"SELECT m.fecha, a.ticker, m.marca, m.detalle FROM precios_marcas m JOIN activos a ON a.id = m.activo_id "
            f"WHERE {' AND '.join(condiciones)} ORDER BY m.fecha, a.ticker, m.marca;", params):
        out.setdefault(fecha, []).append({"ticker": ticker, "marca": marca, "detalle": detalle})
    return out


def _con_marcas(filas: list[dict], marcas: dict[str, list[dict]]) -> list[dict]:
    for r in filas:
        if r["fecha"] in marcas:
            r["marcas"] = marcas[r["fecha"]]
    return filas


TICKERS_POR_INDICADOR = {"ccl_mep_brecha_pct": (TICKER_MEP, TICKER_CCL),
                         "brecha_minorista_mep_pct": (TICKER_MEP,),
                         "brecha_mayorista_mep_pct": (TICKER_MEP, TICKER_A3500),
                         "usd_oficial_mayorista": (TICKER_A3500,)}


def marcas_de_indicador(con, indicador_id: str, desde: str | None = None) -> dict[str, list[dict]]:
    """Marcas de los precios que entran en un indicador derivado (vacio si no usa `precios`)."""
    tickers = TICKERS_POR_INDICADOR.get(indicador_id)
    return marcas_precios(con, tickers, desde) if tickers else {}


def es_habil_fn(con):
    """Devuelve una funcion fecha (YYYY-MM-DD) -> bool con la regla del docstring."""
    a3500 = set(_serie_precios(con, TICKER_A3500))
    ultimo = max(a3500) if a3500 else None

    def es_habil(fecha: str) -> bool:
        if date.fromisoformat(fecha).weekday() >= 5:
            return False
        return ultimo is None or fecha in a3500 or fecha > ultimo
    return es_habil


def brecha_ccl_mep_historico(con, desde: str | None = None, hasta: str | None = None) -> list[dict]:
    """1 fila por dia habil donde MEP y CCL tienen precio ese dia."""
    mep = _serie_precios(con, TICKER_MEP, desde, hasta)
    ccl = _serie_precios(con, TICKER_CCL, desde, hasta)
    es_habil = es_habil_fn(con)
    return _con_marcas([
        {"fecha": f, "mep": m, "ccl": ccl[f], "brecha_pct": round((ccl[f] / m - 1) * 100, 3)}
        for f, m in mep.items() if f in ccl and es_habil(f)
    ], marcas_precios(con, (TICKER_MEP, TICKER_CCL), desde, hasta))


def brecha_oficial_mep_historico(con, oficial: str, desde: str | None = None,
                                 hasta: str | None = None) -> list[dict]:
    """`oficial` = 'minorista' o 'mayorista'. 1 fila por dia habil con los dos datos."""
    if oficial == "minorista":
        ofi = serie_minorista(con, desde, hasta)
    elif oficial == "mayorista":
        ofi = serie_mayorista(con, desde, hasta)
    else:
        raise ValueError(f"oficial invalido: {oficial!r}")
    mep = _serie_precios(con, TICKER_MEP, desde, hasta)
    es_habil = es_habil_fn(con)
    tickers = (TICKER_MEP,) if oficial == "minorista" else (TICKER_MEP, TICKER_A3500)
    return _con_marcas([
        {"fecha": f, "mep": mep[f], oficial: o, "brecha_pct": round((mep[f] / o - 1) * 100, 3)}
        for f, o in ofi.items() if f in mep and o and es_habil(f)
    ], marcas_precios(con, tickers, desde, hasta))


def brecha_ccl_mep_actual(con) -> dict | None:
    """Ultimo valor disponible -- usado por el chequeo de umbrales para
    `ccl_mep_brecha_pct`, que no vive cacheado en ningun lado."""
    filas = brecha_ccl_mep_historico(con)
    return filas[-1] if filas else None
