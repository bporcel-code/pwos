"""
PWOS -- Cobros por especie (ticket "Retorno total de bonos y CEDEARs",
2026-11-30). Se calcula al vuelo (decision del usuario, sin tabla nueva): cada
cobro de cupon, amortizacion o dividendo, atribuido a su especie y a su
contenedor, con de donde sale.

Fuentes, en orden de prioridad (un movimiento se atribuye una sola vez):
  1. `renta.cobros_atribuidos_manual` (configuracion): movimiento_id -> ticker,
     para lo que no se puede decidir solo (dividendos de un broker que llegan sin ticker,
     empates del cronograma).
  2. Cierre de nominal: `renta` con fila en `operaciones_activos` (amortizacion
     100 %, la especie esta en la fila).
  3. `renta.amortizaciones_confirmadas_manual` (ya existia).
  4. Ticker en el texto del broker (clasificadores de renta_dividendos /
     formatos_renta_privados), solo si el ticker existe en `activos`.
  5. Vinculo ya hecho por conciliar_flujos (`flujos_esperados.movimiento_id`).
  6. Cronograma: un `renta` sin ticker del mismo contenedor, dentro de la
     ventana del pago y con monto parecido al teorico, SOLO si es el unico
     candidato de ese pago y ese pago su unico candidato (ADR-013). Si el
     pago mezcla interes y amortizacion, se reparte con la proporcion del
     cronograma (`reparto=True`; el total no cambia).
  7. Teorico: un pago del cronograma con tenencia en el contenedor el dia
     anterior y sin cobro real atribuido en la ventana entra con el monto del
     cronograma, `verificado=False` ("cobro sin verificar"). Para dividendos
     pasados no hay teorico (no hay historia de dividendos por accion): entra
     solo lo real.

No se atribuyen: caucion, interes de saldo y lo que matchee
`renta.textos_sin_especie`. Lo que queda sin especie va en `sin_atribuir`
(o en `a_confirmar` si tiene mas de un candidato), nunca se reparte a ojo.
"""
from collections import defaultdict
from datetime import date, timedelta

import configuracion
import dashboard
import renta_dividendos as rd
from tir_bonos import TIPOS_RENTA_FIJA, cer_rezagado, fecha_carga_cronograma
from valorizacion import parte_propia, pct_de, pct_propiedad_por_cuenta

TIPOS_RV = ("accion", "cedear")
# Ventana (dias antes, dias despues) de la fecha del cronograma: la misma que
# conciliar_flujos para cupon y amortizacion.
VENTANA_DIAS = (4, 10)
TOLERANCIA_MONTO = (0.75, 1.30)  # real / teorico, para atribuir sin ticker


def _cobros_manuales() -> dict[int, str]:
    return {int(k): v for k, v in configuracion.get("renta", "cobros_atribuidos_manual", default={}).items()}


def _textos_sin_especie() -> tuple[str, ...]:
    return tuple(t.lower() for t in configuracion.get("renta", "textos_sin_especie", default=[]))


def _moneda_compatible(teorica: str, real: str) -> bool:
    return (teorica == "USD" and real in ("USD", "USD_CCL")) or teorica == real


def _tipo_cobro(tipo_activo: str, es_amortizacion: bool) -> str:
    if tipo_activo in TIPOS_RV:
        return "dividendo"
    return "amortizacion" if es_amortizacion else "cupon"


def _movimientos_renta(con) -> list[dict]:
    pcts = pct_propiedad_por_cuenta(con)
    filas = con.execute("""
        SELECT m.id, m.fecha, m.monto, m.moneda, m.descripcion, co.nombre, co.id, c.id
        FROM movimientos m
        JOIN cuentas c ON c.id = m.cuenta_destino_id
        JOIN contenedores co ON co.id = c.contenedor_id
        WHERE m.tipo = 'renta' AND m.naturaleza = 'efectivo'
        ORDER BY m.fecha, m.id;
    """).fetchall()
    return [
        {"id": f[0], "fecha": f[1], "monto": parte_propia(f[2], pct_de(pcts, f[7])), "moneda": f[3],
         "descripcion": f[4] or "", "broker": f[5], "contenedor_id": f[6]}
        for f in filas
    ]


def _tenencias_por_contenedor(con) -> dict[tuple[int, int], list[tuple[str, float]]]:
    """(activo_id, contenedor_id) -> [(fecha, cantidad acumulada)] en orden,
    misma regla de signo que vista_posiciones."""
    filas = con.execute("""
        SELECT activo_id, contenedor_id, fecha, cantidad FROM (
            SELECT oa.activo_id, oa.contenedor_id, m.fecha,
                   CASE WHEN m.tipo = 'compra_activo' THEN oa.cantidad ELSE -oa.cantidad END AS cantidad
            FROM operaciones_activos oa JOIN movimientos m ON m.id = oa.movimiento_id
            UNION ALL
            SELECT activo_id, contenedor_id, fecha, cantidad_despues - cantidad_antes
            FROM eventos_corporativos
        ) ORDER BY activo_id, contenedor_id, fecha;
    """).fetchall()
    serie: dict[tuple[int, int], list] = defaultdict(list)
    acumulado: dict[tuple[int, int], float] = defaultdict(float)
    for activo_id, contenedor_id, fecha, cantidad in filas:
        clave = (activo_id, contenedor_id)
        acumulado[clave] += cantidad
        serie[clave].append((fecha, acumulado[clave]))
    return serie


def _cantidad_al(serie: list[tuple[str, float]], fecha: str) -> float:
    """Cantidad al cierre de `fecha` (inclusive)."""
    cantidad = 0.0
    for f, acumulada in serie:
        if f > fecha:
            break
        cantidad = acumulada
    return cantidad


def _pagos_teoricos(con, hoy: date) -> tuple[list[dict], list[dict]]:
    """Pagos del cronograma ya vencidos con tenencia en cada contenedor: una
    fila por (activo, contenedor, fecha) con interes y amortizacion. Los CER
    se llevan del CER de la carga del cronograma al de la fecha del pago."""
    tenencias = _tenencias_por_contenedor(con)
    contenedores_por_activo: dict[int, list[int]] = defaultdict(list)
    for activo_id, contenedor_id in tenencias:
        contenedores_por_activo[activo_id].append(contenedor_id)

    filas = con.execute(f"""
        SELECT c.activo_id, a.ticker, a.tipo, c.fecha_pago, c.tipo_pago, c.monto_por_vn, r.moneda_pago
        FROM cronograma_pagos_bonos c
        JOIN activos a ON a.id = c.activo_id
        JOIN bonos_referencia r ON r.activo_id = c.activo_id
        WHERE c.fecha_pago <= ? AND c.monto_por_vn > 0 AND r.moneda_pago IS NOT NULL
          AND a.tipo IN ({",".join("?" * len(TIPOS_RENTA_FIJA))})
        ORDER BY c.activo_id, c.fecha_pago;
    """, (hoy.isoformat(), *TIPOS_RENTA_FIJA)).fetchall()

    pagos: dict[tuple, dict] = {}
    sin_calcular = []
    cer_carga_cache: dict[int, float | None] = {}
    for activo_id, ticker, tipo, fecha, tipo_pago, monto_vn, moneda_pago in filas:
        if moneda_pago not in ("USD", "ARS", "USD_LINKED"):
            continue
        factor = 1.0
        if tipo == "bono_cer":
            if activo_id not in cer_carga_cache:
                carga = fecha_carga_cronograma(con, activo_id)
                cer_carga_cache[activo_id] = cer_rezagado(con, carga) if carga else None
            cer_pago = cer_rezagado(con, date.fromisoformat(fecha))
            if cer_carga_cache[activo_id] is None or cer_pago is None:
                sin_calcular.append({"ticker": ticker, "fecha": fecha, "motivo": "falta el CER de la carga o del pago"})
                continue
            factor = cer_pago / cer_carga_cache[activo_id]
        dia_anterior = (date.fromisoformat(fecha) - timedelta(days=1)).isoformat()
        for contenedor_id in contenedores_por_activo.get(activo_id, []):
            cantidad = _cantidad_al(tenencias[(activo_id, contenedor_id)], dia_anterior)
            if cantidad <= 1e-6:
                continue
            p = pagos.setdefault((activo_id, contenedor_id, fecha), {
                "activo_id": activo_id, "ticker": ticker, "tipo_activo": tipo,
                "contenedor_id": contenedor_id, "fecha": fecha,
                "moneda": "USD" if moneda_pago == "USD" else "ARS",
                "interes": 0.0, "amortizacion": 0.0,
            })
            p["interes" if tipo_pago == "interes" else "amortizacion"] += monto_vn * cantidad / 100.0 * factor
    return list(pagos.values()), sin_calcular


def cobros_por_especie(con, hoy: date | None = None) -> dict:
    """{"cobros": [...], "a_confirmar": [...], "sin_atribuir": [...],
    "teoricos_sin_calcular": [...]}. Cada cobro: activo_id, ticker,
    contenedor_id, fecha, tipo (cupon/amortizacion/dividendo), monto, moneda,
    movimiento_id (None si es teorico), metodo, verificado, reparto."""
    hoy = hoy or configuracion.hoy()
    activos = {t: (i, tp) for i, t, tp in con.execute("SELECT id, ticker, tipo FROM activos;")}
    ticker_de = {i: t for t, (i, _tp) in activos.items()}
    tipo_de = {i: tp for _t, (i, tp) in activos.items()}
    cierre_nominal = dict(con.execute("""
        SELECT m.id, oa.activo_id FROM movimientos m
        JOIN operaciones_activos oa ON oa.movimiento_id = m.id WHERE m.tipo = 'renta';
    """).fetchall())
    vinculo_flujo = {
        mid: (aid, tf) for mid, aid, tf in con.execute("""
            SELECT movimiento_id, activo_id, tipo_flujo FROM flujos_esperados
            WHERE movimiento_id IS NOT NULL AND activo_id IS NOT NULL
              AND tipo_flujo IN ('cupon', 'amortizacion', 'dividendo');
        """)
    }
    manuales = _cobros_manuales()
    amort_manual = dashboard.AMORTIZACIONES_CONFIRMADAS_MANUAL
    sin_especie = _textos_sin_especie()

    cobros: list[dict] = []
    pendientes: list[dict] = []  # sin especie todavia: candidatos del cronograma

    def agregar(mov, activo_id, tipo, metodo, monto=None, reparto=False):
        cobros.append({
            "activo_id": activo_id, "ticker": ticker_de[activo_id], "contenedor_id": mov["contenedor_id"],
            "fecha": mov["fecha"], "tipo": tipo, "monto": mov["monto"] if monto is None else monto,
            "moneda": mov["moneda"], "movimiento_id": mov["id"], "metodo": metodo,
            "verificado": True, "reparto": reparto,
        })

    for mov in _movimientos_renta(con):
        texto = mov["descripcion"].lower()
        if rd._es_caucion(mov["broker"], texto):
            continue
        mid = mov["id"]
        if mid in manuales:
            entrada = activos.get(manuales[mid])
            if entrada is None:
                pendientes.append({**mov, "motivo": f"ticker manual {manuales[mid]!r} no existe en activos"})
                continue
            agregar(mov, entrada[0], _tipo_cobro(entrada[1], mid in amort_manual), "manual")
            continue
        if mid in cierre_nominal:
            aid = cierre_nominal[mid]
            agregar(mov, aid, _tipo_cobro(tipo_de[aid], True), "cierre_nominal")
            continue
        if mid in amort_manual and amort_manual[mid] in activos:
            aid = activos[amort_manual[mid]][0]
            agregar(mov, aid, "amortizacion", "amortizacion_manual")
            continue
        clasificador = rd._clasificador(mov["broker"])
        categoria, ticker = clasificador(mov["descripcion"], mid) if clasificador else ("sin_clasificador", None)
        if ticker in activos:
            aid, tipo_activo = activos[ticker]
            es_amort = categoria == "amortizacion" or rd._es_amortizacion_textual(mov["broker"], ticker, mov["descripcion"])
            agregar(mov, aid, _tipo_cobro(tipo_activo, es_amort), "texto")
            continue
        if mid in vinculo_flujo:
            aid, tipo_flujo = vinculo_flujo[mid]
            agregar(mov, aid, tipo_flujo, "conciliacion")
            continue
        # Despues del vinculo de conciliar_flujos: un broker usa el mismo texto
        # para el interes del saldo y para dividendos de CEDEARs.
        if any(t in texto for t in sin_especie):
            continue
        if categoria == "sin_clasificador":
            continue  # bancos y billeteras: interes, alquileres; no son de una especie
        pendientes.append({**mov, "categoria": categoria, "ticker_texto": ticker})

    # --- cronograma: cubrir con lo real, atribuir sin ticker, o teorico ---
    pagos, sin_calcular = _pagos_teoricos(con, hoy)
    reales_por_clave: dict[tuple[int, int], list[str]] = defaultdict(list)
    for c in cobros:
        reales_por_clave[(c["activo_id"], c["contenedor_id"])].append(c["fecha"])

    def en_ventana(fecha_real: str, fecha_pago: str) -> bool:
        d = (date.fromisoformat(fecha_real) - date.fromisoformat(fecha_pago)).days
        return -VENTANA_DIAS[0] <= d <= VENTANA_DIAS[1]

    descubiertos = []
    for p in pagos:
        if any(en_ventana(f, p["fecha"]) for f in reales_por_clave[(p["activo_id"], p["contenedor_id"])]):
            continue  # el pago ya tiene un cobro real atribuido
        descubiertos.append(p)

    candidatos_de_pago: dict[int, list[int]] = defaultdict(list)
    candidatos_de_mov: dict[int, list[int]] = defaultdict(list)
    for i, p in enumerate(descubiertos):
        total = p["interes"] + p["amortizacion"]
        for j, mov in enumerate(pendientes):
            if mov.get("motivo") or mov["contenedor_id"] != p["contenedor_id"]:
                continue
            if mov.get("categoria") == "dividendo_sin_atribuir":
                continue
            if not _moneda_compatible(p["moneda"], mov["moneda"]) or not en_ventana(mov["fecha"], p["fecha"]):
                continue
            if total > 0 and TOLERANCIA_MONTO[0] <= mov["monto"] / total <= TOLERANCIA_MONTO[1]:
                candidatos_de_pago[i].append(j)
                candidatos_de_mov[j].append(i)

    usados: set[int] = set()
    for i, p in enumerate(descubiertos):
        cands = candidatos_de_pago.get(i, [])
        if len(cands) == 1 and len(candidatos_de_mov[cands[0]]) == 1:
            j = cands[0]
            mov = pendientes[j]
            usados.add(j)
            total = p["interes"] + p["amortizacion"]
            partes = [(t, p[k]) for t, k in (("cupon", "interes"), ("amortizacion", "amortizacion")) if p[k] > 0]
            for tipo, parte in partes:
                agregar(mov, p["activo_id"], tipo, "cronograma_monto",
                        monto=mov["monto"] * parte / total, reparto=len(partes) > 1)
            continue
        # Sin cobro real: entra el teorico, sin verificar.
        for tipo, clave in (("cupon", "interes"), ("amortizacion", "amortizacion")):
            if p[clave] > 0:
                cobros.append({
                    "activo_id": p["activo_id"], "ticker": p["ticker"], "contenedor_id": p["contenedor_id"],
                    "fecha": p["fecha"], "tipo": tipo, "monto": p[clave], "moneda": p["moneda"],
                    "movimiento_id": None, "metodo": "teorico_cronograma", "verificado": False, "reparto": False,
                })

    contenedor_nombre = dict(con.execute("SELECT id, nombre FROM contenedores;").fetchall())
    a_confirmar, sin_atribuir = [], []
    for j, mov in enumerate(pendientes):
        if j in usados:
            continue
        fila = {"movimiento_id": mov["id"], "contenedor": contenedor_nombre.get(mov["contenedor_id"]),
                "fecha": mov["fecha"], "monto": round(mov["monto"], 2), "moneda": mov["moneda"],
                "descripcion": mov["descripcion"]}
        if mov.get("motivo"):
            sin_atribuir.append({**fila, "motivo": mov["motivo"]})
        elif candidatos_de_mov.get(j):
            fila["candidatos"] = sorted({descubiertos[i]["ticker"] for i in candidatos_de_mov[j]})
            a_confirmar.append(fila)
        else:
            sin_atribuir.append(fila)

    cobros.sort(key=lambda c: (c["ticker"], c["fecha"], c["contenedor_id"]))
    return {"cobros": cobros, "a_confirmar": a_confirmar, "sin_atribuir": sin_atribuir,
            "teoricos_sin_calcular": sin_calcular}
