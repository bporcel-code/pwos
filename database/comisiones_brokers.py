"""
PWOS -- comisiones por broker: comparacion, recomendacion, auditoria y lo
pagado (ticket "Comisiones por broker", etapa 4). Solo lee: sale de
`aranceles_broker` (tarifarios), `costos_operacion` (lo cobrado) y
`auditoria_comisiones.auditar`. Lo usa GET /api/comisiones-brokers.

Cuatro vistas:
  (a) recomendacion por categoria: el broker mas barato para el tamanio de
      operacion habitual (mediana del bruto en USD de las compras/ventas de los
      ultimos 12 meses) con la tarifa que paga ESTA cuenta (con asesor: lo
      acordado si hay, si no la general) y el ahorro anual con el volumen real:
      volumen de cada broker usado x (su % - el % del mas barato). Solo se
      recomienda cambiar si el ahorro supera `comisiones.
      ahorro_minimo_para_cambiar_usd` (default 20); si no, "da igual".
  (b) matriz broker x categoria: costo de ida y vuelta (compra + venta) para
      un tamanio (USD 200 / 1.000 / 5.000) con la tarifa vigente hoy:
      arancel (+ IVA en renta variable) + derechos de mercado (+ IVA en renta
      variable). Letras con TNA: a PLAZO_LETRAS_DIAS dias. Se muestra tambien la
      tarifa sin asesor (general) de cada broker.
  (c) auditoria: resumen por broker y operaciones (auditoria_comisiones).
  (d) lo pagado: costo total en USD por broker (al MEP de cada dia), cantidad
      de operaciones y periodo, total y ultimos 12 meses.
"""
from datetime import date, timedelta
from statistics import median

import configuracion
from auditoria_comisiones import CATEGORIA_POR_TIPO, auditar, _aranceles, _vigente
from dashboard import precio_fx_historico

CATEGORIAS = ("renta_variable", "titulo_publico", "on", "letra")
NOMBRE_CATEGORIA = {"renta_variable": "Acciones y CEDEARs", "titulo_publico": "Bonos", "on": "ONs", "letra": "Letras"}
TAMANIOS_USD = (200, 1000, 5000)
PLAZO_LETRAS_DIAS = 90
IVA = 0.21


def _cfg():
    return configuracion.get("comisiones", default={}) or {}


def _pct_tarifa(fila):
    """% de una fila de tarifa para la matriz (TNA a PLAZO_LETRAS_DIAS); None si solo publica un tope."""
    if fila is None:
        return None
    if fila["pct"] is not None:
        return fila["pct"]
    if fila["tna"] is not None:
        return fila["tna"] * PLAZO_LETRAS_DIAS / 365
    return None


def _costo_un_lado(tarifas, broker, cat, perfil_cuenta, hoy):
    """% de una compra (o una venta) sobre el bruto, con IVA y derechos; y el detalle."""
    general = _vigente(tarifas, broker, "comision", "general", cat, "ARS", "secundario", hoy)
    acordado = _vigente(tarifas, broker, "comision", "acordado", cat, "ARS", "secundario", hoy) if perfil_cuenta else None
    ref = acordado or general
    arancel = _pct_tarifa(ref)
    if arancel is None:
        return None
    dm = _vigente(tarifas, "BYMA", "derecho_mercado", "mercado", cat, "ARS", "secundario", hoy)
    dm_pct = (dm or {}).get("pct") or 0.0
    iva_ar = IVA if ref["iva"] else 0.0
    iva_dm = IVA if (dm or {}).get("iva") else 0.0
    total = arancel * (1 + iva_ar) + dm_pct * (1 + iva_dm)
    gen = _pct_tarifa(general)
    total_general = None if gen is None else gen * (1 + (IVA if general["iva"] else 0.0)) + dm_pct * (1 + iva_dm)
    return {"pct": round(total, 4), "arancel_pct": round(arancel, 4), "iva_arancel": bool(ref["iva"]),
            "derechos_pct": dm_pct, "perfil": "acordado" if acordado else "general",
            "pct_sin_asesor": None if total_general is None else round(total_general, 4),
            "tna": ref.get("tna"), "fuente": ref.get("fuente_archivo")}


def _ops_12m(con, hoy):
    desde = (date.fromisoformat(hoy) - timedelta(days=365)).isoformat()
    filas = con.execute(
        "SELECT c.nombre, m.fecha, a.ticker, a.tipo, co.moneda, co.monto_bruto, co.costo_total FROM costos_operacion co "
        "JOIN operaciones_activos o ON o.id = co.operacion_id JOIN movimientos m ON m.id = o.movimiento_id "
        "JOIN activos a ON a.id = o.activo_id JOIN contenedores c ON c.id = o.contenedor_id "
        "WHERE co.operacion = 'secundario' AND co.monto_bruto IS NOT NULL AND m.fecha > ?", (desde,)).fetchall()
    override = _cfg().get("categoria_por_ticker", {})
    out = []
    for broker, fecha, ticker, tipo, moneda, bruto, costo in filas:
        mep = precio_fx_historico(con, "USD_MEP", fecha)
        if moneda == "ARS" and not mep:
            continue
        a_usd = (lambda x: x / mep) if moneda == "ARS" else (lambda x: x)
        out.append({"broker": broker, "categoria": override.get(ticker) or CATEGORIA_POR_TIPO.get(tipo),
                    "bruto_usd": a_usd(bruto), "costo_usd": a_usd(costo)})
    return out


def comisiones_brokers(con, tamanio_usd: float = 1000, hoy: str | None = None) -> dict:
    hoy = hoy or configuracion.hoy().isoformat()
    cfg = _cfg()
    asesor = set(cfg.get("con_asesor", []))
    minimo_cambio = float(cfg.get("ahorro_minimo_para_cambiar_usd", 20))
    tarifas = _aranceles(con)
    brokers = sorted({t["entidad"] for t in tarifas if t["concepto"] == "comision"})

    # (b) matriz
    costos = {(b, c): _costo_un_lado(tarifas, b, c, b in asesor, hoy) for b in brokers for c in CATEGORIAS}
    matriz = []
    for b in brokers:
        fila = {"broker": b, "con_asesor": b in asesor, "categorias": {}}
        for c in CATEGORIAS:
            x = costos[(b, c)]
            fila["categorias"][c] = None if x is None else {
                **x, "ida_y_vuelta_pct": round(2 * x["pct"], 4), "ida_y_vuelta_usd": round(2 * x["pct"] / 100 * tamanio_usd, 2),
                "ida_y_vuelta_sin_asesor_usd": None if x["pct_sin_asesor"] is None else round(2 * x["pct_sin_asesor"] / 100 * tamanio_usd, 2)}
        matriz.append(fila)

    # (a) recomendacion
    ops = _ops_12m(con, hoy)
    recomendaciones = []
    for c in CATEGORIAS:
        de_cat = [o for o in ops if o["categoria"] == c]
        opciones = {b: costos[(b, c)] for b in brokers if costos[(b, c)] is not None}
        if not opciones:
            continue
        habitual = round(median(o["bruto_usd"] for o in de_cat), 2) if de_cat else None
        mejor = min(opciones, key=lambda b: opciones[b]["pct"])
        volumen = {}
        for o in de_cat:
            volumen[o["broker"]] = volumen.get(o["broker"], 0.0) + o["bruto_usd"]
        ahorro = sum(v * (opciones[b]["pct"] - opciones[mejor]["pct"]) / 100 for b, v in volumen.items() if b in opciones)
        cambiar = ahorro > minimo_cambio
        recomendaciones.append({
            "categoria": c, "nombre": NOMBRE_CATEGORIA[c], "operaciones_12m": len(de_cat), "tamanio_habitual_usd": habitual,
            "volumen_12m_usd": {b: round(v, 2) for b, v in sorted(volumen.items())},
            "broker_sugerido": mejor, "pct_sugerido": opciones[mejor]["pct"],
            "ida_y_vuelta_habitual_usd": None if habitual is None else round(2 * opciones[mejor]["pct"] / 100 * habitual, 2),
            "ahorro_anual_usd": round(ahorro, 2), "recomienda_cambiar": cambiar,
            "accion": (f"Operá {NOMBRE_CATEGORIA[c].lower()} en {mejor}: te ahorra USD {ahorro:,.2f} por año con tu volumen"
                       if cambiar else
                       ("Sin operaciones en los últimos 12 meses" if not de_cat else
                        f"Da igual, elegí por comodidad (ahorro posible USD {ahorro:,.2f}/año, menos de USD {minimo_cambio:g})")),
        })

    # (c) auditoria y (d) lo pagado
    aud = auditar(con)
    pagado = {}
    for r in con.execute(
            "SELECT c.nombre, m.fecha, co.moneda, co.costo_total FROM costos_operacion co JOIN operaciones_activos o ON "
            "o.id = co.operacion_id JOIN movimientos m ON m.id = o.movimiento_id JOIN contenedores c ON c.id = o.contenedor_id"):
        broker, fecha, moneda, costo = r
        mep = precio_fx_historico(con, "USD_MEP", fecha)
        usd = costo if moneda != "ARS" else (costo / mep if mep else None)
        p = pagado.setdefault(broker, {"operaciones": 0, "costo_usd": 0.0, "desde": fecha, "hasta": fecha,
                                       "operaciones_12m": 0, "costo_12m_usd": 0.0, "sin_mep": 0})
        p["operaciones"] += 1
        p["desde"], p["hasta"] = min(p["desde"], fecha), max(p["hasta"], fecha)
        if usd is None:
            p["sin_mep"] += 1
            continue
        p["costo_usd"] += usd
        if fecha > (date.fromisoformat(hoy) - timedelta(days=365)).isoformat():
            p["operaciones_12m"] += 1
            p["costo_12m_usd"] += usd
    for p in pagado.values():
        p["costo_usd"], p["costo_12m_usd"] = round(p["costo_usd"], 2), round(p["costo_12m_usd"], 2)

    return {
        "hoy": hoy, "tamanio_usd": tamanio_usd, "tamanios_usd": list(TAMANIOS_USD), "plazo_letras_dias": PLAZO_LETRAS_DIAS,
        "ahorro_minimo_para_cambiar_usd": minimo_cambio,
        "recomendaciones": recomendaciones, "matriz": matriz,
        "auditoria": {"resumen": aud["resumen"], "avisos": aud["avisos"],
                      "operaciones": [{k: v for k, v in o.items() if k != "fuente_cobro"} | {"fuente_cobro": o.get("fuente_cobro")}
                                      for o in aud["operaciones"]]},
        "pagado": dict(sorted(pagado.items())),
    }
