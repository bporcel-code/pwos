"""
PWOS -- Ingreso de la cartera contra las metas de renta (2026-12-08, ticket del
vault «Ingreso de la cartera contra las metas de renta», Marco §A3b). Lo que
devuelve `/api/ingreso-cartera` y dibuja el panel «Ingreso contra metas».

Construido sobre lo que ya hay, sin un calculo paralelo:
  - Cobrado: ingreso_cartera.py (la definicion unica: cupones sin
    amortizaciones, dividendos, interes en USD, caucion, alquileres netos; el
    interes en pesos aparte y fuera del total). Ultimos 12 meses y año
    calendario, por fuente y por mes.
  - Proyectado, proximos 12 meses (el flujo del panel de pagos):
      cupon      `flujos_esperados` pendientes del cronograma (teorico ->
                 «sin verificar»)
      alquiler   `flujos_esperados` de contrato (bruto: no hay gastos futuros)
      dividendo  lo cobrado en el mismo mes del año anterior (regla del ticket:
                 dividendos de los ultimos 12 meses)
      interes    capital de los plazos fijos en USD x la ultima TNA manual de
                 su banco (`liquidez_usd_tasas`), repartido por mes; el banco
                 de cada contenedor sale de un mapa explicito de la
                 configuracion (ADR-013), sin mapa no se proyecta y se avisa
    Caucion y cuentas remuneradas no se proyectan (el ticket no las lista).
  - Dolares de hoy: el cobrado se deflacta por el CPI de EE.UU. (`us_cpi_nivel`
    en macro_historico): monto x CPI ultimo / CPI del mes del cobro. Un mes
    posterior al ultimo CPI publicado queda con factor 1 (se avisa). El
    proyectado no se deflacta: ya esta en dolares de hoy.
  - Metas (configuracion `metas_renta`): % = ingreso mensual promedio / meta,
    cobrado y proyectado, con y sin alquileres. Semaforo de la meta vigente:
    verde >= 100 %, amarillo 75-100 %, rojo < 75 %.
"""
import calendar
from datetime import date

import configuracion
import ingreso_cartera
from alarmas_cartera import _n
from dashboard import obtener_precio_fx

FUENTES = ingreso_cartera.FUENTES
VERDE_DESDE_PCT = 100.0
AMARILLO_DESDE_PCT = 75.0


def _mes_suma(mes: str, n: int) -> str:
    a, m = int(mes[:4]), int(mes[5:7])
    total = a * 12 + (m - 1) + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def _sumar_meses_fecha(d: date, n: int) -> date:
    total = d.year * 12 + (d.month - 1) + n
    anio, mes = total // 12, total % 12 + 1
    return date(anio, mes, min(d.day, calendar.monthrange(anio, mes)[1]))


# ------------------------------------------------------------------- metas

def config_metas() -> dict:
    cfg = configuracion.get("metas_renta", default={}) or {}
    metas = [{"id": m["id"], "nombre": m["nombre"], "usd_mes": float(m["usd_mes"])} for m in cfg.get("metas", [])]
    vigente = cfg.get("vigente")
    if metas and vigente not in {m["id"] for m in metas}:
        vigente = metas[0]["id"]
    return {"metas": metas, "vigente": vigente,
            "pf_instrumento_por_contenedor": cfg.get("pf_instrumento_por_contenedor", {})}


def semaforo(pct: float | None) -> str:
    if pct is None:
        return "gris"
    if pct >= VERDE_DESDE_PCT:
        return "verde"
    return "amarillo" if pct >= AMARILLO_DESDE_PCT else "rojo"


# --------------------------------------------------------------------- CPI

def serie_cpi(con) -> dict[str, float]:
    """{AAAA-MM: nivel} del CPI de EE.UU."""
    return {f[:7]: v for f, v in con.execute(
        "SELECT fecha, valor FROM macro_historico WHERE clave = 'us_cpi_nivel' ORDER BY fecha;")}


def factores_cpi(con, meses: list[str]) -> tuple[dict[str, float], dict]:
    """Factor a dolares de hoy por mes y la referencia usada."""
    cpi = serie_cpi(con)
    if not cpi:
        return {m: 1.0 for m in meses}, {"mes_cpi": None, "meses_sin_cpi": meses}
    ultimo = max(cpi)
    factores, sin_cpi = {}, []
    for m in meses:
        if m in cpi:
            factores[m] = cpi[ultimo] / cpi[m]
        else:
            factores[m] = 1.0
            sin_cpi.append(m)
    return factores, {"mes_cpi": ultimo, "meses_sin_cpi": sin_cpi}


# ----------------------------------------------------------------- cobrado

def _bloque(por_mes: dict, factores: dict, meses: list[str]) -> dict:
    """Totales nominales y reales por fuente de los `meses` pedidos."""
    nominal = {f: 0.0 for f in FUENTES}
    real = {f: 0.0 for f in FUENTES}
    for m in meses:
        fila = por_mes.get(m, {})
        for f in FUENTES:
            v = fila.get(f, 0.0)
            nominal[f] += v
            real[f] += v * factores.get(m, 1.0)
    return {"nominal_por_fuente": {k: round(v, 2) for k, v in nominal.items()},
            "real_por_fuente": {k: round(v, 2) for k, v in real.items()},
            "total_nominal_usd": round(sum(nominal.values()), 2),
            "total_real_usd": round(sum(real.values()), 2)}


def cobrado(con, hoy: date, mep=None, ccl=None) -> dict:
    desde12 = ingreso_cartera.desde_meses_antes(hoy, 12)
    r12 = ingreso_cartera.ingreso_cartera(con, desde12.isoformat(), hoy.isoformat(), mep, ccl)
    ranio = ingreso_cartera.ingreso_cartera(con, f"{hoy.year}-01-01", hoy.isoformat(), mep, ccl)
    meses12 = []
    m = desde12.isoformat()[:7]
    while m <= hoy.isoformat()[:7]:
        meses12.append(m)
        m = _mes_suma(m, 1)
    factores, ref_cpi = factores_cpi(con, meses12)
    por_mes = [{"mes": mes, "por_fuente": r12["por_mes"].get(mes, {f: 0.0 for f in FUENTES + ingreso_cartera.FUENTES_APARTE}),
                "factor_cpi": round(factores[mes], 5)} for mes in meses12]
    for fila in por_mes:
        fila["total_nominal_usd"] = round(sum(fila["por_fuente"].get(f, 0.0) for f in FUENTES), 2)
        fila["total_real_usd"] = round(fila["total_nominal_usd"] * fila["factor_cpi"], 2)
    ult12 = _bloque(r12["por_mes"], factores, meses12)
    meses_anio = [x for x in meses12 if x.startswith(str(hoy.year))]
    # El año calendario puede empezar antes de la ventana de 12 meses (en enero, no): factores propios.
    fact_anio, _ = factores_cpi(con, sorted(ranio["por_mes"]))
    anio = _bloque(ranio["por_mes"], fact_anio, sorted(ranio["por_mes"]))
    return {
        "ultimos_12m": {**ult12, "desde": r12["desde"], "hasta": r12["hasta"],
                        "interes_pesos_usd": r12["aparte_usd"]["interes_pesos"],
                        "excluido_usd": r12["excluido_usd"]},
        "anio": {**anio, "anio": hoy.year, "desde": ranio["desde"], "hasta": ranio["hasta"],
                 "meses": len(meses_anio) or hoy.month,
                 "interes_pesos_usd": ranio["aparte_usd"]["interes_pesos"]},
        "por_mes": por_mes, "cpi": ref_cpi,
    }


# -------------------------------------------------------------- proyectado

def _interes_plazo_fijo(con, mapa: dict) -> dict:
    """Capital de plazos fijos en USD por contenedor x ultima TNA manual de su banco."""
    from valorizacion import pct_de, pct_propiedad_por_cuenta, parte_propia
    pcts = pct_propiedad_por_cuenta(con)
    capital: dict[str, float] = {}
    for cuenta_id, _alias, moneda, estado, contenedor, saldo in con.execute("SELECT * FROM vista_saldos_cuenta;"):
        if estado == "plazo_fijo" and moneda == "USD" and saldo and saldo > 0.005:
            capital[contenedor] = capital.get(contenedor, 0.0) + parte_propia(saldo, pct_de(pcts, cuenta_id))
    detalle, avisos, anual = [], [], 0.0
    for contenedor, cap in sorted(capital.items()):
        instrumento = mapa.get(contenedor)
        fila = con.execute(
            "SELECT fecha, tna FROM liquidez_usd_tasas WHERE tipo = 'plazo_fijo' AND fuente = 'manual' "
            "AND instrumento = ? ORDER BY fecha DESC LIMIT 1;", (instrumento,)).fetchone() if instrumento else None
        if fila is None:
            avisos.append(f"Plazo fijo en USD de {contenedor} (USD {_n(cap)}) sin tasa: falta "
                          f"{'el mapa en metas_renta.pf_instrumento_por_contenedor' if not instrumento else f'una TNA manual de {instrumento}'}; no se proyecta.")
            continue
        interes = cap * fila[1] / 100
        anual += interes
        detalle.append({"contenedor": contenedor, "instrumento": instrumento, "capital_usd": round(cap, 2),
                        "tna_pct": fila[1], "fecha_tna": fila[0], "interes_anual_usd": round(interes, 2)})
    return {"anual_usd": round(anual, 2), "detalle": detalle, "avisos": avisos}


def proyectado(con, hoy: date, cobrado_por_mes: dict, mep=None) -> dict:
    mep = mep or obtener_precio_fx(con, "USD_MEP")
    hasta = _sumar_meses_fecha(hoy, 12)
    meses = [_mes_suma(hoy.isoformat()[:7], i) for i in range(13)]  # el mes en curso (resto) + 12
    por_mes = {m: {f: 0.0 for f in FUENTES} for m in meses}

    for fecha, tipo, moneda, monto, monto_usd in con.execute(
        """SELECT fecha_estimada, tipo_flujo, moneda, monto_estimado, monto_estimado_usd FROM flujos_esperados
           WHERE estado = 'pendiente' AND tipo_flujo IN ('cupon', 'alquiler')
             AND fecha_estimada > ? AND fecha_estimada <= ?;""",
        (hoy.isoformat(), hasta.isoformat()),
    ):
        if monto_usd is None:
            monto_usd = monto if moneda in ("USD", "USD_CCL") else monto / mep
        por_mes[fecha[:7]][tipo] += monto_usd

    # Dividendos: lo cobrado el mismo mes del año anterior (solo los meses futuros completos).
    for m in meses[1:]:
        por_mes[m]["dividendo"] += cobrado_por_mes.get(_mes_suma(m, -12), {}).get("dividendo", 0.0)

    pf = _interes_plazo_fijo(con, config_metas()["pf_instrumento_por_contenedor"])
    for m in meses[1:]:
        por_mes[m]["interes_plazo_fijo"] += pf["anual_usd"] / 12

    # Ventana de 12 meses: del dia siguiente a hoy a la misma fecha dentro de un año. El dividendo y el
    # plazo fijo van por mes completo (12 meses futuros); cupones y alquileres, por fecha exacta.
    total = {f: round(sum(por_mes[m][f] for m in meses), 2) for f in FUENTES}
    filas = [{"mes": m, "por_fuente": {k: round(v, 2) for k, v in por_mes[m].items()},
              "total_usd": round(sum(por_mes[m].values()), 2)} for m in meses]
    return {"desde": date.fromordinal(hoy.toordinal() + 1).isoformat(), "hasta": hasta.isoformat(),
            "por_fuente": total, "total_usd": round(sum(total.values()), 2),
            "por_mes": filas, "plazo_fijo": pf, "sin_verificar": True}


# ------------------------------------------------------------------- todo

def _contra_metas(total_12m: float, alquiler_12m: float, metas: list[dict], vigente: str | None) -> list[dict]:
    out = []
    for m in metas:
        con_alq = total_12m / 12 / m["usd_mes"] * 100
        sin_alq = (total_12m - alquiler_12m) / 12 / m["usd_mes"] * 100
        out.append({**m, "pct": round(con_alq, 1), "pct_sin_alquileres": round(sin_alq, 1),
                    "semaforo": semaforo(con_alq), "semaforo_sin_alquileres": semaforo(sin_alq),
                    "vigente": m["id"] == vigente})
    return out


def ingreso_contra_metas(con, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    mep = obtener_precio_fx(con, "USD_MEP")
    ccl = obtener_precio_fx(con, "USD_CCL")
    cfg = config_metas()
    cob = cobrado(con, hoy, mep, ccl)
    cobrado_por_mes = {f["mes"]: f["por_fuente"] for f in cob["por_mes"]}
    pro = proyectado(con, hoy, cobrado_por_mes, mep)

    u12 = cob["ultimos_12m"]
    cob_total = u12["total_real_usd"]
    cob_alq = u12["real_por_fuente"]["alquiler"]
    metas_cobrado = _contra_metas(cob_total, cob_alq, cfg["metas"], cfg["vigente"])
    metas_proyectado = _contra_metas(pro["total_usd"], pro["por_fuente"]["alquiler"], cfg["metas"], cfg["vigente"])
    vig = next((m for m in cfg["metas"] if m["id"] == cfg["vigente"]), None)

    avisos = list(pro["plazo_fijo"]["avisos"])
    if cob["cpi"]["mes_cpi"] is None:
        avisos.append("Sin CPI de EE.UU. en la base: el cobrado va sin deflactar.")
    elif cob["cpi"]["meses_sin_cpi"]:
        avisos.append(f"Sin CPI publicado para {', '.join(cob['cpi']['meses_sin_cpi'])}: esos meses van sin deflactar.")
    return {
        "hoy": hoy.isoformat(), "metas": cfg["metas"], "meta_vigente": vig,
        "cobrado": {**cob, "promedio_mensual_real_usd": round(cob_total / 12, 2), "contra_metas": metas_cobrado},
        "proyectado": {**pro, "promedio_mensual_usd": round(pro["total_usd"] / 12, 2), "contra_metas": metas_proyectado},
        "avisos": avisos,
    }
