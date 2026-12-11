"""
PWOS -- costo total de acceso a un ETF por CEDEAR (ticket ETF, Fase 6a, v2.79).

Desglose de la seccion 7c de las fichas de tesis, por ruta de compra (en
pesos o en la especie D en dolares MEP), para un monto en USD:

  Se pierde (y otra vez al vender):
    - spread_mitad = spread / 2: se compra al precio vendedor; contra el precio
      del medio se paga la mitad de la diferencia entre puntas.
    - comision    = arancel + derechos de mercado, con IVA, del broker mas
      barato para esta cuenta en acciones y CEDEARs (comisiones_brokers).
  Se pierde todos los anios:
    - costo anual del ETF (expense ratio).
  Solo se pierde si al vender es menor:
    - prima del CEDEAR contra NY, al dolar cable (cedear_moneda).
  Riesgo, no costo (al vender tambien se cobra al cable):
    - brecha CCL/MEP = CCL / MEP - 1.

  entrada_sin_comision = spread_mitad + prima
  entrada_total        = entrada_sin_comision + comision
  ida_y_vuelta_seguro  = 2 x (spread_mitad + comision)    # lo que se pierde seguro al entrar y salir

Puntas: en vivo durante la rueda; fuera de la rueda las del libro son ordenes
viejas, asi que se usa el promedio de 20 ruedas del registro (liquidez_cedear)
y, si todavia no hay registro, el dato en vivo marcado `fuera_de_rueda`.
Cada numero dice de donde salio. Calculo al vuelo, no guarda nada.
"""
import liquidez_cedear

SEGMENTOS = {"ARS": ("ars", "prima_ars_pct"), "USD": ("usd", "prima_usd_pct")}
NOMBRE_RUTA = {"ARS": "en pesos", "USD": "en dólares MEP (especie D)"}


def _r(x, nd=4):
    return None if x is None else round(x, nd)


def _elegir(vivo, promedio, fuera_de_horario: bool):
    """(valor, fuente): en rueda manda el vivo; fuera de rueda, el promedio."""
    if not fuera_de_horario and vivo is not None:
        return vivo, "en_vivo"
    if promedio is not None:
        return promedio, "promedio_20"
    if vivo is not None:
        return vivo, "fuera_de_rueda"
    return None, None


def ruta(ev: dict | None, segmento: str, prom: dict | None, comision_pct: float | None, monto_usd: float,
         fuera_de_horario: bool) -> dict:
    clave, clave_prima = SEGMENTOS[segmento]
    p = (ev or {}).get(clave) or {}
    ny = (ev or {}).get("ny") or {}
    vivo_spread = liquidez_cedear.spread_pct(p.get("bid"), p.get("ask"))
    vivo_prima = ny.get(clave_prima) if ny.get("estado_ny") == "ok" else None
    spread, f_spread = _elegir(vivo_spread, (prom or {}).get("spread_pct"), fuera_de_horario)
    prima, f_prima = _elegir(vivo_prima, (prom or {}).get("prima_pct"), fuera_de_horario)
    mitad = None if spread is None else spread / 2
    sin_com = None if mitad is None or prima is None else mitad + prima
    total = None if sin_com is None or comision_pct is None else sin_com + comision_pct
    seguro = None if mitad is None or comision_pct is None else 2 * (mitad + comision_pct)

    def usd(pct):
        return None if pct is None else round(pct / 100 * monto_usd, 2)

    return {
        "segmento": segmento, "nombre": NOMBRE_RUTA[segmento], "especie": p.get("symbol"),
        "spread_pct": _r(spread), "spread_fuente": f_spread, "spread_mitad_pct": _r(mitad),
        "prima_pct": _r(prima), "prima_fuente": f_prima, "comision_pct": _r(comision_pct),
        "entrada_sin_comision_pct": _r(sin_com), "entrada_total_pct": _r(total), "ida_y_vuelta_seguro_pct": _r(seguro),
        "usd": {"spread_mitad": usd(mitad), "prima": usd(prima), "comision": usd(comision_pct),
                "entrada_sin_comision": usd(sin_com), "entrada_total": usd(total), "ida_y_vuelta_seguro": usd(seguro)},
        "liquidez_20": prom,
    }


def costo_acceso(ticker: str, ev: dict | None, prom_ticker: dict | None, comision: dict | None,
                 expense_ratio_pct: float | None, mep: float | None, ccl: float | None, monto_usd: float,
                 fuera_de_horario: bool) -> dict:
    com = (comision or {}).get("pct")
    rutas = {s: ruta(ev, s, (prom_ticker or {}).get(s), com, monto_usd, fuera_de_horario) for s in SEGMENTOS}
    con_total = [r for r in rutas.values() if r["entrada_total_pct"] is not None]
    mas_barata = min(con_total, key=lambda r: r["entrada_total_pct"])["segmento"] if con_total else None
    brecha = None if not mep or not ccl else (ccl / mep - 1) * 100
    avisos = []
    if ev is None:
        avisos.append("Sin datos de mercado en vivo: solo el registro de liquidez.")
    elif ev.get("estado") not in ("ok", None):
        avisos.append(f"Evaluación del CEDEAR: {ev.get('estado')}.")
    if not prom_ticker:
        avisos.append("Todavía no hay registro de liquidez: el spread y la prima son de un solo momento.")
    else:
        ruedas = max((p or {}).get("ruedas", 0) for p in prom_ticker.values())
        objetivo = max((p or {}).get("ruedas_objetivo", 0) for p in prom_ticker.values())
        if ruedas < objetivo:
            avisos.append(f"El promedio del registro tiene {ruedas} de {objetivo} ruedas.")
    if fuera_de_horario and not prom_ticker:
        avisos.append("Fuera de la rueda: las puntas del libro son órdenes viejas; tomalo como referencia.")
    return {
        "ticker": ticker, "monto_usd": monto_usd, "rutas": rutas, "ruta_mas_barata": mas_barata,
        "expense_ratio_pct": expense_ratio_pct,
        "costo_anual_usd": None if expense_ratio_pct is None else round(expense_ratio_pct / 100 * monto_usd, 2),
        "brecha_pct": _r(brecha), "brecha_usd": None if brecha is None else round(brecha / 100 * monto_usd, 2),
        "avisos": avisos,
    }


def comision_rv(resultado_comisiones: dict) -> dict | None:
    """Del resultado de comisiones_brokers: el broker mas barato para esta
    cuenta en acciones y CEDEARs, con su % de un lado (con IVA y derechos)."""
    for r in resultado_comisiones.get("recomendaciones", []):
        if r["categoria"] == "renta_variable":
            return {"broker": r["broker_sugerido"], "pct": r["pct_sugerido"], "ida_y_vuelta_pct": round(2 * r["pct_sugerido"], 4),
                    "fuente": "comisiones-brokers (tarifario vigente, con IVA y derechos de mercado)"}
    return None
