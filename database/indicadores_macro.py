"""
PWOS -- Indicadores macro con historial, umbrales y objetivos (Epica 21,
2026-09-29). Nucleo compartido por el cargador (cargar_indicadores_macro.py),
cargar_benchmarks_macro.py, la API y las alertas de tesis
(alertas_umbrales.py):

- `indicadores_catalogo` (schema v2.39) es la UNICA lista de indicadores.
  De ahi salen la validacion de `tesis_umbrales.indicador` (antes un CHECK
  SQL + `INDICADORES_VALIDOS` + `_CLAVE_BENCHMARKS` + la lista de app.js,
  4 copias a mano), el mapeo a `benchmarks_macro` (`clave_benchmark`) y
  las etiquetas del front (GET /api/indicadores-catalogo).
- La serie vive en `macro_historico` (reusada y ampliada, decision del
  usuario 2026-09-29, en vez de una tabla nueva): `clave` =
  `indicadores_catalogo.id`. Se escribe SOLO con `upsert_serie`: la
  ultima version de un dato revisado por la fuente pisa a la anterior
  (FRED revisa el CPI, INDEC el EMAE), un NULL/NaN nunca pisa un valor
  existente, y cada carga informa cuantas filas existentes cambiaron.
- `calcular_metricas` es la UNICA funcion de delta 3m/12m y percentil 10
  anios -- se calcula al vuelo desde la serie, no se guarda. Tests en
  test_indicadores_macro.py.
- Los indicadores DERIVADOS (`DERIVADOS`) no viven en `macro_historico`: se
  calculan al vuelo (la brecha desde `precios`, el resto desde otras series:
  prima de riesgo, Merval en USD, y desde v2.56 el acumulado de 20 ruedas de
  las compras del BCRA, las reservas netas de encajes y su cociente con los
  vencimientos en ME).

Sin FK real hacia el catalogo: las conexiones de api.py no activan
PRAGMA foreign_keys (deuda tecnica anotada aparte en ESTADO_PWOS.md), asi
que la validacion contra el catalogo se hace aca, en Python.
"""
import calendar
import json
import math
import statistics
from bisect import bisect_right
from datetime import date, datetime, timedelta

from brecha_cambiaria import brecha_ccl_mep_historico, brecha_oficial_mep_historico, serie_mayorista
import configuracion

TIPOS_DELTA = ("pp", "pct")
# semanal/anual: Tanda 3 (v2.41). Semanal se trata como diaria (tolerancia en
# dias); anual, por mes calendario con 2 meses de tolerancia -> su delta a
# 3 meses queda vacio (no hay dato trimestral) y el de 12 compara con el anio previo.
FRECUENCIAS = ("diaria", "semanal", "mensual", "trimestral", "anual")
OPERADORES = ("mayor_que", "menor_que")

# Hasta donde se acepta una observacion de referencia MAS VIEJA que la
# fecha objetivo del delta (nunca una posterior). Diaria: en dias (fines
# de semana, feriados, huecos cortos de la fuente). Mensual/trimestral:
# en meses calendario -- la comparacion es por mes, no por dia, porque
# las fuentes fechan distinto (FRED el dia 1, INDEC/argentinadatos fin de
# mes) y "30-nov menos 3 meses" no puede caer en un mes equivocado.
TOLERANCIA_DIAS_DIARIA = 10
# Semanal: 17 dias = hasta 2 semanas sin dato (FactSet publica algunas
# semanas una edicion reducida sin el P/E -- hueco real de la fuente, no se inventa).
TOLERANCIA_DIAS = {"diaria": TOLERANCIA_DIAS_DIARIA, "semanal": 17}
TOLERANCIA_MESES = {"mensual": 1, "trimestral": 2, "anual": 2}

VENTANA_PERCENTIL_MESES = 120  # 10 anios

# Antiguedad maxima esperada del ultimo dato, en dias corridos (v2.51, ticket
# S5b del 2026-11-05): la edad maxima que llega a tener el dato justo antes de
# que entre el siguiente (frecuencia + rezago de publicacion + margen; diaria
# y semanal medidas el 2026-11-06 contra las cargas de n8n). Se cuenta
# desde el FIN del periodo que cubre la observacion (fin_periodo), no desde
# su fecha: las fuentes fechan distinto (el EMAE de agosto viene como 01-08,
# la inflacion de septiembre como 30-09). Un indicador lo sobrescribe con
# `indicadores_catalogo.max_dias_sin_dato` (NULL = este default).
MAX_DIAS_SIN_DATO = {"diaria": 7, "semanal": 21, "mensual": 75, "trimestral": 150, "anual": 450}

# Series de empleo de EEUU (v2.47) que 2020 deforma (nominas -20 millones en
# un mes, subsidios > 6 millones): el percentil se calcula igual y la tarjeta
# lo avisa mientras la ventana de 10 anios incluya 2020.
NOTA_VENTANA_2020 = ("nominas_eeuu_prom3m", "subsidios_desempleo_4s", "participacion_eeuu")

# Comparacion de "cambio de valor" en upsert_serie: redondeo a 4
# decimales, la misma precision con la que append_macro_historico
# guardaba hasta la Epica 21 -- asi una recarga de datos viejos con mas
# decimales no se cuenta como "revision" de la fuente.
DECIMALES_COMPARACION = 4


# ---------------------------------------------------------------- utilidades
def restar_meses(d: date, meses: int) -> date:
    """`d` menos `meses` meses calendario; el dia se recorta al ultimo del
    mes destino (31-may menos 3 meses = 28/29-feb)."""
    total = d.year * 12 + (d.month - 1) - meses
    anio, mes0 = divmod(total, 12)
    ultimo = calendar.monthrange(anio, mes0 + 1)[1]
    return date(anio, mes0 + 1, min(d.day, ultimo))


def _indice_mes(d: date) -> int:
    return d.year * 12 + d.month - 1


def fecha_iso(f) -> str:
    """Normaliza date / datetime / pandas.Timestamp / str a 'YYYY-MM-DD'."""
    if isinstance(f, str):
        return date.fromisoformat(f[:10]).isoformat()
    if isinstance(f, datetime) or hasattr(f, "to_pydatetime"):
        return f.date().isoformat()
    if isinstance(f, date):
        return f.isoformat()
    raise ValueError(f"fecha no reconocida: {f!r}")


def float_limpio(v) -> float | None:
    """float nativo de Python (nunca numpy -- leccion del BLOB), o None si
    el valor es None/NaN/infinito/no numerico."""
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _serie_limpia(serie) -> tuple[list[date], list[float]]:
    """Ordena por fecha, descarta valores invalidos y deja 1 valor por
    fecha (el ultimo que aparece)."""
    por_fecha: dict[date, float] = {}
    for f, v in serie:
        x = float_limpio(v)
        if x is None:
            continue
        por_fecha[date.fromisoformat(fecha_iso(f))] = x
    fechas = sorted(por_fecha)
    return fechas, [por_fecha[f] for f in fechas]


# ---------------------------------------------------- delta 3m/12m y percentil
def _referencia(fechas: list[date], fecha_actual: date, meses: int, frecuencia: str) -> int | None:
    """Indice de la observacion de referencia para el delta a `meses`:
    la mas reciente que NO pasa hacia adelante de fecha_actual - meses,
    dentro de la tolerancia de su frecuencia. None si no hay."""
    objetivo = restar_meses(fecha_actual, meses)
    if frecuencia in ("diaria", "semanal"):
        i = bisect_right(fechas, objetivo) - 1
        if i < 0 or (objetivo - fechas[i]).days > TOLERANCIA_DIAS[frecuencia]:
            return None
        return i
    mes_objetivo = _indice_mes(objetivo)
    candidato = None
    for i, f in enumerate(fechas):
        if _indice_mes(f) <= mes_objetivo:
            candidato = i
        else:
            break
    if candidato is None or mes_objetivo - _indice_mes(fechas[candidato]) > TOLERANCIA_MESES[frecuencia]:
        return None
    return candidato


def _delta(actual: float, ref: float, tipo_delta: str) -> float | None:
    if tipo_delta == "pp":
        return actual - ref
    # pct: variacion porcentual. Sin sentido con base <= 0 (todos los
    # indicadores `pct` del catalogo son niveles positivos).
    if ref <= 0:
        return None
    return (actual / ref - 1) * 100


def percentil(valores: list[float], x: float) -> float | None:
    """Posicion de `x` dentro de `valores` (que lo incluye): 0 = minimo,
    100 = maximo. Empates contados a la mitad (rango medio), asi una
    serie constante da 50. None con menos de 2 observaciones."""
    n = len(valores)
    if n < 2:
        return None
    menores = sum(1 for v in valores if v < x)
    iguales = sum(1 for v in valores if v == x)
    return 100 * (menores + 0.5 * (iguales - 1)) / (n - 1)


def calcular_metricas(serie, tipo_delta: str, frecuencia: str) -> dict:
    """`serie`: iterable de (fecha, valor). Devuelve valor actual (ultima
    observacion, con SU fecha), delta a 3 y 12 meses (con la fecha de la
    observacion contra la que se comparo) y percentil del valor actual
    en la ventana de 10 anios que termina en la fecha actual. Si hay
    menos de 10 anios de historia, el percentil usa lo que haya y
    `historia_corta` = True (la UI muestra "n anios de historia")."""
    if tipo_delta not in TIPOS_DELTA:
        raise ValueError(f"tipo_delta invalido: {tipo_delta!r}")
    if frecuencia not in FRECUENCIAS:
        raise ValueError(f"frecuencia invalida: {frecuencia!r}")

    fechas, valores = _serie_limpia(serie)
    vacio = {
        "valor": None, "fecha": None,
        "delta_3m": None, "fecha_ref_3m": None,
        "delta_12m": None, "fecha_ref_12m": None,
        "percentil_10a": None, "mediana_10a": None, "n_obs_ventana": 0,
        "anios_historia": None, "historia_corta": None,
    }
    if not fechas:
        return vacio

    fecha_actual, actual = fechas[-1], valores[-1]
    out = dict(vacio, valor=actual, fecha=fecha_actual.isoformat())

    for meses, sufijo in ((3, "3m"), (12, "12m")):
        i = _referencia(fechas, fecha_actual, meses, frecuencia)
        if i is not None:
            out[f"delta_{sufijo}"] = _delta(actual, valores[i], tipo_delta)
            out[f"fecha_ref_{sufijo}"] = fechas[i].isoformat()

    inicio_ventana = restar_meses(fecha_actual, VENTANA_PERCENTIL_MESES)
    ventana = [v for f, v in zip(fechas, valores) if f >= inicio_ventana]
    out["percentil_10a"] = percentil(ventana, actual)
    # Mediana de la misma ventana (Tanda 4): contexto, no
    # decide colores. Mediana y no media: no la deforman los extremos.
    out["mediana_10a"] = statistics.median(ventana) if ventana else None
    out["n_obs_ventana"] = len(ventana)
    primera_en_ventana = max(fechas[0], inicio_ventana)
    out["anios_historia"] = round((fecha_actual - primera_en_ventana).days / 365.25, 1)
    # Historia corta = la serie arranca DESPUES del inicio de la ventana
    # (con el mismo margen que el delta, para no marcar como "corta" una
    # mensual que arranca el 1ro de un mes y la ventana el 30).
    margen = timedelta(days=TOLERANCIA_DIAS[frecuencia] if frecuencia in TOLERANCIA_DIAS
                       else 31 * TOLERANCIA_MESES[frecuencia])
    out["historia_corta"] = fechas[0] > inicio_ventana + margen
    return out


# ---------------------------------------------------------------- dato vencido
def fin_periodo(fecha: date, frecuencia: str) -> date:
    """Ultimo dia del periodo que cubre una observacion: el mes, el trimestre
    o el anio que contiene `fecha` (sirve igual si la fuente fecha el dia 1 o
    el ultimo). Diaria y semanal: la fecha misma."""
    if frecuencia == "mensual":
        return date(fecha.year, fecha.month, calendar.monthrange(fecha.year, fecha.month)[1])
    if frecuencia == "trimestral":
        mes = ((fecha.month - 1) // 3 + 1) * 3
        return date(fecha.year, mes, calendar.monthrange(fecha.year, mes)[1])
    if frecuencia == "anual":
        return date(fecha.year, 12, 31)
    return fecha


def vencimiento(fecha, frecuencia: str, max_dias: int | None = None, hoy: date | None = None) -> dict:
    """Antiguedad del ultimo dato: `dias_sin_dato` = hoy - fin del periodo
    (nunca negativo), `max_dias_sin_dato` = el del catalogo o el default de
    la frecuencia, `dato_vencido` = dias > max. Sin dato: no esta vencido
    (la tarjeta ya dice "sin datos todavia")."""
    if frecuencia not in FRECUENCIAS:
        raise ValueError(f"frecuencia invalida: {frecuencia!r}")
    maximo = max_dias if max_dias is not None else MAX_DIAS_SIN_DATO[frecuencia]
    if not fecha:
        return {"max_dias_sin_dato": maximo, "dias_sin_dato": None, "dato_vencido": False}
    hoy = hoy or configuracion.hoy()
    f = fecha if isinstance(fecha, date) else date.fromisoformat(str(fecha)[:10])
    dias = max(0, (hoy - fin_periodo(f, frecuencia)).days)
    return {"max_dias_sin_dato": maximo, "dias_sin_dato": dias, "dato_vencido": dias > maximo}


# ---------------------------------------------------------------- catalogo
_COLS_CATALOGO = ("id", "nombre", "seccion", "unidad", "tipo_delta", "frecuencia", "fuente",
                  "serie_origen", "prioridad", "activo", "orden", "clave_benchmark", "decimales", "semaforo",
                  "max_dias_sin_dato", "grafico")

# Tipo de grafico de la tarjeta (v2.56): NULL = linea con zonas; barras con signo
# para los flujos, con el lado favorable (verde) = positivo o negativo.
GRAFICOS = (None, "barras_positivo", "barras_negativo")


def catalogo(con, solo_activos: bool = True) -> list[dict]:
    where = "WHERE activo = 1" if solo_activos else ""
    filas = con.execute(
        f"SELECT {', '.join(_COLS_CATALOGO)} FROM indicadores_catalogo {where} ORDER BY orden, id;"
    ).fetchall()
    return [dict(zip(_COLS_CATALOGO, f)) for f in filas]


def indicador(con, indicador_id: str) -> dict | None:
    fila = con.execute(
        f"SELECT {', '.join(_COLS_CATALOGO)} FROM indicadores_catalogo WHERE id = ?;", (indicador_id,)
    ).fetchone()
    return dict(zip(_COLS_CATALOGO, fila)) if fila else None


def validar_indicador(con, indicador_id: str, solo_activos: bool = True) -> dict:
    """Devuelve la fila del catalogo o levanta ValueError. Reemplaza el
    CHECK hardcodeado de tesis_umbrales.indicador (Epica 21)."""
    ind = indicador(con, indicador_id)
    if ind is None or (solo_activos and not ind["activo"]):
        raise ValueError(f"indicador invalido: {indicador_id!r} (no esta activo en indicadores_catalogo)")
    return ind


def id_por_clave_benchmark(con, clave_benchmark: str) -> str | None:
    fila = con.execute(
        "SELECT id FROM indicadores_catalogo WHERE clave_benchmark = ?;", (clave_benchmark,)
    ).fetchone()
    return fila[0] if fila else None


# ---------------------------------------------------------------- serie
def _serie_brecha(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    return [(r["fecha"], r["brecha_pct"]) for r in brecha_ccl_mep_historico(con, desde, hasta)]


def _serie_brecha_oficial(oficial: str):
    """v2.69: MEP / oficial (minorista o mayorista) - 1, mismo MEP que la brecha CCL/MEP."""
    def serie(con, desde=None, hasta=None) -> list[tuple[str, float]]:
        return [(r["fecha"], r["brecha_pct"]) for r in brecha_oficial_mep_historico(con, oficial, desde, hasta)]
    return serie


def _mes_idx(fecha: str) -> int:
    return int(fecha[:4]) * 12 + int(fecha[5:7])


def _serie_ventana(clave: str, n: int, promedio: bool):
    """v2.70: suma (o promedio) de `n` meses CONSECUTIVOS de una serie mensual; un mes sin
    los n valores no tiene punto (nada interpolado). La ventana se arma con toda la historia."""
    def serie(con, desde=None, hasta=None) -> list[tuple[str, float]]:
        base = leer_serie(con, clave, None, hasta)
        por_mes = {_mes_idx(f): v for f, v in base}
        out = []
        for f, _ in base:
            k = _mes_idx(f)
            vals = [por_mes.get(k - i) for i in range(n)]
            if all(v is not None for v in vals) and (not desde or f >= desde):
                total = sum(vals)
                out.append((f, total / n if promedio else total))
        return out
    return serie


def _serie_diferencia(a: str, b: str):
    """v2.70: a - b en los meses que tienen las dos."""
    def serie(con, desde=None, hasta=None) -> list[tuple[str, float]]:
        sb = dict(leer_serie(con, b, desde, hasta))
        return [(f, v - sb[f]) for f, v in leer_serie(con, a, desde, hasta) if f in sb]
    return serie


def tasa_real_mensual_ars(tea_diaria, rem_12m) -> list[tuple[str, float]]:
    """v2.71: tasa real ex ante en pesos, mensual (% por mes). Por mes con REM:
    (1 + TEA promedio de la TAMAR en ese mes)^(1/12) / (1 + REM inflacion 12m)^(1/12) - 1.
    Un mes sin TAMAR o sin REM no tiene punto (nada interpolado). Fecha = 1ro del mes."""
    por_mes: dict[str, list[float]] = {}
    for f, v in tea_diaria:
        if v is not None:
            por_mes.setdefault(str(f)[:7], []).append(v)
    out = []
    for f, rem in rem_12m:
        mes = str(f)[:7]
        if rem is None or mes not in por_mes:
            continue
        tea = sum(por_mes[mes]) / len(por_mes[mes])
        out.append((f"{mes}-01", ((1 + tea / 100) ** (1 / 12) / (1 + rem / 100) ** (1 / 12) - 1) * 100))
    return sorted(out)


def _serie_tasa_real_ars(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    # El mes de `desde` entero: el promedio de la TAMAR no puede arrancar a mitad de mes.
    desde_mes = f"{desde[:7]}-01" if desde else None
    return tasa_real_mensual_ars(leer_serie(con, "tamar_tea", desde_mes, hasta),
                                 leer_serie(con, "rem_inflacion_12m", desde_mes, hasta))


# v2.72: pesos fijos del DXY (ICE) para el diferencial de tasas de politica.
PESOS_DXY = {"tasa_bce": 0.576, "tasa_boj": 0.136, "tasa_boe": 0.119, "tasa_boc": 0.091,
             "tasa_riksbank": 0.042, "tasa_snb": 0.036}


def diferencial_tasas(fed, componentes: dict[str, list]) -> list[tuple[str, float]]:
    """Fed (punto medio) - promedio ponderado con los pesos del DXY, solo en las
    fechas que tienen las 7 tasas (nada interpolado)."""
    por = {k: dict(v) for k, v in componentes.items()}
    out = []
    for f, v in fed:
        if all(f in por.get(k, {}) for k in PESOS_DXY):
            out.append((f, v - sum(w * por[k][f] for k, w in PESOS_DXY.items())))
    return out


def _serie_diferencial(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    return diferencial_tasas(leer_serie(con, "fed_tasa_politica", desde, hasta),
                             {k: leer_serie(con, k, desde, hasta) for k in PESOS_DXY})


def regimen_descuento(valor: float | None) -> str | None:
    """Lo que descuenta el mercado (UST 2a - EFFR), regimen propuesto en el ticket
    (texto, sin color): > 0,75 subas; 0,25-0,75 neutral; < 0 bajas. El tramo
    0-0,25 el ticket no lo nombra: «entre neutral y bajas»."""
    if valor is None:
        return None
    if valor > 0.75:
        return "descuenta subas"
    if valor >= 0.25:
        return "neutral"
    if valor >= 0:
        return "entre neutral y bajas"
    return "descuenta bajas"


def _serie_mayorista(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    """v2.69: el A3500 que ya esta en `precios` (USD_A3500, BCRA variable 5), sin duplicarlo."""
    return list(serie_mayorista(con, desde, hasta).items())


def _serie_prima_riesgo(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    """Prima de riesgo de acciones (Tanda 3, #31) = rendimiento de las
    ganancias esperadas (100 / P/E forward) - tasa real 10 anios (TIPS), en
    cada fecha con P/E, contra la TIPS de ese dia o la habil mas cercana
    hacia atras (hasta 10 dias; si no hay, esa fecha no se calcula)."""
    pe = leer_serie(con, "pe_forward", desde, hasta)
    if not pe:
        return []
    tips = leer_serie(con, "tips_10y", (date.fromisoformat(pe[0][0]) - timedelta(days=15)).isoformat(), hasta)
    fechas_t = [date.fromisoformat(f) for f, _ in tips]
    out = []
    for f, v in pe:
        d = date.fromisoformat(f)
        i = bisect_right(fechas_t, d) - 1
        if v and v > 0 and i >= 0 and (d - fechas_t[i]).days <= TOLERANCIA_DIAS_DIARIA:
            out.append((f, 100 / v - tips[i][1]))
    return out


def _serie_merval_usd(con, desde=None, hasta=None, componente: str = "merval") -> list[tuple[str, float]]:
    """Merval en dolares CCL (ajuste de la Epica 21, 2026-09-30: el Merval
    en pesos nominales daba siempre un percentil alto por la inflacion) =
    indice / USD_CCL de `precios` (diaria desde 2013), contra el CCL del
    mismo dia o el habil anterior (hasta 5 dias; si no hay, no se calcula).
    `componente`: "merval" (S&P Merval, hasta el 16-10-2026) o "msci_merval"
    (MSCI Merval, desde el 19-10-2026): dos indices distintos, nunca empalmados."""
    merval = leer_serie(con, componente, desde, hasta)
    if not merval:
        return []
    condiciones, params = ["a.ticker = 'USD_CCL'", "p.precio > 0", "p.fecha >= ?"], [
        (date.fromisoformat(merval[0][0]) - timedelta(days=7)).isoformat()]
    if hasta:
        condiciones.append("p.fecha <= ?")
        params.append(hasta)
    ccl = con.execute(
        f"SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id "
        f"WHERE {' AND '.join(condiciones)} ORDER BY p.fecha;", params).fetchall()
    fechas_c = [date.fromisoformat(f) for f, _ in ccl]
    out = []
    for f, v in merval:
        d = date.fromisoformat(f)
        i = bisect_right(fechas_c, d) - 1
        if i >= 0 and (d - fechas_c[i]).days <= 5:
            out.append((f, v / ccl[i][1]))
    return out


RUEDAS_ACUMULADO = 20


def calendario_ruedas(con, desde: str | None = None, hasta: str | None = None) -> list[str]:
    """Ruedas del BCRA = fechas con compras O con reservas (las reservas se
    publican todos los dias habiles). Un dia con reservas y sin compras es una
    compra que la fuente no publico (todavia), no un 0."""
    condiciones, params = ["clave IN ('compras_bcra', 'reservas_bcra')"], []
    if desde:
        condiciones.append("fecha >= ?")
        params.append(desde)
    if hasta:
        condiciones.append("fecha <= ?")
        params.append(hasta)
    return [f for (f,) in con.execute(
        f"SELECT DISTINCT fecha FROM macro_historico WHERE {' AND '.join(condiciones)} ORDER BY fecha;", params)]


def acumulado_ruedas(compras: dict[str, float], ruedas: list[str], n: int = RUEDAS_ACUMULADO) -> list[dict]:
    """Acumulado movil de las compras del BCRA (v2.56, ticket S6b): en cada
    fecha con compra publicada, la suma de las ultimas `n` ruedas del
    calendario que terminan en ella. Una rueda sin compra publicada no suma
    ni cuenta como 0 (queda en `faltantes`); un 0 publicado suma 0 (puede que
    el BCRA no haya comprado) y se cuenta en `ceros`. Sin `n` ruedas de
    calendario hacia atras (inicio de la serie), esa fecha no se calcula.
    El calendario arranca en la primera compra publicada (las reservas tienen
    historia mas larga: antes no hay "rueda sin publicar", hay serie que no existia).
    Funcion pura (tests)."""
    if not compras:
        return []
    inicio = min(compras)
    ruedas = [r for r in ruedas if r >= inicio]
    out = []
    for i, f in enumerate(ruedas):
        if f not in compras or i + 1 < n:
            continue
        ventana = ruedas[i + 1 - n:i + 1]
        con_dato = [d for d in ventana if d in compras]
        out.append({
            "fecha": f, "valor": sum(compras[d] for d in con_dato), "desde": ventana[0],
            "ruedas": n, "con_dato": len(con_dato),
            "faltantes": [d for d in ventana if d not in compras],
            "ceros": [d for d in con_dato if compras[d] == 0],
        })
    return out


def _acumulado_compras(con, desde=None, hasta=None) -> list[dict]:
    # Margen para que la primera fecha pedida tenga sus 20 ruedas hacia atras.
    desde_cal = (date.fromisoformat(desde) - timedelta(days=60)).isoformat() if desde else None
    compras = dict(leer_serie(con, "compras_bcra", desde_cal, hasta))
    filas = acumulado_ruedas(compras, calendario_ruedas(con, desde_cal, hasta))
    return [r for r in filas if not desde or r["fecha"] >= desde]


def _serie_compras_20r(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    return [(r["fecha"], r["valor"]) for r in _acumulado_compras(con, desde, hasta)]


TOLERANCIA_COMPONENTE_DIAS = 5
# Lo que se resta de las brutas. Si aparece una serie publica confiable (swap, pases), se suma aca.
COMPONENTES_RESERVAS_NETAS = ("encajes_usd_bcra",)


def _valor_hasta(fechas: list[date], valores: list[float], d: date, tolerancia: int) -> float | None:
    """Valor de la fecha `d` o del dato anterior mas cercano, hasta `tolerancia` dias antes."""
    i = bisect_right(fechas, d) - 1
    if i < 0 or (d - fechas[i]).days > tolerancia:
        return None
    return valores[i]


def _serie_reservas_netas(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    """Reservas netas de encajes (v2.56) = brutas - cuentas corrientes en ME en
    el BCRA (encajes, BCRA 1243), en cada fecha de las brutas, contra el encaje
    del mismo dia o el anterior (hasta 5 dias; si no hay, esa fecha no se
    calcula). NO resta el swap con China (el BCRA no publica una serie), los
    pases (la variable 76 no los registra desde 2016) ni otros pasivos de corto
    plazo: es una cota superior de las netas."""
    brutas = leer_serie(con, "reservas_bcra", desde, hasta)
    if not brutas:
        return []
    desde_comp = (date.fromisoformat(brutas[0][0]) - timedelta(days=TOLERANCIA_COMPONENTE_DIAS)).isoformat()
    componentes = []
    for clave in COMPONENTES_RESERVAS_NETAS:
        serie = leer_serie(con, clave, desde_comp, hasta)
        componentes.append(([date.fromisoformat(f) for f, _ in serie], [v for _, v in serie]))
    out = []
    for f, v in brutas:
        d = date.fromisoformat(f)
        restas = [_valor_hasta(fs, vs, d, TOLERANCIA_COMPONENTE_DIAS) for fs, vs in componentes]
        if None not in restas:
            out.append((f, v - sum(restas)))
    return out


def _serie_venc_reservas_netas(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    """Vencimientos de titulos en ME a 12 meses / reservas netas (v2.56), en %:
    en cada fecha de los vencimientos (trimestral), contra las reservas netas de
    esa fecha o hasta 10 dias antes."""
    venc = leer_serie(con, "vencimientos_me_12m", desde, hasta)
    if not venc:
        return []
    netas = _serie_reservas_netas(con, (date.fromisoformat(venc[0][0]) - timedelta(days=15)).isoformat(), hasta)
    fechas_n, valores_n = [date.fromisoformat(f) for f, _ in netas], [v for _, v in netas]
    out = []
    for f, v in venc:
        n = _valor_hasta(fechas_n, valores_n, date.fromisoformat(f), TOLERANCIA_DIAS_DIARIA)
        if n and n > 0:
            out.append((f, v / n * 100))
    return out


# --- Zonaprop: alquiler en USD/m2 y rentabilidad bruta (v2.59) ---------------
# Unidad media del informe: departamento de 2 ambientes / 1 dormitorio, 50 m2
# (pagina "Unidad media" de cada edicion). Conversion con el MEP PROMEDIO del
# mes del dato (precios, USD_MEP), coherente con ADR-001. La rentabilidad que
# publica Zonaprop no se usa: en 2022-2024 la calculo con el dolar oficial
# (por encima de la calculada con el MEP: hasta 1,6 pp en CABA y 3,3 pp en
# Cordoba 2023-10, con la brecha cerca del 140%; control 2026-11-19).
SUPERFICIE_UNIDAD_ZPINDEX_M2 = 50


def _mep_promedio_mensual(con, desde=None, hasta=None) -> dict[str, float]:
    """{'AAAA-MM': promedio del MEP de ese mes} desde `precios` (USD_MEP)."""
    condiciones, params = ["a.ticker = 'USD_MEP'", "p.precio > 0"], []
    if desde:
        condiciones.append("p.fecha >= ?")
        params.append(desde[:7] + "-01")
    if hasta:
        condiciones.append("p.fecha <= ?")
        params.append(hasta[:7] + "-31")
    return dict(con.execute(
        "SELECT substr(p.fecha, 1, 7), AVG(p.precio) FROM precios p JOIN activos a ON a.id = p.activo_id "
        f"WHERE {' AND '.join(condiciones)} GROUP BY 1;", params).fetchall())


def _serie_alquiler_usd_m2(region: str):
    def serie(con, desde=None, hasta=None) -> list[tuple[str, float]]:
        """Alquiler publicado (ARS/mes) / MEP promedio del mes / 50 m2, en
        USD/m2 por mes. Sin MEP de ese mes, esa fecha no se calcula."""
        alq = leer_serie(con, f"zpindex_{region}_alquiler_ars_mes", desde, hasta)
        if not alq:
            return []
        mep = _mep_promedio_mensual(con, alq[0][0], alq[-1][0])
        return [(f, v / mep[f[:7]] / SUPERFICIE_UNIDAD_ZPINDEX_M2) for f, v in alq if mep.get(f[:7])]
    return serie


def _serie_rentabilidad_zpindex(region: str):
    def serie(con, desde=None, hasta=None) -> list[tuple[str, float]]:
        """Rentabilidad bruta anual en % = alquiler USD/m2 x 12 / venta USD/m2,
        en cada edicion con las dos cifras (misma fecha)."""
        venta = dict(leer_serie(con, f"zpindex_{region}_venta_usd_m2", desde, hasta))
        return [(f, v * 12 / venta[f] * 100) for f, v in _serie_alquiler_usd_m2(region)(con, desde, hasta)
                if venta.get(f)]
    return serie


# --- Escribanos CABA: monto medio por escritura en USD con el MEP (v2.60) ----
# El Colegio publica el monto medio en USD convertido con el DOLAR OFICIAL
# promedio: en el cepo (2019-2023) sobreestima el valor en dolares. Se rearma el
# monto en pesos (USD publicado x su dolar) y se divide por el MEP promedio del
# mes (ADR-001). El MEP de `precios` arranca en 2018-10: antes, sin cepo
# (mercado unificado desde dic-2015 hasta sep-2019), se usa el USD publicado.
INICIO_CEPO_2019 = "2019-09"


def _serie_escribanos_usd_mep(con, desde=None, hasta=None) -> list[tuple[str, float]]:
    usd_oficial = leer_serie(con, "escribanos_caba_monto_medio_usd_oficial", desde, hasta)
    if not usd_oficial:
        return []
    dolar = dict(leer_serie(con, "escribanos_caba_dolar_oficial", desde, hasta))
    mep = _mep_promedio_mensual(con, usd_oficial[0][0], usd_oficial[-1][0])
    out = []
    for f, usd in usd_oficial:
        if mep.get(f[:7]) and dolar.get(f):
            out.append((f, usd * dolar[f] / mep[f[:7]]))
        elif f[:7] < INICIO_CEPO_2019:
            out.append((f, usd))
    return out


# Indicadores sin fila en macro_historico: su serie se calcula al vuelo.
DERIVADOS = {"ccl_mep_brecha_pct": _serie_brecha, "prima_riesgo_acciones": _serie_prima_riesgo,
             "merval_usd_ccl": _serie_merval_usd,
             "msci_merval_usd_ccl": lambda con, desde=None, hasta=None: _serie_merval_usd(con, desde, hasta,
                                                                                     "msci_merval"),
             "compras_bcra_20r": _serie_compras_20r,
             "reservas_netas_bcra": _serie_reservas_netas,
             "vencimientos_me_reservas_netas_pct": _serie_venc_reservas_netas,
             # v2.59: Zonaprop, Cordoba (principal) y CABA (referencia)
             "zpindex_cordoba_alquiler_usd_m2": _serie_alquiler_usd_m2("cordoba"),
             "zpindex_caba_alquiler_usd_m2": _serie_alquiler_usd_m2("caba"),
             "zpindex_cordoba_rentabilidad_pct": _serie_rentabilidad_zpindex("cordoba"),
             "zpindex_caba_rentabilidad_pct": _serie_rentabilidad_zpindex("caba"),
             # v2.60: Escribanos CABA en USD con el MEP
             "escribanos_caba_monto_medio_usd": _serie_escribanos_usd_mep,
             # v2.69: brechas cambiarias contra el oficial (mismo MEP que la CCL/MEP)
             "usd_oficial_mayorista": _serie_mayorista,
             "brecha_minorista_mep_pct": _serie_brecha_oficial("minorista"),
             "brecha_mayorista_mep_pct": _serie_brecha_oficial("mayorista"),
             # v2.70: flujos de dolares (convicción A1)
             "cc_cambiaria_prom3m_musd": _serie_ventana("cc_cambiaria_musd", 3, promedio=True),
             "personas_compras_netas_prom3m_musd": _serie_ventana("personas_compras_netas_musd", 3, promedio=True),
             "balanza_energetica_musd": _serie_diferencia("ica_exp_cye_musd", "ica_imp_cyl_musd"),
             "balanza_energetica_12m_musd": _serie_ventana("balanza_energetica_musd", 12, promedio=False),
             "saldo_comercial_musd": _serie_diferencia("ica_exportaciones_musd", "ica_importaciones_musd"),
             "saldo_comercial_12m_musd": _serie_ventana("saldo_comercial_musd", 12, promedio=False),
             # v2.71: tasa real ex ante en pesos (TAMAR TEA vs. REM)
             "tasa_real_ex_ante_ars": _serie_tasa_real_ars,
             # v2.72: Fed y diferencial de tasas
             "descuento_fed_2y": _serie_diferencia("ust_2y", "effr"),
             "diferencial_tasas_dxy": _serie_diferencial}


def leer_serie(con, indicador_id: str, desde: str | None = None, hasta: str | None = None) -> list[tuple[str, float]]:
    if indicador_id in DERIVADOS:
        return DERIVADOS[indicador_id](con, desde, hasta)
    condiciones, params = ["clave = ?"], [indicador_id]
    if desde:
        condiciones.append("fecha >= ?")
        params.append(desde)
    if hasta:
        condiciones.append("fecha <= ?")
        params.append(hasta)
    return con.execute(
        f"SELECT fecha, valor FROM macro_historico WHERE {' AND '.join(condiciones)} ORDER BY fecha;", params
    ).fetchall()


def upsert_serie(con, indicador_id: str, puntos, origen: str | None = None) -> dict:
    """Carga idempotente de observaciones en `macro_historico`.

    - Solo indicadores del catalogo (activos o no) y nunca un DERIVADO.
    - Un valor None/NaN/infinito se DESCARTA: nunca pisa un valor
      existente (condicion del usuario, 2026-09-29).
    - Fila nueva -> INSERT. Fila existente con valor distinto (a 4
      decimales) -> UPDATE con `actualizado_en`, y se cuenta como
      `filas_actualizadas` (la fuente reviso el dato). Igual -> no se toca.
    - INSERT ... ON CONFLICT DO UPDATE, nunca INSERT OR IGNORE (que
      silencia violaciones de CHECK, leccion documentada).

    - `origen` (v2.52): el camino de carga (cargas_macro.ORIGENES). Si viene,
      el intento queda en `indicadores_cargas`, en la misma transaccion,
      aunque la fuente no haya devuelto ningun punto. Sin `origen` (tests,
      scripts viejos) no se registra nada.

    No hace commit: el llamador maneja la transaccion."""
    if indicador_id in DERIVADOS:
        raise ValueError(f"{indicador_id!r} es derivado (se calcula al vuelo), no se guarda")
    validar_indicador(con, indicador_id, solo_activos=False)
    if origen is not None:
        import cargas_macro   # import tardio: cargas_macro importa este modulo
        previa, esperada = cargas_macro.antes_de_cargar(con, indicador_id)
        resumen = _upsert_serie(con, indicador_id, puntos)
        cargas_macro.registrar(con, indicador_id, origen, ok=True, filas_nuevas=resumen["filas_nuevas"],
                               filas_actualizadas=resumen["filas_actualizadas"], ultima_fecha_previa=previa,
                               ultima_fecha_fuente=resumen["ultima_fecha"], esperada=esperada)
        return resumen
    return _upsert_serie(con, indicador_id, puntos)


def _upsert_serie(con, indicador_id: str, puntos) -> dict:

    limpios: dict[str, float] = {}
    descartadas = 0
    for f, v in puntos:
        x = float_limpio(v)
        if x is None:
            descartadas += 1
            continue
        limpios[fecha_iso(f)] = round(x, 6)

    resumen = {"indicador": indicador_id, "filas_nuevas": 0, "filas_actualizadas": 0,
               "sin_cambio": 0, "descartadas": descartadas,
               "ultima_fecha": max(limpios) if limpios else None, "cambios": [], "error": None}
    if not limpios:
        return resumen

    existentes = dict(con.execute(
        "SELECT fecha, valor FROM macro_historico WHERE clave = ? AND fecha BETWEEN ? AND ?;",
        (indicador_id, min(limpios), max(limpios)),
    ).fetchall())

    filas = []
    for f in sorted(limpios):
        nuevo, viejo = limpios[f], existentes.get(f)
        if viejo is None:
            resumen["filas_nuevas"] += 1
        elif round(viejo, DECIMALES_COMPARACION) == round(nuevo, DECIMALES_COMPARACION):
            resumen["sin_cambio"] += 1
            continue
        else:
            resumen["filas_actualizadas"] += 1
            resumen["cambios"].append({"fecha": f, "antes": viejo, "despues": nuevo})
        filas.append((indicador_id, f, nuevo))

    con.executemany(
        """
        INSERT INTO macro_historico (clave, fecha, valor, actualizado_en)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT (clave, fecha) DO UPDATE SET
            valor = excluded.valor,
            actualizado_en = CURRENT_TIMESTAMP;
        """,
        filas,
    )
    # Solo las ultimas 10 revisiones (las mas recientes son las que importan).
    resumen["cambios"] = resumen["cambios"][-10:]
    return resumen


# ---------------------------------------------------------------- anotaciones
_COLS_ANOTACION = ("umbral_valor", "umbral_direccion", "objetivo_valor", "nota",
                   "umbral_d3m_valor", "umbral_d3m_direccion", "rojo_valor", "umbral_inclusivo",
                   "rojo_d3m_valor", "actualizado")

# Centinela de guardar_anotacion: "el umbral de velocidad no vino en el
# pedido" (se conserva el guardado), distinto de None ("vino vacio" = borrar).
NO_ENVIADO = object()


def anotaciones(con) -> dict[str, dict]:
    filas = con.execute(
        f"SELECT indicador_id, {', '.join(_COLS_ANOTACION)} FROM indicadores_anotaciones;"
    ).fetchall()
    return {f[0]: dict(zip(_COLS_ANOTACION, f[1:])) for f in filas}


def _umbral_limpio(valor, direccion, campo: str, etiqueta: str) -> tuple[float | None, str | None]:
    """Valor + direccion de un umbral: vacios -> None, direccion valida, y
    van juntos (los dos o ninguno)."""
    valor = float_limpio(valor) if valor not in (None, "") else None
    direccion = direccion or None
    if direccion is not None and direccion not in OPERADORES:
        raise ValueError(f"{campo}_direccion invalida: {direccion!r} (validas: {OPERADORES})")
    if (valor is None) != (direccion is None):
        raise ValueError(f"el {etiqueta} necesita valor Y direccion (o ninguno de los dos)")
    return valor, direccion


def _rojo_limpio(rojo_valor, umbral_valor, umbral_direccion, etiqueta: str = "umbral de nivel") -> float | None:
    """Rojo (v2.56 nivel, v2.57 velocidad): solo con su umbral y estrictamente
    mas alla de el, en la misma direccion (umbral > 650 -> rojo > 650)."""
    rojo = float_limpio(rojo_valor) if rojo_valor not in (None, "") else None
    if rojo is None:
        return None
    if umbral_valor is None:
        raise ValueError(f"el rojo necesita un {etiqueta} (el rojo es el segundo escalon del umbral)")
    if not cumple(umbral_direccion, rojo, umbral_valor):
        op = ">" if umbral_direccion == "mayor_que" else "<"
        raise ValueError(f"el rojo tiene que estar mas alla del umbral: {etiqueta} {op} {umbral_valor:g}, "
                         f"rojo {op} {umbral_valor:g} (vino {rojo:g})")
    return rojo


def guardar_anotacion(con, indicador_id: str, *, umbral_valor=None, umbral_direccion=None,
                      objetivo_valor=None, nota=None,
                      umbral_d3m_valor=NO_ENVIADO, umbral_d3m_direccion=NO_ENVIADO,
                      rojo_valor=NO_ENVIADO, umbral_inclusivo=NO_ENVIADO,
                      rojo_d3m_valor=NO_ENVIADO) -> dict | None:
    """Guarda (UPSERT) lo que el usuario escribe sobre un indicador. Todo vacio
    = borra la anotacion. Cada umbral (nivel y velocidad) va con valor y
    direccion juntos. Si el umbral de velocidad no viene (NO_ENVIADO en los
    dos campos, ej. una pantalla vieja), se conserva el guardado; para
    borrarlo se mandan los dos en None. El rojo (v2.56) igual: NO_ENVIADO
    conserva el guardado, None lo borra. No hace commit."""
    validar_indicador(con, indicador_id)
    umbral_valor, umbral_direccion = _umbral_limpio(umbral_valor, umbral_direccion, "umbral", "umbral")
    objetivo_valor = float_limpio(objetivo_valor) if objetivo_valor not in (None, "") else None
    nota = (nota or "").strip() or None

    previa = anotaciones(con).get(indicador_id) or {}
    if umbral_d3m_valor is NO_ENVIADO and umbral_d3m_direccion is NO_ENVIADO:
        umbral_d3m_valor = previa.get("umbral_d3m_valor")
        umbral_d3m_direccion = previa.get("umbral_d3m_direccion")
    else:
        umbral_d3m_valor = None if umbral_d3m_valor is NO_ENVIADO else umbral_d3m_valor
        umbral_d3m_direccion = None if umbral_d3m_direccion is NO_ENVIADO else umbral_d3m_direccion
    umbral_d3m_valor, umbral_d3m_direccion = _umbral_limpio(
        umbral_d3m_valor, umbral_d3m_direccion, "umbral_d3m", "umbral de velocidad")
    if rojo_valor is NO_ENVIADO:
        rojo_valor = previa.get("rojo_valor")
        # Pantalla vieja que borra el umbral: el rojo guardado no puede quedar solo.
        if umbral_valor is None:
            rojo_valor = None
    rojo_valor = _rojo_limpio(rojo_valor, umbral_valor, umbral_direccion)
    # Comparacion inclusiva (v2.56): igual que el rojo, NO_ENVIADO conserva; sin umbral no aplica.
    if umbral_inclusivo is NO_ENVIADO:
        umbral_inclusivo = previa.get("umbral_inclusivo") or 0
    umbral_inclusivo = 1 if (umbral_inclusivo and umbral_valor is not None) else 0
    # Rojo de velocidad (v2.57): mismas reglas que el de nivel, contra el umbral de velocidad.
    if rojo_d3m_valor is NO_ENVIADO:
        rojo_d3m_valor = previa.get("rojo_d3m_valor") if umbral_d3m_valor is not None else None
    rojo_d3m_valor = _rojo_limpio(rojo_d3m_valor, umbral_d3m_valor, umbral_d3m_direccion, "umbral de velocidad")

    if umbral_valor is None and objetivo_valor is None and nota is None and umbral_d3m_valor is None:
        con.execute("DELETE FROM indicadores_anotaciones WHERE indicador_id = ?;", (indicador_id,))
        return None

    con.execute(
        """
        INSERT INTO indicadores_anotaciones
            (indicador_id, umbral_valor, umbral_direccion, objetivo_valor, nota,
             umbral_d3m_valor, umbral_d3m_direccion, rojo_valor, umbral_inclusivo, rojo_d3m_valor, actualizado)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT (indicador_id) DO UPDATE SET
            umbral_valor = excluded.umbral_valor,
            umbral_direccion = excluded.umbral_direccion,
            objetivo_valor = excluded.objetivo_valor,
            nota = excluded.nota,
            umbral_d3m_valor = excluded.umbral_d3m_valor,
            umbral_d3m_direccion = excluded.umbral_d3m_direccion,
            rojo_valor = excluded.rojo_valor,
            umbral_inclusivo = excluded.umbral_inclusivo,
            rojo_d3m_valor = excluded.rojo_d3m_valor,
            actualizado = CURRENT_TIMESTAMP;
        """,
        (indicador_id, umbral_valor, umbral_direccion, objetivo_valor, nota,
         umbral_d3m_valor, umbral_d3m_direccion, rojo_valor, umbral_inclusivo, rojo_d3m_valor),
    )
    return anotaciones(con).get(indicador_id)


def cumple(operador: str, valor_actual: float, valor_umbral: float, inclusivo: bool = False) -> bool:
    """Misma regla para los umbrales de tesis (alertas_umbrales.py) y los
    de la tarjeta del indicador: estricto, igual al umbral no cruza. Con
    `inclusivo` (v2.56, solo el umbral de nivel y el rojo de la tarjeta), igual
    cruza (>= / <=): datos de un decimal, donde el valor exacto es frecuente."""
    if inclusivo:
        return valor_actual >= valor_umbral if operador == "mayor_que" else valor_actual <= valor_umbral
    return valor_actual > valor_umbral if operador == "mayor_que" else valor_actual < valor_umbral


def umbral_cruzado(valor: float | None, anotacion: dict | None) -> bool:
    if valor is None or not anotacion or anotacion.get("umbral_valor") is None:
        return False
    return cumple(anotacion["umbral_direccion"], valor, anotacion["umbral_valor"],
                  bool(anotacion.get("umbral_inclusivo")))


def umbral_d3m_cruzado(delta_3m: float | None, anotacion: dict | None) -> bool:
    """Umbral de velocidad (v2.44): contra el delta a 3 meses, en la unidad
    del `tipo_delta` (pct = variacion %, pp = diferencia en la unidad del
    indicador). Misma regla estricta que el de nivel. Sin delta (historia
    corta o sin referencia dentro de la tolerancia) no cruza.
    El delta se redondea a 6 decimales antes de comparar: es una cuenta, no
    un valor guardado, y el ruido binario rompe "igual no cruza" (ej.
    38000/40000 da -5.000000000000004 %, que es "menor que -5")."""
    if delta_3m is None or not anotacion or anotacion.get("umbral_d3m_valor") is None:
        return False
    return cumple(anotacion["umbral_d3m_direccion"], round(delta_3m, 6), anotacion["umbral_d3m_valor"])


# ---------------------------------------------------------------- maquina economica
SEMAFOROS = (("productividad", "Productividad"), ("ciclo_corto", "Ciclo corto"),
             ("ciclo_largo", "Ciclo largo"), ("valuacion", "Valuación"))
_GRAVEDAD = {"rojo": 3, "amarillo": 2, "verde": 1}


def _color_escalones(valor, direccion, umbral, rojo, inclusivo: bool) -> str:
    """Un eje (nivel o velocidad): pasado el rojo -> rojo; pasado el umbral -> amarillo; si no, verde."""
    if rojo is not None and cumple(direccion, valor, rojo, inclusivo):
        return "rojo"
    if cumple(direccion, valor, umbral, inclusivo):
        return "amarillo"
    return "verde"


def objetivo_cumplido(valor: float | None, anotacion: dict | None) -> bool:
    """El objetivo se cumple del lado bueno, inclusive. El lado bueno lo da la
    direccion del umbral de nivel (o la de velocidad si no hay de nivel):
    'mayor_que' (malo cuando sube) -> bueno es <= objetivo. Sin direccion, no se sabe."""
    if valor is None or not anotacion or anotacion.get("objetivo_valor") is None:
        return False
    direccion = anotacion.get("umbral_direccion") or anotacion.get("umbral_d3m_direccion")
    if direccion is None:
        return False
    objetivo = anotacion["objetivo_valor"]
    return valor <= objetivo if direccion == "mayor_que" else valor >= objetivo


def estado_indicador(valor: float | None, delta_3m: float | None, anotacion: dict | None,
                     dato_vencido: bool = False) -> dict:
    """LA regla de color de un indicador (ticket del 10-11, convencion del
    proceso macro: umbral = amarillo, rojo = rojo; ADR-034). Decide el punto del
    semaforo, el ultimo punto y las zonas del grafico, la maquina economica y el
    estado que acompana a /api/umbrales-cruzados. En orden:
      1. dato vencido                                 -> gris
      2. sin umbral de nivel ni de velocidad (contexto), o sin dato -> gris
      3. nivel: pasado `rojo_valor` -> rojo; pasado `umbral_valor` -> amarillo;
         si no, verde (direccion y `umbral_inclusivo`)
      4. velocidad (Δ3m, estricto): pasado `rojo_d3m_valor` -> rojo; pasado
         `umbral_d3m_valor` -> amarillo; si no (o sin Δ3m), verde
      5. color = el peor de los ejes que tienen umbral
      6. el objetivo NO cambia el color: `objetivo_cumplido` es una marca aparte.
    Devuelve {color, color_nivel, color_velocidad, objetivo_cumplido}; un eje sin
    umbral sale None."""
    a = anotacion or {}
    out = {"color": "gris", "color_nivel": None, "color_velocidad": None,
           "objetivo_cumplido": objetivo_cumplido(valor, anotacion)}
    if valor is not None and a.get("umbral_valor") is not None:
        out["color_nivel"] = _color_escalones(valor, a["umbral_direccion"], a["umbral_valor"], a.get("rojo_valor"),
                                              bool(a.get("umbral_inclusivo")))
    if valor is not None and a.get("umbral_d3m_valor") is not None:
        # Sin Δ3m (historia corta) no cruza. Redondeo a 6 decimales: ver umbral_d3m_cruzado.
        out["color_velocidad"] = "verde" if delta_3m is None else _color_escalones(
            round(delta_3m, 6), a["umbral_d3m_direccion"], a["umbral_d3m_valor"], a.get("rojo_d3m_valor"), False)
    ejes = [c for c in (out["color_nivel"], out["color_velocidad"]) if c]
    if ejes and not dato_vencido:
        out["color"] = max(ejes, key=lambda c: _GRAVEDAD[c])
    return out


def ultima_tesis_cartera(con) -> dict | None:
    fila = con.execute(
        "SELECT id, fecha, tesis FROM tesis_cartera WHERE estado = 'vigente' ORDER BY fecha DESC, id DESC LIMIT 1;"
    ).fetchone()
    return {"id": fila[0], "fecha": fila[1], "tesis": fila[2]} if fila else None


def maquina_economica(con, indicadores: list[dict] | None = None, hoy: date | None = None) -> dict:
    """Los 4 semaforos del panel: color = el PEOR de sus indicadores con
    color (los grises no cuentan; si todos son grises, gris), con el
    indicador que lo define, la ultima fase escrita por el usuario y el link a
    la tesis vigente mas reciente de la bitacora de la cartera. Un indicador
    con el dato vencido (v2.51) tampoco cuenta: desde la v2.57 su color ya es
    gris (estado_indicador), y el filtro por `dato_vencido` queda de resguardo."""
    indicadores = indicadores if indicadores is not None else listar_indicadores(con, hoy=hoy)
    fases = {s: f for s, f in (
        (r[0], {"fecha": r[1], "fase": r[2]}) for r in con.execute(
            """
            SELECT f.semaforo, f.fecha, f.fase FROM maquina_fases f
            WHERE f.id = (SELECT id FROM maquina_fases g WHERE g.semaforo = f.semaforo
                          ORDER BY g.fecha DESC, g.id DESC LIMIT 1);
            """))}
    revisiones = dict(con.execute("SELECT semaforo, COUNT(*) FROM maquina_fases GROUP BY semaforo;").fetchall())
    semaforos = []
    for sid, nombre in SEMAFOROS:
        miembros = [{"id": i["id"], "nombre": i["nombre"], "color": i["color"], "valor": i["valor"],
                     "fecha": i["fecha"], "unidad": i["unidad"], "decimales": i["decimales"],
                     "dato_vencido": i.get("dato_vencido", False), "dias_sin_dato": i.get("dias_sin_dato")}
                    for i in indicadores if i.get("semaforo") == sid]
        con_color = [m for m in miembros if m["color"] != "gris" and not m["dato_vencido"]]
        define = max(con_color, key=lambda m: _GRAVEDAD[m["color"]]) if con_color else None
        semaforos.append({
            "id": sid, "nombre": nombre, "color": define["color"] if define else "gris",
            "define": define, "indicadores": miembros,
            "fase": fases.get(sid), "revisiones": revisiones.get(sid, 0),
        })
    return {"semaforos": semaforos, "tesis_macro": ultima_tesis_cartera(con)}


def guardar_fase(con, semaforo: str, fase: str, fecha: str | None = None) -> int:
    """Nueva revision de la fase de un semaforo (nunca pisa la anterior). No hace commit."""
    if semaforo not in dict(SEMAFOROS):
        raise ValueError(f"semaforo invalido: {semaforo!r} (validos: {[s for s, _ in SEMAFOROS]})")
    fase = (fase or "").strip()
    if not fase:
        raise ValueError("la fase no puede estar vacia")
    fecha = fecha_iso(fecha) if fecha else configuracion.hoy().isoformat()
    cur = con.execute("INSERT INTO maquina_fases (semaforo, fecha, fase) VALUES (?, ?, ?);", (semaforo, fecha, fase))
    return cur.lastrowid


def listar_fases(con, semaforo: str) -> list[dict]:
    if semaforo not in dict(SEMAFOROS):
        raise ValueError(f"semaforo invalido: {semaforo!r}")
    return [{"id": r[0], "fecha": r[1], "fase": r[2], "creado_en": r[3]} for r in con.execute(
        "SELECT id, fecha, fase, creado_en FROM maquina_fases WHERE semaforo = ? ORDER BY fecha DESC, id DESC;",
        (semaforo,))]


# ---------------------------------------------------------------- lecturas
def valores_actuales(con) -> dict[str, dict]:
    """Ultima observacion de CADA indicador con historial (1 consulta) +
    los derivados. Usado por alertas_umbrales.py -- reemplaza el mapeo
    a mano `_CLAVE_BENCHMARKS`."""
    out = {
        clave: {"valor": valor, "fecha": fecha}
        for clave, fecha, valor in con.execute(
            """
            SELECT m.clave, m.fecha, m.valor FROM macro_historico m
            JOIN (SELECT clave, MAX(fecha) AS f FROM macro_historico GROUP BY clave) u
              ON u.clave = m.clave AND u.f = m.fecha;
            """
        )
    }
    for ind_id in DERIVADOS:
        serie = leer_serie(con, ind_id)
        if serie:
            out[ind_id] = {"valor": serie[-1][1], "fecha": serie[-1][0]}
    return out


DXY_DESVIO_AVISO_PCT = 0.5   # v2.71: decision del usuario (04-12)


def control_dxy(dxy, dxy_h10) -> dict | None:
    """Ultima fecha con los dos: DXY de Yahoo vs. el recalculado con la H.10.
    `aviso` si se separan mas de DXY_DESVIO_AVISO_PCT. Sin fecha comun -> None."""
    h10 = dict(dxy_h10)
    comunes = [(f, v) for f, v in dxy if f in h10 and h10[f]]
    if not comunes:
        return None
    f, v = comunes[-1]
    desvio = (v / h10[f] - 1) * 100
    return {"control_fecha": f, "dxy_h10": h10[f], "dxy_yahoo": v, "desvio_pct": desvio,
            "aviso": abs(desvio) > DXY_DESVIO_AVISO_PCT}


def _detalle_extra(con, ind: dict, serie, benchmarks: dict) -> dict | None:
    """Contexto que no es la serie en si: horizontes del REM y
    probabilidades de la Fed (detalle_json de benchmarks_macro), MEP/CCL
    de la brecha, acumulado de 20 ruedas de las compras del BCRA."""
    if ind["id"] == "ccl_mep_brecha_pct":
        filas = brecha_ccl_mep_historico(con, desde=(configuracion.hoy() - timedelta(days=30)).isoformat())
        if not filas:
            return None
        return {"mep": filas[-1]["mep"], "ccl": filas[-1]["ccl"]} | (
            {"marcas": filas[-1]["marcas"]} if "marcas" in filas[-1] else {})
    if ind["id"] in ("brecha_minorista_mep_pct", "brecha_mayorista_mep_pct"):
        oficial = "minorista" if ind["id"] == "brecha_minorista_mep_pct" else "mayorista"
        filas = brecha_oficial_mep_historico(con, oficial,
                                             desde=(configuracion.hoy() - timedelta(days=30)).isoformat())
        if not filas:
            return None
        return {"mep": filas[-1]["mep"], "oficial": filas[-1][oficial], "tipo_oficial": oficial} | (
            {"marcas": filas[-1]["marcas"]} if "marcas" in filas[-1] else {})
    # v2.70: flujos de dolares. El dato del ultimo mes (3m) y lo que forma cada saldo.
    if ind["id"] in ("cc_cambiaria_prom3m_musd", "personas_compras_netas_prom3m_musd") and serie:
        base = ind["id"].replace("_prom3m", "")
        mes = leer_serie(con, base, desde=serie[-1][0], hasta=serie[-1][0])
        return {"mes": serie[-1][0], "valor_mes": mes[-1][1]} if mes else None
    if ind["id"] in ("balanza_energetica_musd", "saldo_comercial_musd") and serie:
        a, b = (("ica_exp_cye_musd", "ica_imp_cyl_musd") if ind["id"] == "balanza_energetica_musd"
                else ("ica_exportaciones_musd", "ica_importaciones_musd"))
        f = serie[-1][0]
        va, vb = leer_serie(con, a, desde=f, hasta=f), leer_serie(con, b, desde=f, hasta=f)
        return {"mes": f, "exportaciones": va[-1][1], "importaciones": vb[-1][1]} if va and vb else None
    if ind["id"] in ("balanza_energetica_12m_musd", "saldo_comercial_12m_musd") and serie:
        hasta = date.fromisoformat(serie[-1][0])
        return {"desde": restar_meses(hasta, 11).isoformat()[:7] + "-01", "hasta": serie[-1][0]}
    # v2.71: control del DXY de Yahoo contra el recalculado con la H.10 (ultima fecha comun).
    if ind["id"] == "dxy" and serie:
        return control_dxy(serie, leer_serie(con, "dxy_h10",
                                             desde=(date.fromisoformat(serie[-1][0]) - timedelta(days=60)).isoformat()))
    # v2.72: lo que descuenta el mercado, diferencial, FedWatch de 6 meses y dot plot.
    if ind["id"] == "descuento_fed_2y" and serie:
        f = serie[-1][0]
        u2, ef = leer_serie(con, "ust_2y", desde=f, hasta=f), leer_serie(con, "effr", desde=f, hasta=f)
        return {"regimen": regimen_descuento(serie[-1][1]), "ust_2y": u2[-1][1] if u2 else None,
                "effr": ef[-1][1] if ef else None}
    if ind["id"] == "diferencial_tasas_dxy" and serie:
        f = serie[-1][0]
        tasas = {k: leer_serie(con, k, desde=f, hasta=f)[-1][1] for k in ("fed_tasa_politica", *PESOS_DXY)}
        resto = sum(w * tasas[k] for k, w in PESOS_DXY.items())
        return {"fecha": f, "fed": tasas["fed_tasa_politica"], "promedio_resto": resto,
                "tasas": {k: tasas[k] for k in PESOS_DXY}}
    if ind["id"] == "fed_subas_6m" and serie:
        filas = con.execute("SELECT reunion, tasa_implicita_post, prob_baja, prob_sin_cambio, prob_suba, "
                            "probabilidades_json, mas_probable, effr, calendario FROM fedwatch_reuniones "
                            "WHERE fecha_dato = ? ORDER BY reunion;", (serie[-1][0],)).fetchall()
        if not filas:
            return None
        return {"rueda": serie[-1][0], "effr": filas[0][7], "calendario": filas[0][8],
                "reuniones": [{"reunion": r[0], "tasa_implicita_post": r[1], "prob_baja": r[2],
                               "prob_sin_cambio": r[3], "prob_suba": r[4],
                               "probabilidades": json.loads(r[5]), "mas_probable": r[6]} for r in filas]}
    if ind["id"] == "fed_dot_fin_anio" and serie:
        f = serie[-1][0]
        sig = leer_serie(con, "fed_dot_anio_sig", desde=f, hasta=f)
        fed = json.loads(benchmarks["fed"]) if benchmarks.get("fed") else {}
        return {"edicion": f, "anio": int(f[:4]), "anio_sig_valor": sig[-1][1] if sig else None,
                "prox_reunion_fomc": fed.get("prox_reunion_fomc"),
                "prox_reunion_con_sep": fed.get("prox_reunion_con_sep"), "prox_sep_fomc": fed.get("prox_sep_fomc")}
    if ind["id"] == "tasa_real_ex_ante_ars" and serie:
        f = serie[-1][0]
        tea = leer_serie(con, "tamar_tea", desde=f, hasta=f[:7] + "-31")
        rem = leer_serie(con, "rem_inflacion_12m", desde=f, hasta=f[:7] + "-31")
        if tea and rem:
            return {"mes": f, "tamar_tea_promedio": sum(v for _, v in tea) / len(tea), "ruedas": len(tea),
                    "rem_inflacion_12m": rem[-1][1]}
        return None
    if ind["id"] == "prima_riesgo_acciones" and serie:
        pe = leer_serie(con, "pe_forward", desde=serie[-1][0], hasta=serie[-1][0])
        if pe:
            rendimiento = 100 / pe[-1][1]
            return {"pe_forward": pe[-1][1], "rendimiento_ganancias": rendimiento,
                    "tips_10y": rendimiento - serie[-1][1]}
        return None
    if ind["id"] == "compras_bcra":
        ultimas = [v for _, v in serie[-20:] if v is not None]
        if not ultimas:
            return None
        return {"acumulado_20_ruedas": sum(ultimas), "desde": serie[-len(ultimas)][0]}
    if ind["id"] == "compras_bcra_20r" and serie:
        # La ventana del ultimo punto: cuantas ruedas con dato, cuales en 0, cuales sin publicar.
        filas = _acumulado_compras(con, desde=serie[-1][0])
        if filas:
            u = filas[-1]
            return {k: u[k] for k in ("desde", "ruedas", "con_dato", "faltantes", "ceros")}
        return None
    clave = ind.get("clave_benchmark")
    if clave and clave in benchmarks and benchmarks[clave]:
        return json.loads(benchmarks[clave])
    return None


# Aviso fijo en la tarjeta (2026-11-06): el MSCI Merval reemplazo al S&P Merval y no se empalman.
NOTA_INDICADOR = {i: "índice nuevo desde 19-10-2026, sin comparación con el S&P Merval"
                  for i in ("msci_merval", "msci_merval_usd_ccl")}
# Metodologia de las reservas netas (v2.56), a la vista en la tarjeta.
NOTA_RESERVAS_NETAS = ("metodología: brutas − encajes de depósitos en USD (BCRA 1243). NO resta el swap con "
                       "China (el BCRA no publica una serie), los pases (la serie 76 del BCRA no los registra "
                       "desde 2016) ni otros pasivos de corto plazo: SOBREESTIMA las netas")
NOTA_INDICADOR["reservas_netas_bcra"] = NOTA_RESERVAS_NETAS
# v2.72
NOTA_INDICADOR["oro_compras_bc_t"] = ("carga manual del Excel de Gold Demand Trends (Consejo Mundial del Oro, "
                                      "Goldhub), trimestral: sale ~1 mes después del cierre del trimestre; cargar_oro_bancos_centrales.py con el Excel en descargas/WGC")
NOTA_INDICADOR["descuento_fed_2y"] = ("régimen propuesto: > 0,75 descuenta subas · 0,25-0,75 neutral · "
                                      "< 0 descuenta bajas (texto, sin color)")
NOTA_INDICADOR["diferencial_tasas_dxy"] = ("punto medio de la banda de la Fed − promedio de BCE, BoJ, BoE, BoC, "
                                           "Riksbank y SNB con los pesos del DXY (57,6/13,6/11,9/9,1/4,2/3,6)")
# v2.71: el BCRA no publica tasa de politica desde el 10-07-2025 (fin de las LEFI).
NOTA_INDICADOR["pases_terceros_1d_tna"] = ("tasa de MERCADO (pases entre terceros a 1 día), no de política: el BCRA no "
                                           "publica tasa de política desde el 10-07-2025")
NOTA_INDICADOR["tasa_real_ex_ante_ars"] = ("TAMAR en TEA (la del REM es inflación efectiva); umbral verde en borrador, "
                                           "se calibra con la historia")
NOTA_INDICADOR["vencimientos_me_reservas_netas_pct"] = ("contra las reservas netas de encajes, sin restar swap ni "
                                                        "pases: el cociente real es mayor")
# Zonaprop (v2.59): de donde sale cada serie, a la vista en la tarjeta.
_ZP_HISTORIA = ("historia desde informes archivados (Internet Archive) y vivos; las ediciones con las cifras en "
                "imagen no se leen por OCR")
NOTA_INDICADOR["zpindex_cordoba_venta_usd_m2"] = (
    "precio PUBLICADO (oferta), Córdoba capital. Zonaprop publica Córdoba en forma irregular: hay huecos y el "
    f"Δ3m/Δ12m usa la edición anterior más cercana. {_ZP_HISTORIA}; 2023-04, 2023-07, 2023-10 y 2024-08 "
    "cargados a mano (imagen), verificados")
NOTA_INDICADOR["zpindex_caba_venta_usd_m2"] = f"precio PUBLICADO (oferta), referencia. {_ZP_HISTORIA}"
for _r in ("cordoba", "caba"):
    NOTA_INDICADOR[f"zpindex_{_r}_alquiler_ars_mes"] = (
        "alquiler PUBLICADO de la unidad media (2 ambientes / 1 dormitorio, 50 m²), en pesos por mes")
    NOTA_INDICADOR[f"zpindex_{_r}_alquiler_usd_m2"] = (
        "alquiler publicado en pesos / MEP promedio del mes / 50 m² (unidad media del informe)")
NOTA_INDICADOR["zpindex_cordoba_rentabilidad_pct"] = (
    "bruta = alquiler × 12 / venta, con el MEP promedio del mes. NO es la que publica Zonaprop: en 2022-2024 "
    "la publicada usaba el dólar oficial y queda hasta 3,3 pp arriba (2023-10: 6,0% publicada, 2,7% con MEP). "
    "Publicada: 2,49% 2020-12, "
    "3,98% 2022-05, 5,42% 2023-04, 5,68% 2023-07, 6,0% 2023-10, 5,31% 2024-08, 7,53% 2025-02 y 2025-05, "
    "6,74% 2025-11, 7,80% 2026-03")
NOTA_INDICADOR["zpindex_caba_rentabilidad_pct"] = (
    "bruta = alquiler × 12 / venta, con el MEP promedio del mes. NO es la que publica Zonaprop: en 2022-2024 "
    "la publicada usaba el dólar oficial y queda hasta 1,6 pp arriba (2024-01: 5,43% publicada, 3,84% "
    "con MEP); desde 2025 la diferencia es menor a 0,3 pp")
# Cierres en CABA (v2.60): que mide cada serie, a la vista en la tarjeta.
NOTA_INDICADOR["escribanos_caba_monto_medio_usd"] = (
    "monto medio POR ESCRITURA de compraventa (no por m²: le afecta qué se vende cada mes), con el MEP promedio "
    "del mes. El Colegio lo publica con el dólar oficial, que en el cepo lo sobreestima (el publicado queda "
    "guardado aparte, sin tarjeta); hasta 2018-09 (sin cepo y sin MEP en la base) se usa el publicado")
NOTA_INDICADOR["escribanos_caba_escrituras"] = "cantidad de escrituras de compraventa por mes, Ciudad de Buenos Aires"
NOTA_INDICADOR["ucema_caba_cierre_usd_m2"] = (
    "precio de CIERRE promedio de departamentos en CABA (operaciones de la red RE/MAX, metodología UCEMA); "
    "abril 2020 sin dato en la fuente")
NOTA_INDICADOR["ucema_caba_descuento_pct"] = (
    "precio de venta vs. precio publicado en las mismas operaciones: el descuento de negociación (negativo)")
# Brechas cambiarias (v2.69): las tres con el mismo MEP, solo dias habiles.
_MEP_BRECHAS = ("MEP de PWOS (dolarapi «venta» al cierre de las 17 h; la fuente no informa el bono). "
                "Solo días hábiles")
NOTA_INDICADOR["ccl_mep_brecha_pct"] = f"CCL / MEP − 1. {_MEP_BRECHAS}"
NOTA_INDICADOR["brecha_minorista_mep_pct"] = (
    f"MEP / oficial minorista − 1; positiva = el MEP es más caro. {_MEP_BRECHAS}; el oficial llega del BCRA el día "
    "hábil siguiente. Precio sin impuestos ni percepciones. Desde el 26-09-2025 (Com. «A» 8336) quien compra "
    "oficial no puede operar títulos con liquidación en dólares por 90 días: la brecha mide cuánto vale esa "
    "restricción. Semáforo propuesto, a calibrar en el comité")
NOTA_INDICADOR["brecha_mayorista_mep_pct"] = (f"MEP / A3500 − 1. {_MEP_BRECHAS}; el A3500 llega del BCRA el día "
                                              "hábil siguiente")
NOTA_INDICADOR["usd_oficial_minorista"] = ("promedio vendedor de los bancos (BCRA, Com. «B» 9791), no la pizarra "
                                           "de un banco: la del Nación quedó ~0,2 % por debajo (mediana 2025-26)")
NOTA_INDICADOR["usd_oficial_mayorista"] = "tipo de cambio de referencia Com. «A» 3500 (el de los dollar-linked)"
# Flujos de dolares (v2.70, convicción A1).
_CC = ("cuenta corriente del BALANCE CAMBIARIO del BCRA (lo que pasó por el mercado de cambios: bienes, servicios, "
       "intereses y utilidades), no la de la balanza de pagos del INDEC. El BCRA revisa meses ya publicados")
NOTA_INDICADOR["cc_cambiaria_musd"] = _CC
NOTA_INDICADOR["cc_cambiaria_prom3m_musd"] = f"promedio de los últimos 3 meses (solo con los 3). {_CC}"
_PH = ("compras de billetes y transferencias de divisas sin fines específicos de personas humanas, netas de "
       "ventas (+ = compran). Parte de lo comprado queda depositado en bancos locales: no todo sale del sistema")
NOTA_INDICADOR["personas_compras_netas_musd"] = _PH
NOTA_INDICADOR["personas_compras_netas_prom3m_musd"] = f"promedio de los últimos 3 meses (solo con los 3). {_PH}"
_ENERGIA = ("exportaciones de combustibles y energía (rubro CyE) − importaciones de combustibles y lubricantes (uso "
            "CyL), INDEC. Los últimos meses son provisorios")
NOTA_INDICADOR["balanza_energetica_musd"] = _ENERGIA
NOTA_INDICADOR["balanza_energetica_12m_musd"] = f"suma de 12 meses (solo con los 12). {_ENERGIA}"
NOTA_INDICADOR["saldo_comercial_musd"] = "exportaciones − importaciones de bienes (INDEC, ICA); últimos meses provisorios"
NOTA_INDICADOR["saldo_comercial_12m_musd"] = "suma de 12 meses (solo con los 12) del saldo comercial de bienes del INDEC"


# Cordoba (pedido del usuario, 2026-11-19): la tarjeta dice de cuando es el ultimo
# dato (sale de la serie: se actualiza solo con una edicion nueva). El dato
# vencido sigue en gris; max_dias_sin_dato no se extiende.
NOTA_PUBLICACION_IRREGULAR = {f"zpindex_cordoba_{s}" for s in
                              ("venta_usd_m2", "alquiler_ars_mes", "alquiler_usd_m2", "rentabilidad_pct")}
_MESES_CORTOS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def _nota_ventana(indicador_id: str, fecha: str | None) -> str | None:
    if indicador_id in NOTA_PUBLICACION_IRREGULAR and fecha:
        d = date.fromisoformat(fecha[:10])
        aviso = f"Publicación irregular de Zonaprop; último dato {_MESES_CORTOS[d.month - 1]}-{d.year}."
        return f"{aviso} {NOTA_INDICADOR[indicador_id]}" if indicador_id in NOTA_INDICADOR else aviso
    if indicador_id in NOTA_INDICADOR:
        return NOTA_INDICADOR[indicador_id]
    if indicador_id not in NOTA_VENTANA_2020 or not fecha:
        return None
    inicio = restar_meses(date.fromisoformat(fecha), VENTANA_PERCENTIL_MESES)
    return "la ventana de 10 años incluye 2020" if inicio <= date(2020, 12, 31) else None


def listar_indicadores(con, hoy: date | None = None) -> list[dict]:
    """Todo lo que muestra la tarjeta de cada indicador activo: catalogo +
    valor/fecha/deltas/percentil + anotacion + umbrales cruzados (nivel,
    velocidad y el OR de los dos) + antiguedad del dato (v2.51).

    Dato vencido: los tres umbrales salen en None ("no se sabe": un dato
    viejo ni dispara ni apaga una alerta) y lo que diria el dato viejo queda
    en `umbral_cruzado_dato_vencido`. Valores, deltas, percentil y `color`
    no cambian."""
    hoy = hoy or configuracion.hoy()
    anot = anotaciones(con)
    benchmarks = dict(con.execute("SELECT clave, detalle_json FROM benchmarks_macro;").fetchall())
    import alerta_klr     # import tardio: alerta_klr importa este modulo
    klr = alerta_klr.marcas(alerta_klr.estado(con, hoy))
    out = []
    for ind in catalogo(con):
        serie = leer_serie(con, ind["id"])
        metricas = calcular_metricas(serie, ind["tipo_delta"], ind["frecuencia"])
        venc = vencimiento(metricas["fecha"], ind["frecuencia"], ind["max_dias_sin_dato"], hoy)
        a = anot.get(ind["id"])
        nivel = umbral_cruzado(metricas["valor"], a)
        velocidad = umbral_d3m_cruzado(metricas["delta_3m"], a)
        con_dato_vencido = None
        if venc["dato_vencido"]:
            con_dato_vencido, nivel, velocidad = nivel or velocidad, None, None
        out.append({
            **ind,
            **metricas,
            **venc,          # pisa el max_dias_sin_dato crudo del catalogo con el efectivo
            "anotacion": a,
            "umbral_nivel_cruzado": nivel,
            "umbral_d3m_cruzado": velocidad,
            # OR de los dos: lo que ya lo usaba (borde de alerta) sigue igual.
            "umbral_cruzado": None if venc["dato_vencido"] else (nivel or velocidad),
            "umbral_cruzado_dato_vencido": con_dato_vencido,
            # LA regla de color (v2.57): color, color_nivel, color_velocidad, objetivo_cumplido.
            # La usan el semaforo, el grafico y la maquina economica.
            **estado_indicador(metricas["valor"], metricas["delta_3m"], a, venc["dato_vencido"]),
            "detalle": _detalle_extra(con, ind, serie, benchmarks),
            "nota_ventana": _nota_ventana(ind["id"], metricas["fecha"]),
            # v2.73: testigo del sistema de alerta temprana (KLR), aparte del semaforo; None si no es testigo.
            "klr": klr.get(ind["id"]),
        })
    return out


def estados_de(con, ids, hoy: date | None = None) -> dict[str, dict]:
    """El estado de la TARJETA (estado_indicador) de los indicadores pedidos,
    sin armar el listado completo. Lo usa /api/umbrales-cruzados para devolver
    el mismo color que las tarjetas. Un id fuera del catalogo no aparece."""
    hoy = hoy or configuracion.hoy()
    anot = anotaciones(con)
    out = {}
    for ind_id in dict.fromkeys(ids):
        ind = indicador(con, ind_id)
        if ind is None:
            continue
        m = calcular_metricas(leer_serie(con, ind_id), ind["tipo_delta"], ind["frecuencia"])
        venc = vencimiento(m["fecha"], ind["frecuencia"], ind["max_dias_sin_dato"], hoy)
        out[ind_id] = estado_indicador(m["valor"], m["delta_3m"], anot.get(ind_id), venc["dato_vencido"])
    return out


def vencimientos(con, hoy: date | None = None, actuales: dict | None = None) -> dict[str, dict]:
    """Antiguedad del ultimo dato de CADA indicador del catalogo (activos o
    no: una tesis puede tener un umbral sobre uno dado de baja), sin calcular
    deltas ni percentiles. La usan alertas_umbrales.py y vencidos()."""
    hoy = hoy or configuracion.hoy()
    actuales = actuales if actuales is not None else valores_actuales(con)
    out = {}
    for ind in catalogo(con, solo_activos=False):
        fecha = (actuales.get(ind["id"]) or {}).get("fecha")
        out[ind["id"]] = {**vencimiento(fecha, ind["frecuencia"], ind["max_dias_sin_dato"], hoy), "fecha": fecha}
    return out


def vencidos(con, hoy: date | None = None) -> list[dict]:
    """Indicadores ACTIVOS con el dato vencido, el mas atrasado primero
    (GET /api/indicadores-vencidos, para el comite semanal)."""
    venc = vencimientos(con, hoy)
    filas = [{"id": i["id"], "nombre": i["nombre"], "seccion": i["seccion"], "frecuencia": i["frecuencia"],
              "fuente": i["fuente"], **venc[i["id"]]}
             for i in catalogo(con) if venc[i["id"]]["dato_vencido"]]
    return sorted(filas, key=lambda f: (-f["dias_sin_dato"], f["id"]))
