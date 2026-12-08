"""
PWOS -- Ultima y proxima actualizacion de los indicadores macro (schema
v2.52, parte B del ticket de indicadores macro, 2026-11-06).

Dos ejes distintos de `dato_vencido` (v2.51, antiguedad del dato): este
modulo dice la CAUSA (que paso con las cargas) y CUANDO llega el proximo dato.

- `indicadores_cargas` (log): una fila por intento y por indicador, la
  escribe cada cargador en el mismo lugar donde escribe la serie
  (indicadores_macro.upsert_serie / cargar_benchmarks_macro.upsert_benchmark
  con `origen` = el camino de carga) y, si falla la descarga, su `except`
  (registrar_error). Si la corrida entera falla, la API (o puesta_al_dia al
  reejecutar) anota error para cada indicador del camino que no llego a
  registrar nada (registrar_corrida_fallida). Cada fila guarda tambien la
  proxima publicacion que se esperaba ANTES del intento y si trajo un periodo
  nuevo: asi se puede comparar despues la fecha estimada contra la real.
  Los intentos arrancan con el deploy de la v2.52: no se reconstruyen.
- `calendario_publicaciones`: fechas oficiales de publicacion. Por ahora solo
  FRED (cargar_indicadores_macro.actualizar_calendario_fred, en cada
  refresco). INDEC y BCRA: proxima estimada (decision del usuario, 2026-11-06).
- Al leer (agregar_actualizacion, encima de listar_indicadores, sin tocar
  nada de lo que ya calcula):
  * ultima_actualizacion = creado_en del periodo mas reciente (cuando entro
    un periodo nuevo); ultima_revision = la ultima vez que la fuente reviso
    un valor viejo. Salen de macro_historico, asi que valen hacia atras.
  * proxima_actualizacion (proxima_publicacion): diaria -> proximo dia habil +
    rezago medido, estimada; con calendario -> primera fecha posterior al FIN
    del periodo siguiente (una revision del periodo ya cargado no cuenta
    como dato nuevo: la productividad del 08-12 revisa el 3T, no trae el 4T);
    sin calendario -> fin del periodo siguiente + rezago medido, estimada.
  * estado_actualizacion, en orden de precedencia: error_descarga,
    sin_intentos, sin_dato_nuevo, al_dia; `manual` para las cargas manuales
    (nunca sin_intentos) y `sin_registro` para lo que no pasa por estos
    cargadores (la brecha sale de `precios`).

Horas: `intento_en` y `macro_historico.creado_en` son UTC (CURRENT_TIMESTAMP
de SQLite); la API las devuelve en hora argentina (UTC-3, sin horario de
verano). "Hoy" para los estados = la fecha argentina.
"""
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import configuracion
import indicadores_macro as im

ORIGENES = ("macro", "benchmarks", "economia_real", "zpindex", "puesta_al_dia", "backfill", "manual",
            "inmobiliario",   # v2.60: cargar_inmobiliario_cierre.py (Escribanos CABA, UCEMA M2 Real)
            "clases_activo",  # v2.61: cargar_series_clases_activo.py (insumos de series por clase de activo)
            "flujos_dolares")  # v2.70: cargar_flujos_dolares.py (balance cambiario BCRA + ICA INDEC)
# Cada cuanto deberia intentar cada camino (para `sin_intentos`). puesta_al_dia
# solo corre cuando falta algo, backfill y manual son a mano: no tienen cadencia.
CADENCIA = {"macro": "diaria", "benchmarks": "diaria", "economia_real": 35, "zpindex": 35, "inmobiliario": 35,
            "clases_activo": 35, "flujos_dolares": 8}   # v2.70: job semanal de los lunes
# Cargas manuales: estado `manual` con la fecha de la ultima carga (nunca
# sin_intentos). deuda_externa_pct paso al camino macro el 2026-11-06. v2.72: compras de oro
# de los bancos centrales (Excel de Gold Demand Trends del Consejo Mundial del Oro, sin API).
CARGA_MANUAL: set[str] = {"oro_compras_bc_t"}
# Derivados: su estado sale del componente que lo explica (el peor). La brecha
# solo depende de `precios`, que no pasa por estos cargadores.
DEPENDENCIAS = {"merval_usd_ccl": ("merval",), "msci_merval_usd_ccl": ("msci_merval",),
                "prima_riesgo_acciones": ("pe_forward", "tips_10y"),
                "ccl_mep_brecha_pct": (),
                # v2.56 (bloque 7): el acumulado depende de las compras; las reservas solo dan el calendario.
                "compras_bcra_20r": ("compras_bcra",),
                "reservas_netas_bcra": ("reservas_bcra", "encajes_usd_bcra"),
                "vencimientos_me_reservas_netas_pct": ("vencimientos_me_12m", "reservas_bcra", "encajes_usd_bcra"),
                # v2.59 (Zonaprop): el MEP sale de `precios` (sin registro, como la brecha).
                "zpindex_cordoba_alquiler_usd_m2": ("zpindex_cordoba_alquiler_ars_mes",),
                "zpindex_caba_alquiler_usd_m2": ("zpindex_caba_alquiler_ars_mes",),
                "zpindex_cordoba_rentabilidad_pct": ("zpindex_cordoba_alquiler_ars_mes",
                                                     "zpindex_cordoba_venta_usd_m2"),
                "zpindex_caba_rentabilidad_pct": ("zpindex_caba_alquiler_ars_mes", "zpindex_caba_venta_usd_m2"),
                # v2.60: el MEP sale de `precios` (sin registro).
                "escribanos_caba_monto_medio_usd": ("escribanos_caba_monto_medio_usd_oficial",
                                                    "escribanos_caba_dolar_oficial"),
                # v2.69 (brechas cambiarias): MEP y A3500 salen de `precios` (sin registro, como la CCL/MEP).
                "usd_oficial_mayorista": (),
                "brecha_minorista_mep_pct": ("usd_oficial_minorista",),
                "brecha_mayorista_mep_pct": (),
                # v2.70 (flujos de dolares): los derivados dependen de sus series guardadas.
                "cc_cambiaria_prom3m_musd": ("cc_cambiaria_musd",),
                "personas_compras_netas_prom3m_musd": ("personas_compras_netas_musd",),
                "balanza_energetica_musd": ("ica_exp_cye_musd", "ica_imp_cyl_musd"),
                "balanza_energetica_12m_musd": ("ica_exp_cye_musd", "ica_imp_cyl_musd"),
                "saldo_comercial_musd": ("ica_exportaciones_musd", "ica_importaciones_musd"),
                "saldo_comercial_12m_musd": ("ica_exportaciones_musd", "ica_importaciones_musd"),
                # v2.71: tasa real ex ante en pesos (TAMAR TEA del refresco macro + REM de benchmarks).
                "tasa_real_ex_ante_ars": ("tamar_tea", "rem_inflacion_12m"),
                # v2.72: Fed y diferencial de tasas (todo del refresco macro).
                "descuento_fed_2y": ("ust_2y", "effr"),
                "diferencial_tasas_dxy": ("fed_tasa_politica", "tasa_bce", "tasa_boj", "tasa_boe", "tasa_boc",
                                          "tasa_riksbank", "tasa_snb")}
PRECEDENCIA = ("error_descarga", "sin_intentos", "sin_dato_nuevo", "al_dia")
# Rezago de publicacion cuando todavia no hay cargas incrementales para medirlo
# (dias corridos desde el fin del periodo hasta que entra el dato).
REZAGO_DEFAULT = {"diaria": 1, "semanal": 5, "mensual": 45, "trimestral": 60, "anual": 120}
# Rezago conocido por indicador, mientras no haya cargas incrementales para
# medirlo (mapa explicito, ADR-013): el REM sale ~5 dias despues de fin de mes y
# toda su historia entro por backfill. Con la primera publicacion medida, manda la medicion.
REZAGO_CONOCIDO = {"rem_inflacion_12m": 5, "rem_devaluacion_esperada_12m": 5}
# Un dia de creado_en con mas filas que esto para una clave es un backfill (cientos de filas), no
# una publicacion: no se usa para medir el rezago.
MAX_FILAS_DIA_INCREMENTAL = 7   # una tanda semanal de FRED trae 5 dias habiles juntos
VENTANA_REZAGO_DIAS = 365
RETENCION_DIAS = 90
DIAS_PROXIMOS = 7
OFFSET_AR = timedelta(hours=-3)

# Series de FRED que marcan cuando entra un periodo nuevo de cada indicador NO
# diario (los diarios siempre van con proxima estimada). Para los cocientes, la
# serie que llega ultima (el PBI sale con la misma publicacion).
FRED_CALENDARIO = {
    "core_cpi_ia": "CPILFESL",
    "tasa_real_corto": "CPILFESL",
    "us_cpi_interanual": "CPIAUCNS",
    "desempleo_eeuu": "UNRATE",
    "sahm": "SAHMREALTIME",
    "nominas_eeuu_prom3m": "PAYEMS",
    "participacion_eeuu": "CIVPART",
    "subsidios_desempleo_4s": "IC4WSA",
    "ahorro_personal": "PSAVERT",
    "nfci": "NFCI",
    "balance_fed": "WALCL",
    "productividad_ia": "OPHNFB",
    "clu_ia": "ULCNFB",
    "comp_real_ia": "COMPRNFB",
    "deuda_pbi_eeuu": "GFDEGDQ188S",
    "intereses_pbi_eeuu": "A091RC1Q027SBEA",
    "inversion_it_pbi": "A679RC1Q027SBEA",
    "ganancias_pbi": "CP",
    "buffett": "NCBEILQ027S",
    "deficit_federal_pbi": "FYFSGDA188S",
    # v2.72
    "core_pce_ia": "PCEPILFE",
    "fed_dot_fin_anio": "FEDTARMD",
    "fed_dot_largo_plazo": "FEDTARMDLR",
}

# Publicaciones de FRED que traen el periodo nuevo recien en una edicion
# posterior: dias minimos desde el fin del periodo. Las ganancias de empresas
# (CP) no salen con la estimacion adelantada del PBI (~30 dias) sino con la
# segunda (~55 dias). Deuda/PBI (GFDEGDQ188S): el 2T entro el 30-10, 122 dias
# despues del fin del trimestre; las fechas mas cercanas de su release no lo traen.
FRED_DIAS_MINIMOS = {"ganancias_pbi": 45, "deuda_pbi_eeuu": 90}

_SECRETOS = re.compile(r"(api_key|apikey|token|key|password)=[^&\s'\"]+", re.IGNORECASE)
_MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


# ---------------------------------------------------------------- fechas
def ahora_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ts(texto: str | None) -> datetime | None:
    return datetime.fromisoformat(str(texto).replace("T", " ")[:19]) if texto else None


def a_hora_ar(ts_utc) -> str | None:
    """'YYYY-MM-DD HH:MM' en hora argentina, desde un timestamp UTC."""
    t = ts_utc if isinstance(ts_utc, datetime) else _ts(ts_utc)
    return (t + OFFSET_AR).strftime("%Y-%m-%d %H:%M") if t else None


def hoy_ar(ahora: datetime | None = None) -> date:
    if configuracion.es_demo():
        return configuracion.hoy()
    return ((ahora or ahora_utc()) + OFFSET_AR).date()


def dia_habil_siguiente(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def dias_habiles_entre(a: date, b: date) -> int:
    """Dias habiles (lunes a viernes, sin feriados) estrictamente entre a y b."""
    n, d = 0, a + timedelta(days=1)
    while d < b:
        n += d.weekday() < 5
        d += timedelta(days=1)
    return n


def fin_periodo_siguiente(fecha: date, frecuencia: str) -> date:
    """Ultimo dia del periodo que sigue al de `fecha` (el proximo dato)."""
    if frecuencia == "diaria":
        return dia_habil_siguiente(fecha)
    if frecuencia == "semanal":
        return fecha + timedelta(days=7)
    if frecuencia == "anual":
        return date(fecha.year + 1, 12, 31)
    fin = im.fin_periodo(fecha, frecuencia)
    return im.fin_periodo(fin + timedelta(days=1 if frecuencia == "mensual" else 80), frecuencia)


def etiqueta_periodo(fin: date, frecuencia: str) -> str:
    if frecuencia == "mensual":
        return f"{_MESES[fin.month - 1]}-{fin.year % 100:02d}"
    if frecuencia == "trimestral":
        return f"{(fin.month - 1) // 3 + 1}T-{fin.year % 100:02d}"
    if frecuencia == "anual":
        return str(fin.year)
    return fin.strftime("%d-%m")


# ---------------------------------------------------------------- proxima publicacion
def proxima(frecuencia: str, ultima_fecha, calendario: list[tuple[date, str]] | None = None,
            rezago: int | None = None, dias_minimos: int = 0) -> dict:
    """Proxima publicacion esperada del periodo siguiente al ultimo cargado."""
    vacio = {"proxima_actualizacion": None, "proxima_tipo": None, "proxima_periodo": None, "proxima_fuente": None}
    if not ultima_fecha:
        return vacio
    f = ultima_fecha if isinstance(ultima_fecha, date) else date.fromisoformat(str(ultima_fecha)[:10])
    sig = fin_periodo_siguiente(f, frecuencia)
    etiqueta = etiqueta_periodo(sig, frecuencia)
    rez = rezago if rezago is not None else REZAGO_DEFAULT[frecuencia]
    if frecuencia != "diaria":
        # Antes del fin del periodo siguiente solo puede ser una revision. Si la
        # release publica el periodo en una de sus ediciones posteriores, el
        # minimo esta en FRED_DIAS_MINIMOS (mapa explicito, ADR-013).
        minimo = sig + timedelta(days=dias_minimos)
        for d, fuente in calendario or ():
            if d > sig and d >= minimo:
                return {"proxima_actualizacion": d.isoformat(), "proxima_tipo": "calendario",
                        "proxima_periodo": etiqueta, "proxima_fuente": fuente}
    d = sig + timedelta(days=max(0, rez))
    if frecuencia == "diaria":
        while d.weekday() >= 5:
            d += timedelta(days=1)
    return {"proxima_actualizacion": d.isoformat(), "proxima_tipo": "estimada",
            "proxima_periodo": etiqueta, "proxima_fuente": None}


def _filas_incrementales(con, claves: tuple | None, hoy: date):
    """Una sola pasada (funcion de ventana): las filas de un dia de creado_en con
    pocas filas para su clave, es decir publicaciones y no backfills."""
    desde = (hoy - timedelta(days=VENTANA_REZAGO_DIAS)).isoformat()
    filtro, params = "", [desde]
    if claves is not None:
        filtro = f" AND clave IN ({','.join('?' * len(claves))})"
        params += list(claves)
    return con.execute(f"""
        SELECT clave, fecha, creado_en FROM (
            SELECT clave, fecha, creado_en,
                   COUNT(*) OVER (PARTITION BY clave, substr(creado_en, 1, 10)) AS n
            FROM macro_historico WHERE creado_en >= ?{filtro})
        WHERE n <= {MAX_FILAS_DIA_INCREMENTAL};""", params).fetchall()


# El rezago solo cambia cuando entran datos: se recalcula si cambia el dia o la tabla.
_CACHE_REZAGOS: dict = {}


def rezagos_medidos(con, frecuencias: dict[str, str], hoy: date, claves: tuple | None = None) -> dict[str, int]:
    """Mediana de (dia en que entro - fin del periodo) por clave, solo con las
    cargas incrementales (no los backfills)."""
    if claves is None:
        marca = (hoy, con.execute("SELECT COUNT(*), MAX(id), MAX(creado_en) FROM macro_historico;").fetchone(),
                 tuple(sorted(frecuencias.items())))
        if _CACHE_REZAGOS.get("marca") == marca:
            return dict(_CACHE_REZAGOS["valor"])
        valor = _rezagos(con, frecuencias, hoy, None)
        _CACHE_REZAGOS.update(marca=marca, valor=valor)
        return dict(valor)
    return _rezagos(con, frecuencias, hoy, claves)


def _rezagos(con, frecuencias: dict[str, str], hoy: date, claves: tuple | None) -> dict[str, int]:
    por_clave = defaultdict(list)
    for clave, fecha, creado in _filas_incrementales(con, claves, hoy):
        frec = frecuencias.get(clave)
        if frec:
            fin = im.fin_periodo(date.fromisoformat(fecha), frec)
            por_clave[clave].append(((_ts(creado) + OFFSET_AR).date() - fin).days)
    return {c: max(0, round(statistics.median(v))) for c, v in por_clave.items() if v}


def calendarios(con, indicador_id: str | None = None) -> dict[str, list[tuple[date, str]]]:
    sql = "SELECT indicador_id, fecha_esperada, fuente_calendario FROM calendario_publicaciones"
    filas = con.execute(sql + (" WHERE indicador_id = ?" if indicador_id else "") + " ORDER BY fecha_esperada;",
                        (indicador_id,) if indicador_id else ()).fetchall()
    out = defaultdict(list)
    for i, f, fuente in filas:
        out[i].append((date.fromisoformat(f), fuente))
    return out


def guardar_calendario(con, indicador_id: str, fechas, fuente: str, hoy: date | None = None) -> int:
    """Reemplaza las fechas FUTURAS de esta fuente para el indicador (la fuente
    puede mover una fecha) y agrega las que falten; las pasadas quedan, para
    comparar contra cuando entro el dato. No hace commit."""
    hoy = hoy or hoy_ar()
    im.validar_indicador(con, indicador_id, solo_activos=False)
    con.execute("DELETE FROM calendario_publicaciones WHERE indicador_id = ? AND fuente_calendario = ? "
                "AND fecha_esperada >= ?;", (indicador_id, fuente, hoy.isoformat()))
    n = 0
    for f in sorted({im.fecha_iso(x) for x in fechas}):
        n += con.execute("INSERT INTO calendario_publicaciones (indicador_id, fecha_esperada, fuente_calendario) "
                         "VALUES (?, ?, ?) ON CONFLICT (indicador_id, fecha_esperada) DO NOTHING;",
                         (indicador_id, f, fuente)).rowcount
    return n


# ---------------------------------------------------------------- registro de intentos
def limpiar_error(texto) -> str | None:
    if texto is None:
        return None
    return _SECRETOS.sub(lambda m: f"{m.group(1)}=****", str(texto))[:500]


def _estado_previo(con, indicador_id: str, hoy: date) -> tuple[str | None, dict]:
    """Ultima fecha cargada y la proxima publicacion que se esperaba, antes
    del intento (lo que despues se compara contra lo que paso)."""
    ind = im.indicador(con, indicador_id)
    previa = con.execute("SELECT MAX(fecha) FROM macro_historico WHERE clave = ?;", (indicador_id,)).fetchone()[0]
    if not ind or not previa:
        return previa, proxima("diaria", None)
    rez = rezagos_medidos(con, {indicador_id: ind["frecuencia"]}, hoy, (indicador_id,)).get(
        indicador_id, REZAGO_CONOCIDO.get(indicador_id))
    return previa, proxima(ind["frecuencia"], previa, calendarios(con, indicador_id).get(indicador_id), rez,
                           FRED_DIAS_MINIMOS.get(indicador_id, 0))


def antes_de_cargar(con, indicador_id: str, hoy: date | None = None) -> tuple[str | None, dict]:
    return _estado_previo(con, indicador_id, hoy or hoy_ar())


def registrar(con, indicador_id: str, origen: str, *, ok: bool, error=None, filas_nuevas: int = 0,
              filas_actualizadas: int = 0, ultima_fecha_previa=None, ultima_fecha_fuente=None,
              esperada: dict | None = None, intento_en: datetime | None = None) -> None:
    """Una fila del log. No hace commit (va en la transaccion del cargador)."""
    if origen not in ORIGENES:
        raise ValueError(f"origen invalido: {origen!r} (validos: {ORIGENES})")
    periodo_nuevo = bool(ok and filas_nuevas and ultima_fecha_fuente
                         and (ultima_fecha_previa is None or str(ultima_fecha_fuente) > str(ultima_fecha_previa)))
    esperada = esperada or {}
    con.execute(
        """INSERT INTO indicadores_cargas (indicador_id, intento_en, origen, ok, error, filas_nuevas,
               filas_actualizadas, ultima_fecha_previa, ultima_fecha_fuente, periodo_nuevo,
               proxima_esperada, proxima_tipo)
           VALUES (?, COALESCE(?, CURRENT_TIMESTAMP), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
        (indicador_id, intento_en.strftime("%Y-%m-%d %H:%M:%S") if intento_en else None, origen, int(bool(ok)),
         limpiar_error(error), int(filas_nuevas or 0), int(filas_actualizadas or 0), ultima_fecha_previa,
         ultima_fecha_fuente, int(periodo_nuevo), esperada.get("proxima_actualizacion"), esperada.get("proxima_tipo")))


def registrar_error(con, indicadores, origen: str, error, intento_en: datetime | None = None) -> int:
    """Un intento fallido por indicador (los que no estan en el catalogo se
    ignoran: una base parcial no hace fallar el registro). No hace commit."""
    n = 0
    for i in indicadores:
        if im.indicador(con, i) is None or i in im.DERIVADOS:
            continue
        previa, esperada = antes_de_cargar(con, i)
        registrar(con, i, origen, ok=False, error=error or "error sin detalle", ultima_fecha_previa=previa,
                  esperada=esperada, intento_en=intento_en)
        n += 1
    return n


def registrar_corrida_fallida(con, origen: str, indicadores, desde_utc: datetime, error) -> int:
    """La corrida entera fallo (timeout, traceback, conexion cortada): error
    para cada indicador del camino que no registro nada desde `desde_utc`."""
    ya = {r[0] for r in con.execute(
        "SELECT DISTINCT indicador_id FROM indicadores_cargas WHERE origen = ? AND intento_en >= ?;",
        (origen, desde_utc.strftime("%Y-%m-%d %H:%M:%S")))}
    return registrar_error(con, [i for i in indicadores if i not in ya], origen, error)


def podar(con, ahora: datetime | None = None) -> int:
    """Retencion: se borran los intentos de mas de RETENCION_DIAS, salvo los
    que trajeron un periodo nuevo (sirven para comparar estimada vs. real)."""
    limite = ((ahora or ahora_utc()) - timedelta(days=RETENCION_DIAS)).strftime("%Y-%m-%d %H:%M:%S")
    return con.execute("DELETE FROM indicadores_cargas WHERE intento_en < ? AND periodo_nuevo = 0;",
                       (limite,)).rowcount


# ---------------------------------------------------------------- estado
def _atrasado(origen: str, ultimo: datetime, hoy: date) -> bool:
    cad = CADENCIA.get(origen)
    dia = (ultimo + OFFSET_AR).date()
    if cad == "diaria":
        return dias_habiles_entre(dia, hoy) >= 1
    return cad is not None and (hoy - dia).days > cad


def calcular_estado(intentos: list[dict], proxima_actualizacion: str | None, hoy: date,
                    manual: bool = False, dato_vencido: bool = False) -> dict:
    """`intentos`: filas del log de UN indicador (intento_en UTC datetime,
    origen, ok, error, periodo_nuevo), en cualquier orden. Precedencia:
    error_descarga > sin_intentos > sin_dato_nuevo > al_dia. error_descarga
    solo si fallo el ultimo intento de algun camino Y ADEMAS el dato esta
    vencido o ningun camino tuvo un intento exitoso despues del fallo (regla
    del camino de respaldo, ticket de cargas cortadas 2026-11-06: la EFFR al dia
    por FRED no se pone en rojo porque falle la NY Fed). El camino que falla
    igual se informa en `caminos_con_error`."""
    intentos = sorted(intentos, key=lambda r: r["intento_en"])
    ultimo_por_camino = {}
    for r in intentos:
        ultimo_por_camino[r["origen"]] = r
    caminos = [{"origen": o, "ultimo_intento": a_hora_ar(r["intento_en"]), "ok": bool(r["ok"]),
                "error": r["error"]} for o, r in sorted(ultimo_por_camino.items())]
    con_error = [r for r in ultimo_por_camino.values() if not r["ok"]]
    exitos = [r["intento_en"] for r in intentos if r["ok"]]
    con_cadencia = {o: r for o, r in ultimo_por_camino.items() if o in CADENCIA}
    atrasados = sorted(o for o, r in con_cadencia.items() if _atrasado(o, r["intento_en"], hoy))
    ultimo = intentos[-1] if intentos else None
    error_vigente = next((r for r in sorted(con_error, key=lambda r: r["intento_en"], reverse=True)
                          if dato_vencido or not any(t > r["intento_en"] for t in exitos)), None)
    out = {"caminos": caminos, "caminos_con_error": sorted(r["origen"] for r in con_error),
           "caminos_atrasados": atrasados,
           "ultimo_intento": a_hora_ar(ultimo["intento_en"]) if ultimo else None,
           "ultimo_intento_ok": bool(ultimo["ok"]) if ultimo else None,
           "ultimo_error": error_vigente["error"] if error_vigente else (
               con_error[-1]["error"] if con_error else None),
           "ultimo_error_en": a_hora_ar((error_vigente or (con_error[-1] if con_error else {})).get("intento_en"))}
    if manual:
        return {**out, "estado_actualizacion": "manual"}
    if error_vigente:
        return {**out, "estado_actualizacion": "error_descarga"}
    if not con_cadencia or len(atrasados) == len(con_cadencia):
        return {**out, "estado_actualizacion": "sin_intentos"}
    if proxima_actualizacion:
        prox = date.fromisoformat(proxima_actualizacion)
        intento_despues = any(r["ok"] and (r["intento_en"] + OFFSET_AR).date() >= prox for r in intentos)
        if hoy > prox and intento_despues:
            return {**out, "estado_actualizacion": "sin_dato_nuevo"}
    return {**out, "estado_actualizacion": "al_dia"}


_VACIO = {"ultima_actualizacion": None, "ultima_revision": None, "ultimo_intento": None, "ultimo_intento_ok": None,
          "ultimo_error": None, "ultimo_error_en": None, "proxima_actualizacion": None, "proxima_tipo": None,
          "proxima_periodo": None, "proxima_fuente": None, "estado_actualizacion": None, "estado_componente": None,
          "caminos": [], "caminos_con_error": [], "caminos_atrasados": []}


def _entradas(con) -> dict[str, dict]:
    """Por clave: cuando entro el periodo mas reciente y la ultima revision."""
    out = {c: {"ultima_actualizacion": a_hora_ar(cr)} for c, cr in con.execute("""
        SELECT m.clave, m.creado_en FROM macro_historico m
        JOIN (SELECT clave, MAX(fecha) AS f FROM macro_historico GROUP BY clave) u
          ON u.clave = m.clave AND u.f = m.fecha;""")}
    for c, rev in con.execute("""SELECT clave, MAX(actualizado_en) FROM macro_historico
                                 WHERE actualizado_en > datetime(creado_en, '+1 minute') GROUP BY clave;"""):
        out.setdefault(c, {"ultima_actualizacion": None})["ultima_revision"] = a_hora_ar(rev)
    return out


def _intentos(con, desde: datetime) -> dict[str, list[dict]]:
    out = defaultdict(list)
    for i, t, origen, ok, error, pn in con.execute(
            "SELECT indicador_id, intento_en, origen, ok, error, periodo_nuevo FROM indicadores_cargas "
            "WHERE intento_en >= ? ORDER BY intento_en;", (desde.strftime("%Y-%m-%d %H:%M:%S"),)):
        out[i].append({"intento_en": _ts(t), "origen": origen, "ok": ok, "error": error, "periodo_nuevo": pn})
    return out


def _estado_de(ind_id, frec, ultima_fecha, entradas, rezagos, cal, intentos, hoy, vencido=False) -> dict:
    prox = proxima(frec, ultima_fecha, cal.get(ind_id), rezagos.get(ind_id, REZAGO_CONOCIDO.get(ind_id)),
                   FRED_DIAS_MINIMOS.get(ind_id, 0))
    est = calcular_estado(intentos.get(ind_id, []), prox["proxima_actualizacion"], hoy, ind_id in CARGA_MANUAL,
                          vencido)
    e = entradas.get(ind_id, {})
    return {**_VACIO, **prox, **est, "ultima_actualizacion": e.get("ultima_actualizacion"),
            "ultima_revision": e.get("ultima_revision")}


def agregar_actualizacion(con, indicadores: list[dict], ahora: datetime | None = None) -> list[dict]:
    """Agrega a cada fila de listar_indicadores los campos de ultima/proxima
    actualizacion y el estado. No cambia ningun campo existente."""
    ahora = ahora or ahora_utc()
    hoy = hoy_ar(ahora)
    if configuracion.es_demo():
        # Demo: sin registro de cargas (y "hoy" fijo): solo la proxima publicacion.
        return [{**ind, **_VACIO, **proxima(ind["frecuencia"], ind.get("fecha"))} for ind in indicadores]
    cat = {i["id"]: i for i in im.catalogo(con, solo_activos=False)}
    frecs = {i: c["frecuencia"] for i, c in cat.items()}
    entradas = _entradas(con)
    rezagos = rezagos_medidos(con, frecs, hoy)
    cal = calendarios(con)
    intentos = _intentos(con, ahora - timedelta(days=RETENCION_DIAS + 30))
    ultimas = {c: f for c, f in con.execute("SELECT clave, MAX(fecha) FROM macro_historico GROUP BY clave;")}
    out = []
    for ind in indicadores:
        deps = DEPENDENCIAS.get(ind["id"])
        if deps is None:
            extra = _estado_de(ind["id"], ind["frecuencia"], ind.get("fecha"), entradas, rezagos, cal, intentos, hoy,
                               bool(ind.get("dato_vencido")))
            out.append({**ind, **extra})
            continue
        prox = proxima(ind["frecuencia"], ind.get("fecha"), None, None)
        if not deps:
            out.append({**ind, **_VACIO, **prox, "estado_actualizacion": "sin_registro"})
            continue
        def _vencido(d):
            c = cat.get(d)
            return bool(c) and im.vencimiento(ultimas.get(d), c["frecuencia"], c["max_dias_sin_dato"],
                                              hoy)["dato_vencido"]
        comps = [(d, _estado_de(d, frecs.get(d, ind["frecuencia"]), ultimas.get(d), entradas, rezagos, cal,
                                intentos, hoy, _vencido(d))) for d in deps]
        # El componente que lo explica: el de peor estado; empate -> el que entro hace mas tiempo.
        d, peor = min(comps, key=lambda c: (PRECEDENCIA.index(c[1]["estado_actualizacion"])
                                            if c[1]["estado_actualizacion"] in PRECEDENCIA else 99,
                                            c[1]["ultima_actualizacion"] or ""))
        # Proxima del derivado: su ultima fecha, con el rezago medido del componente que lo explica.
        prox = proxima(ind["frecuencia"], ind.get("fecha"), None, rezagos.get(d))
        out.append({**ind, **peor, **prox, "estado_componente": d})
    return out


def _resumen_fila(i: dict, *campos) -> dict:
    return {k: i.get(k) for k in ("id", "nombre", "fuente", "frecuencia", *campos)}


def calendario_datos(indicadores_con_estado: list[dict], hoy: date | None = None) -> dict:
    """Bloque "Calendario de datos" (GET /api/calendario-datos, comite):
    (a) problemas: dato vencido, estado distinto de al_dia (incluye manual) o
    algun camino con error; (b) proximos: publicaciones en los proximos 7 dias,
    sin las diarias (salen todos los dias habiles: no ayudan a decidir si esperar)."""
    hoy = hoy or hoy_ar()
    tranquilos = (None, "al_dia", "sin_registro")
    problemas = [_resumen_fila(i, "fecha", "dias_sin_dato", "max_dias_sin_dato", "dato_vencido",
                               "estado_actualizacion", "estado_componente", "ultima_actualizacion", "ultimo_intento",
                               "ultimo_error", "caminos_con_error")
                 for i in indicadores_con_estado
                 if i.get("dato_vencido") or i.get("estado_actualizacion") not in tranquilos or i.get("caminos_con_error")]
    problemas.sort(key=lambda p: (not p["dato_vencido"], -(p["dias_sin_dato"] or 0), p["id"]))
    limite = (hoy + timedelta(days=DIAS_PROXIMOS)).isoformat()
    proximos = [_resumen_fila(i, "proxima_actualizacion", "proxima_tipo", "proxima_periodo", "proxima_fuente")
                for i in indicadores_con_estado
                if i.get("proxima_actualizacion") and i.get("frecuencia") != "diaria"
                and hoy.isoformat() <= i["proxima_actualizacion"] <= limite]
    proximos.sort(key=lambda p: (p["proxima_actualizacion"], p["proxima_tipo"] != "calendario", p["id"]))
    return {"hoy": hoy.isoformat(), "problemas": problemas, "proximos": proximos}


def indicadores_del_camino(con, origen: str, tanda: int | None = None) -> list[str]:
    """Los indicadores que intenta una corrida de ese camino (para anotar el
    error cuando la corrida entera falla). Import tardio: solo hace falta
    cuando algo fallo, y los cargadores traen dependencias pesadas."""
    if origen == "macro":
        import cargar_indicadores_macro as m
        return m.indicadores_refresco(tanda)
    from cargar_benchmarks_macro import indicadores_de_claves
    if origen == "benchmarks":
        import cargar_benchmarks_macro as m
        return indicadores_de_claves(con, [c for _, c, _ in m.PASOS])
    if origen == "economia_real":
        import cargar_indicadores_economia_real as m
        return indicadores_de_claves(con, [c for _, c, _ in m.pasos()])
    if origen == "zpindex":
        import cargar_zpindex as m
        return indicadores_de_claves(con, m.claves_del_camino())  # v2.59: venta + alquiler
    if origen == "inmobiliario":
        # Sus claves son ids del catalogo (upsert_serie directo, sin benchmarks_macro).
        import cargar_inmobiliario_cierre as m
        marcas = ", ".join("?" * len(m.CLAVES))
        return [r[0] for r in con.execute(f"SELECT id FROM indicadores_catalogo WHERE id IN ({marcas}) ORDER BY id;",
                                          m.CLAVES)]
    if origen == "clases_activo":
        import cargar_series_clases_activo as m
        marcas = ", ".join("?" * len(m.CLAVES))
        return [r[0] for r in con.execute(f"SELECT id FROM indicadores_catalogo WHERE id IN ({marcas}) ORDER BY id;",
                                          m.CLAVES)]
    if origen == "flujos_dolares":
        import cargar_flujos_dolares as m
        marcas = ", ".join("?" * len(m.CLAVES))
        return [r[0] for r in con.execute(f"SELECT id FROM indicadores_catalogo WHERE id IN ({marcas}) ORDER BY id;",
                                          m.CLAVES)]
    raise ValueError(f"camino sin corrida propia: {origen!r}")
