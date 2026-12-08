"""
PWOS -- Retorno total por posicion (ticket "Retorno total de bonos y CEDEARs",
2026-11-30). Al vuelo, sobre los cobros de cobros_especie.py.

Decisiones del usuario (2026-11-30):
  - Periodo = CICLO VIGENTE del ticker: desde la ultima vez que la tenencia
    total (todos los brokers) estuvo en 0. Las ventas parciales del ciclo
    entran como flujos (lo cobrado por la venta).
  - Dolar: el de la convencion de cada activo (ADR-001): CCL para CEDEARs,
    MEP para el resto. Cada compra, venta y cobro en pesos al dolar de SU
    fecha (mismo criterio que el panel de Ganancia); el valor de hoy al de hoy.

Formulas (en USD, ciclo vigente):
  retorno_precio_pct = (valor hoy + ventas - invertido) / invertido
  retorno_total_pct  = (valor hoy + ventas + cobros - invertido) / invertido
  tir_tenencia_pct   = XIRR de compras (-), ventas (+), cobros (+) y valor hoy (+)

Casos especiales, sin inventar numeros:
  - Bono recibido por canje (`bonos.costo_origen_canje`): el ciclo es la
    cadena entera (compras del bono de origen + cobros de todos los bonos de
    la cadena); las transferencias de titulos del canje no son flujo.
  - Dividendo en especie confirmado (`renta.dividendos_en_especie_confirmados`):
    entra a costo 0 (su valor ya esta en el valor de hoy).
  - Otra compra en especie, o un dolar historico faltante: la posicion queda
    `verificable=False` con el motivo, sin porcentajes.
  - TIR con menos de DIAS_MINIMOS_TIR de ciclo: None (anualizar unas semanas
    da numeros sin sentido: 3 meses de +17 % salen como 92 % anual).
  - Pago teorico en la fecha de vencimiento o despues, con la posicion todavia
    abierta (la ronda no la cerro): no se suma; el valor de hoy al ultimo
    precio ya lo representa (nota en `notas_retorno`).
  - Cobros teoricos (`verificado=False` en cobros_especie) se suman, pero se
    informan aparte en `cobros_sin_verificar_usd` / `cobros_sin_verificar`.
"""
from collections import defaultdict
from datetime import date

import configuracion
import cobros_especie
from dashboard import DIVIDENDOS_EN_ESPECIE_CONFIRMADOS, precio_fx_historico
from tir_bonos import COSTO_ORIGEN_CANJE, TIPOS_RENTA_FIJA, xirr
from valorizacion import TIPOS_CCL, convertir_a_usd, precio_actual, valor_posicion_nativo

TIPOS_CON_RETORNO = (*TIPOS_RENTA_FIJA, "accion", "cedear")
DIAS_MINIMOS_TIR = 90
# Lo que se suma a cada fila de /api/rotacion-bonos y /api/tenencias-rv.
CAMPOS_API = (
    "fecha_inicio_ciclo", "invertido_ciclo_usd", "ventas_ciclo_usd", "cobros_acumulados_usd",
    "cobros_cupon_usd", "cobros_amortizacion_usd", "cobros_dividendo_usd",
    "cobros_sin_verificar_usd", "cobros_sin_verificar", "retorno_precio_pct", "retorno_total_pct",
    "tir_tenencia_pct", "motivo_tir", "notas_retorno", "canje_origen",
)


def campos_api(fila: dict | None) -> dict:
    """Campos de retorno total para sumar a una fila de la API (todos en None
    si el ticker no tiene calculo). `retorno_verificable` / `motivo_retorno`
    con nombre propio para no pisar el `verificable` de cada endpoint."""
    fila = fila or {"verificable": False, "motivo_retorno": "sin calculo de retorno total"}
    salida = {k: fila.get(k) for k in CAMPOS_API}
    salida["retorno_verificable"] = fila.get("verificable", False)
    salida["motivo_retorno"] = fila.get("motivo_retorno")
    return salida


def _a_usd(con, monto: float, moneda: str, fecha: str, tipo_activo: str, hoy: date,
           mep: float, ccl: float) -> float | None:
    if moneda in ("USD", "USD_CCL"):
        return monto
    if moneda != "ARS":
        return None
    moneda_fx = "USD_CCL" if tipo_activo in TIPOS_CCL else "USD_MEP"
    fx = precio_fx_historico(con, moneda_fx, fecha)
    if fx is None and fecha == hoy.isoformat():
        fx = ccl if moneda_fx == "USD_CCL" else mep  # el cierre de hoy todavia no esta guardado
    return monto / fx if fx else None


def _operaciones(con, activo_ids: list[int]) -> list[tuple]:
    """(fecha, tipo_mov, naturaleza, cantidad con signo, monto, moneda, activo_id), en orden;
    los splits antes que las operaciones del mismo dia."""
    marcas = ",".join("?" * len(activo_ids))
    return con.execute(f"""
        SELECT fecha, tipo_mov, naturaleza, cantidad, monto, moneda, activo_id FROM (
            SELECT m.fecha, m.tipo AS tipo_mov, m.naturaleza,
                   CASE WHEN m.tipo = 'compra_activo' THEN oa.cantidad ELSE -oa.cantidad END AS cantidad,
                   m.monto, m.moneda, oa.activo_id, 1 AS orden, m.id AS id
            FROM operaciones_activos oa JOIN movimientos m ON m.id = oa.movimiento_id
            WHERE oa.activo_id IN ({marcas})
            UNION ALL
            SELECT fecha, 'evento_corporativo', 'en_especie', cantidad_despues - cantidad_antes,
                   0, NULL, activo_id, 0, id
            FROM eventos_corporativos WHERE activo_id IN ({marcas})
        ) ORDER BY fecha, orden, id;
    """, (*activo_ids, *activo_ids)).fetchall()


def _inicio_ciclo(ops: list[tuple], activo_id: int) -> int:
    """Indice de la primera operacion del ciclo vigente del activo."""
    cantidad, inicio = 0.0, 0
    for i, op in enumerate(ops):
        if op[6] != activo_id:
            continue
        cantidad += op[3]
        if cantidad <= 1e-6:
            inicio = i + 1
    return inicio


def retorno_por_ticker(con, mep: float, ccl: float, hoy: date | None = None,
                       cobros: dict | None = None) -> dict[str, dict]:
    """ticker -> metricas de retorno total, para cada posicion abierta de renta
    fija o variable. `cobros` = resultado de cobros_especie.cobros_por_especie
    (se calcula si no viene)."""
    hoy = hoy or configuracion.hoy()
    cobros = cobros if cobros is not None else cobros_especie.cobros_por_especie(con, hoy)
    cobros_por_activo: dict[int, list[dict]] = defaultdict(list)
    for c in cobros["cobros"]:
        cobros_por_activo[c["activo_id"]].append(c)
    id_de = dict(con.execute("SELECT ticker, id FROM activos;").fetchall())

    abiertas = con.execute(f"""
        SELECT a.id, a.ticker, a.tipo, SUM(vp.cantidad)
        FROM vista_posiciones vp JOIN activos a ON a.id = vp.activo_id
        WHERE a.tipo IN ({",".join("?" * len(TIPOS_CON_RETORNO))})
        GROUP BY a.id HAVING SUM(vp.cantidad) > 1e-6;
    """, TIPOS_CON_RETORNO).fetchall()

    resultado = {}
    for activo_id, ticker, tipo, cantidad in abiertas:
        origenes = [id_de[t] for t in COSTO_ORIGEN_CANJE.get(ticker, ()) if t in id_de]
        familia = [activo_id, *origenes]
        ops = _operaciones(con, familia)
        if origenes:
            ciclo = ops  # cadena de canje entera
        else:
            ciclo = ops[_inicio_ciclo(ops, activo_id):]
        fila: dict = {"ticker": ticker, "verificable": True, "motivo_retorno": None,
                      "fecha_inicio_ciclo": ciclo[0][0] if ciclo else None,
                      "canje_origen": COSTO_ORIGEN_CANJE.get(ticker) and list(COSTO_ORIGEN_CANJE[ticker])}
        if not ciclo:
            fila.update(verificable=False, motivo_retorno="sin operaciones en el ciclo vigente")
            resultado[ticker] = fila
            continue
        inicio = ciclo[0][0]

        flujos: list[tuple[date, float]] = []
        invertido = ventas = 0.0
        notas = []

        def no_verificable(motivo):
            if fila["verificable"]:
                fila.update(verificable=False, motivo_retorno=motivo)

        for fecha, tipo_mov, naturaleza, _cant, monto, moneda, aid in ciclo:
            if tipo_mov == "compra_activo":
                if naturaleza == "en_especie":
                    if origenes:
                        continue  # titulo recibido por el canje: no es plata nueva
                    if ticker in DIVIDENDOS_EN_ESPECIE_CONFIRMADOS:
                        notas.append(f"dividendo en especie del {fecha} a costo 0")
                        continue
                    no_verificable(f"compra en especie del {fecha} (canje/ajuste) sin costo real")
                    continue
                usd = _a_usd(con, monto, moneda, fecha, tipo, hoy, mep, ccl)
                if usd is None:
                    no_verificable(f"sin dolar historico para la compra del {fecha}")
                    continue
                invertido += usd
                flujos.append((date.fromisoformat(fecha), -usd))
            elif tipo_mov == "venta_activo" and naturaleza == "efectivo":
                usd = _a_usd(con, monto, moneda, fecha, tipo, hoy, mep, ccl)
                if usd is None:
                    no_verificable(f"sin dolar historico para la venta del {fecha}")
                    continue
                ventas += usd
                flujos.append((date.fromisoformat(fecha), usd))
            # renta (cierre de nominal: la plata esta en los cobros), transferencias
            # de titulos y splits no son flujo.

        cobrado = defaultdict(float)
        sin_verificar = 0.0
        vencimiento = con.execute(
            "SELECT MAX(fecha_pago) FROM cronograma_pagos_bonos WHERE activo_id = ?;", (activo_id,)
        ).fetchone()[0]
        for aid in familia:
            for c in cobros_por_activo.get(aid, []):
                if not (inicio <= c["fecha"] <= hoy.isoformat()):
                    continue
                if not c["verificado"] and aid == activo_id and vencimiento and c["fecha"] >= vencimiento:
                    # Vencido y la ronda todavia no cerro la posicion: el valor de
                    # hoy (ultimo precio) ya representa ese pago; sumarlo seria doble.
                    if "vencido" not in " ".join(notas):
                        notas.append(f"vencido el {vencimiento}, pendiente de la ronda: se valua al ultimo precio")
                    continue
                usd = _a_usd(con, c["monto"], c["moneda"], c["fecha"], tipo, hoy, mep, ccl)
                if usd is None:
                    no_verificable(f"sin dolar historico para el cobro del {c['fecha']}")
                    continue
                cobrado[c["tipo"]] += usd
                if not c["verificado"]:
                    sin_verificar += usd
                flujos.append((date.fromisoformat(c["fecha"]), usd))
        cobros_total = sum(cobrado.values())

        precio = precio_actual(con, activo_id)
        valor = None
        if precio is not None:
            valor = convertir_a_usd(tipo, valor_posicion_nativo(tipo, cantidad, precio[0]), precio[1], mep, ccl)
        else:
            no_verificable("sin precio de mercado")

        fila.update({
            "invertido_ciclo_usd": round(invertido, 2),
            "ventas_ciclo_usd": round(ventas, 2),
            "valor_hoy_usd": round(valor, 2) if valor is not None else None,
            "cobros_acumulados_usd": round(cobros_total, 2),
            "cobros_cupon_usd": round(cobrado["cupon"], 2),
            "cobros_amortizacion_usd": round(cobrado["amortizacion"], 2),
            "cobros_dividendo_usd": round(cobrado["dividendo"], 2),
            "cobros_sin_verificar_usd": round(sin_verificar, 2),
            "cobros_sin_verificar": sin_verificar > 0.005,
            "retorno_precio_pct": None, "retorno_total_pct": None, "tir_tenencia_pct": None,
            "notas_retorno": notas,
        })
        if fila["verificable"] and invertido <= 1e-9:
            no_verificable("sin costo en el ciclo vigente")
        if fila["verificable"]:
            fila["retorno_precio_pct"] = round((valor + ventas - invertido) / invertido * 100, 2)
            fila["retorno_total_pct"] = round((valor + ventas + cobros_total - invertido) / invertido * 100, 2)
            if (hoy - date.fromisoformat(inicio)).days < DIAS_MINIMOS_TIR:
                fila["motivo_tir"] = f"ciclo de menos de {DIAS_MINIMOS_TIR} dias"
            else:
                tir = xirr(flujos + [(hoy, valor)])
                fila["tir_tenencia_pct"] = round(tir * 100, 2) if tir is not None else None
                if tir is None:
                    fila["motivo_tir"] = "la TIR no converge"
        resultado[ticker] = fila
    return resultado
