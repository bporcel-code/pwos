"""
PWOS -- MEP/CCL historicos de argentinadatos con el desfase de fecha detectado
(v2.69, 2026-11-26, ticket «Brechas cambiarias», punto 5).

argentinadatos (cotizaciones/dolares/bolsa y contadoconliqui) es la historia de
dolarapi, la misma fuente que el job de precios de las 18:05. Desde el
2026-09-05 fecha cada cierre con el dia SIGUIENTE: el cierre del lunes aparece
con fecha martes (en 39 de 43 dias habiles el valor que PWOS capturo de
dolarapi el dia D esta en argentinadatos con fecha D+1). Antes estaba bien
(2020-2025 coincide el mismo dia con el MEP implicito AL30/AL30D de Rava).
Ademas revisa valores viejos: lo que devuelve para una fecha puede cambiar.

Como no se sabe si lo van a corregir, el desfase no se fija: se DETECTA en
cada corrida comparando la serie contra las capturas propias de dolarapi
(`precios.fuente = 'dolarapi'`, dias habiles, ultimos VENTANA_DIAS dias). Si no
hay evidencia clara (menos de MIN_COMPARACIONES comparaciones no ambiguas, o
ningun desfase con al menos MIN_FRACCION de coincidencias) devuelve None y el
llamador NO rellena: queda "sin dato" (lo ambiguo bloquea, ADR-013).

El desfase es en dias CORRIDOS: el valor de la fecha D es serie[D + desfase].
Con desfase 1, el sabado toma serie[domingo] = cierre del viernes, que es lo
que la valuacion espera para un fin de semana.
"""
from datetime import date, timedelta

VENTANA_DIAS = 60
MIN_COMPARACIONES = 5
MIN_FRACCION = 0.8
TOLERANCIA = 0.005   # pesos: los dos vienen con 1 decimal


def capturas_propias(con, ticker: str, hasta: date, ventana_dias: int = VENTANA_DIAS) -> list[tuple[str, float]]:
    """(fecha, valor) capturados por el job de precios (dolarapi) en dias de semana."""
    desde = (hasta - timedelta(days=ventana_dias)).isoformat()
    filas = con.execute(
        "SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id "
        "WHERE a.ticker = ? AND p.fuente = 'dolarapi' AND p.fecha BETWEEN ? AND ? ORDER BY p.fecha;",
        (ticker, desde, hasta.isoformat())).fetchall()
    return [(f, v) for f, v in filas if date.fromisoformat(f).weekday() < 5]


def _igual(a: float | None, b: float) -> bool:
    return a is not None and abs(a - b) <= TOLERANCIA


def detectar_desfase(serie: dict[str, float], capturas: list[tuple[str, float]]) -> tuple[int | None, dict]:
    """Devuelve (0, 1 o None, conteo). Una captura que coincide con los dos dias (valor
    repetido) no informa y se descarta."""
    n = c0 = c1 = 0
    for f, v in capturas:
        sig = (date.fromisoformat(f) + timedelta(days=1)).isoformat()
        m0, m1 = _igual(serie.get(f), v), _igual(serie.get(sig), v)
        if m0 and m1:
            continue
        if f not in serie or sig not in serie:
            continue
        n += 1
        c0 += m0
        c1 += m1
    conteo = {"comparaciones": n, "mismo_dia": c0, "dia_siguiente": c1}
    if n < MIN_COMPARACIONES:
        return None, conteo
    if c1 / n >= MIN_FRACCION:
        return 1, conteo
    if c0 / n >= MIN_FRACCION:
        return 0, conteo
    return None, conteo


def valor_en(serie: dict[str, float], fecha: str, desfase: int) -> float | None:
    return serie.get((date.fromisoformat(fecha) + timedelta(days=desfase)).isoformat())
