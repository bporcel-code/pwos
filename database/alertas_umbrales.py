"""
PWOS -- Epica 12 Parte 2 (2026-09-13): chequeo
automatico de los umbrales estructurados (`tesis_umbrales`, Parte 1)
contra el valor MAS RECIENTE de cada indicador, en cada carga del
dashboard -- sin notificacion push, alcanza con marcar la tesis la
proxima vez que el usuario abra PWOS.

Fuente del "valor actual" por indicador (Epica 21, 2026-09-29): la
ultima observacion de su serie en `macro_historico`, o al vuelo para los
derivados (ccl_mep_brecha_pct, desde `precios`) -- ver
indicadores_macro.valores_actuales. Antes era un mapeo a mano
(`_CLAVE_BENCHMARKS`) hacia `benchmarks_macro` + 2 casos especiales; con
el catalogo, cualquier indicador nuevo se chequea sin tocar este modulo,
con la misma regla que el umbral escrito sobre la tarjeta del indicador
(indicadores_macro.cumple).

Si un indicador no tiene dato disponible (serie vacia, o sin precios de
FX ese dia), el umbral queda con `valor_actual=None` y `cruzado=False` --
nunca se asume "cruzado" sin dato real.

Dato vencido (v2.51, ver indicadores_macro.vencimiento): la fila sale con
`dato_vencido=True`, `cruzado=None` (un dato viejo ni dispara ni apaga la
alerta, el badge de la tesis no lo cuenta) y lo que diria el dato viejo en
`cruzado_dato_vencido`.

Estado de la tarjeta (v2.57): cada fila trae ademas `estado_indicador`, el color
de la tarjeta de su indicador (indicadores_macro.estado_indicador, la misma
funcion que el semaforo y el grafico) y `objetivo_cumplido`. `cruzado` sigue
siendo el umbral PROPIO de la tesis, que puede ser distinto del de la tarjeta.

Indicadores de cartera (2026-12-08, alarmas_cartera.py): `cartera_*`, valor
calculado al vuelo sobre la cartera (solo si hay algun umbral que los use),
sin vencimiento ni color de tarjeta; traen `detalle` (texto con el desglose)
y `nombre`/`unidad` del catalogo de cartera.
"""
import alarmas_cartera
from indicadores_macro import cumple as _cumple
from indicadores_macro import estados_de as _estados_de
from indicadores_macro import valores_actuales as _valores_actuales
from indicadores_macro import vencimientos as _vencimientos


def chequear_umbrales(con, tesis_tabla: str | None = None, tesis_id: int | None = None, hoy=None) -> list[dict]:
    """Devuelve la evaluacion de CADA umbral (no solo los cruzados) --
    el front decide que hacer con `cruzado`. `tesis_tabla` opcional
    filtra a una sola bitacora (asi cada una de las 3 solo trae lo
    suyo). `tesis_id` opcional acota a UNA tesis puntual -- el uso real
    es la tarjeta de esa tesis pidiendo el detalle de sus propios
    umbrales (mismo request sirve para el badge Y para el desglose,
    reemplaza al GET crudo de tesis_umbrales para fines de display)."""
    valores_actuales = _valores_actuales(con)
    vencimientos = _vencimientos(con, hoy, valores_actuales)

    condiciones, params = [], []
    if tesis_tabla:
        condiciones.append("tesis_tabla = ?")
        params.append(tesis_tabla)
    if tesis_id is not None:
        condiciones.append("tesis_id = ?")
        params.append(tesis_id)
    where = f"WHERE {' AND '.join(condiciones)}" if condiciones else ""

    filas = con.execute(
        f"""
        SELECT id, tesis_tabla, tesis_id, indicador, operador, valor, accion
        FROM tesis_umbrales
        {where}
        ORDER BY id;
        """,
        params,
    ).fetchall()

    de_cartera = {f[3] for f in filas if alarmas_cartera.es_indicador_cartera(f[3])}
    valores_cartera = alarmas_cartera.valores_actuales(con, hoy, de_cartera) if de_cartera else {}
    estados = _estados_de(con, [f[3] for f in filas if f[3] not in de_cartera], hoy)
    resultado = []
    for umbral_id, tt, tesis_id, indicador, operador, valor_umbral, accion in filas:
        if indicador in de_cartera:
            info = alarmas_cartera.INDICADORES[indicador]
            actual = valores_cartera.get(indicador)
            valor_actual = actual["valor"] if actual else None
            resultado.append({
                "umbral_id": umbral_id, "tesis_tabla": tt, "tesis_id": tesis_id, "indicador": indicador,
                "operador": operador, "valor_umbral": valor_umbral, "valor_actual": valor_actual,
                "fecha_valor_actual": actual["fecha"] if actual else None,
                "cruzado": (_cumple(operador, valor_actual, valor_umbral, inclusivo=info["inclusivo"])
                            if valor_actual is not None else False),
                "dato_vencido": False, "dias_sin_dato": None, "max_dias_sin_dato": None,
                "cruzado_dato_vencido": None, "accion": accion,
                "estado_indicador": "gris", "objetivo_cumplido": False,
                "de_cartera": True, "nombre": info["nombre"], "unidad": info["unidad"],
                "inclusivo": info["inclusivo"], "detalle": actual["detalle"] if actual else None,
            })
            continue
        actual = valores_actuales.get(indicador)
        valor_actual = actual["valor"] if actual else None
        fecha_valor_actual = actual["fecha"] if actual else None
        cruzado = _cumple(operador, valor_actual, valor_umbral) if valor_actual is not None else False
        venc = vencimientos.get(indicador) or {}
        vencido = bool(venc.get("dato_vencido"))
        resultado.append({
            "umbral_id": umbral_id,
            "tesis_tabla": tt,
            "tesis_id": tesis_id,
            "indicador": indicador,
            "operador": operador,
            "valor_umbral": valor_umbral,
            "valor_actual": valor_actual,
            "fecha_valor_actual": fecha_valor_actual,
            "cruzado": None if vencido else cruzado,
            "dato_vencido": vencido,
            "dias_sin_dato": venc.get("dias_sin_dato"),
            "max_dias_sin_dato": venc.get("max_dias_sin_dato"),
            "cruzado_dato_vencido": cruzado if vencido else None,
            "accion": accion,
            "estado_indicador": (estados.get(indicador) or {}).get("color", "gris"),
            "objetivo_cumplido": (estados.get(indicador) or {}).get("objetivo_cumplido", False),
        })
    return resultado
