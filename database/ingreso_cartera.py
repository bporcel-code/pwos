"""
PWOS -- Ingreso COBRADO de la cartera en una ventana de fechas (2026-12-08,
ticket del vault "Ingreso de la cartera contra las metas de renta", Marco
§A3b). Una sola definicion, la usan las alarmas de la tesis de cartera
(alarmas_cartera.py) y la va a reusar el panel de metas de ese ticket.

Que cuenta (USD, cada cobro al dolar de su fecha):
  cupon               renta de bonos (sin amortizaciones: capital devuelto)
  dividendo           acciones/CEDEARs en efectivo (atribuidos o no)
  interes_plazo_fijo  interes de plazo fijo en USD (banco)
  interes_cuenta      interes de cuentas remuneradas en USD (bancos y billeteras)
  caucion             interes de caucion (decision del usuario 08-12: cuenta)
  alquiler            alquileres NETOS: tabla `alquileres` menos
                      `gastos_propiedad`, cada uno en su fecha

Aparte, visible pero FUERA del total (decision del usuario 08-12):
  interes_pesos       interes de plazo fijo y cuentas en ARS, convertido al
                      MEP de su fecha. Parte es compensacion por la
                      devaluacion, no ingreso en dolares; por eso no mide el
                      ritmo hacia las metas.

Montos en USD nominales; la deflacion por CPI queda para el ticket de metas.

La clasificacion de cada movimiento NO se repite aca: sale de
renta_dividendos.cobros_clasificados, el mismo criterio que el panel de renta
cobrada. Lo que no es ingreso (amortizaciones) o no se pudo clasificar se
devuelve aparte en `excluido`, nunca se descarta en silencio.

Limite real de los datos: cada contenedor arranca en su primer movimiento
cargado (cada banco desde su primer extracto importado); una ventana que
empieza antes cuenta solo lo que hay. No se interpola nada.
"""
import calendar
from datetime import date

import renta_dividendos
from dashboard import obtener_precio_fx

FUENTES = ("cupon", "dividendo", "interes_plazo_fijo", "interes_cuenta", "caucion", "alquiler")
FUENTES_APARTE = ("interes_pesos",)

_FUENTE_POR_CATEGORIA = {
    "renta": "cupon",
    "dividendo": "dividendo",
    "dividendo_sin_atribuir": "dividendo",
    "caucion": "caucion",
}


def _fuente_interes(descripcion: str | None, moneda: str) -> str:
    if moneda not in ("USD", "USD_CCL"):
        return "interes_pesos"
    return "interes_plazo_fijo" if "plazo fijo" in (descripcion or "").lower() else "interes_cuenta"


def cobros(con, desde: str, hasta: str, mep: float | None = None, ccl: float | None = None) -> dict:
    """Lista de cobros entre `desde` y `hasta` (inclusive), cada uno con su
    `fuente` (FUENTES o FUENTES_APARTE), mas lo excluido."""
    mep = mep or obtener_precio_fx(con, "USD_MEP")
    ccl = ccl or obtener_precio_fx(con, "USD_CCL")
    incluidos, excluidos = [], []
    for c in renta_dividendos.cobros_clasificados(con, mep, ccl, desde, hasta):
        cat = c["categoria"]
        if cat == "interes_bancario":
            fuente = _fuente_interes(c["descripcion"], c["moneda"])
        else:
            fuente = _FUENTE_POR_CATEGORIA.get(cat)
        fila = {"fecha": c["fecha"], "contenedor": c["contenedor"], "descripcion": c["descripcion"],
                "moneda": c["moneda"], "monto": c["monto"], "monto_usd": c["monto_usd"],
                "aproximado": c["aproximado"]}
        if fuente:
            incluidos.append({**fila, "fuente": fuente})
        elif cat != "excluido_otros_pasivos":  # alquiler en cuenta: ya esta en `alquileres`
            excluidos.append({**fila, "categoria": cat})

    for prop, periodo, fecha, monto, moneda, monto_usd in con.execute(
        """SELECT p.alias, a.periodo, a.fecha_cobro, a.monto, a.moneda, a.monto_usd
           FROM alquileres a JOIN propiedades p ON p.id = a.propiedad_id
           WHERE a.fecha_cobro >= ? AND a.fecha_cobro <= ? ORDER BY a.fecha_cobro;""",
        (desde, hasta),
    ).fetchall():
        incluidos.append({"fecha": fecha, "contenedor": prop, "descripcion": f"Alquiler {periodo}",
                          "moneda": moneda, "monto": monto, "monto_usd": monto_usd,
                          "aproximado": False, "fuente": "alquiler"})
    for prop, fecha, monto_usd, concepto in con.execute(
        """SELECT p.alias, g.fecha, g.monto_usd, g.concepto
           FROM gastos_propiedad g JOIN propiedades p ON p.id = g.propiedad_id
           WHERE g.fecha >= ? AND g.fecha <= ? ORDER BY g.fecha;""",
        (desde, hasta),
    ).fetchall():
        incluidos.append({"fecha": fecha, "contenedor": prop, "descripcion": f"Gasto: {concepto}",
                          "moneda": "USD", "monto": -monto_usd, "monto_usd": -monto_usd,
                          "aproximado": False, "fuente": "alquiler"})

    incluidos.sort(key=lambda x: x["fecha"])
    return {"incluidos": incluidos, "excluidos": excluidos}


def ingreso_cartera(con, desde: str, hasta: str, mep: float | None = None, ccl: float | None = None) -> dict:
    """Total, por fuente y por mes (AAAA-MM) del ingreso cobrado en la ventana.
    `total_usd` suma solo FUENTES; `interes_pesos` figura en `por_fuente`,
    `por_mes` y `aparte_usd`, pero no entra en el total."""
    r = cobros(con, desde, hasta, mep, ccl)
    todas = FUENTES + FUENTES_APARTE
    por_fuente = {f: 0.0 for f in todas}
    por_mes: dict[str, dict[str, float]] = {}
    for c in r["incluidos"]:
        por_fuente[c["fuente"]] += c["monto_usd"]
        mes = por_mes.setdefault(c["fecha"][:7], {f: 0.0 for f in todas})
        mes[c["fuente"]] += c["monto_usd"]
    excluido: dict[str, float] = {}
    for c in r["excluidos"]:
        excluido[c["categoria"]] = excluido.get(c["categoria"], 0.0) + c["monto_usd"]
    return {
        "desde": desde, "hasta": hasta,
        "total_usd": round(sum(por_fuente[f] for f in FUENTES), 2),
        "aparte_usd": {f: round(por_fuente[f], 2) for f in FUENTES_APARTE},
        "por_fuente": {k: round(v, 2) for k, v in por_fuente.items()},
        "por_mes": {m: {k: round(v, 2) for k, v in d.items()} for m, d in sorted(por_mes.items())},
        "excluido_usd": {k: round(v, 2) for k, v in sorted(excluido.items())},
        "aproximado": any(c["aproximado"] for c in r["incluidos"] if c["fuente"] in FUENTES),
    }


def desde_meses_antes(hasta: date, meses: int) -> date:
    """Primer dia de una ventana movil de `meses` meses que termina en
    `hasta`: el dia siguiente a la misma fecha `meses` meses antes."""
    anio, mes = hasta.year, hasta.month - meses
    while mes <= 0:
        mes += 12
        anio -= 1
    dia = min(hasta.day, calendar.monthrange(anio, mes)[1])
    return date.fromordinal(date(anio, mes, dia).toordinal() + 1)


def ultimos_meses(con, meses: int, hasta: date, mep: float | None = None, ccl: float | None = None) -> dict:
    """Ingreso de la ventana movil de `meses` meses que termina en `hasta` (inclusive)."""
    return ingreso_cartera(con, desde_meses_antes(hasta, meses).isoformat(), hasta.isoformat(), mep, ccl)
