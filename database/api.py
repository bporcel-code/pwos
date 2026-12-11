"""
PWOS -- Backend FastAPI del dashboard web (Tarea 8.4).

Elegido FastAPI + HTML/JS sobre Streamlit a proposito: el usuario esta
aprendiendo herramientas con mira a busqueda laboral, y el patron
API + cliente web es el mas reconocido en el mercado.

Mayormente solo lectura: ningun endpoint del dashboard en si inserta ni
modifica pwos.db. UNICA excepcion deliberada: POST /api/refrescar-bonos-rava
(Epica 9, Tarea 9.3) SI escribe -- ver su docstring para el porque.
Reusa valorizar_saldos_cuenta / valorizar_posiciones / obtener_precio_fx
de dashboard.py (que a su vez usa valorizacion.py) -- no reimplementa
el calculo de patrimonio en un tercer lugar.

Uso:
    uvicorn api:app --host 0.0.0.0 --port 8000

--host 0.0.0.0 escucha en todas las interfaces de red, incluida la IP
de Tailscale de esta PC -- sin esto, el celular no puede acceder aunque
Tailscale este bien configurado (ver glosario.md, "localhost").

SEGURIDAD: los datos son patrimonio financiero real. Este servidor esta
pensado para correr SOLO dentro de la red privada de Tailscale -- nunca
exponerlo a internet publico (port forwarding, servicios como ngrok,
etc.). Sin autenticacion por decision explicita (fuera de alcance de
la primera version): la proteccion hoy es enteramente perimetral
(Tailscale), no de la aplicacion.
"""
import json
import alarmas_cartera
import ingreso_metas
import re
import subprocess
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import configuracion
import valorizacion

# ADR-033 (2026-10-27): la API valua EN VIVO durante la rueda (dolar y precios
# actuales, sin guardarlos); fuera de la rueda, o si la fuente falla, el ultimo
# cierre. Los scripts sueltos no prenden esto y siguen con el cierre.
# Modo demo (PWOS_MODO=demo): apagada, la demo se valua al cierre de su fecha de generacion.
valorizacion.VIVO_HABILITADO = not configuracion.es_demo()

from dashboard import (
    obtener_precio_fx,
    valorizar_saldos_cuenta,
    valorizar_posiciones,
    calcular_ganancia_por_activo,
    calcular_riesgo_por_ticker,
    obtener_benchmarks_macro,
    saldos_nativos_por_contenedor,
)
from renta_dividendos import calcular_renta_y_dividendos_cobrados
from movimientos_gastos import listar_movimientos_gastos
from tir_bonos import rotacion_bonos, sensibilidad_tasa_cartera
from cobros_especie import cobros_por_especie
from retorno_total import campos_api, retorno_por_ticker
from breakeven_implicito import breakeven_inflacion, devaluacion_implicita
from tesis_bonos import crear_tesis, actualizar_tesis, eliminar_tesis, listar_tesis
from tesis_acciones import (
    crear_tesis as crear_tesis_accion, actualizar_tesis as actualizar_tesis_accion,
    eliminar_tesis as eliminar_tesis_accion, listar_tesis as listar_tesis_acciones,
)
from tesis_cartera import (
    crear_tesis as crear_tesis_cartera, actualizar_tesis as actualizar_tesis_cartera,
    eliminar_tesis as eliminar_tesis_cartera, listar_tesis as listar_tesis_cartera,
)
from tesis_inmuebles import (
    crear_tesis as crear_tesis_inmueble, actualizar_tesis as actualizar_tesis_inmueble,
    eliminar_tesis as eliminar_tesis_inmueble, listar_tesis as listar_tesis_inmuebles,
)
from propiedades import listar_propiedades, obtener_propiedad_id
from alquileres import crear_alquiler
from valuaciones import crear_valuacion, valuacion_vigente, listar_valor_inmuebles, valor_inmuebles_usd
from pasivos import crear_pago_pasivo, listar_pasivos, saldo_total_pasivos_usd
from flujo_inmueble import flujo_inmueble, PropiedadNoAplicaError, TASA_DESCUENTO_DEFAULT
from rentabilidad_inmuebles import rentabilidad_inmuebles
from snapshot_portafolio import armar_snapshot
from tesis_umbrales import (
    crear_umbral, listar_umbrales_de_tesis, eliminar_umbral, eliminar_umbrales_de_tesis,
)
import brecha_cambiaria
import control_mep
from brecha_cambiaria import brecha_ccl_mep_historico
from alertas_umbrales import chequear_umbrales
from cargar_mercado_renta_fija_historico import listar_historico as listar_historico_rf
from ratio_bonos import ratio_historico, tickers_con_historial
from cargar_benchmarks_macro import rem_devaluacion_pct
import indicadores_macro
import series_clases_activo
import bitacora_cartera
import patrimonio_diario
import alerta_klr
import cargas_macro
from calendario_flujo import calendario_flujo_mensual, flujos_otros_pasivos
import flujo_estimado
import conciliar_flujos
from simulador_bonos import simular as simular_bono
import clasificar_bonos
from rebalanceo_rv import rebalanceo_renta_variable
from correlacion_rv import analisis_riesgo_rv
from frontera_rv import (
    TOPE_DEFAULT as FRONTERA_TOPE_DEFAULT,
    VENTANA_DEFAULT_SEM as FRONTERA_VENTANA_DEFAULT,
    VENTANA_MIN_SEM as FRONTERA_VENTANA_MIN,
    analisis_frontera_rv,
)
from tenencias_rv import tenencias_rv, composicion_rv, obtener_tesis_rv
from parametros_rv import listar_parametros, actualizar_parametro, leer_parametros
import cedear_moneda
import costo_acceso_etf
import liquidez_cedear
import cedear_caro_barato
from dry_run_precios import obtener_mep, obtener_ccl
import indicadores_rv
import lectura_auto_tesis
import watchlist_rv
import riesgo_etf
import valuacion_etf
import exposicion_rv
import ratios_valuacion
from screener_rv import screener, valuacion_de_ticker
import simulador_rv
from valorizacion import categoria_activo, RENTA_FIJA, RENTA_VARIABLE
from rendimiento import fechas_ancla_disponibles, serie_rendimiento, serie_rendimiento_mensual, punto_provisorio
import cierres_mensuales
import precios_vivo
from riesgo import SIN_DATO as RIESGO_SIN_DATO, bucket_de_score

DB_PATH = Path(__file__).parent / "pwos.db"
STATIC_DIR = Path(__file__).parent / "static"
DATABASE_DIR = Path(__file__).parent

app = FastAPI(title="PWOS Dashboard API")


@app.middleware("http")
async def solo_lectura_en_demo(request, call_next):
    """Modo demo: todo lo que no es lectura (altas, ediciones, refrescos y los
    endpoints que corren scripts, que son todos POST) responde 403."""
    if configuracion.es_demo() and request.method not in ("GET", "HEAD", "OPTIONS"):
        return JSONResponse(status_code=403, content={"detail": "PWOS en modo demo: solo lectura"})
    return await call_next(request)


@app.middleware("http")
async def sin_cache(request, call_next):
    """2026-09-14, encontrado tras deployar la Epica 13: el usuario hizo un
    refresh normal (F5) y siguio viendo el `app.js`/`index.html` de
    ANTES del deploy -- StaticFiles no manda ningun Cache-Control, asi
    que el navegador puede reusar su copia en cache sin siquiera
    revalidar contra el servidor (heuristica estandar para respuestas
    sin esa cabecera). `no-cache` (no `no-store`) fuerza revalidacion
    SIEMPRE -- sigue siendo barato (304 si `app.js` no cambio, via el
    ETag/Last-Modified que StaticFiles ya manda), pero un deploy nuevo
    ya no puede quedar invisible detras de un F5 comun. Aplicado a
    TODAS las respuestas (estaticos Y /api/*) a proposito: en un
    dashboard financiero, JSON viejo servido por el navegador sin
    pegarle al servidor es el mismo problema que un app.js viejo."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache"
    return response


# Whitelist explicita de brokers -> script de dry-run (Tarea 8.2, n8n), de la
# configuracion del usuario (vacia en la demo: el endpoint responde 400).
# Mapa explicito, no heuristica: este endpoint corre un script en el
# sistema, no hay margen para adivinar que "broker" es valido. Cada
# script autodetecta la carpeta de descargas/ mas reciente por su cuenta
# (ver incremental_utils.carpeta_descarga_mas_reciente) - el endpoint solo
# elige QUE script correr.
DRY_RUN_SCRIPTS = {
    b["clave_dry_run"]: b["dry_run"] for b in configuracion.brokers().values() if b.get("dry_run")
}
DRY_RUN_TIMEOUT_SEG = 60


def _conectar() -> sqlite3.Connection:
    if configuracion.es_demo():  # ademas del 403: la base de la demo se abre de solo lectura
        return sqlite3.connect(f"file:{Path(DB_PATH).as_posix()}?mode=ro", uri=True)
    return sqlite3.connect(DB_PATH)


@app.get("/api/resumen")
def resumen():
    """Patrimonio total + subtotales de efectivo/inversiones + cotizaciones
    del dia + ganancia/perdida TOTAL de la cartera (metric card nueva del
    header, rediseño 2026-08-19) -- suma de invertido/valor_actual de
    calcular_ganancia_por_activo, no un promedio de porcentajes.

    CAMBIO 2026-08-27 -- el usuario encontro que este card solo sumaba la
    ganancia NO realizada (posiciones todavia abiertas), ignorando por
    completo la ganancia REALIZADA por ventas (Parte A, 2026-08-26,
    `ganancia_realizada_usd`/`costo_vendido_usd`/`producido_usd` de
    calcular_ganancia_por_activo) -- el header mostraba "perdida" o un
    numero mucho mas chico del real porque plata ya efectivamente
    ganada en ventas pasadas no entraba a la cuenta. Ahora suma ambas:
    retorno NO realizado (valor actual + amortizacion - invertido de lo
    que sigue abierto) MAS retorno realizado (producido - costo vendido
    de lo que ya se vendio). El % tambien se corrigio para no quedar
    inflado/desinflado: el denominador es el costo TOTAL alguna vez
    puesto en juego (invertido remanente + costo ya liberado por
    ventas), no solo el de lo que sigue abierto -- si no, sumar
    ganancia realizada al numerador sin ajustar el denominador
    distorsiona el porcentaje.

    El agregado SOLO suma lo "verificable" en cada lado (no realizado:
    invertido_usd no es None; realizado: ganancia_realizada_verificable)
    -- lo no verificable (compras en especie sin tipo de cambio real,
    o ventas con el mismo problema, ver calcular_ganancia_por_activo)
    queda afuera del total en vez de arrastrar un numero sin base real
    al header."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        saldos = valorizar_saldos_cuenta(con, mep)
        posiciones = valorizar_posiciones(con, mep, ccl)
        total_efectivo = sum(f["valor_usd"] for f in saldos)
        total_inversiones = sum(
            f["valor_usd"] for f in posiciones if f["valor_usd"] is not None
        )

        # Real Estate (2026-09-18): `total_inmuebles` es SOLO propiedades
        # `tipo='activo_fisico'` con valuacion cargada (valor BRUTO, sin
        # netear deuda -- ver valuaciones.py::listar_valor_inmuebles).
        # Un fondo inmobiliario (`fondo_re`) NO entra aca: ya esta contado en
        # `total_efectivo` via su propia cuenta (ver
        # migrar_v228_valuaciones_pasivos.py). `total_pasivos` es el
        # saldo vigente de TODOS los pasivos, tengan o no propiedad
        # vinculada -- se resta siempre, no solo mientras se esta
        # pagando.
        total_inmuebles = valor_inmuebles_usd(con)
        total_pasivos = saldo_total_pasivos_usd(con)
        # Total de activos (bruto, antes de deudas): la UNICA fuente para el
        # header y el centro de la dona (2026-10-30). La raiz del arbol de
        # composicion suma hojas ya redondeadas y difiere en centavos.
        total_activos = total_efectivo + total_inversiones + total_inmuebles

        ganancia = calcular_ganancia_por_activo(con, mep, ccl)

        no_realizada_verificable = [f for f in ganancia if f["invertido_usd"] is not None]
        invertido_abierto = sum(f["invertido_usd"] for f in no_realizada_verificable)
        # retorno no realizado = valor actual + amortizacion ya cobrada
        # (fix 2026-08-21, ver dashboard.py::calcular_ganancia_por_activo)
        # -- tiene que sumar lo mismo que el panel, no solo valor_actual.
        retorno_abierto = sum(
            f["valor_actual_usd"] + f["amortizacion_cobrada_usd"] for f in no_realizada_verificable
        )

        realizada_verificable = [f for f in ganancia if f["tuvo_ventas"] and f["ganancia_realizada_verificable"]]
        costo_vendido = sum(f["costo_vendido_usd"] for f in realizada_verificable)
        producido = sum(f["producido_usd"] for f in realizada_verificable)

        total_invertido = invertido_abierto + costo_vendido
        total_retorno = retorno_abierto + producido
        ganancia_usd = total_retorno - total_invertido
        ganancia_porcentaje = (ganancia_usd / total_invertido * 100) if total_invertido else 0.0

        # Riesgo de cartera (metric card, 2026-08-22): score ponderado por
        # el peso de cada posicion en INVERSIONES (efectivo no participa,
        # mismo criterio que _arbol_por_riesgo). Solo pesa posiciones con
        # score real -- una posicion "No verificable" (ver riesgo.py) no
        # se inventa un numero, simplemente no entra en el promedio, y su
        # peso se reporta aparte en riesgo_cobertura_pct para que no
        # quede escondido.
        riesgo_por_ticker = calcular_riesgo_por_ticker(con)
        valor_con_score = 0.0
        suma_ponderada = 0.0
        for f in posiciones:
            if f["valor_usd"] is None:
                continue
            info = riesgo_por_ticker.get(f["ticker"])
            if info is None or info["score_final"] is None:
                continue
            valor_con_score += f["valor_usd"]
            suma_ponderada += f["valor_usd"] * info["score_final"]

        riesgo_score = (suma_ponderada / valor_con_score) if valor_con_score else None
        riesgo_bucket = bucket_de_score(riesgo_score) if riesgo_score is not None else RIESGO_SIN_DATO
        riesgo_cobertura_pct = (valor_con_score / total_inversiones * 100) if total_inversiones else 0.0

        # Sensibilidad de tasa (BPV/Carry/Breakeven, metric cards
        # 2026-09-11): BPV es magnitud positiva (ver
        # tir_bonos.py::sensibilidad_tasa_cartera), el front lo muestra
        # en negativo ("-$X por +1pb de suba de tasas").
        sensibilidad = sensibilidad_tasa_cartera(con, mep, ccl)

        return {
            "mep": mep,
            "ccl": ccl,
            "total_efectivo": round(total_efectivo, 2),
            "total_inversiones": round(total_inversiones, 2),
            "total_inmuebles": round(total_inmuebles, 2),
            "total_pasivos": round(total_pasivos, 2),
            "total_activos_usd": round(total_activos, 2),
            "patrimonio_total": round(total_activos - total_pasivos, 2),
            "ganancia_usd": round(ganancia_usd, 2),
            "ganancia_porcentaje": round(ganancia_porcentaje, 2),
            "riesgo_score": round(riesgo_score, 2) if riesgo_score is not None else None,
            "riesgo_bucket": riesgo_bucket,
            "riesgo_cobertura_pct": round(riesgo_cobertura_pct, 1),
            "bpv_total_usd": sensibilidad["bpv_total_usd"],
            "carry_pct_total": sensibilidad["carry_pct_total"],
            "breakeven_total_pb": sensibilidad["breakeven_total_pb"],
            "benchmarks_macro": obtener_benchmarks_macro(con),
            # De cuando es el dato con el que se valuo (ADR-033): "vivo" con su
            # hora, o "cierre" con su fecha, y los activos que cayeron al cierre.
            "cotizaciones": valorizacion.cotizaciones_para_pantalla(con),
        }
    finally:
        con.close()


@app.get("/api/snapshot-portafolio")
def snapshot_portafolio():
    """Snapshot de solo lectura de la cartera completa (liquidez / mercado
    financiero / real estate), patrimonio BRUTO sin pasivos -- ver
    snapshot_portafolio.py para la definicion de `exposicion` (moneda
    economica y riesgo de custodia, ejes independientes)."""
    con = _conectar()
    try:
        return armar_snapshot(con)
    finally:
        con.close()


@app.get("/api/ganancia-por-activo")
def ganancia_por_activo():
    """Ganancia/pérdida no realizada por instrumento (tabla del panel
    central del rediseño 2026-08-19) -- ver docstring de
    calcular_ganancia_por_activo (dashboard.py) para el método completo."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        return calcular_ganancia_por_activo(con, mep, ccl)
    finally:
        con.close()


@app.get("/api/renta-dividendos-cobrados")
def renta_dividendos_cobrados():
    """Renta de bonos y dividendos de acciones/CEDEARs YA COBRADOS en el
    año en curso (complemento de lo PROYECTADO del panel de Flujo de
    pagos) -- ver renta_dividendos.py para el método completo (exclusión
    de interés de caución y de amortización, bucket "sin_atribuir" para
    los dividendos de un broker cuyo export no trae el ticker)."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        return calcular_renta_y_dividendos_cobrados(con, mep, ccl)
    finally:
        con.close()


@app.get("/api/movimientos-gastos")
def movimientos_gastos(anio: int | None = None):
    """Movimientos de la esfera consumo (ingreso/egreso) -- primer
    modulo nuevo de la app (Epica 10, "Movimientos y gastos"). Filtro
    vía esferas.tipos_de_esfera("consumo"), no una lista hardcodeada
    aca -- ver movimientos_gastos.py. `categoria` viene en null en
    todas las filas hasta que se siembre un arbol real en `categorias`
    (vacia hoy, auditada en la Épica 10)."""
    con = _conectar()
    try:
        return listar_movimientos_gastos(con, anio=anio)
    finally:
        con.close()


@app.get("/api/rotacion-bonos")
def rotacion_bonos_endpoint():
    """Tabla "Bonos en tenencia" de la solapa Analisis - Bonos: por bono
    de renta fija vigente, PPC / precio hoy / paridad / invertido /
    valorizacion + TIR de entrada vs. TIR de hoy (compresion). Ver
    tir_bonos.py. `invertido_usd` se toma de calcular_ganancia_por_activo
    (mismo criterio que el panel de Ganancia: cada compra al MEP/CCL de
    SU fecha) -- reconcilia PPC/invertido/valorizacion en una sola vista.
    `candidatos_reemplazo` sigue en la respuesta (lo usa el reporte CLI)
    pero el dashboard ya no lo muestra."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        filas = rotacion_bonos(con, mep, ccl)
        invertido_por_ticker = {
            f["ticker"]: f["invertido_usd"]
            for f in calcular_ganancia_por_activo(con, mep, ccl)
        }
        # Retorno total (2026-11-30): cupones y amortizaciones cobrados, ciclo
        # vigente y TIR de la tenencia -- retorno_total.py / cobros_especie.py.
        retornos = retorno_por_ticker(con, mep, ccl)
        for fila in filas:
            # Un bono que entro por canje (monto 0) sale de Ganancia con invertido None:
            # queda el invertido representativo que ya puso rotacion_bonos.
            invertido = invertido_por_ticker.get(fila["ticker"])
            fila["invertido_usd"] = invertido if invertido is not None else fila.get("invertido_usd")
            fila.update(campos_api(retornos.get(fila["ticker"])))
        return filas
    finally:
        con.close()


@app.get("/api/cobros-especie")
def cobros_especie_endpoint(ticker: str | None = None):
    """Cobros de cupon, amortizacion y dividendo atribuidos a cada especie
    (cobros_especie.py), con `verificado=False` para los que salen del
    cronograma sin movimiento real. `a_confirmar` / `sin_atribuir`: los
    `renta` que no se pudieron asignar (se resuelven con
    `renta.cobros_atribuidos_manual` en la configuracion)."""
    con = _conectar()
    try:
        r = cobros_por_especie(con)
        if ticker:
            r["cobros"] = [c for c in r["cobros"] if c["ticker"] == ticker.upper()]
        return r
    finally:
        con.close()


@app.get("/api/calendario-flujo")
def calendario_flujo_endpoint():
    """Epica 11, Herramienta 2 (paso 1): flujo de los proximos 12 meses,
    renta fija PROYECTADA (tenencia vigente x cronograma, reusa
    vista_flujo_fondos_bonos) + ingreso pasivo REAL ya cobrado en bancos/
    billeteras virtuales (interes de plazo fijo, alquiler -- 2026-09-17,
    pedido del usuario). `detalle` por mes trae la fecha exacta de cada
    movimiento. Meses "flojos" marcados (por debajo del 50% del promedio
    de la ventana -- ver calendario_flujo.py)."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        return calendario_flujo_mensual(con, mep, meses=12)
    finally:
        con.close()


@app.get("/api/flujo-cobros")
def flujo_cobros_endpoint():
    """Panel "Flujo de pagos mensual" del Dashboard (ticket "estimado vs.
    real", 2026-10-05, schema v2.45): cada cobro (renta y amortizacion de
    bonos, alquileres, interes bancario) con fecha exacta, contenedor donde
    entra, monto en su moneda y en USD, y estado
    estimado/a_confirmar/cobrado/no_cobrado; + agregado por mes y el
    objetivo de renta. Antes de leer sincroniza los estimados guardados en
    `flujos_esperados` (flujo_estimado.py: local, sin red, solo escribe si
    cambio la tenencia o un contrato) y los concilia con los movimientos
    reales ya cargados (conciliar_flujos.py, Tanda 3). Si la sincronizacion falla (base
    ocupada por otra escritura) se muestra lo ya guardado, con el aviso."""
    con = _conectar()
    try:
        aviso, ambiguos = None, {}
        # La demo ya viene sincronizada y su base es de solo lectura.
        if not configuracion.es_demo():
            try:
                flujo_estimado.sincronizar(con)
                # Tanda 3: vincula lo que la ronda incremental ya cargo (solo los
                # casos sin empate; los empates vuelven como `candidatos`).
                ambiguos = conciliar_flujos.conciliar(con)["ambiguos"]
            except sqlite3.Error as e:
                aviso = f"No se pudieron actualizar los estimados ({e}); se muestran los ya guardados."
        resultado = flujo_estimado.flujo_cobros(con, ambiguos=ambiguos)
        riesgo_por_ticker = calcular_riesgo_por_ticker(con)
        for ev in resultado["eventos"]:
            ev["riesgo_bucket"] = (
                riesgo_por_ticker.get(ev["concepto"], {}).get("bucket", RIESGO_SIN_DATO)
                if ev["tipo"] in ("cupon", "amortizacion") else None
            )
        resultado["aviso"] = aviso
        return resultado
    finally:
        con.close()


@app.get("/api/rebalanceo-rv")
def rebalanceo_rv_endpoint():
    """Epica 11, Herramienta 3: peso actual vs. peso objetivo (tesis
    cargada a mano por el usuario) por posicion de Renta Variable. Ver
    rebalanceo_rv.py -- sin tesis, la fila trae `motivo` en vez de
    `accion`, nunca se inventa un objetivo."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        return rebalanceo_renta_variable(con, mep, ccl)
    finally:
        con.close()


@app.get("/api/bonos-mercado")
def bonos_mercado_endpoint():
    """Epica 11, analizador/simulador de bonos: snapshot cacheado de TODO
    el universo de renta fija que publica Rava (~890 especies) -- la
    tabla que el usuario usaba en docta.com.ar, sin salir del dashboard.
    Refrescado por n8n via POST /api/refrescar-mercado-bonos (Opcion B).

    tir/duration/dm/convexity los calcula Rava a partir del precio real
    de mercado -> se muestran tal cual (matchean docta por
    construccion). `paridad` y `current_yield` NO se incluyen: el
    endpoint masivo de Rava los devuelve en 0 para la mayoria de los
    bonos (verificado 2026-09-08) -- se calculan bien por ticker en
    /api/simular-bono. `precio` es el CRUDO de Rava (sin normalizar
    moneda ni escala) -> va marcado como tal en el frontend, NO se usa
    para calcular nada.

    `categoria` (2026-09-08): clasificacion por
    categoria de mercado (Letras / BONCAP / Bonares / Globales / BOPREAL
    / CER / dollar-linked / provinciales / ON / otros) via
    clasificar_bonos.py -- por patron de ticker, porque Rava no da
    nombre ni tipo utilizable para el 57% de las especies. `en_cartera`
    y `es_variante_especie` (sufijo C/D de la misma emision, ej.
    AL30C/AL30D vs AL30) para que el frontend pueda filtrar/agrupar sin
    recalcular."""
    con = _conectar()
    try:
        tickers_cartera = {
            r[0] for r in con.execute(
                """
                SELECT DISTINCT a.ticker FROM vista_posiciones vp
                JOIN activos a ON a.id = vp.activo_id
                WHERE a.tipo IN ('bono_soberano','bono_provincial','bono_cer','on','lecap');
                """
            ).fetchall()
        }
        filas = con.execute(
            """
            SELECT ticker, nombre, tipo_instrumento, legislacion, tir, duration,
                   dm, convexity, valor_tecnico, precio, vencimiento, actualizado_en,
                   emisor, descripcion, isin, moneda_especie,
                   precio_limpio_vn100, paridad_calc, current_yield_calc, enriquecido_en
            FROM mercado_renta_fija_rava
            WHERE tir IS NOT NULL
            ORDER BY ticker;
            """
        ).fetchall()
        tickers_todos = {r[0] for r in filas}
        cols = ["ticker", "nombre", "tipo_instrumento", "legislacion", "tir_pct",
                "duration", "dm", "convexity", "valor_tecnico", "precio_crudo_rava",
                "vencimiento", "actualizado_en",
                "emisor", "descripcion", "isin", "moneda_especie",
                "precio_limpio_vn100", "paridad_calc", "current_yield_calc", "enriquecido_en"]

        def _es_variante(tk: str) -> bool:
            base = clasificar_bonos._sin_sufijo_especie(tk)
            return base != tk and base in tickers_todos

        def fila_dict(r):
            d = dict(zip(cols, r))
            if d["tir_pct"] is not None:  # Rava lo da como fraccion (0.08) -> %
                d["tir_pct"] = round(d["tir_pct"] * 100, 3)
            for k in ("duration", "dm", "convexity", "valor_tecnico", "precio_limpio_vn100"):
                if d[k] is not None:
                    d[k] = round(d[k], 4)
            # paridad_calc / current_yield_calc guardados como fraccion -> %
            d["paridad_pct"] = round(d.pop("paridad_calc") * 100, 2) if d.get("paridad_calc") is not None else None
            d["current_yield_pct"] = round(d.pop("current_yield_calc") * 100, 3) if d.get("current_yield_calc") is not None else None
            if d["actualizado_en"]:
                d["actualizado_en"] = d["actualizado_en"][:10]
            if d.get("enriquecido_en"):
                d["enriquecido_en"] = d["enriquecido_en"][:10]
            cat = clasificar_bonos.clasificar(d["ticker"], d["tipo_instrumento"], d["legislacion"])
            d["categoria"] = cat
            d["categoria_label"] = clasificar_bonos.CATEGORIA_LABEL[cat]
            d["en_cartera"] = d["ticker"] in tickers_cartera
            d["es_variante_especie"] = _es_variante(d["ticker"])
            return d

        especies = [fila_dict(r) for r in filas]
        conteo = {clave: 0 for clave, _ in clasificar_bonos.CATEGORIAS}
        for e in especies:
            conteo[e["categoria"]] += 1
        categorias = [
            {"clave": clave, "label": label, "total": conteo[clave]}
            for clave, label in clasificar_bonos.CATEGORIAS
        ]
        return {
            "especies": especies,
            "total": len(especies),
            "categorias": categorias,
            "en_cartera_total": sum(1 for e in especies if e["en_cartera"]),
        }
    finally:
        con.close()


@app.get("/api/simular-bono/{ticker}")
def simular_bono_endpoint(ticker: str, precio: float | None = None,
                          tir_objetivo: float | None = None):
    """Epica 11, analizador/simulador de bonos. Devuelve:
      - `mercado`: foto de hoy (TIR/duration/dm/convexidad de Rava +
        paridad/current yield calculados sobre el precio LIMPIO que
        implica esa TIR -- nunca el `precio` crudo del endpoint masivo).
      - `posicion`: tu tenencia + tu precio PWOS, si el bono esta en
        cartera.
      - `cronograma`: pagos futuros (interes/amortizacion) por VN 100.
      - `simulacion`: si se pasa `precio` (por VN 100, en la moneda de
        pago del bono) o `tir_objetivo` (%), las metricas a ese punto +
        el delta de precio vs. mercado.

    Cronograma de bonos EN cartera: de cronograma_pagos_bonos (Rava,
    cacheado). Cualquier otra especie: Rava en vivo
    (rava_client.obtener_flujo_bono). Ver simulador_bonos.py."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        res = simular_bono(con, ticker, precio_vn100=precio,
                           tir_objetivo_pct=tir_objetivo, mep=mep)
        if "error" in res:
            raise HTTPException(status_code=404, detail=res["error"])
        return res
    finally:
        con.close()


@app.get("/api/bonos-cartera-por-categoria")
def bonos_cartera_por_categoria():
    """% de tenencia de renta fija por categoria de mercado (Letras /
    BONCAP / TAMAR / Duales / CER / Bonares / Globales / BOPREAL /
    Provinciales / ON / ...) -- panel de barras de la solapa Analisis -
    Bonos (2026-09-09). Valor por posicion = el mismo
    `valor_actual_usd` de calcular_ganancia_por_activo que ya alimenta la
    torta del dashboard; categoria via clasificar_bonos (por patron de
    ticker + tipo_instrumento/legislacion de mercado_renta_fija_rava)."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        meta = {
            tk: (ti, le) for tk, ti, le in con.execute(
                "SELECT ticker, tipo_instrumento, legislacion FROM mercado_renta_fija_rava;"
            )
        }
        rf = {"bono_soberano", "bono_provincial", "bono_cer", "on", "lecap"}
        por_cat: dict[str, float] = {}
        for f in calcular_ganancia_por_activo(con, mep, ccl):
            if f["tipo"] not in rf or not f.get("posicion_abierta"):
                continue
            valor = f.get("valor_actual_usd") or 0.0
            if valor <= 0:
                continue
            ti, le = meta.get(f["ticker"], (None, None))
            cat = clasificar_bonos.clasificar(f["ticker"], ti, le)
            por_cat[cat] = por_cat.get(cat, 0.0) + valor

        total = sum(por_cat.values())
        filas = [
            {
                "categoria": clave,
                "categoria_label": clasificar_bonos.CATEGORIA_LABEL[clave],
                "valor_usd": round(v, 2),
                "pct": round(v / total * 100, 2) if total else 0.0,
            }
            for clave, v in por_cat.items()
        ]
        filas.sort(key=lambda x: x["valor_usd"], reverse=True)
        return {"total_usd": round(total, 2), "categorias": filas}
    finally:
        con.close()


@app.get("/api/bonos-sensibilidad-por-categoria")
def bonos_sensibilidad_por_categoria():
    """BPV (DV01) y Carry (running yield) de la cartera de renta fija
    por categoria de mercado -- panel al lado de "Tenencias de bonos
    por categoria" (2026-09-11). A diferencia de aquel
    (concentracion por VALOR), este mide concentracion de RIESGO DE
    TASA y cuanto breakeven de carry hay contra ese riesgo. Ver
    tir_bonos.py::sensibilidad_tasa_cartera."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        return sensibilidad_tasa_cartera(con, mep, ccl)
    finally:
        con.close()


def _rem_detalle(con) -> dict | None:
    """`detalle_json` (ya parseado) de la fila `clave='rem'` de
    `benchmarks_macro` -- mismo dato que expone /api/macro-panel, leido
    aca para armar el veredicto `conviene` de breakeven/devaluacion
    implicita (Epica 14 Parte 1, 2026-09-14) sin duplicar la carga del
    REM en un segundo lugar."""
    fila = con.execute(
        "SELECT detalle_json FROM benchmarks_macro WHERE clave = 'rem';"
    ).fetchone()
    if not fila or not fila[0]:
        return None
    return json.loads(fila[0])


@app.get("/api/breakeven-inflacion")
def breakeven_inflacion_endpoint():
    """Breakeven de inflacion (2026-09-11): 1 fila por
    bono CER de TODO el universo de Rava, emparejado con el bono a tasa
    fija (LECAP/BONCAP) de duration mas cercana -- la diferencia de TIR
    (misma moneda, resta simple) es la inflacion que el mercado esta
    pricing in. Ver breakeven_implicito.py para la metodologia completa
    (por que resta y no formula multiplicativa, filtros de calidad de
    dato, por que matching por vecino mas cercano y no interpolacion de
    curva).

    Epica 14 Parte 1 (2026-09-14): cada fila suma `conviene` contra la
    inflacion prox. 12m del REM (BCRA, cacheado en `benchmarks_macro`)."""
    con = _conectar()
    try:
        detalle = _rem_detalle(con)
        inflacion_rem = detalle.get("inflacion_prox12m_pct") if detalle else None
        return breakeven_inflacion(con, inflacion_rem)
    finally:
        con.close()


@app.get("/api/devaluacion-implicita")
def devaluacion_implicita_endpoint():
    """Devaluacion implicita (2026-09-11): 1 fila por
    bono a tasa fija en pesos (LECAP/BONCAP) de TODO el universo de
    Rava, emparejado con el bono dollar-linked o hard-dollar (Bonares/
    Globales/dollar-linked) de duration mas cercana -- la devaluacion
    que el mercado esta pricing in via paridad de tasas (formula
    MULTIPLICATIVA, a diferencia del breakeven de inflacion: aca se
    cruzan 2 monedas). Ver breakeven_implicito.py para la metodologia
    completa.

    Epica 14 Parte 1 (2026-09-14): cada fila suma `conviene` contra la
    devaluacion implicita en el tipo de cambio proyectado del REM (BCRA,
    cacheado en `benchmarks_macro`)."""
    con = _conectar()
    try:
        detalle = _rem_detalle(con)
        devaluacion_rem = rem_devaluacion_pct(detalle)
        return devaluacion_implicita(con, devaluacion_rem)
    finally:
        con.close()


class TesisBonoBody(BaseModel):
    ticker: str | None = None
    fecha: str
    tesis: str
    riesgos: str | None = None
    conviccion: str | None = None


class TesisBonoUpdateBody(BaseModel):
    ticker: str | None = None
    fecha: str | None = None
    tesis: str | None = None
    riesgos: str | None = None
    conviccion: str | None = None
    estado: str | None = None
    reflexion_final: str | None = None
    fecha_reflexion: str | None = None


@app.get("/api/tesis-bonos")
def tesis_bonos_listar():
    """Bitacora de tesis de inversion de bonos (2026-09-12, punto 3 de
    la ronda de Bonos) -- lista COMPLETA, cronologica (mas reciente
    primero), sin filtros server-side: el front filtra por estado/
    instrumento en JS (mismo criterio que "Bonos en tenencia"/"Mercado
    de bonos"). Ver tesis_bonos.py."""
    con = _conectar()
    try:
        return listar_tesis(con)
    finally:
        con.close()


@app.post("/api/tesis-bonos")
def tesis_bonos_crear(body: TesisBonoBody):
    """Crea una tesis nueva (macro si `ticker` es None, micro si apunta
    a un bono) -- siempre nace en estado 'vigente'. Ver tesis_bonos.py::
    crear_tesis para las validaciones (conviccion en rango; `ticker` es
    texto libre, sin validar contra ningun catalogo -- ver docstring
    del modulo para el motivo)."""
    con = _conectar()
    try:
        nuevo_id = crear_tesis(
            con, ticker=body.ticker, fecha=body.fecha, tesis=body.tesis,
            riesgos=body.riesgos, conviccion=body.conviccion,
        )
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.put("/api/tesis-bonos/{tesis_id}")
def tesis_bonos_actualizar(tesis_id: int, body: TesisBonoUpdateBody):
    """Update parcial (editar contenido, o cerrar con reflexion_final +
    fecha_reflexion en la misma llamada) -- ver tesis_bonos.py::
    actualizar_tesis. Los campos no enviados (None) no se tocan."""
    con = _conectar()
    try:
        actualizar_tesis(con, tesis_id, **body.model_dump())
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.delete("/api/tesis-bonos/{tesis_id}")
def tesis_bonos_eliminar(tesis_id: int):
    con = _conectar()
    try:
        eliminar_umbrales_de_tesis(con, "bonos", tesis_id)
        eliminar_tesis(con, tesis_id)
        return {"ok": True}
    finally:
        con.close()


class TesisAccionBody(BaseModel):
    ticker: str | None = None
    fecha: str
    tesis: str
    riesgos: str | None = None
    conviccion: str | None = None


class TesisAccionUpdateBody(BaseModel):
    ticker: str | None = None
    fecha: str | None = None
    tesis: str | None = None
    riesgos: str | None = None
    conviccion: str | None = None
    estado: str | None = None
    reflexion_final: str | None = None
    fecha_reflexion: str | None = None


@app.get("/api/tesis-acciones")
def tesis_acciones_listar():
    """Bitacora de tesis de inversion de Renta Variable (2026-09-12,
    mismo patron que /api/tesis-bonos, ver tesis_acciones.py) -- lista
    COMPLETA, cronologica, sin filtros server-side."""
    con = _conectar()
    try:
        return listar_tesis_acciones(con)
    finally:
        con.close()


@app.post("/api/tesis-acciones")
def tesis_acciones_crear(body: TesisAccionBody):
    con = _conectar()
    try:
        nuevo_id = crear_tesis_accion(
            con, ticker=body.ticker, fecha=body.fecha, tesis=body.tesis,
            riesgos=body.riesgos, conviccion=body.conviccion,
        )
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.put("/api/tesis-acciones/{tesis_id}")
def tesis_acciones_actualizar(tesis_id: int, body: TesisAccionUpdateBody):
    con = _conectar()
    try:
        actualizar_tesis_accion(con, tesis_id, **body.model_dump())
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.delete("/api/tesis-acciones/{tesis_id}")
def tesis_acciones_eliminar(tesis_id: int):
    con = _conectar()
    try:
        eliminar_umbrales_de_tesis(con, "acciones", tesis_id)
        eliminar_tesis_accion(con, tesis_id)
        return {"ok": True}
    finally:
        con.close()


class TesisCarteraBody(BaseModel):
    fecha: str
    tesis: str
    riesgos: str | None = None
    conviccion: str | None = None
    proxima_revision: str | None = None


class TesisCarteraUpdateBody(BaseModel):
    fecha: str | None = None
    tesis: str | None = None
    riesgos: str | None = None
    conviccion: str | None = None
    estado: str | None = None
    reflexion_final: str | None = None
    fecha_reflexion: str | None = None
    proxima_revision: str | None = None  # "" borra la fecha


@app.get("/api/tesis-cartera")
def tesis_cartera_listar():
    """Bitacora de metas/tesis de la cartera COMPLETA (2026-09-12,
    solapa Dashboard) -- sin `ticker`: no hay nocion de micro aca, ver
    tesis_cartera.py. Lista COMPLETA, cronologica, sin filtros
    server-side."""
    con = _conectar()
    try:
        return listar_tesis_cartera(con)
    finally:
        con.close()


@app.post("/api/tesis-cartera")
def tesis_cartera_crear(body: TesisCarteraBody):
    con = _conectar()
    try:
        nuevo_id = crear_tesis_cartera(
            con, fecha=body.fecha, tesis=body.tesis,
            riesgos=body.riesgos, conviccion=body.conviccion,
            proxima_revision=body.proxima_revision,
        )
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.put("/api/tesis-cartera/{tesis_id}")
def tesis_cartera_actualizar(tesis_id: int, body: TesisCarteraUpdateBody):
    con = _conectar()
    try:
        actualizar_tesis_cartera(con, tesis_id, **body.model_dump())
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.delete("/api/tesis-cartera/{tesis_id}")
def tesis_cartera_eliminar(tesis_id: int):
    con = _conectar()
    try:
        eliminar_umbrales_de_tesis(con, "cartera", tesis_id)
        eliminar_tesis_cartera(con, tesis_id)
        return {"ok": True}
    finally:
        con.close()


class TesisInmuebleBody(BaseModel):
    ticker: str | None = None
    fecha: str
    tesis: str
    riesgos: str | None = None
    conviccion: str | None = None
    contenedor_cobro: str | None = None


class TesisInmuebleUpdateBody(BaseModel):
    ticker: str | None = None
    fecha: str | None = None
    tesis: str | None = None
    riesgos: str | None = None
    conviccion: str | None = None
    estado: str | None = None
    reflexion_final: str | None = None
    fecha_reflexion: str | None = None
    contenedor_cobro: str | None = None


@app.get("/api/tesis-inmuebles")
def tesis_inmuebles_listar():
    """Bitacora de tesis de inversion de Real Estate (Epica 15 Parte B,
    2026-09-15, mismo patron que /api/tesis-bonos -- `ticker` reusado
    como identificador corto de la propiedad, ver tesis_inmuebles.py)
    -- lista COMPLETA, cronologica, sin filtros server-side. Sin pestana
    propia todavia: vive en el Dashboard, al lado de tesis-cartera."""
    con = _conectar()
    try:
        return listar_tesis_inmuebles(con)
    finally:
        con.close()


@app.post("/api/tesis-inmuebles")
def tesis_inmuebles_crear(body: TesisInmuebleBody):
    con = _conectar()
    try:
        nuevo_id = crear_tesis_inmueble(
            con, ticker=body.ticker, fecha=body.fecha, tesis=body.tesis,
            riesgos=body.riesgos, conviccion=body.conviccion,
            contenedor_cobro=body.contenedor_cobro,
        )
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.put("/api/tesis-inmuebles/{tesis_id}")
def tesis_inmuebles_actualizar(tesis_id: int, body: TesisInmuebleUpdateBody):
    con = _conectar()
    try:
        actualizar_tesis_inmueble(con, tesis_id, **body.model_dump())
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.delete("/api/tesis-inmuebles/{tesis_id}")
def tesis_inmuebles_eliminar(tesis_id: int):
    con = _conectar()
    try:
        eliminar_umbrales_de_tesis(con, "inmuebles", tesis_id)
        eliminar_tesis_inmueble(con, tesis_id)
        return {"ok": True}
    finally:
        con.close()


# ---- Real Estate -- valuacion/deuda/TIR (2026-09-18) ----
# Primeros endpoints de `propiedades.py`/`alquileres.py` (CRUD desde la
# Epica 17 Fase 4, 2026-09-17, pero sin UI/API todavia) + los nuevos de
# esta sesion (valuaciones.py/pasivos.py/flujo_inmueble.py).

class ValuacionBody(BaseModel):
    propiedad_id: int
    fecha: str
    valor_usd: float
    fuente: str | None = None


class AlquilerBody(BaseModel):
    propiedad_id: int
    periodo: str
    monto: float
    moneda: str
    fecha_cobro: str


class PagoPasivoBody(BaseModel):
    pasivo_id: int
    fecha: str
    monto_usd: float


@app.get("/api/propiedades")
def propiedades_listar():
    """Catalogo de propiedades con su valuacion vigente (bruta y la
    parte propia), el pasivo vinculado (si existe) y TIR/VPN (solo
    `activo_fisico`, tasa default 6% -- ver TASA_DESCUENTO_DEFAULT en
    flujo_inmueble.py) -- tabla del panel Real Estate. `valuacion` es
    None si la propiedad todavia no tiene ninguna fila en `valuaciones`
    (no se asume un valor).

    TIR/VPN se calculan ACA (llamado directo a flujo_inmueble(), no un
    fetch HTTP a /api/flujo-inmueble) para que el front pueda mostrarlos
    en la tabla con el MISMO request que ya trae las propiedades --
    2026-09-19: evitar N requests (uno por
    propiedad) para mostrar este dato. `tasa_descuento_pct`/
    `tasa_descuento_fuente` viajan tambien (2026-09-19, fix de la misma
    fecha: mostrar de donde sale la tasa, no solo el numero de TIR/VPN)
    -- mismos campos que devuelve /api/flujo-inmueble/{alias}, no se
    duplica el texto de la fuente en 2 lugares. Para un `fondo_re`
    (un fondo inmobiliario) todo esto queda en None directo, sin llamar a
    flujo_inmueble (que igual tirara PropiedadNoAplicaError para ese
    tipo)."""
    con = _conectar()
    try:
        pasivos_por_propiedad = {
            p["propiedad_id"]: p for p in listar_pasivos(con) if p["propiedad_id"] is not None
        }
        resultado = []
        for p in listar_propiedades(con):
            tir_pct = vpn_usd = tasa_descuento_pct = tasa_descuento_fuente = None
            if p["tipo"] == "activo_fisico":
                flujo = flujo_inmueble(con, p["id"])
                tir_pct, vpn_usd = flujo["tir_pct"], flujo["vpn_usd"]
                tasa_descuento_pct = flujo["tasa_descuento_pct"]
                tasa_descuento_fuente = flujo["tasa_descuento_fuente"]
            resultado.append({
                **p,
                "valuacion": valuacion_vigente(con, p["id"]),
                "pasivo": pasivos_por_propiedad.get(p["id"]),
                "tir_pct": tir_pct,
                "vpn_usd": vpn_usd,
                "tasa_descuento_pct": tasa_descuento_pct,
                "tasa_descuento_fuente": tasa_descuento_fuente,
            })
        return resultado
    finally:
        con.close()


@app.post("/api/valuaciones")
def valuaciones_crear(body: ValuacionBody):
    con = _conectar()
    try:
        try:
            nuevo_id = crear_valuacion(
                con, propiedad_id=body.propiedad_id, fecha=body.fecha,
                valor_usd=body.valor_usd, fuente=body.fuente,
            )
        except sqlite3.IntegrityError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Ya existe una valuacion cargada para esa propiedad en {body.fecha} ({e}).",
            )
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.post("/api/alquileres")
def alquileres_crear(body: AlquilerBody):
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        try:
            nuevo_id = crear_alquiler(
                con, propiedad_id=body.propiedad_id, periodo=body.periodo, monto=body.monto,
                moneda=body.moneda, mep=mep, fecha_cobro=body.fecha_cobro,
            )
        except sqlite3.IntegrityError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Ya existe un alquiler cargado para esa propiedad en {body.periodo} ({e}).",
            )
        return {"ok": True, "id": nuevo_id}
    finally:
        con.close()


@app.get("/api/pasivos")
def pasivos_listar():
    """Pasivos con su saldo vigente (monto_original_usd menos la suma
    de sus pagos_pasivo, calculado al leer -- ver pasivos.py)."""
    con = _conectar()
    try:
        return listar_pasivos(con)
    finally:
        con.close()


@app.post("/api/pagos-pasivo")
def pagos_pasivo_crear(body: PagoPasivoBody):
    con = _conectar()
    try:
        nuevo_id = crear_pago_pasivo(con, pasivo_id=body.pasivo_id, fecha=body.fecha, monto_usd=body.monto_usd)
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.get("/api/flujo-inmueble/{alias}")
def flujo_inmueble_endpoint(alias: str, tasa: float = TASA_DESCUENTO_DEFAULT):
    """Flujo de caja (alquileres + pagos de pasivo + valuacion terminal
    NETA de la deuda pendiente) + TIR/VPN de una propiedad puntual --
    ver flujo_inmueble.py para el metodo completo. `alias` (ej.
    "DEPTO-EJEMPLO"), no el id numerico interno -- mismo identificador
    que usa el usuario en todo el resto de Real Estate (alta_propiedad.py,
    cargar_alquiler.py, etc.), nunca el id de `propiedades`. Solo
    aplica a propiedades `tipo='activo_fisico'` -- 400 para un
    `fondo_re`, un fondo inmobiliario (ver PropiedadNoAplicaError). Se
    recalcula siempre al vuelo, nada queda guardado -- cada alquiler/
    pago/valuacion nueva lo actualiza solo. `tasa` (anual, ej. 0.06 =
    6%) es query param, ajustable desde el front -- default importado
    de flujo_inmueble.TASA_DESCUENTO_DEFAULT (nunca hardcodeado aca, ver
    fix 2026-09-19: antes este endpoint tenia su PROPIO default de
    0.10 sin relacion con el del modulo, un 2do lugar donde ese numero
    podia quedar desactualizado)."""
    con = _conectar()
    try:
        propiedad_id = obtener_propiedad_id(con, alias)
        if propiedad_id is None:
            raise HTTPException(status_code=404, detail=f"No existe la propiedad '{alias}'.")
        try:
            return flujo_inmueble(con, propiedad_id, tasa_descuento=tasa)
        except PropiedadNoAplicaError as e:
            raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.get("/api/rentabilidad-inmuebles")
def rentabilidad_inmuebles_endpoint():
    """Rentabilidad real en USD de cada propiedad activo_fisico (precios
    inmobiliarios, etapa 3, 2026-11-20): por mes, current yield sobre la
    tasacion fija y yield on cost; ultimos 12 meses bruta y neta parcial (sin
    impuestos); contrato vigente a MEP de hoy; ajustes del contrato contra el
    IPC trimestral en las dos alineaciones, serrucho y punta a punta; indice y
    rentabilidad de Zonaprop Cordoba al lado. Solo lectura, al vuelo (ver
    rentabilidad_inmuebles.py)."""
    con = _conectar()
    try:
        return rentabilidad_inmuebles(con)
    finally:
        con.close()


@app.get("/api/comisiones-brokers")
def comisiones_brokers_endpoint(tamanio: float = 1000):
    """Comisiones por broker (ticket de comisiones, etapa 4, 2026-11-23):
    (a) recomendacion por tipo de activo (broker mas barato para el tamanio
    habitual y ahorro anual con el volumen real), (b) matriz broker x tipo
    con el costo de ida y vuelta para `tamanio` USD, (c) auditoria del
    tarifario contra lo cobrado y (d) lo pagado. Solo lectura, al vuelo
    (comisiones_brokers.py)."""
    from comisiones_brokers import comisiones_brokers
    if not 0 < tamanio <= 10_000_000:
        raise HTTPException(status_code=400, detail="tamanio tiene que ser un monto positivo en USD")
    con = _conectar()
    try:
        return comisiones_brokers(con, tamanio)
    finally:
        con.close()


@app.get("/api/liquidez-usd")
def liquidez_usd_endpoint():
    """Alternativas de liquidez en dolares sin riesgo de precio (v2.67): caucion
    en dolares por broker (tasa neta de arancel y derechos), fondos money market
    en dolares y plazo fijo en dolares, en formato comparable (TNA bruta, costo,
    TNA neta, plazo de salida, riesgo de precio) + la mejor tasa neta de cada
    tipo. Solo lectura (liquidez_usd.py). Sin dato = null con el motivo."""
    import liquidez_usd
    con = _conectar()
    try:
        return liquidez_usd.alternativas(con)
    finally:
        con.close()


@app.post("/api/refrescar-liquidez-usd")
def refrescar_liquidez_usd(partes: str = "caucion,money_market,plazo_fijo"):
    """Lo llama n8n (v2.67): a diario `partes=caucion,money_market`, semanal
    `partes=plazo_fijo`. Cada parte por separado (una fuente caida no frena a
    las otras); si alguna falla, HTTP 500 con el detalle y lo que si se cargo
    queda. Sin backup por corrida (OK del usuario pendiente): tablas de referencia
    chicas, corre antes del backup diario de precios (18:05)."""
    import liquidez_usd
    lista = [p.strip() for p in partes.split(",") if p.strip()]
    con = _conectar()
    try:
        con.execute("BEGIN;")
        try:
            res = liquidez_usd.refrescar(con, lista)
        except ValueError as e:
            con.execute("ROLLBACK;")
            raise HTTPException(status_code=400, detail=str(e))
        con.execute("COMMIT;")
        ok = con.execute("PRAGMA integrity_check;").fetchone()[0]
        res["integrity_check"] = ok
        if not res["ok"] or ok != "ok":
            raise HTTPException(status_code=500, detail=res)
        return res
    finally:
        con.close()


class PlazoFijoManualBody(BaseModel):
    banco: str
    tna: float
    fecha: str
    plazo_dias: int = 30
    notas: str | None = None


@app.post("/api/liquidez-usd/plazo-fijo-manual")
def liquidez_usd_pf_manual(body: PlazoFijoManualBody):
    """Tasa de plazo fijo en dolares de un banco, cargada a mano desde el
    homebanking (v2.67; semanal, de los bancos que elija el usuario). Origen
    'manual' con su fecha. Repetir banco/plazo/fecha corrige la tasa."""
    import liquidez_usd
    con = _conectar()
    try:
        res = liquidez_usd.cargar_pf_manual(con, body.banco, body.tna, body.fecha, body.plazo_dias, body.notas)
        con.commit()
        return {"ok": True, **res}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


class TesisUmbralBody(BaseModel):
    tesis_tabla: str
    tesis_id: int
    indicador: str
    operador: str
    valor: float
    accion: str


@app.get("/api/tesis-umbrales")
def tesis_umbrales_listar(tesis_tabla: str, tesis_id: int):
    """Epica 12 Parte 1 (2026-09-12): umbrales de monitoreo de UNA
    tesis puntual (query params obligatorios, a diferencia de las 3
    bitacoras que traen todo de una) -- el front los pide bajo demanda
    por tesis, no de a miles como el resto. Ver tesis_umbrales.py."""
    con = _conectar()
    try:
        return listar_umbrales_de_tesis(con, tesis_tabla, tesis_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.post("/api/tesis-umbrales")
def tesis_umbrales_crear(body: TesisUmbralBody):
    con = _conectar()
    try:
        nuevo_id = crear_umbral(
            con, tesis_tabla=body.tesis_tabla, tesis_id=body.tesis_id,
            indicador=body.indicador, operador=body.operador,
            valor=body.valor, accion=body.accion,
        )
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.delete("/api/tesis-umbrales/{umbral_id}")
def tesis_umbrales_eliminar(umbral_id: int):
    con = _conectar()
    try:
        eliminar_umbral(con, umbral_id)
        return {"ok": True}
    finally:
        con.close()


@app.get("/api/umbrales-cruzados")
def umbrales_cruzados_endpoint(tesis_tabla: str | None = None, tesis_id: int | None = None):
    """Epica 12 Parte 2 (2026-09-13): evalua CADA umbral de
    `tesis_umbrales` contra el valor mas reciente de su indicador (ver
    alertas_umbrales.py) -- se recalcula en cada carga del dashboard,
    no hay nada cacheado ni programado por n8n para esto. Devuelve la
    evaluacion completa (no solo los cruzados), el front decide que
    mostrar. `tesis_tabla` opcional (cada bitacora pide solo lo suyo
    para el badge de todas sus tarjetas) + `tesis_id` opcional (una
    tarjeta puntual pidiendo el detalle de sus propios umbrales). Con el
    dato del indicador vencido (v2.51): `dato_vencido` true, `cruzado` null
    y lo que diria el dato viejo en `cruzado_dato_vencido`."""
    con = _conectar()
    try:
        return chequear_umbrales(con, tesis_tabla=tesis_tabla, tesis_id=tesis_id)
    finally:
        con.close()


@app.get("/api/macro-panel")
def macro_panel():
    """Panel de contexto macro para las solapas de Analisis (2026-09-09):
    inflacion AR (INDEC) + REM (BCRA), CPI EEUU (BLS), tasa y expectativa
    de la Fed (NY Fed + cme-fedwatch), riesgo pais Argentina (EMBI+,
    2026-09-11). Todo cacheado en `benchmarks_macro`
    (1 fila por clave, UPSERT) -- se refresca con cargar_benchmarks_macro.py,
    nunca se pega a las fuentes externas en cada request. `detalle` es el
    JSON parseado de detalle_json (horizontes del REM, distribucion de
    probabilidad de la Fed)."""
    import json as _json
    con = _conectar()
    try:
        out = {}
        for clave, valor_pct, fecha_dato, fuente, detalle_json in con.execute(
            "SELECT clave, valor_pct, fecha_dato, fuente, detalle_json FROM benchmarks_macro;"
        ):
            out[clave] = {
                "valor_pct": valor_pct,
                "fecha_dato": fecha_dato,
                "fuente": fuente,
                "detalle": _json.loads(detalle_json) if detalle_json else None,
            }
        return out
    finally:
        con.close()


@app.get("/api/riesgo-rv")
def riesgo_rv_endpoint():
    """Epica 19, Fase 4 (2026-09-22): correlacion (mapa de calor + pares
    redundantes), volatilidad anualizada, contribucion al riesgo por
    posicion y diversificacion efectiva -- ver correlacion_rv.py /
    retornos_rv.py. Reemplaza /api/correlacion-rv (Epica 11): retornos
    SEMANALES (antes diarios) y subyacente USD para CEDEARs (antes todo
    via MEP). Solo informativo, no decide nada."""
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        t = tenencias_rv(con, r["mep"], r["ccl"], bruto)
        pesos = {p["ticker"]: p["pct_rv"] / 100 for p in t["posiciones"]}
        salida = analisis_riesgo_rv(con, pesos)
        # Ticket ETF, Fase 2 (2026-12-09): bloque mensual contra ACWI para la
        # watchlist y los CEDEARs en cartera (riesgo_etf.py). Si falla, el resto
        # de la solapa sigue andando y el error queda a la vista.
        try:
            salida["etf"] = riesgo_etf.analisis_etf(con)
        except Exception as e:  # noqa: BLE001
            salida["etf"] = {"error": f"{type(e).__name__}: {e}"}
        return salida
    finally:
        con.close()


@app.get("/api/mezcla-rv")
def mezcla_rv_endpoint(
    pesos: str = Query(..., description="TICKER:PESO separados por coma, en %, que sumen 100. Ej.: ACWI:50,VIG:25,EFA:15,XLV:10"),
    desde: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
):
    """Ticket ETF, Fase 2 (2026-12-09): simulador de mezclas con cierres
    diarios en USD ajustados, rebalanceo mensual y ventana comun a todos los
    componentes (riesgo_etf.simular_mezcla). Calculo al vuelo, no guarda nada.
    Diagnostico, no pronostico."""
    con = _conectar()
    try:
        try:
            return riesgo_etf.mezcla(con, riesgo_etf.parsear_pesos(pesos), desde)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    finally:
        con.close()


@app.get("/api/exposicion-rv")
def exposicion_rv_endpoint(
    plan: str | None = Query(None, description="TICKER:PESO en %, que sumen 100. Ej.: ACWI:50,VIG:25,EFA:15,XLV:10"),
    monto_plan_usd: float | None = Query(None, gt=0),
    incluir_cartera: bool = Query(True),
):
    """Ticket ETF, Fase 4 (v2.77): exposicion consolidada del bloque de acciones
    -- cada ETF abierto por dentro (composicion_etf) mas las acciones sueltas:
    % por pais (EE.UU.) y por sector (salud total con el detalle por via), las
    10 mayores empresas sumando todas las vias y alertas (sector > tope de
    parametros_rv; top 3 de XLV > 40 %). Cartera actual y/o un plan
    (pesos x monto). Solo lee."""
    cartera = None
    if incluir_cartera:
        r = resumen()
        bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        if incluir_cartera:
            t = tenencias_rv(con, r["mep"], r["ccl"], bruto)
            cartera = {p["ticker"]: p["valor_usd"] for p in t["posiciones"]}
        try:
            pesos = riesgo_etf.parsear_pesos(plan) if plan else None
            return exposicion_rv.exposicion(con, cartera, pesos, monto_plan_usd)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    finally:
        con.close()


@app.get("/api/composicion-etf/{ticker}")
def composicion_etf_detalle(ticker: str):
    """Ticket ETF, Fase 4 (v2.77): composicion de un ETF (o accion) -- 10 mayores
    posiciones con su peso, reparto por pais y por sector, % EE.UU., salud y top 3."""
    con = _conectar()
    try:
        comp = exposicion_rv.leer_composicion(con, ticker.strip().upper())
        if comp is None:
            raise HTTPException(status_code=404, detail=f"{ticker.upper()} no tiene composición cargada")
        return exposicion_rv.resumen_composicion(comp)
    finally:
        con.close()


@app.get("/api/frontera-rv")
def frontera_rv_endpoint(
    tope_pct: float = Query(FRONTERA_TOPE_DEFAULT * 100, ge=5, le=100),
    ventana_sem: int = Query(FRONTERA_VENTANA_DEFAULT, ge=FRONTERA_VENTANA_MIN, le=520),
    desvio_pp: float = Query(5.0, ge=0.5, le=50),
    extra: str | None = Query(None, description="Tickers de la watchlist separados por coma; entran con peso actual 0."),
):
    """Epica 19, Fase 5 (2026-09-23): frontera eficiente de la RV en cartera
    -- minima varianza (guia principal), maximo Sharpe (referencia, sensible
    a retornos historicos) y la cartera actual, con tabla de desvios por
    activo. Calculo AL VUELO (patron de flujo_inmueble.py): no guarda nada,
    los insumos salen siempre de las posiciones actuales + `precios`. Ver
    frontera_rv.py. Solo informativo, nunca recomienda comprar/vender."""
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        t = tenencias_rv(con, r["mep"], r["ccl"], bruto)
        pesos = {p["ticker"]: p["pct_rv"] / 100 for p in t["posiciones"]}
        try:
            return analisis_frontera_rv(con, pesos, tope=tope_pct / 100, ventana_sem=ventana_sem, desvio_pp=desvio_pp,
                                        extra=(extra or "").split(","))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    finally:
        con.close()


class TesisInversionBody(BaseModel):
    motivo: str | None = None
    riesgo: str | None = None
    horizonte: str | None = None
    precio_objetivo: float | None = None
    criterio_venta: str | None = None
    peso_objetivo_pct: float | None = None
    # v2.31 (Ficha de posicion / cubetas)
    cubeta: Literal["valor_puro", "calidad", "mayor_riesgo"] | None = None
    valor_intrinseco_min: float | None = None
    valor_intrinseco_max: float | None = None
    margen_seguridad_req_pct: float | None = None
    proxima_revision: date | None = None
    tendencia_secular: str | None = None
    ventaja_competitiva: str | None = None
    pre_mortem: str | None = None
    alertas_sumar: str | None = None
    alertas_reducir: str | None = None


@app.post("/api/tesis/{ticker}")
def guardar_tesis(ticker: str, body: TesisInversionBody):
    """Tesis de inversion de un ticker (Epica 11, H3; UPDATE parcial
    desde v2.31). El usuario la completa a mano, no hay feed externo posible.

    UPDATE PARCIAL: solo se tocan los campos que VIAJAN en el body. Un
    campo ausente no se toca; uno que viaja explicitamente en `null` SI
    se borra (asi el formulario de rebalanceo, que manda todos sus campos
    con null en los vacios, se comporta igual que antes). Esto es lo que
    permite guardar la Ficha de posicion por secciones (Tesis / Valuacion
    / Alertas) sobre la misma fila sin pisar las demas. Si la fila no
    existe se crea. Los nombres de columna salen de los campos del modelo
    (whitelist), nunca del input del usuario."""
    campos = body.model_dump(exclude_unset=True)
    if campos.get("proxima_revision") is not None:
        campos["proxima_revision"] = campos["proxima_revision"].isoformat()

    # Validaciones de los campos de valuacion (v2.31). Los campos viejos
    # (peso_objetivo_pct, precio_objetivo...) no se validan aca: siempre
    # aceptaron lo que mandara el formulario de rebalanceo.
    for campo in ("valor_intrinseco_min", "valor_intrinseco_max"):
        if campos.get(campo) is not None and campos[campo] < 0:
            raise HTTPException(status_code=400, detail=f"'{campo}' no puede ser negativo")
    if campos.get("margen_seguridad_req_pct") is not None and not (0 <= campos["margen_seguridad_req_pct"] <= 100):
        raise HTTPException(status_code=400, detail="'margen_seguridad_req_pct' tiene que estar entre 0 y 100")

    con = _conectar()
    try:
        fila = con.execute("SELECT id FROM activos WHERE ticker = ?;", (ticker,)).fetchone()
        if fila is None:
            raise HTTPException(status_code=404, detail=f"Ticker {ticker!r} no existe en 'activos'")
        activo_id = fila[0]

        if "valor_intrinseco_min" in campos or "valor_intrinseco_max" in campos:
            actual = con.execute(
                "SELECT valor_intrinseco_min, valor_intrinseco_max FROM tesis_inversion WHERE activo_id = ?;",
                (activo_id,),
            ).fetchone() or (None, None)
            vmin = campos.get("valor_intrinseco_min", actual[0])
            vmax = campos.get("valor_intrinseco_max", actual[1])
            if vmin is not None and vmax is not None and vmin > vmax:
                raise HTTPException(status_code=400, detail="El valor intrínseco mínimo no puede ser mayor que el máximo")
        con.execute("INSERT OR IGNORE INTO tesis_inversion (activo_id) VALUES (?);", (activo_id,))
        if campos:
            sets = ", ".join(f"{col} = ?" for col in campos)
            con.execute(
                f"UPDATE tesis_inversion SET {sets}, actualizado_en = CURRENT_TIMESTAMP WHERE activo_id = ?;",
                (*campos.values(), activo_id),
            )
        con.commit()
        return {"ok": True, "ticker": ticker, "campos_actualizados": list(campos)}
    finally:
        con.close()


@app.get("/api/tesis/{ticker}")
def obtener_tesis(ticker: str):
    """La tesis completa de un ticker (todos los campos, None si no
    cargados) para precargar la Ficha de posicion. `existe`=False si el
    ticker todavia no tiene fila de tesis."""
    con = _conectar()
    try:
        return obtener_tesis_rv(con, ticker)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        con.close()


@app.get("/api/tenencias-rv")
def tenencias_rv_endpoint():
    """Solapa Analisis - Acciones (rediseño 2026-09-21, Fase 1): tenencias
    de Renta Variable con % de la RV, % del patrimonio BRUTO, cubeta,
    topes y KPIs. Patrimonio bruto = patrimonio_total + total_pasivos de
    /api/resumen (efectivo + inversiones + inmuebles, sin restar deuda) --
    se toma de ahi, no se recalcula. Ver tenencias_rv.py."""
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        return tenencias_rv(con, r["mep"], r["ccl"], bruto)
    finally:
        con.close()


@app.get("/api/composicion-rv")
def composicion_rv_endpoint():
    """Cubetas vs. banda objetivo, top 5 y concentracion por sector.
    Se arma sobre tenencias_rv (mismos numeros que /api/tenencias-rv)."""
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        return composicion_rv(con, tenencias_rv(con, r["mep"], r["ccl"], bruto))
    finally:
        con.close()


@app.get("/api/alertas-rv")
def alertas_rv_endpoint():
    """Alertas de la solapa Acciones (revision obligatoria a -30 %,
    indicadores en rojo / amarillo 2 lecturas seguidas, topes). Misma
    lista que alimenta el KPI "Alertas activas" -- ver alertas_rv.py."""
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        t = tenencias_rv(con, r["mep"], r["ccl"], bruto)
        return {
            "alertas": t["alertas"],
            "activas": t["kpis"]["alertas_activas"],
            "atenuadas": t["kpis"]["alertas_atenuadas"],
            "parametros": t["parametros"],
        }
    finally:
        con.close()


def _ejecutar_indicadores(fn):
    """404 si algo referenciado no existe, 400 si el dato no es valido."""
    con = _conectar()
    try:
        return fn(con)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


class IndicadorCrearBody(BaseModel):
    ticker: str
    nombre: str
    direccion: Literal["mayor_es_mejor", "menor_es_mejor", "rango"]
    umbral_verde: float
    umbral_rojo: float
    fuente: str | None = None
    frecuencia: str | None = None
    # v2.80: limites de arriba de un rango y lectura automatica
    umbral_verde_alto: float | None = None
    umbral_rojo_alto: float | None = None
    clave_auto: str | None = None


class IndicadorEditarBody(BaseModel):
    nombre: str | None = None
    fuente: str | None = None
    frecuencia: str | None = None
    direccion: Literal["mayor_es_mejor", "menor_es_mejor", "rango"] | None = None
    umbral_verde: float | None = None
    umbral_rojo: float | None = None
    umbral_verde_alto: float | None = None
    umbral_rojo_alto: float | None = None
    clave_auto: str | None = None
    activo: bool | None = None


class LecturaIndicadorBody(BaseModel):
    fecha: date
    valor: float


@app.get("/api/tesis-indicadores")
def tesis_indicadores_listar(ticker: str):
    """Indicadores de UNA posicion (activos y archivados) con su historial
    (mas reciente primero), estado actual y si lleva 2 amarillos seguidos."""
    return _ejecutar_indicadores(lambda con: indicadores_rv.listar_indicadores(con, ticker))


@app.post("/api/tesis-indicadores")
def tesis_indicadores_crear(body: IndicadorCrearBody):
    def _crear(con):
        nuevo_id = indicadores_rv.crear_indicador(
            con, ticker=body.ticker, nombre=body.nombre, direccion=body.direccion,
            umbral_verde=body.umbral_verde, umbral_rojo=body.umbral_rojo,
            fuente=body.fuente, frecuencia=body.frecuencia,
            umbral_verde_alto=body.umbral_verde_alto, umbral_rojo_alto=body.umbral_rojo_alto,
            clave_auto=body.clave_auto,
        )
        return {"ok": True, "id": nuevo_id}
    return _ejecutar_indicadores(_crear)


@app.put("/api/tesis-indicadores/{indicador_id}")
def tesis_indicadores_editar(indicador_id: int, body: IndicadorEditarBody):
    """UPDATE parcial (solo los campos que viajan). Si cambia la direccion o
    algun umbral, se recalcula el estado de todo el historial."""
    def _editar(con):
        indicadores_rv.actualizar_indicador(con, indicador_id, body.model_dump(exclude_unset=True))
        return {"ok": True, "id": indicador_id}
    return _ejecutar_indicadores(_editar)


@app.delete("/api/tesis-indicadores/{indicador_id}")
def tesis_indicadores_eliminar(indicador_id: int):
    """Borra el indicador Y todas sus lecturas. Para archivarlo sin perder
    nada: PUT con activo=false."""
    def _eliminar(con):
        indicadores_rv.eliminar_indicador(con, indicador_id)
        return {"ok": True}
    return _ejecutar_indicadores(_eliminar)


@app.post("/api/tesis-indicadores/{indicador_id}/historial")
def tesis_indicadores_cargar_lectura(indicador_id: int, body: LecturaIndicadorBody):
    """Una lectura por indicador y fecha: cargar la misma fecha corrige la
    anterior. Devuelve el estado calculado."""
    def _cargar(con):
        estado = indicadores_rv.cargar_lectura(con, indicador_id, body.fecha, body.valor)
        return {"ok": True, "estado": estado}
    return _ejecutar_indicadores(_cargar)


@app.post("/api/refrescar-indicadores-tesis")
def refrescar_indicadores_tesis(dry_run: bool = False):
    """Ticket ETF, Fase 6b (v2.80): carga la lectura de hoy de cada indicador
    de tesis activo con `clave_auto` (lectura_auto_tesis.py). Job semanal de
    n8n. Solo datos que ya estan en la base: no sale a la red (~1 s)."""
    return _ejecutar_indicadores(lambda con: lectura_auto_tesis.refrescar(con, escribir=not dry_run))


@app.get("/api/tesis-indicadores-claves")
def tesis_indicadores_claves():
    """Catalogo de claves de lectura automatica (para la pantalla)."""
    return {"claves": [{"clave": k, "lleva_parametro": v[0], "descripcion": v[1]}
                       for k, v in lectura_auto_tesis.CLAVES.items()]}


@app.delete("/api/tesis-indicadores/{indicador_id}/historial/{fecha}")
def tesis_indicadores_eliminar_lectura(indicador_id: int, fecha: str):
    def _eliminar(con):
        indicadores_rv.eliminar_lectura(con, indicador_id, fecha)
        return {"ok": True}
    return _ejecutar_indicadores(_eliminar)


@app.get("/api/screener-rv")
def screener_rv_endpoint():
    """Screener Graham-Plus (Fase 3): filas de cartera + watchlist con las compuertas
    C0-C3, estado de valor y margen, mas el Top 5 por margen de seguridad. Lee la
    base (fundamentales_rv), nunca le pega a Yahoo -- ver screener_rv.py."""
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        return screener(con, tenencias_rv(con, r["mep"], r["ccl"], bruto))
    finally:
        con.close()


@app.get("/api/valuacion-rv/{ticker}")
def valuacion_rv_endpoint(ticker: str):
    """Valuacion de UN ticker para la Ficha: Graham estricto vs Graham-Plus, valor
    intrinseco y estado de valor. Solo lee la base."""
    con = _conectar()
    try:
        salida = valuacion_de_ticker(con, ticker)
        # Ticket ETF, Fase 3 (v2.76): un ETF no tiene Graham; trae su valuacion propia.
        if salida.get("tipo_instrumento") == "etf" or valuacion_etf.es_etf(con, ticker.strip().upper()):
            salida["etf"] = valuacion_etf.valuacion_etf(con, ticker)
        return salida
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        con.close()


@app.get("/api/valuacion-etf")
def valuacion_etf_lista():
    """Ticket ETF, Fase 3 (v2.76): P/E contra su promedio de 20 anios con semaforo
    (<= 110 % verde, 110-130 % amarillo, > 130 % rojo = no se compra), dividendo,
    costo anual y patrimonio de cada ETF de la watchlist y de la cartera. Solo lee."""
    con = _conectar()
    try:
        return valuacion_etf.resumen_etf(con)
    finally:
        con.close()


@app.get("/api/valuacion-etf/ratios")
def valuacion_etf_ratios():
    """v2.78 (ratios historicos de valuacion, 2026-12-10): P/E del ETF / P/E de la
    referencia, mensual (EFA, IEMG, VIG, XLV contra el S&P 500; EFA, IEMG contra
    ACWI): hoy, promedio y desvio de 10 y 20 anios, percentil, z y semaforo
    (+-0,5 desvios; verde solo si 20 y 10 anios coinciden; rojo si las dos dan
    descuento chico; si no, amarillo -- decision del usuario 10-12). Series de
    per_etf_historia (worldperatio). Solo lee. Va antes de /{ticker}."""
    con = _conectar()
    try:
        return ratios_valuacion.ratios_valuacion(con)
    finally:
        con.close()


@app.get("/api/valuacion-etf/{ticker}")
def valuacion_etf_detalle(ticker: str):
    con = _conectar()
    try:
        if not valuacion_etf.es_etf(con, ticker.strip().upper()):
            raise HTTPException(status_code=404, detail=f"{ticker.upper()} no figura como ETF")
        return valuacion_etf.valuacion_etf(con, ticker)
    finally:
        con.close()


class PromedioPerBody(BaseModel):
    ticker: str
    anios: Literal[5, 10, 20]
    base: Literal["ttm", "forward"]
    per_promedio: float
    fuente: str
    fecha_dato: str
    nota: str | None = None


class LecturaPerBody(BaseModel):
    ticker: str
    base: Literal["ttm", "forward"]
    per: float
    fuente: str
    fecha: str
    nota: str | None = None


@app.post("/api/valuacion-etf/promedio")
def valuacion_etf_cargar_promedio(body: PromedioPerBody):
    """Carga a mano un promedio de 5/10/20 anios del P/E con fuente y fecha (una
    fila por carga; vale la mas reciente). Devuelve la valuacion actualizada."""
    con = _conectar()
    try:
        return valuacion_etf.cargar_promedio(con, body.ticker, body.anios, body.base, body.per_promedio, body.fuente,
                                             body.fecha_dato, body.nota)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        con.close()


@app.post("/api/valuacion-etf/lectura")
def valuacion_etf_cargar_lectura(body: LecturaPerBody):
    """Carga a mano una lectura del P/E de otra fuente (worldperatio, el emisor);
    las de yfinance las carga el job semanal."""
    con = _conectar()
    try:
        return valuacion_etf.cargar_lectura(con, body.ticker, body.base, body.per, body.fuente, body.fecha, body.nota)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        con.close()


@app.delete("/api/valuacion-etf/promedio")
def valuacion_etf_borrar_promedio(ticker: str, anios: int, base: str, fuente: str, fecha_dato: str):
    con = _conectar()
    try:
        valuacion_etf.borrar(con, "promedio", {"ticker": ticker, "anios": anios, "base": base, "fuente": fuente,
                                               "fecha_dato": fecha_dato})
        return {"ok": True}
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        con.close()


@app.delete("/api/valuacion-etf/lectura")
def valuacion_etf_borrar_lectura(ticker: str, fecha: str, base: str, fuente: str):
    con = _conectar()
    try:
        valuacion_etf.borrar(con, "lectura", {"ticker": ticker, "fecha": fecha, "base": base, "fuente": fuente})
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        con.close()


def _tickers_cartera(con) -> set[str]:
    mep, ccl = obtener_precio_fx(con, "USD_MEP"), obtener_precio_fx(con, "USD_CCL")
    return {p["ticker"] for p in calcular_ganancia_por_activo(con, mep, ccl)
            if p["tipo"] in ("accion", "cedear") and p["posicion_abierta"]}


class WatchlistCrearBody(BaseModel):
    ticker: str
    nombre: str | None = None
    cubeta_sugerida: Literal["valor_puro", "calidad", "mayor_riesgo"] | None = None
    notas: str | None = None
    rol: Literal["candidata", "referencia"] = "candidata"


class WatchlistEditarBody(BaseModel):
    nombre: str | None = None
    cubeta_sugerida: Literal["valor_puro", "calidad", "mayor_riesgo"] | None = None
    notas: str | None = None
    rol: Literal["candidata", "referencia"] | None = None


def _ejecutar_watchlist(fn):
    con = _conectar()
    try:
        return fn(con)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.get("/api/watchlist-rv")
def watchlist_rv_listar():
    return _ejecutar_watchlist(watchlist_rv.listar_watchlist)


@app.post("/api/watchlist-rv")
def watchlist_rv_agregar(body: WatchlistCrearBody):
    def _agregar(con):
        t = watchlist_rv.agregar(con, body.ticker, nombre=body.nombre, cubeta_sugerida=body.cubeta_sugerida,
                                 notas=body.notas, tickers_cartera=_tickers_cartera(con), rol=body.rol)
        return {"ok": True, "ticker": t}
    return _ejecutar_watchlist(_agregar)


@app.put("/api/watchlist-rv/{ticker}")
def watchlist_rv_editar(ticker: str, body: WatchlistEditarBody):
    """UPDATE parcial: solo los campos que viajan (uno en null explicito se borra)."""
    def _editar(con):
        watchlist_rv.actualizar(con, ticker, body.model_dump(exclude_unset=True))
        return {"ok": True}
    return _ejecutar_watchlist(_editar)


@app.delete("/api/watchlist-rv/{ticker}")
def watchlist_rv_eliminar(ticker: str):
    """Saca la candidata de la watchlist y borra su fila de fundamentales (si no es
    una posicion abierta)."""
    def _eliminar(con):
        watchlist_rv.eliminar(con, ticker, _tickers_cartera(con))
        return {"ok": True}
    return _ejecutar_watchlist(_eliminar)


FUNDAMENTALES_SCRIPT = "cargar_fundamentales_rv.py"
FUNDAMENTALES_TIMEOUT_COMPLETO_SEG = 900   # ~26 tickers x ~5 s de Yahoo + pausa entre tickers
FUNDAMENTALES_TIMEOUT_UNO_SEG = 120
_TICKER_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,14}$")
_fundamentales_lock = threading.Lock()


@app.post("/api/refrescar-fundamentales-rv")
def refrescar_fundamentales_rv(ticker: str | None = None):
    """Corre cargar_fundamentales_rv.py como subproceso (yfinance): sin `ticker`,
    todas las posiciones abiertas + la watchlist (con backup; unos 2 minutos); con
    `ticker`, solo ese (rapido, sin backup). Misma EXCEPCION deliberada a "solo
    lectura" que el resto de los refrescos. api.py NUNCA le pega a Yahoo en un GET: el
    unico camino es este POST, a demanda (sin cron). Una sola corrida a la vez (409).
    El script recibe `--db` explicito: siempre escribe en la base que esta sirviendo
    esta API."""
    if ticker is not None and not _TICKER_ARG_RE.match(ticker):
        raise HTTPException(status_code=400, detail=f"Ticker inválido: {ticker!r}")
    if not _fundamentales_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una actualización de fundamentales en curso")
    try:
        comando = [sys.executable, FUNDAMENTALES_SCRIPT, "--db", str(DB_PATH)]
        if ticker:
            comando += ["--ticker", ticker.upper()]
        try:
            resultado = subprocess.run(
                comando, cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=FUNDAMENTALES_TIMEOUT_UNO_SEG if ticker else FUNDAMENTALES_TIMEOUT_COMPLETO_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="la actualización de fundamentales no terminó a tiempo (timeout)")
    finally:
        _fundamentales_lock.release()
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-2000:]}
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


PRECIOS_RV_SCRIPT = "cargar_precios_rv.py"
PRECIOS_RV_TIMEOUT_UNO_SEG = 60
PRECIOS_RV_TIMEOUT_COMPLETO_SEG = 600   # ~25 tickers con la historia completa: ~2 min el 09-12
_series_rv_lock = threading.Lock()


@app.post("/api/refrescar-series-rv")
def refrescar_series_rv():
    """v2.75 (ticket de ETF): corre cargar_precios_rv.py entero -- cierres diarios
    ajustados desde el inicio y dividendos de los subyacentes de los CEDEARs en
    cartera + toda la watchlist (yfinance). Job diario de n8n a las 18:30 (despues
    del cierre de NY). Escribe solo lo que cambio; SIN backup propio: las dos
    tablas se rearman desde la fuente con el mismo script y el backup del dia ya
    lo dejo precios (18:05). Una corrida a la vez (409)."""
    if not _series_rv_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una actualización de series de RV en curso")
    try:
        try:
            resultado = subprocess.run(
                [sys.executable, PRECIOS_RV_SCRIPT, "--db", str(DB_PATH), "--estricto"],
                cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=PRECIOS_RV_TIMEOUT_COMPLETO_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="la actualización de series de RV no terminó a tiempo (timeout)")
    finally:
        _series_rv_lock.release()
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-2000:]}
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


VALUACION_ETF_SCRIPT = "cargar_valuacion_etf.py"
VALUACION_ETF_TIMEOUT_SEG = 300
_valuacion_etf_lock = threading.Lock()


@app.post("/api/refrescar-valuacion-etf")
def refrescar_valuacion_etf():
    """v2.76 (ticket de ETF, Fase 3): corre cargar_valuacion_etf.py -- P/E de 12
    meses (y proyectado si Yahoo lo da), costo anual, patrimonio y rendimiento de
    cada ETF de la watchlist y la cartera. Job SEMANAL de n8n. Solo agrega las
    filas del dia; sin backup propio. Una corrida a la vez (409)."""
    if not _valuacion_etf_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una actualización de la valuación de ETF en curso")
    try:
        try:
            resultado = subprocess.run(
                [sys.executable, VALUACION_ETF_SCRIPT, "--db", str(DB_PATH), "--estricto"],
                cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=VALUACION_ETF_TIMEOUT_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="la valuación de ETF no terminó a tiempo (timeout)")
    finally:
        _valuacion_etf_lock.release()
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-2000:]}
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


PER_HISTORIA_SCRIPT = "cargar_per_historia.py"
PER_HISTORIA_TIMEOUT_SEG = 180
_per_historia_lock = threading.Lock()


@app.post("/api/refrescar-per-historia")
def refrescar_per_historia():
    """v2.78: corre cargar_per_historia.py -- P/E mensual historico de ACWI (VT),
    EFA, IEMG (EEM), S&P 500 y XLV desde worldperatio. Job SEMANAL de n8n (junto
    al de valuacion). Reemplaza la serie de cada ticker; sin backup propio. Una
    corrida a la vez (409)."""
    if not _per_historia_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una actualización del P/E histórico en curso")
    try:
        try:
            resultado = subprocess.run(
                [sys.executable, PER_HISTORIA_SCRIPT, "--db", str(DB_PATH), "--estricto"],
                cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=PER_HISTORIA_TIMEOUT_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="el P/E histórico no terminó a tiempo (timeout)")
    finally:
        _per_historia_lock.release()
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-2000:]}
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


COMPOSICION_ETF_SCRIPT = "cargar_composicion_etf.py"
COMPOSICION_ETF_TIMEOUT_SEG = 600
_composicion_etf_lock = threading.Lock()


@app.post("/api/refrescar-composicion-etf")
def refrescar_composicion_etf():
    """v2.77 (ticket de ETF, Fase 4): corre cargar_composicion_etf.py -- tenencias,
    sectores y paises de cada ETF (archivos de iShares, Vanguard y State Street;
    si un emisor falla, el top 10 de yfinance marcado «parcial») y de las acciones
    en cartera. Job SEMANAL de n8n. Reemplaza la foto de cada ticker; una parcial
    no pisa una completa reciente. Sin backup propio. Una corrida a la vez (409)."""
    if not _composicion_etf_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una actualización de la composición de ETF en curso")
    try:
        try:
            resultado = subprocess.run(
                [sys.executable, COMPOSICION_ETF_SCRIPT, "--db", str(DB_PATH), "--estricto"],
                cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=COMPOSICION_ETF_TIMEOUT_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="la composición de ETF no terminó a tiempo (timeout)")
    finally:
        _composicion_etf_lock.release()
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-2000:]}
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


def _correr_loader_rv(script: str, ticker: str, timeout_seg: int) -> dict:
    resultado = subprocess.run(
        [sys.executable, script, "--db", str(DB_PATH), "--ticker", ticker],
        cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_seg,
    )
    return {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
            "stdout": resultado.stdout[-2000:], "stderr": resultado.stderr[-1000:]}


class SimularCompraBody(BaseModel):
    ticker: str
    monto_usd: float
    fuente_fondos: str   # "aporte_nuevo" o el ticker de una posicion a vender
    cubeta: Literal["valor_puro", "calidad", "mayor_riesgo"] | None = None
    sector: str | None = None
    forzar_actualizacion: bool = False   # re-descarga aunque ya haya datos del candidato


@app.post("/api/simular-compra-rv")
def simular_compra_rv_endpoint(body: SimularCompraBody):
    """Epica 19, Fase 4 (2026-09-22): Simulador de compra -- pesos, correlacion
    y riesgo ANTES/DESPUES de una compra hipotetica (ver simulador_rv.py).
    Herramienta de diagnostico, nunca dice comprar/vender. NO persiste nada
    salvo `guardar: true` (fila en `simulaciones_compra_rv`, v2.34).

    Asegura los datos del candidato ANTES de simular (7.2 del ticket:
    "dispara la carga a demanda... si hace falta"): solo corre los 2 loaders
    (cargar_fundamentales_rv.py / cargar_precios_rv.py, `--ticker` -- ad hoc,
    no hace falta que el candidato ya este en la watchlist) si el ticker
    todavia no tiene fila, o si `forzar_actualizacion`. Mismo lock y mismo
    patron de subproceso que /api/refrescar-fundamentales-rv: api.py nunca le
    pega a Yahoo en un GET, y nunca en cada simulacion si el dato ya esta."""
    try:
        ticker = watchlist_rv.normalizar_ticker(body.ticker)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # tenencias_rv es solo lectura local (sin red): se calcula UNA vez, antes
    # del fetch del candidato, y se reusa despues -- el fetch no cambia nada
    # de la cartera, solo trae datos SOBRE el candidato. Validar aca (monto,
    # fuente_fondos) ANTES de la red: sin esto, un pedido invalido (ej.
    # vender mas de lo que hay) igual gastaba unos segundos pegandole a
    # Yahoo antes de fallar.
    r = resumen()
    bruto = r["patrimonio_total"] + r["total_pasivos"]
    con = _conectar()
    try:
        t = tenencias_rv(con, r["mep"], r["ccl"], bruto)
    finally:
        con.close()
    try:
        simulador_rv.validar_entrada(t, body.monto_usd, body.fuente_fondos)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not _fundamentales_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay una actualización de datos en curso")
    try:
        con = _conectar()
        try:
            tiene_fund = con.execute("SELECT 1 FROM fundamentales_rv WHERE ticker = ?;", (ticker,)).fetchone() is not None
            tiene_precios = con.execute("SELECT 1 FROM precios_candidatas WHERE ticker = ? LIMIT 1;", (ticker,)).fetchone() is not None
        finally:
            con.close()
        try:
            if body.forzar_actualizacion or not tiene_fund:
                r1 = _correr_loader_rv(FUNDAMENTALES_SCRIPT, ticker, FUNDAMENTALES_TIMEOUT_UNO_SEG)
                if not r1["ok"]:
                    raise HTTPException(status_code=500, detail={"paso": "fundamentales", **r1})
            if body.forzar_actualizacion or not tiene_precios:
                r2 = _correr_loader_rv(PRECIOS_RV_SCRIPT, ticker, PRECIOS_RV_TIMEOUT_UNO_SEG)
                if not r2["ok"]:
                    raise HTTPException(status_code=500, detail={"paso": "precios", **r2})
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="la actualización de datos del candidato no terminó a tiempo (timeout)")
    finally:
        _fundamentales_lock.release()

    con = _conectar()
    try:
        try:
            resultado = simulador_rv.simular(con, t, ticker, body.monto_usd, body.fuente_fondos, body.cubeta, body.sector)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return resultado
    finally:
        con.close()


class GuardarSimulacionBody(BaseModel):
    ticker: str
    monto_usd: float
    fuente_fondos: str
    resultado: dict


@app.post("/api/simulaciones-compra-rv")
def guardar_simulacion_endpoint(body: GuardarSimulacionBody):
    """Guardado EXPLICITO (7.6 del ticket) de una simulacion YA CALCULADA --
    persiste tal cual el `resultado` que ya devolvio /api/simular-compra-rv,
    sin volver a simular ni tocar la red ni el lock. Separado a proposito de
    ese endpoint: "Guardar esta simulación" en la UI persiste EXACTO lo que
    esta en pantalla, no un recalculo que podria diferir (y que competiria
    por el lock de red con cualquier otra actualizacion en curso)."""
    con = _conectar()
    try:
        nuevo_id = simulador_rv.guardar_simulacion(con, body.ticker, body.monto_usd, body.fuente_fondos, body.resultado)
        return {"ok": True, "guardado_id": nuevo_id}
    finally:
        con.close()


def _datos_mercado_cedear_demo() -> dict:
    """Modo demo: la foto del cierre que guardo generar_demo.py (ver
    cedear_moneda.leer_cierre_demo), sin red."""
    f = cedear_moneda.leer_cierre_demo()
    ctx = {"panel": f["panel"], "fecha_dato": f["fecha_dato"], "mep": f["mep"], "ccl": f["ccl"],
           "precios_ny": f["precios_ny"], "ny_error": None}
    con = _conectar()
    try:
        ctx["umbral"] = leer_parametros(con)["umbral_cedear_solo_usd_pct"]
        ctx["ratios"] = cedear_moneda.leer_ratios(con)
    finally:
        con.close()
    return ctx


def _datos_mercado_cedear() -> dict:
    """Todo lo que hace falta para evaluar, bajado UNA sola vez por pedido:
    panel de CEDEARs + MEP (502 si fallan: sin puntas o sin MEP no hay nada que
    evaluar), umbral del caso B, y para la comparacion contra NY (Fase 2) el
    CCL, los paneles usa_stocks/usa_adrs y `ratios_cedear`. Si falla solo la
    parte de NY, la herramienta sigue andando sin ella (`ny_error`)."""
    if configuracion.es_demo():
        return _datos_mercado_cedear_demo()
    # Las 4 bajadas son independientes: en paralelo (en serie tardaban ~15 s,
    # medido 2026-09-25: panel 3,8 + MEP 2,4 + CCL 2,0 + paneles NY 7,3).
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_panel = pool.submit(cedear_moneda.obtener_panel_puntas)
        f_mep = pool.submit(obtener_mep)
        f_ccl = pool.submit(obtener_ccl)
        f_ny = pool.submit(cedear_moneda.obtener_precios_ny)
    try:
        panel, fecha_dato = f_panel.result()
        mep = f_mep.result()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo leer data912/dolarapi: {e}")
    ctx = {"panel": panel, "fecha_dato": fecha_dato, "mep": mep, "ccl": None, "precios_ny": None, "ny_error": None}
    try:
        ctx["ccl"] = f_ccl.result()
        ctx["precios_ny"] = f_ny.result()
    except Exception as e:
        ctx["ny_error"] = f"Sin comparacion contra NY: no se pudo leer data912 (usa_stocks/usa_adrs) o el CCL: {e}"
    con = _conectar()
    try:
        ctx["umbral"] = leer_parametros(con)["umbral_cedear_solo_usd_pct"]
        ctx["ratios"] = cedear_moneda.leer_ratios(con)
    finally:
        con.close()
    return ctx


def _evaluar_cedear(ticker: str, ctx: dict) -> dict:
    return cedear_moneda.evaluar_ticker(
        ticker, ctx["panel"], ctx["mep"]["venta"], ctx["umbral"],
        ratios=ctx["ratios"] if ctx["precios_ny"] is not None else None,
        precios_ny=ctx["precios_ny"], ccl=ctx["ccl"]["venta"] if ctx["ccl"] else None,
        precio_etf=cedear_moneda.precio_etf_yfinance)


def _envolver_cedear(evaluaciones, ctx: dict) -> dict:
    mep, ccl = ctx["mep"], ctx["ccl"]
    return {
        "evaluaciones": evaluaciones,
        "mep": {"venta": mep["venta"], "fecha_actualizacion": mep["fecha_actualizacion"], "fuente": "dolarapi.com (bolsa)"},
        "ccl": ({"venta": ccl["venta"], "fecha_actualizacion": ccl["fecha_actualizacion"],
                 "fuente": "dolarapi.com (contadoconliqui)"} if ccl else None),
        "fecha_dato": ctx["fecha_dato"],
        "fuera_de_horario": cedear_moneda.fuera_de_horario(ctx["fecha_dato"]),
        "consultado_en": cedear_moneda.ahora_ar(),
        "fuente": f"data912.com/live/{cedear_moneda.PANEL_CEDEARS} (punta vendedora)",
        "fuente_ny": f"data912.com/live/{'+'.join(cedear_moneda.PANELES_NY)} (ultimo operado); ETFs: yfinance",
        "ny_error": ctx["ny_error"],
        "ratios_cargados": len(ctx["ratios"]),
        "umbral_solo_usd_pct": ctx["umbral"],
        "desvio_max_vs_mep_pct": cedear_moneda.DESVIO_MAX_VS_MEP * 100,
        "desvio_max_ratio_pct": cedear_moneda.DESVIO_MAX_RATIO * 100,
    }


def _origen_cedears_cartera_watchlist() -> dict[str, set[str]]:
    """{ticker BYMA: {"cartera", "watchlist"}} de los CEDEARs con posicion
    abierta y de la watchlist (sin las acciones locales .BA)."""
    con = _conectar()
    try:
        mep_db, ccl_db = obtener_precio_fx(con, "USD_MEP"), obtener_precio_fx(con, "USD_CCL")
        cartera = {p["ticker"] for p in calcular_ganancia_por_activo(con, mep_db, ccl_db)
                   if p["tipo"] == "cedear" and p["posicion_abierta"]}
        watchlist = {w["ticker"] for w in watchlist_rv.listar_watchlist(con) if not w["ticker"].endswith(".BA")}
    finally:
        con.close()
    origen: dict[str, set[str]] = {}
    for t, o in [(t, "cartera") for t in cartera] + [(t, "watchlist") for t in watchlist]:
        origen.setdefault(cedear_moneda.ticker_byma(t), set()).add(o)
    return origen


@app.get("/api/cedear-moneda")
def cedear_moneda_todos():
    """"¿CEDEAR en pesos o en dolares?" para todos los CEDEARs en cartera
    (posicion abierta) + la watchlist, ordenado por spread (mayor primero,
    los que no se pudieron evaluar al final). Calculo en vivo, no guarda
    nada. Ver cedear_moneda.py."""
    ctx = _datos_mercado_cedear()
    origen = _origen_cedears_cartera_watchlist()
    evaluaciones = []
    for t in sorted(origen):
        ev = _evaluar_cedear(t, ctx)
        ev["origen"] = sorted(origen[t])
        evaluaciones.append(ev)
    evaluaciones.sort(key=lambda e: (e["spread_pct"] is None or e["estado"] != "ok", -(e["spread_pct"] or 0)))
    return _envolver_cedear(evaluaciones, ctx)


@app.get("/api/cedear-moneda/{ticker}")
def cedear_moneda_uno(ticker: str):
    """Evaluacion de UN CEDEAR (ticker BYMA en pesos, ej. NFLX; tambien
    acepta B.D o un ticker de Yahoo mapeado en TICKER_YAHOO_A_BYMA)."""
    if not _TICKER_ARG_RE.match(ticker or ""):
        raise HTTPException(status_code=400, detail=f"Ticker invalido: {ticker!r}")
    ctx = _datos_mercado_cedear()
    return _envolver_cedear([_evaluar_cedear(ticker, ctx)], ctx)


LIQUIDEZ_CEDEAR_SCRIPT = "registrar_liquidez_cedear.py"
LIQUIDEZ_CEDEAR_TIMEOUT_SEG = 180
_liquidez_cedear_lock = threading.Lock()


@app.post("/api/registrar-liquidez-cedear")
def registrar_liquidez_cedear():
    """Ticket ETF, Fase 6a (v2.79): corre registrar_liquidez_cedear.py -- foto
    diaria de puntas, spread, volumen y prima de los CEDEARs de la watchlist y
    la cartera. Job DIARIO de n8n en horario de rueda (p. ej. 15:30); fuera de
    la rueda o en un feriado no registra y responde ok. Una corrida a la vez (409)."""
    if not _liquidez_cedear_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Ya hay un registro de liquidez en curso")
    try:
        try:
            resultado = subprocess.run(
                [sys.executable, LIQUIDEZ_CEDEAR_SCRIPT, "--db", str(DB_PATH), "--estricto"],
                cwd=DATABASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=LIQUIDEZ_CEDEAR_TIMEOUT_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="el registro de liquidez no terminó a tiempo (timeout)")
    finally:
        _liquidez_cedear_lock.release()
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-2000:]}
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


@app.get("/api/costo-acceso-etf")
def costo_acceso_etf_endpoint(monto_usd: float = Query(1000, gt=0)):
    """Ticket ETF, Fase 6a (v2.79): costo total de acceso por CEDEAR de cada ETF
    candidato o en cartera (costo_acceso_etf.py, seccion 7c de las fichas):
    spread, prima, comision del broker mas barato, costo anual y brecha CCL/MEP
    aparte (riesgo, no costo), por ruta (pesos o especie D). En rueda, puntas en
    vivo; fuera de rueda, el promedio de 20 ruedas del registro. Solo lee."""
    from comisiones_brokers import comisiones_brokers
    con = _conectar()
    try:
        etf = [e for e in valuacion_etf.resumen_etf(con)["etf"] if e["rol"] in ("candidata", "cartera")]
        tickers = [cedear_moneda.ticker_byma(e["ticker"]) for e in etf]
        prom = liquidez_cedear.promedios(con, tickers)
        comision = costo_acceso_etf.comision_rv(comisiones_brokers(con))
        mep_db, ccl_db = obtener_precio_fx(con, "USD_MEP"), obtener_precio_fx(con, "USD_CCL")
    finally:
        con.close()
    ctx, error_mercado = None, None
    try:
        ctx = _datos_mercado_cedear()
    except HTTPException as e:
        error_mercado = str(e.detail)
    fuera = cedear_moneda.fuera_de_horario(ctx["fecha_dato"]) if ctx else True
    mep = ctx["mep"]["venta"] if ctx else mep_db
    ccl = (ctx["ccl"]["venta"] if ctx and ctx["ccl"] else ccl_db)
    filas = []
    for e, t in zip(etf, tickers):
        ev = _evaluar_cedear(t, ctx) if ctx else None
        fila = costo_acceso_etf.costo_acceso(t, ev, prom.get(t), comision, (e.get("fondo") or {}).get("expense_ratio_pct"),
                                             mep, ccl, monto_usd, bool(fuera))
        fila.update(ticker_etf=e["ticker"], rol=e["rol"])
        filas.append(fila)
    return {"monto_usd": monto_usd, "comision": comision, "mep": mep, "ccl": ccl,
            "brecha_pct": None if not mep or not ccl else round((ccl / mep - 1) * 100, 4),
            "fecha_dato": ctx["fecha_dato"] if ctx else None, "fuera_de_horario": bool(fuera),
            "error_mercado": error_mercado, "ruedas_promedio": liquidez_cedear.RUEDAS_PROMEDIO, "etf": filas}


@app.get("/api/cedear-caro-barato")
def cedear_caro_barato_endpoint():
    """Fase 3: CCL implicito de CADA CEDEAR con ratio contra la mediana del
    mercado (set de referencia con reglas explicitas, ver cedear_caro_barato.py),
    desvio contra KO, valor teorico y badge barato/caro. Una sola bajada de
    paneles para todo el universo. La referencia usa siempre el universo
    completo; `filas` trae todo y cada fila dice si es de cartera/watchlist.
    yfinance (ETFs sin data912) SOLO para cartera/watchlist: pedir los ~58 ETFs
    de golpe tardo 103 s con 10 fallas (2026-09-25). Calculo en vivo."""
    ctx = _datos_mercado_cedear()
    if ctx["ny_error"]:
        raise HTTPException(status_code=502, detail=ctx["ny_error"])
    origen = _origen_cedears_cartera_watchlist()
    mep, ccl = ctx["mep"]["venta"], ctx["ccl"]["venta"]
    evaluaciones = []
    for t in sorted(set(ctx["ratios"]) | set(origen)):
        ev = cedear_moneda.evaluar_ticker(
            t, ctx["panel"], mep, ctx["umbral"], ratios=ctx["ratios"], precios_ny=ctx["precios_ny"], ccl=ccl,
            precio_etf=cedear_moneda.precio_etf_yfinance if t in origen else None)
        ev["origen"] = sorted(origen.get(t, ()))
        evaluaciones.append(ev)
    con = _conectar()
    try:
        umbral_alerta = leer_parametros(con)["desvio_cedear_alerta_pct"]
    finally:
        con.close()
    fuera = cedear_moneda.fuera_de_horario(ctx["fecha_dato"])
    res = cedear_caro_barato.calcular(evaluaciones, mep, ccl, umbral_alerta, fuera)
    res["filas"].sort(key=lambda f: (f["desvio_vs_ref_pct"] is None, f["desvio_vs_ref_pct"] or 0))
    res.update(fecha_dato=ctx["fecha_dato"], consultado_en=cedear_moneda.ahora_ar(), mep=mep,
               fuente_ccl_bonos="dolarapi.com (contadoconliqui)")
    return res


class ParametroRvBody(BaseModel):
    valor: float | None


@app.get("/api/parametros-rv")
def parametros_rv_endpoint():
    con = _conectar()
    try:
        return listar_parametros(con)
    finally:
        con.close()


@app.put("/api/parametros-rv/{clave}")
def actualizar_parametro_rv(clave: str, body: ParametroRvBody):
    """Edita un parametro existente de `parametros_rv` (no crea claves).
    400 si el valor no es valido, 404 si la clave no existe."""
    con = _conectar()
    try:
        try:
            actualizar_parametro(con, clave, body.valor)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Parametro {clave!r} no existe")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "clave": clave, "valor": body.valor}
    finally:
        con.close()


@app.get("/api/rendimiento-serie")
def rendimiento_serie():
    """Rendimiento total de la cartera en el tiempo (Modified Dietz,
    2026-08-21) -- ver rendimiento.py para el método completo y sus
    límites reales (la serie arranca en la primera fecha con foto de
    cartera COMPLETA, hoy 2026-07-14 -- no es todo el historial, ver
    ESTADO_PWOS.md). `fechas_ancla_disponibles` se recalcula en cada
    request en vez de cachearse: correr `importador_precios.py` de
    nuevo agrega una fecha ancla nueva sola, sin tocar este endpoint."""
    con = _conectar()
    try:
        # Fuente: cierres mensuales manuales del usuario (cierres_mensuales,
        # cargados del sheet) -- ver rendimiento.py::serie_rendimiento_mensual
        # y ESTADO_PWOS.md 2026-09-03. La reconstruccion ledger+precios
        # (serie_rendimiento) quedo para el reporte de reconciliacion.
        tramos = serie_rendimiento_mensual(con)
        return [
            {
                "fecha_inicio": t["fecha_inicio"],
                "fecha_fin": t["fecha_fin"],
                "dias": t["dias"],
                "completo": t["completo"],
                "faltantes": t["faltantes"],
                "bmv_usd": t.get("bmv_usd"),
                "emv_usd": t.get("emv_usd"),
                "flujo_neto_usd": t.get("flujo_neto_usd"),
                "rendimiento_pct": t.get("rendimiento_pct"),
                "acumulado_pct": t.get("acumulado_pct"),
                "flujos": [
                    {"fecha": f["fecha"], "monto_usd": f["monto_usd"], "descripcion": f["descripcion"]}
                    for f in t.get("flujos", [])
                ],
            }
            for t in tramos
        ]
    finally:
        con.close()


@app.get("/api/inversiones-por-tipo")
def inversiones_por_tipo():
    """Subtotal + porcentaje de INVERSIONES por tipo de activo, para el grafico
    de composicion. Posiciones sin precio cargado se excluyen del subtotal
    (mismo criterio que dashboard.py) pero no rompen el calculo."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        posiciones = valorizar_posiciones(con, mep, ccl)

        subtotales: dict[str, float] = {}
        for f in posiciones:
            if f["valor_usd"] is None:
                continue
            subtotales[f["tipo"]] = subtotales.get(f["tipo"], 0.0) + f["valor_usd"]

        total = sum(subtotales.values())
        filas = [
            {
                "tipo": tipo,
                "valor_usd": round(valor, 2),
                "porcentaje": round(valor / total * 100, 1) if total else 0.0,
            }
            for tipo, valor in subtotales.items()
        ]
        filas.sort(key=lambda f: -f["valor_usd"])
        return filas
    finally:
        con.close()


@app.get("/api/composicion-rf-rv")
def composicion_rf_rv():
    """Subtotal + porcentaje de INVERSIONES agrupado en renta_fija /
    renta_variable / otro (ver valorizacion.categoria_activo). Es el
    indicador de mas alto nivel del dashboard sobre la cartera invertida
    (Tanda 1, 2026-08-07) -- el usuario hace seguimiento de este split como
    metrica principal de su estrategia (ver ESTADO_PWOS.md seccion 6)."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        posiciones = valorizar_posiciones(con, mep, ccl)

        subtotales: dict[str, float] = {}
        for f in posiciones:
            if f["valor_usd"] is None:
                continue
            categoria = categoria_activo(f["tipo"])
            subtotales[categoria] = subtotales.get(categoria, 0.0) + f["valor_usd"]

        total = sum(subtotales.values())
        filas = [
            {
                "categoria": categoria,
                "valor_usd": round(valor, 2),
                "porcentaje": round(valor / total * 100, 1) if total else 0.0,
            }
            for categoria, valor in subtotales.items()
            if valor > 1e-6  # omitir "otro" cuando no hay ninguna posicion sin clasificar
        ]
        filas.sort(key=lambda f: -f["valor_usd"])
        return filas
    finally:
        con.close()


@app.get("/api/por-contenedor")
def por_contenedor():
    """Patrimonio total (efectivo + inversiones) agrupado por contenedor
    (ALyC/broker) -- monto USD y porcentaje del total (Tanda 1,
    2026-08-07). Dinamico contra los contenedores que tengan saldo/
    posiciones reales hoy, no una lista fija de brokers -- si en el
    futuro se carga un contenedor nuevo (o uno viejo vuelve
    a tener actividad), aparece solo, sin tocar este endpoint."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        saldos = valorizar_saldos_cuenta(con, mep)
        posiciones = valorizar_posiciones(con, mep, ccl)

        subtotales: dict[str, float] = {}
        for f in saldos:
            subtotales[f["contenedor"]] = subtotales.get(f["contenedor"], 0.0) + f["valor_usd"]
        for f in posiciones:
            if f["valor_usd"] is None:
                continue
            subtotales[f["contenedor"]] = subtotales.get(f["contenedor"], 0.0) + f["valor_usd"]

        total = sum(subtotales.values())
        filas = [
            {
                "contenedor": contenedor,
                "valor_usd": round(valor, 2),
                "porcentaje": round(valor / total * 100, 1) if total else 0.0,
            }
            for contenedor, valor in subtotales.items()
            if abs(valor) > 1e-6
        ]
        filas.sort(key=lambda f: -f["valor_usd"])
        return filas
    finally:
        con.close()


def _nodo(clave: str, valor_usd: float, children: list[dict] | None = None) -> dict:
    """Nodo generico de arbol para el drill-down del dashboard (Tarea
    rediseño 2026-08-19). `clave` es el codigo estable (ticker, tipo de
    activo, contenedor, o una de las 3 categorias macro) -- el frontend
    ya resuelve la etiqueta legible y el color a partir de esa clave
    (mismos diccionarios TIPO_LABELS/CONTENEDOR_LABELS/CATEGORIA_LABELS
    que usaban los indicadores viejos, extendidos donde hacia falta) en
    vez de mandar el nombre ya traducido desde aca -- una sola fuente de
    verdad para las etiquetas, el mismo criterio que ya usaba app.js."""
    nodo = {"clave": clave, "valor_usd": round(valor_usd, 2)}
    if children:
        children = sorted(children, key=lambda c: -c["valor_usd"])
        nodo["children"] = children
    return nodo


def _hijos_por_ticker(posiciones: list[dict], filtro) -> list[dict]:
    """Agrupa posiciones (ya valorizadas) que cumplen `filtro(fila)` por
    ticker, sumando entre contenedores (una misma especie puede estar
    repartida en mas de un broker) -- son las hojas de nivel 3."""
    subtotales: dict[str, float] = {}
    for f in posiciones:
        if f["valor_usd"] is None or not filtro(f):
            continue
        subtotales[f["ticker"]] = subtotales.get(f["ticker"], 0.0) + f["valor_usd"]
    return [_nodo(ticker, valor) for ticker, valor in subtotales.items() if abs(valor) > 1e-6]


def _arbol_por_tipo(saldos: list[dict], posiciones: list[dict], inmuebles: list[dict]) -> dict:
    """Dimension 'Tipo de activo': Efectivo / Renta fija / Renta variable
    / Inmuebles en el nivel 1 -- mismos 3 baldes que ya usaba
    /api/composicion-rf-rv (valorizacion.categoria_activo), mas Efectivo
    (que ese endpoint no cubria porque solo miraba inversiones) y, desde
    2026-09-18, Inmuebles. Nivel 2 = por broker dentro de Efectivo, por
    propiedad dentro de Inmuebles, o por subtipo de activo
    (bono_soberano/on/lecap/.../accion/cedear -- el campo `tipo` que ya
    trae vista_posiciones, sin inventar una clasificacion nueva) dentro
    de RF/RV. Nivel 3 = ticker (o nada, para Inmuebles -- 2 niveles
    alcanzan, no hay una 3ra dimension debajo de cada propiedad).

    `inmuebles` es SIEMPRE valor BRUTO (valuacion x pct_propiedad, sin
    netear el pasivo asociado) -- mismo criterio que el resto de este
    arbol (ninguna otra rama neta un pasivo contra su activo, esta
    dimension es composicion de ACTIVOS, no patrimonio neto). Por eso
    el `total` que devuelve esta funcion queda, a proposito, por
    ENCIMA del patrimonio_total de /api/resumen en el monto de
    total_pasivos -- mismo patron ya documentado para el arbol
    'Riesgo' (`_arbol_por_riesgo`), que tambien difiere del total a
    proposito, por otro motivo. `pasivos` NO se agrega como rama propia
    aca: esta dimension se renderiza como donut (ver app.js::renderDonut,
    filtra `valor_usd > 0` y calcula fracciones de arco sobre el total)
    -- un valor negativo rompe esa geometria, no es solo un tema de
    gusto visual. Se resta unicamente en el escalar de /api/resumen."""
    efectivo_por_broker: dict[str, float] = {}
    for f in saldos:
        efectivo_por_broker[f["contenedor"]] = efectivo_por_broker.get(f["contenedor"], 0.0) + f["valor_usd"]
    hijos_efectivo = [_nodo(c, v) for c, v in efectivo_por_broker.items() if abs(v) > 1e-6]
    total_efectivo = sum(n["valor_usd"] for n in hijos_efectivo)

    hijos_rf = []
    for tipo in RENTA_FIJA:
        hijos_tipo = _hijos_por_ticker(posiciones, lambda f, t=tipo: f["tipo"] == t)
        if hijos_tipo:
            hijos_rf.append(_nodo(tipo, sum(n["valor_usd"] for n in hijos_tipo), hijos_tipo))
    total_rf = sum(n["valor_usd"] for n in hijos_rf)

    hijos_rv = []
    for tipo in RENTA_VARIABLE:
        hijos_tipo = _hijos_por_ticker(posiciones, lambda f, t=tipo: f["tipo"] == t)
        if hijos_tipo:
            hijos_rv.append(_nodo(tipo, sum(n["valor_usd"] for n in hijos_tipo), hijos_tipo))
    total_rv = sum(n["valor_usd"] for n in hijos_rv)

    # "otro" (tipos no clasificados en RF ni RV, ej. fci): mismo criterio
    # que /api/composicion-rf-rv, se omite si no hay ninguna posicion asi.
    hijos_otro = _hijos_por_ticker(
        posiciones, lambda f: f["tipo"] not in RENTA_FIJA and f["tipo"] not in RENTA_VARIABLE
    )
    total_otro = sum(n["valor_usd"] for n in hijos_otro)

    hijos_inmuebles = [_nodo(f["alias"], f["valor_usd_propio"]) for f in inmuebles if abs(f["valor_usd_propio"]) > 1e-6]
    total_inmuebles = sum(n["valor_usd"] for n in hijos_inmuebles)

    raiz_children = []
    if hijos_efectivo:
        raiz_children.append(_nodo("efectivo", total_efectivo, hijos_efectivo))
    if hijos_rf:
        raiz_children.append(_nodo("renta_fija", total_rf, hijos_rf))
    if hijos_rv:
        raiz_children.append(_nodo("renta_variable", total_rv, hijos_rv))
    if hijos_otro:
        raiz_children.append(_nodo("otro", total_otro, hijos_otro))
    if hijos_inmuebles:
        raiz_children.append(_nodo("inmuebles", total_inmuebles, hijos_inmuebles))

    total = total_efectivo + total_rf + total_rv + total_otro + total_inmuebles
    return _nodo("total", total, raiz_children)


def _arbol_por_broker(saldos: list[dict], posiciones: list[dict]) -> dict:
    """Dimension 'Broker': nivel 1 = contenedor (ALyC/broker), nivel 2 =
    'efectivo' (agregado, todas las cuentas/monedas de ese broker juntas
    -- el detalle por moneda queda para /api/efectivo si algun dia se
    engancha) + un nodo por ticker que tenga ese broker. Reemplaza/
    incluye a /api/por-contenedor (Tanda 1, 2026-08-07)."""
    efectivo_por_broker: dict[str, float] = {}
    pct_por_broker: dict[str, float] = {}
    for f in saldos:
        efectivo_por_broker[f["contenedor"]] = efectivo_por_broker.get(f["contenedor"], 0.0) + f["valor_usd"]
        pct_por_broker[f["contenedor"]] = f.get("pct_propiedad", 100.0)

    posiciones_por_broker: dict[str, dict[str, float]] = {}
    for f in posiciones:
        if f["valor_usd"] is None:
            continue
        por_ticker = posiciones_por_broker.setdefault(f["contenedor"], {})
        por_ticker[f["ticker"]] = por_ticker.get(f["ticker"], 0.0) + f["valor_usd"]

    contenedores = set(efectivo_por_broker) | set(posiciones_por_broker)
    raiz_children = []
    for contenedor in contenedores:
        hijos = []
        efectivo_valor = efectivo_por_broker.get(contenedor, 0.0)
        if abs(efectivo_valor) > 1e-6:
            # Contenedor compartido (ADR-032): el valor ya es la parte propia.
            pct = pct_por_broker.get(contenedor, 100.0)
            clave = "efectivo" if pct >= 100 else f"Efectivo ({pct:g}% del saldo real)"
            hijos.append(_nodo(clave, efectivo_valor))
        for ticker, valor in posiciones_por_broker.get(contenedor, {}).items():
            if abs(valor) > 1e-6:
                hijos.append(_nodo(ticker, valor))
        total_broker = sum(n["valor_usd"] for n in hijos)
        if hijos and abs(total_broker) > 1e-6:
            raiz_children.append(_nodo(contenedor, total_broker, hijos))

    total = sum(n["valor_usd"] for n in raiz_children)
    return _nodo("total", total, raiz_children)


def _arbol_por_riesgo(posiciones: list[dict], riesgo_por_ticker: dict[str, dict]) -> dict:
    """Dimension 'Riesgo' (scorecard propio, ver database/riesgo.py y
    ESTADO_PWOS.md): nivel 1 = bucket (Conservador/Moderado/Arriesgado/
    No verificable), nivel 2 = ticker. Efectivo NO participa de esta
    dimension -- el scorecard no lo cubre (sin riesgo de mercado en
    este sentido, mismo criterio que "Ganancia/perdida"), asi que el
    total de este arbol es menor al patrimonio total a proposito, no es
    un bug de agregacion."""
    por_bucket: dict[str, dict[str, float]] = {}
    for f in posiciones:
        if f["valor_usd"] is None:
            continue
        info = riesgo_por_ticker.get(f["ticker"])
        bucket = info["bucket"] if info else RIESGO_SIN_DATO
        por_ticker = por_bucket.setdefault(bucket, {})
        por_ticker[f["ticker"]] = por_ticker.get(f["ticker"], 0.0) + f["valor_usd"]

    raiz_children = []
    for bucket, por_ticker in por_bucket.items():
        hijos = [_nodo(ticker, valor) for ticker, valor in por_ticker.items() if abs(valor) > 1e-6]
        if hijos:
            raiz_children.append(_nodo(bucket, sum(n["valor_usd"] for n in hijos), hijos))

    total = sum(n["valor_usd"] for n in raiz_children)
    return _nodo("total", total, raiz_children)


@app.get("/api/composicion-jerarquica")
def composicion_jerarquica():
    """Arbol de composicion de cartera para el drill-down del dashboard
    (Tarea rediseño 2026-08-19, + dimension 'Riesgo' 2026-08-22) -- las
    3 dimensiones que ofrece el selector del panel izquierdo, calculadas
    juntas en una sola llamada (mismos datos de origen, costo marginal
    de calcular cada dimension adicional es minimo). Reemplaza a
    /api/composicion-rf-rv, /api/inversiones-por-tipo y
    /api/por-contenedor como fuente del panel de composicion -- esos 3
    endpoints quedan sin uso en el frontend nuevo, no se borraron del
    backend (podrian servir para otra cosa, y no rompen nada estando
    quietos)."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        ccl = obtener_precio_fx(con, "USD_CCL")
        saldos = valorizar_saldos_cuenta(con, mep)
        posiciones = valorizar_posiciones(con, mep, ccl)
        riesgo_por_ticker = calcular_riesgo_por_ticker(con)
        inmuebles = listar_valor_inmuebles(con)
        return {
            "tipo_activo": _arbol_por_tipo(saldos, posiciones, inmuebles),
            "broker": _arbol_por_broker(saldos, posiciones),
            "riesgo": _arbol_por_riesgo(posiciones, riesgo_por_ticker),
        }
    finally:
        con.close()


@app.get("/api/eventos-flujo-fondos-bonos")
def eventos_flujo_fondos_bonos():
    """Eventos individuales de pago futuro de renta fija, SIN agregar por
    mes (Tarea rediseño 2026-08-19) -- para la tabla del panel de flujo
    de pagos, que se filtra en el frontend sobre estos datos ya traidos
    (un clic en una barra del grafico no dispara una consulta nueva).
    Mismos campos que ya definimos para este panel: ticker, fecha_pago,
    tipo_pago, monto_usd, es_estimado, tipo_instrumento, legislacion, +
    riesgo_bucket (2026-08-22, activa el filtro "Riesgo" del panel).
    Reusa vista_flujo_fondos_bonos (misma fuente que el endpoint mensual
    /api/flujo-fondos-bonos, que sigue existiendo para el grafico de
    barras) - no reimplementa el calculo de conversion a USD aca.

    `otros_usd` (2026-09-17): se suman tambien los
    eventos de ingreso pasivo REAL (interes de plazo fijo, alquiler) --
    `ticker` pasa a ser el nombre del contenedor para estas filas (no
    hay ticker real), y sin `tipo_instrumento`/`legislacion`/riesgo de
    bono -- `riesgo_bucket` cae a RIESGO_SIN_DATO, mismo criterio que un
    ticker sin score todavia (no hay concepto de riesgo de bono para un
    interes bancario)."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        riesgo_por_ticker = calcular_riesgo_por_ticker(con)
        filas = con.execute("""
            SELECT ticker, fecha_pago, tipo_pago, monto_usd, es_estimado,
                   tipo_instrumento, legislacion
            FROM vista_flujo_fondos_bonos
            ORDER BY fecha_pago;
        """).fetchall()
        eventos = [
            {
                "ticker": ticker,
                "fecha_pago": fecha_pago,
                "tipo_pago": tipo_pago,
                "monto_usd": round(monto_usd, 2),
                "es_estimado": bool(es_estimado),
                "tipo_instrumento": tipo_instrumento,
                "legislacion": legislacion,
                "riesgo_bucket": riesgo_por_ticker.get(ticker, {}).get("bucket", RIESGO_SIN_DATO),
            }
            for ticker, fecha_pago, tipo_pago, monto_usd, es_estimado, tipo_instrumento, legislacion in filas
        ]
        mes_desde = configuracion.hoy().replace(day=1).strftime("%Y-%m")
        eventos.extend(
            {
                "ticker": otro["concepto"],
                "fecha_pago": otro["fecha"],
                "tipo_pago": "otros",
                "monto_usd": otro["monto_usd"],
                "es_estimado": otro["es_estimado"],
                "tipo_instrumento": None,
                "legislacion": None,
                "riesgo_bucket": RIESGO_SIN_DATO,
            }
            for otro in flujos_otros_pasivos(con, mep, mes_desde)
        )
        eventos.sort(key=lambda e: e["fecha_pago"])
        return eventos
    finally:
        con.close()


@app.get("/api/efectivo")
def efectivo():
    """Detalle de cada cuenta de efectivo valorizada en USD."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        saldos = valorizar_saldos_cuenta(con, mep)
        return [
            {"concepto": f["concepto"], "valor_usd": round(f["valor_usd"], 2)}
            for f in saldos
        ]
    finally:
        con.close()


@app.get("/api/efectivo-por-contenedor")
def efectivo_por_contenedor():
    """Saldo de efectivo en moneda NATIVA por contenedor y slot de cuenta
    (disponible/caucionado x ARS/USD + USD cable) -- para cruzar contra
    cada app de broker. No convierte a USD (para eso esta /api/efectivo).
    Un slot en null = ese contenedor no tiene esa cuenta."""
    con = _conectar()
    try:
        return saldos_nativos_por_contenedor(con)
    finally:
        con.close()


@app.get("/api/flujo-fondos-bonos")
def flujo_fondos_bonos():
    """Flujo de fondos futuro de renta fija por mes calendario, en USD
    -- interés vs. amortización por separado (Tarea nueva, 2026-08-12).
    Reusa vista_flujo_fondos_mensual (que a su vez reusa
    cronograma_pagos_bonos + bonos_referencia + vista_posiciones), no
    reimplementa el calculo aca. `tiene_estimado`: true si algun monto
    del mes es un pago en ARS convertido al MEP de HOY (tipo de cambio
    futuro desconocido) -- no se mezcla sin distincion con lo que ya es
    una cifra cierta en USD.

    `otros_usd` (2026-09-17): ingreso pasivo REAL ya
    cobrado en bancos/billeteras (interés de plazo fijo, alquiler) --
    mismo `flujos_otros_pasivos` que ya usa /api/calendario-flujo, sin
    reimplementar el filtro/exclusion en un tercer lugar."""
    con = _conectar()
    try:
        mep = obtener_precio_fx(con, "USD_MEP")
        filas = con.execute(
            "SELECT mes, tipo_pago, es_estimado, monto_usd FROM vista_flujo_fondos_mensual;"
        ).fetchall()

        por_mes: dict[str, dict] = {}
        for mes, tipo_pago, es_estimado, monto_usd in filas:
            fila = por_mes.setdefault(
                mes, {"mes": mes, "interes_usd": 0.0, "amortizacion_usd": 0.0, "otros_usd": 0.0, "tiene_estimado": False}
            )
            fila[f"{tipo_pago}_usd"] += monto_usd
            fila["tiene_estimado"] = fila["tiene_estimado"] or bool(es_estimado)

        mes_desde = configuracion.hoy().replace(day=1).strftime("%Y-%m")
        for otro in flujos_otros_pasivos(con, mep, mes_desde):
            fila = por_mes.setdefault(
                otro["fecha"][:7],
                {"mes": otro["fecha"][:7], "interes_usd": 0.0, "amortizacion_usd": 0.0, "otros_usd": 0.0, "tiene_estimado": False},
            )
            fila["otros_usd"] += otro["monto_usd"]
            fila["tiene_estimado"] = fila["tiene_estimado"] or otro["es_estimado"]

        resultado = sorted(por_mes.values(), key=lambda f: f["mes"])
        for f in resultado:
            f["interes_usd"] = round(f["interes_usd"], 2)
            f["amortizacion_usd"] = round(f["amortizacion_usd"], 2)
            f["otros_usd"] = round(f["otros_usd"], 2)
            f["total_usd"] = round(f["interes_usd"] + f["amortizacion_usd"] + f["otros_usd"], 2)
        return resultado
    finally:
        con.close()


@app.post("/api/dry-run/{broker}")
def dry_run(broker: str):
    """Dispara el dry-run de solo lectura de un broker como subproceso
    (Tarea 8.2, pensado para n8n) y devuelve su salida. NUNCA inserta en
    pwos.db: el dry-run en si ya es de solo lectura por diseno, y este
    endpoint no tiene ningun camino hacia insertar_movimientos.py /
    importar_incremental (la insercion real siempre queda para que el usuario
    la corra a mano, con confirmacion explicita)."""
    script = DRY_RUN_SCRIPTS.get(broker)
    if script is None:
        raise HTTPException(
            status_code=400,
            detail=f"broker invalido: {broker!r}. Validos: {sorted(DRY_RUN_SCRIPTS)}",
        )

    try:
        resultado = subprocess.run(
            [sys.executable, script],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=DRY_RUN_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=f"dry-run de {broker} no termino en {DRY_RUN_TIMEOUT_SEG}s (timeout)",
        )

    cuerpo = {
        "broker": broker,
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


RAVA_REFRESH_SCRIPT = "cargar_bonos_referencia_flujo.py"
RAVA_REFRESH_TIMEOUT_SEG = 120  # 22 tickers x 2 llamados a Rava c/u, con margen


@app.post("/api/refrescar-bonos-rava")
def refrescar_bonos_rava():
    """Corre cargar_bonos_referencia_flujo.py como subproceso (Epica 9,
    Tarea 9.3, pensado para n8n semanal). EXCEPCION DELIBERADA a la
    regla de "solo lectura" del resto de este archivo -- a diferencia
    de /api/dry-run/{broker}, este endpoint SI escribe en pwos.db (UPSERT
    real vía la logica ya verificada del script, no una insercion nueva
    aca). Justificado porque bonos_referencia/cronograma_pagos_bonos son
    datos de referencia (clasificacion, cronograma de pagos publicado),
    no el ledger de movimientos/operaciones -- no hay ambiguedad de
    deduplicacion ni juicio humano que hacer para cargarlos, mismo
    criterio de "automatizar lo que ya se pueda automatizar con
    confianza" de la Epica 8. El script ya es tolerante a fallos por
    ticker y hace su propio backup antes de escribir."""
    try:
        resultado = subprocess.run(
            [sys.executable, RAVA_REFRESH_SCRIPT],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=RAVA_REFRESH_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=f"refresco de bonos Rava no termino en {RAVA_REFRESH_TIMEOUT_SEG}s (timeout)",
        )

    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


MERCADO_BONOS_REFRESH_SCRIPT = "cargar_mercado_renta_fija_rava.py"
MERCADO_BONOS_REFRESH_TIMEOUT_SEG = 90  # 1 llamado a Rava (~890 especies) + calculo
                                        # in-process de precio_limpio/paridad (sin red extra)


@app.post("/api/refrescar-mercado-bonos")
def refrescar_mercado_bonos():
    """Corre cargar_mercado_renta_fija_rava.py como subproceso. Refresca
    el snapshot de TODO el universo de renta fija de Rava
    (mercado_renta_fija_rava, ~890 especies) -- la fuente del panel
    "Mercado de bonos" y del precio de referencia del simulador
    (Opcion B: tabla cacheada, n8n la refresca en horario de mercado).

    Misma EXCEPCION deliberada a "solo lectura" que /api/refrescar-bonos-rava:
    escribe en pwos.db, pero es un UPSERT sobre una tabla de mercado
    100% derivada de Rava, re-ejecutable, sin FK, sin juicio humano. El
    script hace su transaccion unica con rollback + integrity_check
    post-commit (NO copia completa de la base: correria decenas de veces
    por dia, ver su docstring)."""
    try:
        resultado = subprocess.run(
            [sys.executable, MERCADO_BONOS_REFRESH_SCRIPT],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=MERCADO_BONOS_REFRESH_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=f"refresco de mercado de bonos no termino en {MERCADO_BONOS_REFRESH_TIMEOUT_SEG}s (timeout)",
        )

    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


PRECIOS_REFRESH_SCRIPT = "importador_precios.py"
PRECIOS_REFRESH_TIMEOUT_SEG = 60  # dolarapi.com (MEP/CCL) + data912.com (paneles de acciones/CEDEARs/bonos)


@app.post("/api/refrescar-precios")
def refrescar_precios():
    """Corre importador_precios.py como subproceso (2026-09-13,
    encontrado que `precios` llevaba 9 dias sin actualizarse -- ver
    ESTADO_PWOS.md, ya le habia pasado antes el 2026-08-31). A
    diferencia de refrescar-mercado-bonos/refrescar-macro, este NUNCA
    estuvo wireado a nada -- desde que se escribio (Tarea 6, 2026-07-14)
    fue "manual bajo demanda", sin API ni cron. Usa solo fuentes
    publicas (dolarapi.com, data912.com), sin credenciales de Windows
    -- sin motivo tecnico para no automatizarlo, a diferencia de
    enriquecer_mercado_bonos.py (necesita credenciales de la API de un broker del
    Credential Manager, inaccesible desde el contenedor Linux).

    Misma EXCEPCION deliberada a "solo lectura" que el resto de los
    refrescos: UPSERT (`INSERT OR IGNORE` sobre `UNIQUE(activo_id,
    fecha)`, correr esto de nuevo el mismo dia es un no-op), con su
    propio backup + integrity_check."""
    try:
        resultado = subprocess.run(
            [sys.executable, PRECIOS_REFRESH_SCRIPT],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=PRECIOS_REFRESH_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=f"refresco de precios no termino en {PRECIOS_REFRESH_TIMEOUT_SEG}s (timeout)",
        )

    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


PUESTA_AL_DIA_SCRIPT = "puesta_al_dia.py"
PUESTA_AL_DIA_TIMEOUT_SEG = 900  # peor caso: hueco grande de renta fija (Rava, 1,5 s por ticker) + reejecucion del job macro
_puesta_al_dia_lock = threading.Lock()


@app.post("/api/puesta-al-dia")
def puesta_al_dia():
    """Puesta al dia de jobs (2026-09-24, ver puesta_al_dia.py): recupera desde la
    fuente lo que los jobs de n8n no pudieron cargar por PC apagada/suspendida.
    Lo dispara un workflow HORARIO de n8n. Idempotente: si no falta nada es un
    no-op real (sin backup, sin escritura, sin red). Devuelve el resultado en
    JSON (`rellenos`, `pendientes`, `alertas`, `errores`); 409 si ya hay una
    corrida en curso (una corrida larga no debe pisarse con la del tick siguiente).
    Un crash o timeout del script devuelve 500/504: lo captura el workflow de alertas."""
    if not _puesta_al_dia_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="ya hay una puesta al dia en curso")
    try:
        try:
            resultado = subprocess.run(
                [sys.executable, PUESTA_AL_DIA_SCRIPT], cwd=DATABASE_DIR, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=PUESTA_AL_DIA_TIMEOUT_SEG,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail=f"la puesta al dia no termino en {PUESTA_AL_DIA_TIMEOUT_SEG}s (timeout)")
        lineas = [l for l in resultado.stdout.strip().splitlines() if l.strip()]
        if resultado.returncode != 0 or not lineas:
            raise HTTPException(status_code=500, detail={"returncode": resultado.returncode, "stderr": resultado.stderr[-2000:],
                                                          "stdout": resultado.stdout[-1000:]})
        try:
            return json.loads(lineas[-1])
        except json.JSONDecodeError:
            raise HTTPException(status_code=500, detail={"error": "la ultima linea de salida no es JSON", "stdout": resultado.stdout[-1000:]})
    finally:
        _puesta_al_dia_lock.release()


@app.get("/api/puesta-al-dia/log")
def puesta_al_dia_log(limite: int = Query(50, ge=1, le=500)):
    """Ultimas filas de la bitacora `puesta_al_dia_log` (que se relleno, de que fuente, alertas emitidas)."""
    con = _conectar()
    try:
        cols = ["id", "ejecucion", "tarea", "accion", "fecha_dato", "filas", "fuente", "detalle", "creado_en"]
        filas = con.execute(f"SELECT {', '.join(cols)} FROM puesta_al_dia_log ORDER BY id DESC LIMIT ?;", (limite,)).fetchall()
        return [dict(zip(cols, f)) for f in filas]
    finally:
        con.close()


MACRO_REFRESH_SCRIPT = "cargar_benchmarks_macro.py"
MACRO_REFRESH_TIMEOUT_SEG = 120  # xlsx del BCRA + BLS + NY Fed + cme-fedwatch + yfinance
# 05-12: un solo cargador macro por vez (benchmarks, indicadores, backfill).
# A las 19 h la corrida de n8n se trabo con dos manuales lanzadas encima
# ("database is locked"), y las dos manuales, en paralelo, pasaron los 300 s.
# La segunda llamada recibe 409 y no arranca otro subproceso.
_cargador_macro_lock = threading.Lock()


def _tomar_cargador_macro(que: str) -> None:
    if not _cargador_macro_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=f"ya hay un cargador macro en curso; {que} no se corre encima")


def _anotar_corrida_fallida(origen: str, desde, error: str, tanda: int | None = None) -> None:
    """v2.52: la corrida entera de un cargador fallo (timeout, traceback,
    conexion cortada) -> error en indicadores_cargas para cada indicador de ese
    camino que no llego a registrar nada. Nunca tapa el error original."""
    try:
        con = _conectar()
        try:
            with con:
                cargas_macro.registrar_corrida_fallida(
                    con, origen, cargas_macro.indicadores_del_camino(con, origen, tanda), desde, error)
        finally:
            con.close()
    except Exception as e:
        print(f"(no se pudo anotar la corrida fallida de {origen}: {type(e).__name__}: {e})")


@app.post("/api/refrescar-macro")
def refrescar_macro():
    """Corre cargar_benchmarks_macro.py como subproceso -- refresca
    `benchmarks_macro` (inflacion AR + REM, CPI EEUU, Fed, devaluacion,
    S&P 500, riesgo pais EMBI+) para el header del dashboard y el panel macro de las solapas
    de Analisis. Misma excepcion deliberada a "solo lectura" que
    /api/refrescar-mercado-bonos: UPSERT sobre una tabla de referencia
    100% derivada de fuentes externas, re-ejecutable, tolerante a fallos
    por benchmark. No necesita credenciales (todas las fuentes son
    publicas sin key) -- corre bien dentro del contenedor. Pensado para
    n8n, cadencia diaria. 409 si ya corre otro cargador macro."""
    _tomar_cargador_macro("el refresco de benchmarks")
    try:
        return _refrescar_macro()
    finally:
        _cargador_macro_lock.release()


def _refrescar_macro() -> dict:
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run(
            [sys.executable, MACRO_REFRESH_SCRIPT, "--db", str(DB_PATH)],  # la base de la API (regla --db, 04-12)
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=MACRO_REFRESH_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        _anotar_corrida_fallida("benchmarks", desde, f"la corrida no termino en {MACRO_REFRESH_TIMEOUT_SEG}s (timeout)")
        raise HTTPException(
            status_code=504,
            detail=f"refresco macro no termino en {MACRO_REFRESH_TIMEOUT_SEG}s (timeout)",
        )
    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        _anotar_corrida_fallida("benchmarks", desde, "la corrida termino con error: "
                                + (resultado.stderr.strip().splitlines() or ["sin detalle"])[-1][:300])
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


ECONOMIA_REAL_SCRIPT = "cargar_indicadores_economia_real.py"
ECONOMIA_REAL_TIMEOUT_SEG = 180  # SIPA solo pesa ~29MB, + xlsx del BCRA/INDEC -- mas margen que refrescar-macro


@app.post("/api/refrescar-indicadores-economia-real")
def refrescar_indicadores_economia_real():
    """Corre cargar_indicadores_economia_real.py como subproceso --
    refresca los 5 indicadores de economia real argentina (Epica 16,
    2026-09-15: patentamientos DNRPA, construccion ISAC, empleo privado
    SIPA, mora de hogares BCRA, industria EMI) en `benchmarks_macro` +
    `macro_historico`. A diferencia de /api/refrescar-macro (diario),
    esto es cadencia MENSUAL -- pensado para un Schedule Trigger de n8n
    propio, separado del resto (los datos no cambian entre corridas del
    mismo mes, correrlo mas seguido no aporta nada)."""
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run(
            [sys.executable, ECONOMIA_REAL_SCRIPT],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=ECONOMIA_REAL_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        _anotar_corrida_fallida("economia_real", desde, f"la corrida no termino en {ECONOMIA_REAL_TIMEOUT_SEG}s (timeout)")
        raise HTTPException(
            status_code=504,
            detail=f"refresco de indicadores de economia real no termino en {ECONOMIA_REAL_TIMEOUT_SEG}s (timeout)",
        )
    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        _anotar_corrida_fallida("economia_real", desde, "la corrida termino con error: "
                                + (resultado.stderr.strip().splitlines() or ["sin detalle"])[-1][:300])
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


ZPINDEX_SCRIPT = "cargar_zpindex.py"
# 3 PDF (~1-1.5MB c/u) + 1 HEAD por mes hacia atras (hasta 12) por region, y si no aparece, 9 variantes en los
# ultimos 3 meses. Zonaprop tarda ~3 s por HEAD: Cordoba sin publicar desde 2026-03 lleva ~26 s y las 3 regiones
# ~40 s (medido 2026-11-19, v2.59); 90 s quedaba justo.
ZPINDEX_TIMEOUT_SEG = 180


@app.post("/api/refrescar-zpindex")
def refrescar_zpindex():
    """Corre cargar_zpindex.py como subproceso -- refresca el precio de
    venta USD/m2 de Zonaprop (CABA, Cordoba, Rosario) en
    `benchmarks_macro`, sin `macro_historico` (Epica 16, 2026-09-15:
    la fuente no publica serie pasada, "arranca de cero"). Cadencia
    MENSUAL -- mismo criterio que /api/refrescar-indicadores-economia-
    real, Schedule Trigger de n8n propio."""
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run(
            [sys.executable, ZPINDEX_SCRIPT],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=ZPINDEX_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        _anotar_corrida_fallida("zpindex", desde, f"la corrida no termino en {ZPINDEX_TIMEOUT_SEG}s (timeout)")
        raise HTTPException(
            status_code=504,
            detail=f"refresco de zpindex no termino en {ZPINDEX_TIMEOUT_SEG}s (timeout)",
        )
    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        _anotar_corrida_fallida("zpindex", desde, "la corrida termino con error: "
                                + (resultado.stderr.strip().splitlines() or ["sin detalle"])[-1][:300])
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


INMOBILIARIO_SCRIPT = "cargar_inmobiliario_cierre.py"
# ~14 paginas/Excel del Colegio de Escribanos (2 de la categoria, 12 posts + 13 xls) + listado, pagina y PDF de
# UCEMA (~230 KB, 30 paginas): ~1-2 min medido el 2026-11-20 (v2.60).
INMOBILIARIO_TIMEOUT_SEG = 240


@app.post("/api/refrescar-inmobiliario")
def refrescar_inmobiliario():
    """Corre cargar_inmobiliario_cierre.py (v2.60, precios inmobiliarios etapa 2):
    precios de cierre en CABA -- Colegio de Escribanos (monto medio por escritura
    y cantidad de escrituras) y UCEMA/RE/MAX M2 Real (cierre USD/m2 y descuento
    de negociacion). Toda la historia en cada corrida. Cadencia MENSUAL: el
    Colegio publica ~el 22 del mes siguiente y UCEMA ~a mitad de mes (Schedule
    Trigger de n8n propio, a fin de mes)."""
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run([sys.executable, INMOBILIARIO_SCRIPT], cwd=DATABASE_DIR, capture_output=True,
                                   text=True, timeout=INMOBILIARIO_TIMEOUT_SEG)
    except subprocess.TimeoutExpired:
        _anotar_corrida_fallida("inmobiliario", desde,
                                f"la corrida no termino en {INMOBILIARIO_TIMEOUT_SEG}s (timeout)")
        raise HTTPException(status_code=504,
                            detail=f"refresco inmobiliario no termino en {INMOBILIARIO_TIMEOUT_SEG}s (timeout)")
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout, "stderr": resultado.stderr}
    if resultado.returncode != 0:
        _anotar_corrida_fallida("inmobiliario", desde, "la corrida termino con error: "
                                + (resultado.stderr.strip().splitlines() or ["sin detalle"])[-1][:300])
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


FLUJOS_DOLARES_SCRIPT = "cargar_flujos_dolares.py"
# Anexo del BCRA (~19 MB, el cubo del mercado de cambios tarda ~1-2 min en leerse) + busqueda e ICA del INDEC.
FLUJOS_DOLARES_TIMEOUT_SEG = 600


@app.post("/api/refrescar-flujos-dolares")
def refrescar_flujos_dolares():
    """Corre cargar_flujos_dolares.py (v2.70, convicción A1): cuenta corriente cambiaria y
    compras netas de personas humanas (anexo del balance cambiario del BCRA) e intercambio
    comercial del INDEC (exportaciones, importaciones, combustibles). Cadencia SEMANAL (job
    de n8n de los lunes): solo baja y procesa lo que cambio desde la ultima corrida."""
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run([sys.executable, FLUJOS_DOLARES_SCRIPT], cwd=DATABASE_DIR, capture_output=True,
                                   text=True, timeout=FLUJOS_DOLARES_TIMEOUT_SEG)
    except subprocess.TimeoutExpired:
        _anotar_corrida_fallida("flujos_dolares", desde,
                                f"la corrida no termino en {FLUJOS_DOLARES_TIMEOUT_SEG}s (timeout)")
        raise HTTPException(status_code=504,
                            detail=f"refresco de flujos de dolares no termino en {FLUJOS_DOLARES_TIMEOUT_SEG}s")
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout, "stderr": resultado.stderr}
    if resultado.returncode != 0:
        _anotar_corrida_fallida("flujos_dolares", desde, "la corrida termino con error: "
                                + (resultado.stderr.strip().splitlines()
                                   or resultado.stdout.strip().splitlines() or ["sin detalle"])[-1][:300])
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


@app.get("/api/avisos-precios")
def avisos_precios():
    """v2.70: capturas del MEP marcadas como dudosas en los ultimos dias (control contra
    AL30/AL30D, control_mep.py), para el aviso del Dashboard."""
    con = _conectar()
    try:
        return control_mep.avisos(con)
    finally:
        con.close()


CLASES_ACTIVO_SCRIPT = "cargar_series_clases_activo.py"
# yfinance (^SP500TR, ACWI, ARGT: toda la historia), FRED (CPIAUCNS) y BCRA (var. 1194, 2 paginas): < 1 min
# medido el 2026-11-21 (v2.61), mas hasta 90 s de reintentos por fuente si yfinance devuelve vacio. v2.68: +
# MSCI, FRED DGS10/20, BCRA var. 12, alquiler e informes nuevos de IDECBA: ~1 min medido el 2026-11-25 (2 min 20 s
# con un corte del CDN del GCBA y su reintento); la 1ra carga de los 41 informes, 8 min, se hace a mano.
CLASES_ACTIVO_TIMEOUT_SEG = 600


@app.post("/api/refrescar-clases-activo")
def refrescar_clases_activo():
    """Corre cargar_series_clases_activo.py (v2.61): los insumos nuevos de las
    series por clase de activo (S&P 500 TR, ACWI y ARGT ajustados, CPI de EE.UU.
    en nivel, plazo fijo en USD del BCRA). Toda la historia en cada corrida.
    Cadencia MENSUAL (las series son mensuales; Schedule Trigger de n8n propio)."""
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run([sys.executable, CLASES_ACTIVO_SCRIPT], cwd=DATABASE_DIR, capture_output=True,
                                   text=True, timeout=CLASES_ACTIVO_TIMEOUT_SEG)
    except subprocess.TimeoutExpired:
        _anotar_corrida_fallida("clases_activo", desde,
                                f"la corrida no termino en {CLASES_ACTIVO_TIMEOUT_SEG}s (timeout)")
        raise HTTPException(status_code=504,
                            detail=f"refresco de clases de activo no termino en {CLASES_ACTIVO_TIMEOUT_SEG}s (timeout)")
    cuerpo = {"ok": resultado.returncode == 0, "returncode": resultado.returncode,
              "stdout": resultado.stdout, "stderr": resultado.stderr}
    if resultado.returncode != 0:
        # Una fuente que falla ya quedo anotada por el cargador; esto cubre la corrida que se corta entera.
        _anotar_corrida_fallida("clases_activo", desde, "la corrida termino con error: "
                                + (resultado.stderr.strip().splitlines() or ["sin detalle"])[-1][:300])
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


@app.get("/api/series-clases-activo")
def series_clases_activo_endpoint(clase: str | None = None, desde: str | None = None, meses: bool = True):
    """v2.61 (2026-11-21): series mensuales en USD de retorno total por clase de
    activo (insumo de Black-Litterman, paridad de riesgo y CVaR). Por clase:
    indice, retorno nominal y real por mes, marcas (faltante, default,
    cambio_de_indice, alquiler_arrastrado_Nm, sin_cpi), fuente, metodo,
    limitaciones y confianza. `clase`: una sola (ver series_clases_activo.CLASES);
    `desde`: AAAA-MM (el indice arranca en 100 ahi); `meses=false`: solo el resumen.
    v2.68 (2026-11-25): Tesoro de EE.UU. 10 y 20 anios (con `validacion` contra
    IEF/TLT), Merval desde 1999 (marcas dolar_1a1, dolar_ccl_implicito,
    cambio_de_dolar), MSCI Argentina con dividendos, carry en pesos (marca
    corralito), real estate de CABA anual (GCBA) y trimestral (IDECBA) con
    `frecuencia`, y `rentabilidad_caba` (contexto, no entra en retornos)."""
    con = _conectar()
    try:
        return series_clases_activo.series(con, clase=clase, desde=desde, incluir_meses=meses)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


HISTORICO_RF_SCRIPT = "cargar_mercado_renta_fija_historico.py"
HISTORICO_RF_TIMEOUT_SEG = 30  # ~890 filas pero sin red externa (lee mercado_renta_fija_rava
                                # ya cacheada + reusa rotacion_bonos in-process para el overlay de cartera)


@app.post("/api/snapshot-mercado-bonos-historico")
def snapshot_mercado_bonos_historico():
    """Corre cargar_mercado_renta_fija_historico.py como subproceso --
    snapshot DIARIO (no cada 30 min) de TIR/precio/paridad/duration de
    TODO el universo de Rava (~890 especies) + carry/BPV/breakeven solo
    para los ~22 bonos con posicion real, en `mercado_renta_fija_
    historico` (2026-09-11: comparar evolucion de TIR
    entre bonos parecidos y descubrir oportunidades fuera de cartera --
    ver create_schema.py v2.17/v2.18). Pensado para n8n con un trigger
    DIARIO NUEVO, separado del de /api/refrescar-mercado-bonos (cada 30
    min). Misma excepcion deliberada a "solo lectura" que el resto de
    los refrescos: UPSERT re-ejecutable, con su propio backup +
    integrity_check."""
    try:
        resultado = subprocess.run(
            [sys.executable, HISTORICO_RF_SCRIPT],
            cwd=DATABASE_DIR,
            capture_output=True,
            text=True,
            timeout=HISTORICO_RF_TIMEOUT_SEG,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=f"snapshot historico de bonos no termino en {HISTORICO_RF_TIMEOUT_SEG}s (timeout)",
        )
    cuerpo = {
        "ok": resultado.returncode == 0,
        "returncode": resultado.returncode,
        "stdout": resultado.stdout,
        "stderr": resultado.stderr,
    }
    if resultado.returncode != 0:
        raise HTTPException(status_code=500, detail=cuerpo)
    return cuerpo


@app.get("/api/mercado-bonos-historico")
def mercado_bonos_historico_endpoint(ticker: str | None = None, desde: str | None = None,
                                      hasta: str | None = None, en_cartera: bool | None = None):
    """Epica 12 Parte 4 (2026-09-12): lee la serie que
    /api/snapshot-mercado-bonos-historico viene escribiendo desde el
    2026-09-11 -- hasta esta ronda no habia ningun GET para esta tabla.
    `ticker` es el uso esperado (comparar evolucion de TIR de un bono
    puntual), sin filtros devuelve TODO lo snapshoteado (crece ~898
    filas/dia, usar con cuidado)."""
    con = _conectar()
    try:
        return listar_historico_rf(con, ticker=ticker, desde=desde, hasta=hasta, en_cartera=en_cartera)
    finally:
        con.close()


@app.get("/api/bonos-ratio-universo")
def bonos_ratio_universo_endpoint():
    """Epica 14 Parte 2 (2026-09-14): universo de tickers ofrecibles en
    el comparador de ratio -- los que tienen cotizacion real en
    `precios` (no los ~890 de todo Rava, ver ratio_bonos.py). Se pide
    aparte de /api/bonos-mercado porque el universo es distinto (los
    que el usuario opero, no todo el mercado)."""
    con = _conectar()
    try:
        return tickers_con_historial(con)
    finally:
        con.close()


@app.get("/api/bonos-ratio-historico")
def bonos_ratio_historico_endpoint(ticker_a: str, ticker_b: str, desde: str | None = None):
    """Epica 14 Parte 2 (2026-09-14): serie diaria del
    ratio precio_a/precio_b entre 2 bonos cualesquiera (ej. AL30/GD30,
    ley local vs. ley NY -- el "ratio" que siguen los brokers), fuente
    `precios` (cotizacion real de Rava, ya validada contra data912 --
    ver ratio_bonos.py para por que NO se usa mercado_renta_fija_
    historico). Solo los dias donde AMBOS tickers tienen precio ese
    dia (interseccion, sin interpolar). `desde` (YYYY-MM-DD) opcional
    para acotar la ventana."""
    con = _conectar()
    try:
        return ratio_historico(con, ticker_a, ticker_b, desde)
    finally:
        con.close()


@app.get("/api/ccl-mep-brecha-historico")
def ccl_mep_brecha_historico_endpoint(desde: str | None = None, hasta: str | None = None):
    """Epica 12 Parte 4 (2026-09-12): brecha CCL/MEP dia a dia, derivada
    en vivo de las series de precios/USD_MEP y USD_CCL que PWOS ya
    tiene completas (2018-10-29 y 2013-01-02 en adelante) -- sin tabla
    nueva, ver brecha_cambiaria.py."""
    con = _conectar()
    try:
        return brecha_ccl_mep_historico(con, desde=desde, hasta=hasta)
    finally:
        con.close()


@app.get("/api/macro-historico")
def macro_historico_endpoint(clave: str, desde: str | None = None, hasta: str | None = None):
    """Epica 12 Parte 4 (2026-09-12): serie historica de un indicador
    macro puntual (riesgo_pais, inflacion_mensual, inflacion_interanual,
    rem_inflacion_12m, rem_devaluacion_esperada_12m -- ver
    migrar_v222_macro_historico.py para el enum completo). `clave` es
    obligatorio: son series de escalas muy distintas, no tiene sentido
    devolverlas mezcladas."""
    con = _conectar()
    try:
        # v2.61: via leer_serie, para que salgan tambien los derivados que se calculan al vuelo
        # (merval_usd_ccl, msci_merval_usd_ccl, ...); para las claves guardadas es la misma consulta.
        return [{"fecha": f, "valor": v} for f, v in indicadores_macro.leer_serie(con, clave, desde, hasta)]
    finally:
        con.close()


# ------------------------------------------------------------------
# Epica 21 (2026-09-29): indicadores macro con historial, umbrales y
# objetivos. Todo sale de `indicadores_catalogo` + `macro_historico`
# (ver indicadores_macro.py); delta 3m/12m y percentil 10 anios se
# calculan al vuelo en cada GET, no se guardan.
# ------------------------------------------------------------------
INDICADORES_MACRO_SCRIPT = "cargar_indicadores_macro.py"
INDICADORES_MACRO_REFRESCO_TIMEOUT_SEG = 540   # 05-12: sola tarda ~274 s desde la v2.72 (BIS, calendario FRED ~50 s,
                                               # FactSet de 17 s a 2 min); debajo de los 600 s del nodo de n8n
INDICADORES_MACRO_BACKFILL_TIMEOUT_SEG = 900   # historia completa de un indicador (o de todos)


def _correr_cargador_indicadores(args: list[str], timeout: int, tanda: int | None = None,
                                 refresco: bool = False) -> dict:
    """Corre cargar_indicadores_macro.py como subproceso (mismo patron que
    /api/refrescar-macro) y devuelve su resumen por indicador, que el
    script imprime en la linea `RESUMEN_JSON: ...`. Un fallo de UNA
    fuente no es un error del endpoint: viene como `error` en su fila."""
    desde = cargas_macro.ahora_utc()
    try:
        resultado = subprocess.run(
            # --db explicito: la misma base que esta usando la API (mismo
            # criterio que FUNDAMENTALES_SCRIPT), nunca el default del script.
            [sys.executable, INDICADORES_MACRO_SCRIPT, "--db", str(DB_PATH), *args],
            cwd=DATABASE_DIR, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if refresco:
            _anotar_corrida_fallida("macro", desde, f"la corrida no termino en {timeout}s (timeout)", tanda)
        raise HTTPException(status_code=504, detail=f"cargar_indicadores_macro.py no termino en {timeout}s (timeout)")
    resumen = None
    for linea in resultado.stdout.splitlines():
        if linea.startswith("RESUMEN_JSON: "):
            resumen = json.loads(linea[len("RESUMEN_JSON: "):])
    if resultado.returncode != 0 or resumen is None:
        if refresco:
            _anotar_corrida_fallida("macro", desde, "la corrida termino con error: "
                                    + (resultado.stderr.strip().splitlines() or ["sin detalle"])[-1][:300], tanda)
        raise HTTPException(status_code=500, detail={
            "returncode": resultado.returncode, "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-4000:],
        })
    return {
        "ok": True,
        "con_error": sum(1 for r in resumen if r.get("error")),
        "resumen": [
            {k: r.get(k) for k in ("indicador", "filas_nuevas", "filas_actualizadas", "ultima_fecha", "error")}
            for r in resumen
        ],
    }


@app.post("/api/refrescar-indicadores-macro")
def refrescar_indicadores_macro(tanda: int | None = None):
    """Trae lo nuevo de cada fuente (FRED, BCRA, ITCRM, yfinance,
    argentinadatos) y hace upsert en `macro_historico`. Pensado para n8n,
    1 vez por dia despues del cierre de NY (lo cablea el usuario). Devuelve
    {indicador, filas_nuevas, filas_actualizadas, ultima_fecha, error}
    por indicador. `tanda` opcional: solo los indicadores de esa tanda
    de la Epica 21. Si falta la API key de FRED, sus indicadores vienen
    con error "falta FRED_API_KEY" y el resto se carga igual. 409 si ya
    corre otro cargador macro; al terminar (bien, con error o por timeout)
    guarda el nivel KLR del dia (`alerta_klr` en la respuesta)."""
    args = ["--tanda", str(tanda)] if tanda is not None else []
    _tomar_cargador_macro("el refresco de indicadores macro")
    try:
        try:
            r = _correr_cargador_indicadores(args, INDICADORES_MACRO_REFRESCO_TIMEOUT_SEG, tanda, refresco=True)
        finally:
            # 05-12: el nivel KLR del dia no depende de que el cargador termine
            # (va al final del script y un timeout lo saltea): se guarda con lo
            # que haya en la base, salga bien, con error o por timeout.
            klr = _guardar_nivel_klr()
        r["alerta_klr"] = klr
        return r
    finally:
        _cargador_macro_lock.release()


def _guardar_nivel_klr() -> str:
    """Fila 'diario' de hoy en klr_nivel_diario (alerta_klr.guardar_dia), en su
    propia transaccion. Nunca tapa el resultado del refresco: un fallo se
    devuelve como texto."""
    try:
        con = sqlite3.connect(DB_PATH, isolation_level=None, timeout=30)
        try:
            con.execute("BEGIN IMMEDIATE;")
            try:
                msg = alerta_klr.guardar_dia(con)
                con.execute("COMMIT;")
            except BaseException:
                con.execute("ROLLBACK;")
                raise
        finally:
            con.close()
    except Exception as e:
        msg = f"klr_nivel_diario: FALLO ({type(e).__name__}: {e})"
    print(msg)
    return msg


@app.post("/api/backfill-indicadores-macro")
def backfill_indicadores_macro(indicador: str | None = None):
    """Carga historica (manual, una vez): la historia completa que la
    fuente permita de verdad, nunca interpolada. Sin `indicador`, todos."""
    args = ["--backfill"] + (["--indicador", indicador] if indicador else [])
    _tomar_cargador_macro("el backfill de indicadores macro")
    try:
        return _correr_cargador_indicadores(args, INDICADORES_MACRO_BACKFILL_TIMEOUT_SEG)
    finally:
        _cargador_macro_lock.release()


MANTENIMIENTO_BACKUPS_SCRIPT = "mantenimiento_backups.py"
MANTENIMIENTO_BACKUPS_TIMEOUT_SEG = 600  # la 1ra corrida comprime ~170 archivos (~0,5 s c/u); despues, 1-5 por dia


@app.post("/api/mantenimiento-backups")
def mantenimiento_backups(aplicar: bool = False):
    """Compresion + retencion de los backups de pwos.db (2026-09-30, ver
    mantenimiento_backups.py para la politica; nueva el 2026-11-27). Por
    defecto SOLO simula; n8n lo llama con `?aplicar=true` cada 3 horas (desde
    el 27-11; antes 1 vez por dia). Devuelve el resumen (archivos, MB
    antes/despues, cuantos se borraron/comprimieron, espacio libre, errores);
    con errores (incluido "no se borra nada" si el backup mas nuevo no pasa
    integrity_check) responde 500 para que n8n mande el mail."""
    args = [sys.executable, MANTENIMIENTO_BACKUPS_SCRIPT] + (["--aplicar"] if aplicar else [])
    try:
        resultado = subprocess.run(args, cwd=DATABASE_DIR, capture_output=True, text=True,
                                   timeout=MANTENIMIENTO_BACKUPS_TIMEOUT_SEG)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail=f"mantenimiento de backups no termino en {MANTENIMIENTO_BACKUPS_TIMEOUT_SEG}s")
    resumen = next((json.loads(l[len("RESUMEN_JSON: "):]) for l in resultado.stdout.splitlines()
                    if l.startswith("RESUMEN_JSON: ")), None)
    if resultado.returncode != 0 or resumen is None:
        raise HTTPException(status_code=500, detail={"returncode": resultado.returncode,
                                                     "stdout": resultado.stdout[-4000:], "stderr": resultado.stderr[-4000:]})
    if resumen["errores"]:
        raise HTTPException(status_code=500, detail=resumen)   # que n8n lo marque como fallo y mande el mail
    return resumen


@app.get("/api/espacio-backups")
def espacio_backups():
    """v2.71 (retencion de backups): espacio libre del volumen de los backups (V:; el
    contenedor lo ve por el bind mount) y si esta por debajo del umbral (1 GB) para
    el aviso del encabezado. Cuantos backups hay y cuanto ocupan."""
    import mantenimiento_backups as mb
    return mb.resumen_carpeta(configuracion.ruta_backups())


@app.get("/api/rendimiento-provisorio")
def rendimiento_provisorio():
    """Tramo provisorio del mes en curso para la curva de Rendimiento: desde la
    foto del ultimo cierre del sheet hasta el ultimo dia con cierre diario
    completo, calculado con PWOS en los dos extremos (ver
    rendimiento.punto_provisorio). Aparte de /api/rendimiento-serie a
    proposito: el header (YTD, acumulado) sigue solo con cierres firmes.
    null si todavia no hay ningun dia despues de la foto."""
    con = _conectar()
    try:
        return punto_provisorio(con, precios_vivo.ahora_art().date())
    finally:
        con.close()


@app.post("/api/cierres-mensuales")
def cierres_mensuales_endpoint(aplicar: bool = False):
    """Carga incremental del cierre mensual (curva de Rendimiento, ADR-023)
    desde el Excel mas nuevo de la planilla de cierres (patron en la configuracion) en descargas/ (ver
    cierres_mensuales.py). Por defecto SOLO revisa; con `?aplicar=true` inserta
    los meses nuevos (backup + transaccion). Lo dispara el usuario a mano desde n8n
    despues de cargar el mes en el sheet y bajarlo. Si algo no cierra (mes a
    medio cargar, un mes ya cargado que cambio, falta el archivo) responde 409
    con el motivo: n8n lo marca como fallo y manda el mail."""
    try:
        return cierres_mensuales.revisar(db_path=DB_PATH, escribir=aplicar)
    except cierres_mensuales.CierresError as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.get("/api/config-ui")
def config_ui_endpoint():
    """Lo que el frontend toma de la configuracion del usuario: titulo del
    dashboard, nombre del usuario y abreviatura/color de cada broker. En modo
    demo, ademas, la fecha de corte de los datos (el subtitulo la muestra)."""
    out = {
        "titulo": configuracion.get("titulo", default=""),
        "nombre": configuracion.get("nombre", default=""),
        "modo": "demo" if configuracion.es_demo() else "real",
        # Nombre del vault de Obsidian para los links de la linea de tiempo (v2.62); solo en usuario.json.
        "vault_obsidian": configuracion.get("vault_obsidian", default=None),
        "brokers": {n: {"abreviatura": b.get("abreviatura"), "color": b.get("color")}
                    for n, b in configuracion.brokers().items()},
    }
    if configuracion.es_demo():
        out["fecha_datos"] = configuracion.hoy().isoformat()
    return out


@app.get("/api/ingreso-cartera")
def ingreso_cartera_endpoint():
    """Ingreso de la cartera contra las metas de renta (2026-12-08, ticket del
    vault, Marco §A3b): cobrado de los ultimos 12 meses y del año (USD de hoy,
    deflactado por CPI de EE.UU.), proyectado de los proximos 12 meses (sin
    verificar), % de cada meta con y sin alquileres y semaforo de la vigente.
    Solo lectura; ver ingreso_metas.py."""
    con = _conectar()
    try:
        return ingreso_metas.ingreso_contra_metas(con)
    finally:
        con.close()


@app.get("/api/indicadores-cartera")
def indicadores_cartera_endpoint():
    """Indicadores de CARTERA para los umbrales de la tesis de cartera
    (alarmas_cartera.py, 2026-12-08): mismo formato que
    /api/indicadores-catalogo, calculados al vuelo, sin serie guardada."""
    return alarmas_cartera.catalogo()


@app.get("/api/indicadores-catalogo")
def indicadores_catalogo_endpoint():
    """Lista de indicadores activos (id, nombre, unidad, seccion...). De
    aca saca app.js las etiquetas del selector de umbrales de tesis --
    ya no hay una lista a mano en el front."""
    con = _conectar()
    try:
        return indicadores_macro.catalogo(con)
    finally:
        con.close()


@app.get("/api/indicadores-macro")
def indicadores_macro_endpoint():
    """Una fila por indicador activo: catalogo + valor actual con su fecha
    de observacion + delta 3m/12m + percentil 10 anios + anotacion del
    usuario (umbral/objetivo/nota) + `umbral_nivel_cruzado`,
    `umbral_d3m_cruzado` y `umbral_cruzado` (el OR) + detalle extra (REM,
    Fed, MEP/CCL, acumulado de compras del BCRA) + `dias_sin_dato`,
    `max_dias_sin_dato` y `dato_vencido` (v2.51: con el dato vencido, los
    tres umbrales salen en null y lo que diria el dato viejo en
    `umbral_cruzado_dato_vencido`) + (v2.52) ultima/proxima actualizacion y
    `estado_actualizacion` (cargas_macro.agregar_actualizacion: solo agrega
    campos, no cambia los anteriores)."""
    con = _conectar()
    try:
        return cargas_macro.agregar_actualizacion(con, indicadores_macro.listar_indicadores(con))
    finally:
        con.close()


@app.get("/api/calendario-datos")
def calendario_datos_endpoint():
    """Bloque "Calendario de datos" para el comite (v2.52): (a) problemas:
    dato vencido, estado distinto de al_dia (incluye manual) o algun camino de
    carga con error; (b) proximos: publicaciones esperadas en los proximos 7
    dias (calendario de FRED o estimadas). /api/indicadores-vencidos sigue igual."""
    con = _conectar()
    try:
        filas = cargas_macro.agregar_actualizacion(con, indicadores_macro.listar_indicadores(con))
        out = cargas_macro.calendario_datos(filas)
        # v2.73: nivel del sistema de alerta temprana (KLR) con los testigos prendidos (null sin configurar).
        out["alerta_klr"] = alerta_klr.estado(con)
        return out
    finally:
        con.close()


@app.get("/api/alerta-klr")
def alerta_klr_endpoint(meses: int = 24):
    """Sistema de alerta temprana de la deuda (KLR, v2.73): nivel de hoy al
    vuelo (testigos con valor, fecha, umbral y si estan prendidos; cierres de
    los dos meses anteriores) y el cierre de cada mes de `klr_nivel_diario`
    (los ultimos `meses`; 'reconstruido' antes de la v2.73). null en `estado`
    si la base no tiene testigos configurados."""
    con = _conectar()
    try:
        return {"estado": alerta_klr.estado(con),
                "cierres_mensuales": alerta_klr.historia_mensual(con, max(1, min(meses, 240)))}
    finally:
        con.close()


@app.get("/api/indicadores-vencidos")
def indicadores_vencidos_endpoint():
    """Indicadores activos con el dato vencido (v2.51, para el comite
    semanal): id, nombre, fecha del ultimo dato, dias sin dato, maximo
    esperado y fuente, el mas atrasado primero. Vencido = dias desde el fin
    del periodo del ultimo dato > `max_dias_sin_dato` (catalogo, o el
    default de la frecuencia)."""
    con = _conectar()
    try:
        return indicadores_macro.vencidos(con)
    finally:
        con.close()


@app.get("/api/maquina-economica")
def maquina_economica_endpoint():
    """Panel "Maquina economica" (Epica 21, Tanda 4): 4 semaforos
    (productividad, ciclo corto, ciclo largo, valuacion) con el color que
    sale de los umbrales/objetivos del usuario (el peor de sus indicadores;
    sin umbral = gris), el indicador que lo define, la ultima fase escrita
    y la tesis vigente mas reciente de la bitacora de la cartera."""
    con = _conectar()
    try:
        return indicadores_macro.maquina_economica(con)
    finally:
        con.close()


class FaseMaquinaBody(BaseModel):
    fase: str
    fecha: str | None = None


@app.post("/api/maquina-economica/{semaforo}/fase")
def maquina_economica_fase(semaforo: str, body: FaseMaquinaBody):
    """Nueva revision de la "fase actual" de un semaforo (se guarda como
    fila nueva, nunca pisa la anterior)."""
    con = _conectar()
    try:
        nuevo_id = indicadores_macro.guardar_fase(con, semaforo, body.fase, body.fecha)
        con.commit()
        return {"ok": True, "id": nuevo_id}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


class EventoBitacoraBody(BaseModel):
    fecha: str
    tipo: Literal["conclusion", "decision", "hipotesis", "comite", "regla"]
    titulo: str
    resumen: str
    estado: Literal["vigente", "en_observacion", "rota", "cerrada", "reemplazada"] = "vigente"
    id_ref: str | None = None
    nota_vault: str | None = None
    corrige_id: int | None = None


@app.get("/api/variacion-patrimonio")
def variacion_patrimonio():
    """Bases de las variaciones del patrimonio del encabezado (v2.63): la fila
    de `patrimonio_diario` del dia anterior, del mismo dia del mes anterior y
    de la misma fecha del ano anterior (o la anterior mas cercana dentro de la
    tolerancia). null = sin base ("—"). El patrimonio actual es el de
    /api/resumen; la variacion la calcula el front. Incluye aportes y
    retiros: no es rendimiento."""
    con = _conectar()
    try:
        return patrimonio_diario.bases(con)
    finally:
        con.close()


@app.post("/api/patrimonio-diario")
def patrimonio_diario_registrar():
    """Fila de hoy de la serie diaria del patrimonio, con la valuacion del
    snapshot (al cierre). La llama el job diario de n8n que arma el snapshot.
    Idempotente: si hoy ya tiene fila, no se pisa (`nueva: false`). Sin backup
    por corrida: la fila es el mismo dato del snapshot JSON del dia y el backup
    diario lo deja el job de precios (ver ESTADO)."""
    con = _conectar()
    try:
        fila, nueva = patrimonio_diario.registrar_hoy(con)
        con.commit()
        return {"ok": True, "nueva": nueva, "fila": fila}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.get("/api/bitacora-cartera")
def bitacora_cartera_listar(tipo: list[str] | None = Query(None), desde: str | None = None,
                            hasta: str | None = None, historial: bool = False,
                            limite: int | None = Query(None, ge=1, le=1000)):
    """Linea de tiempo de la cartera (v2.62), la mas reciente primero.
    `tipo` se repite para varios (?tipo=decision&tipo=regla). Sin `historial`,
    solo la ultima version de cada evento; con `historial=true`, tambien las
    filas corregidas (`corregida_por`). `ultimo` = el evento vigente mas
    reciente, sin filtros. `total` = cantidad antes de aplicar `limite`."""
    con = _conectar()
    try:
        return bitacora_cartera.listar(con, tipo, desde, hasta, historial, limite)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


@app.post("/api/bitacora-cartera")
def bitacora_cartera_cargar(body: EventoBitacoraBody):
    """Agrega un evento. Las filas no se modifican ni se borran: para corregir
    o cambiar el estado, una fila nueva con `corrige_id`."""
    con = _conectar()
    try:
        evento = bitacora_cartera.guardar(con, **body.model_dump())
        con.commit()
        return {"ok": True, "evento": evento}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except sqlite3.IntegrityError as e:   # p. ej. dos correcciones a la vez de la misma fila
        raise HTTPException(status_code=409, detail=str(e))
    finally:
        con.close()


@app.get("/api/maquina-economica/{semaforo}/fases")
def maquina_economica_fases(semaforo: str):
    """Historial de fases de un semaforo, la mas reciente primero."""
    con = _conectar()
    try:
        return indicadores_macro.listar_fases(con, semaforo)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        con.close()


@app.get("/api/indicadores-macro/{indicador_id}/serie")
def indicador_macro_serie(indicador_id: str, desde: str | None = None):
    """Serie para el grafico de la tarjeta, [{fecha, valor}]. v2.69: los puntos de las
    brechas cambiarias cuyo precio tiene una marca (`precios_marcas`) traen `marcas`."""
    con = _conectar()
    try:
        try:
            indicadores_macro.validar_indicador(con, indicador_id)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        marcas = brecha_cambiaria.marcas_de_indicador(con, indicador_id, desde)
        out = []
        for f, v in indicadores_macro.leer_serie(con, indicador_id, desde=desde):
            punto = {"fecha": f, "valor": v}
            if f in marcas:
                punto["marcas"] = marcas[f]
            out.append(punto)
        return out
    finally:
        con.close()


@app.get("/api/precios-marcas")
def precios_marcas_endpoint(ticker: str | None = None):
    """v2.69: precios puntuales marcados (copia de un cierre anterior, captura dudosa,
    reemplazado por otra fuente), con el valor y la fuente actuales de la fila."""
    con = _conectar()
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='precios_marcas';").fetchone():
            return []
        sql = ("SELECT a.ticker, m.fecha, m.marca, m.detalle, p.precio, p.fuente FROM precios_marcas m "
               "JOIN activos a ON a.id = m.activo_id "
               "LEFT JOIN precios p ON p.activo_id = m.activo_id AND p.fecha = m.fecha")
        params: tuple = ()
        if ticker:
            sql += " WHERE a.ticker = ?"
            params = (ticker,)
        cols = ("ticker", "fecha", "marca", "detalle", "precio", "fuente")
        return [dict(zip(cols, r)) for r in con.execute(sql + " ORDER BY m.fecha, a.ticker;", params)]
    finally:
        con.close()


class AnotacionIndicadorBody(BaseModel):
    umbral_valor: float | None = None
    umbral_direccion: Literal["mayor_que", "menor_que"] | None = None
    objetivo_valor: float | None = None
    nota: str | None = None
    # Umbral de velocidad (v2.44), contra el delta a 3 meses.
    umbral_d3m_valor: float | None = None
    umbral_d3m_direccion: Literal["mayor_que", "menor_que"] | None = None
    # Rojo de nivel (v2.56): segundo escalon del umbral, misma direccion.
    rojo_valor: float | None = None
    # Comparacion inclusiva (>= / <=) del umbral de nivel y del rojo (v2.56).
    umbral_inclusivo: bool | None = None
    # Rojo de velocidad (v2.57): segundo escalon del umbral de Δ3m, misma direccion y unidad.
    rojo_d3m_valor: float | None = None


_CAMPOS_D3M = ("umbral_d3m_valor", "umbral_d3m_direccion")


@app.put("/api/indicadores-macro/{indicador_id}/anotacion")
def indicador_macro_anotacion(indicador_id: str, body: AnotacionIndicadorBody):
    """Guarda umbral/objetivo/nota de un indicador (reemplaza lo anterior;
    todo vacio = borra la anotacion). Cada umbral (nivel y velocidad)
    necesita valor y direccion. Si el pedido NO trae los campos del umbral
    de velocidad (ej. una pantalla vieja en cache), ese umbral se conserva;
    para borrarlo se mandan los dos en null."""
    con = _conectar()
    try:
        campos = body.model_dump()
        if not body.model_fields_set & set(_CAMPOS_D3M):
            for c in _CAMPOS_D3M:
                del campos[c]
        for c in ("rojo_valor", "umbral_inclusivo", "rojo_d3m_valor"):   # pantalla vieja que no los manda: se conservan
            if c not in body.model_fields_set:
                del campos[c]
        anotacion = indicadores_macro.guardar_anotacion(con, indicador_id, **campos)
        con.commit()
        return {"ok": True, "anotacion": anotacion}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        con.close()


# NOTA: NO hay endpoint para enriquecer_mercado_bonos.py (emisor/paridad
# por-ticker via la API de un broker). Ese script lee credenciales de Windows Credential
# Manager (keyring/WinVault) -- inaccesible desde el contenedor Linux,
# mismo limite que el cliente de la API del broker. Se corre en la PC del
# usuario (a mano o Task Scheduler), no via n8n ni el contenedor.


# Registrado despues de los endpoints /api/* a proposito: Starlette
# resuelve rutas en el orden en que se declaran, asi que un mount en
# "/" solo actua como fallback para lo que ninguna ruta anterior
# matcheo (sirve static/index.html en la raiz, sin tapar /api/*).
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
