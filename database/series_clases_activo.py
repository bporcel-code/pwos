"""
PWOS -- series mensuales en USD de retorno total por clase de activo (v2.61,
2026-11-21; ticket del paso 3.2 de la asignacion estrategica: insumo de
Black-Litterman, paridad de riesgo y CVaR). Decisiones del usuario del 21-11.

Se calcula AL VUELO desde `macro_historico` (+ USD_CCL de `precios` via los
derivados del Merval); no guarda nada. Los insumos nuevos los carga
`cargar_series_clases_activo.py`.

Reglas comunes
- Calendario: fin de mes, en USD. Un mes entra solo si ya cerro (su ultimo dia
  es anterior a "hoy", `configuracion.hoy()`).
- Cierre mensual de una serie diaria: la ultima observacion del mes, siempre
  que caiga en los ultimos `TOLERANCIA_CIERRE_DIAS` dias del mes; si no, el
  mes queda FALTANTE (no se rellena).
- Retorno real = (1 + nominal) / (1 + inflacion del mes) - 1, con el CPI de
  EE.UU. en nivel (CPIAUCNS). Sin CPI del mes (todavia no publicado), el real
  queda en null con la marca `sin_cpi`.
- Indice: 100 en el mes anterior al primer retorno, encadenado. Un mes
  faltante no mueve el indice (se marca; `indice_con_huecos` en el resumen).
- Confianza por meses con retorno: >= 120 alta, 36-119 media, < 36 baja (real
  estate: baja forzada, decision del usuario).

Metodo de cada clase: ver `CLASES` (va tal cual en la respuesta de la API).

v2.68 (2026-11-25, ticket «Series de clases de activo v2», paso 3.4; decisiones
del usuario del 25-11): Tesoro de EE.UU. a 10 y 20 anios (sinteticos validados
contra IEF y TLT, bloque `validacion`), Merval en USD desde 1999 (dolar por
tramos: 1 a 1 hasta 2001-11, CCL implicito en GGAL hasta 2012-12, CCL de PWOS
desde 2013), MSCI Argentina en USD con dividendos (desde 2001), carry en pesos
(plazo fijo a 30 dias medido en USD) y real estate de CABA con historia larga:
GCBA ANUAL 2001-2015 e IDECBA TRIMESTRAL desde 2016, cada una su propia serie
(sin empalmar; `frecuencia` en la respuesta: los meses intermedios no tienen
dato, nada se interpola). La rentabilidad por alquiler de CABA desde 2010 va
aparte (`rentabilidad_caba`), solo como contexto: no entra en ningun retorno.
"""
from __future__ import annotations

import calendar
import statistics
from datetime import date, timedelta

import configuracion
import indicadores_macro as im

TOLERANCIA_CIERRE_DIAS = 7
# v2.68: contra que ETF se valida cada sintetico del Tesoro (clave del insumo, nombre).
VALIDACION_ETF = {"rf_ust_10a": ("ief_tr", "IEF"), "rf_ust_20a": ("tlt_tr", "TLT")}
CONFIANZA_ALTA, CONFIANZA_MEDIA = 120, 36

# Renta fija argentina: ventanas de default (cupon 0: solo cambio de precio),
# decision del usuario del 21-11. Inclusive, por mes.
VENTANAS_DEFAULT = (("2001-12", "2005-06"), ("2020-04", "2020-08"))
PLAZOS_RF = {"rf_arg_7a": 7, "rf_arg_2a": 2}

# Merval: el S&P Merval dejo de calcularse el 16-10-2026 y el MSCI Merval
# arranco con base 100.000 ese dia. Se encadenan RETORNOS (no niveles).
CAMBIO_MERVAL = "2026-10-16"
BASE_MSCI_MERVAL = 100_000.0

# Real estate: antiguedad maxima del alquiler arrastrado (meses).
MAX_MESES_ALQUILER_ARRASTRADO = 6

# v2.68: dolar por tramos para Argentina antes del CCL de PWOS.
FIN_CONVERTIBILIDAD = "2001-11"      # ultimo cierre de mes a 1 peso = 1 dolar
INICIO_CCL_PWOS = "2013-01"          # USD_CCL de `precios` (argentinadatos)
RATIO_ADR_GGAL = 10                  # 1 ADR de GGAL = 10 acciones
PRIMER_NIVEL_LARGO = "1998-12"       # primer cierre de las series largas (retornos desde 1999-01)
VENTANA_CORRALITO = ("2001-12", "2002-12")
INICIO_VALIDACION_ETF = "2002-08"    # primer mes completo de IEF y TLT (arrancaron el 26-07-2002)
INICIO_ZONAPROP_CABA = "2020-07"     # rentabilidad: desde aca, Zonaprop (los tramos no se superponen)

CLASES = {
    "liquidez_tbill": {
        "nombre": "Liquidez: T-Bill 3 meses (referencia sin riesgo)",
        "fuente": "yfinance ^IRX (tbill_3m)",
        "retorno_total": "sí (es una tasa)",
        "metodo": "retorno del mes = tasa a fin del mes anterior / 12. ^IRX es tasa de descuento, no rendimiento "
                  "(diferencia chica).",
        "limitaciones": "Referencia sin riesgo de EE.UU.; no es lo accesible desde Argentina.",
    },
    "liquidez_pf_usd": {
        "nombre": "Liquidez: plazo fijo en USD en Argentina (personas humanas)",
        "fuente": "BCRA, variable 1194 (pf_usd_bcra)",
        "retorno_total": "sí (es una tasa)",
        "metodo": "retorno del mes = promedio de la TNA diaria del mes anterior / 12 (la serie diaria es ruidosa: "
                  "por eso el promedio y no el último dato).",
        "limitaciones": "Desde 2010. No captura el riesgo de corralito o pesificación (2001-02) ni el encaje del "
                        "banco; es la tasa promedio del sistema, no la de un banco puntual.",
    },
    "rf_arg_7a": {
        "nombre": "Renta fija Argentina USD: sintético a 7 años (mercado)",
        "fuente": "PWOS: UST 10 años (ust_10y_pct, ^TNX) + riesgo país (riesgo_pais, EMBI de JP Morgan)",
        "retorno_total": "aproximado (cupón = rendimiento)",
        "metodo": "bono de plazo constante repreciado: a fin de cada mes se compra a la par un bono a 7 años con "
                  "cupón anual igual al rendimiento (UST 10a + riesgo país) y a fin del mes siguiente se lo valúa "
                  "(precio sucio, un mes después) con el rendimiento nuevo; captura la convexidad. En las ventanas "
                  "de default (2001-12 → 2005-06 y 2020-04 → 2020-08) cupón 0: solo el cambio de precio, marca "
                  "`default` para poder correr con y sin esos meses.",
        "limitaciones": "Modelo, no precios reales. No captura las quitas (canje 2005 ni 2020) ni la composición "
                        "real del EMBI; el riesgo país es contra UST de plazo parecido, no contra el de 10 años.",
    },
    "rf_arg_2a": {
        "nombre": "Renta fija Argentina USD: sintético a 2 años (parecido a la cartera)",
        "fuente": "PWOS: UST 10 años (ust_10y_pct) + riesgo país (riesgo_pais)",
        "retorno_total": "aproximado (cupón = rendimiento)",
        "metodo": "igual que el de 7 años, con un bono a 2 años. Mismo rendimiento (UST 10a + riesgo país) para "
                  "los dos plazos: no hay curva soberana histórica gratuita.",
        "limitaciones": "Las de 7 años, más: en las crisis la curva argentina se invierte (los cortos rinden más "
                        "que el riesgo país promedio), así que el de 2 años subestima la caída en esos meses.",
    },
    "rv_global_sp500": {
        "nombre": "Renta variable global: S&P 500 Total Return",
        "fuente": "yfinance ^SP500TR (sp500_tr)",
        "retorno_total": "sí",
        "metodo": "cierre de fin de mes del índice de retorno total (dividendos reinvertidos).",
        "limitaciones": "Solo EE.UU.",
    },
    "rv_global_acwi": {
        "nombre": "Renta variable global: MSCI ACWI (ETF ACWI)",
        "fuente": "yfinance ACWI, cierre ajustado (acwi_tr)",
        "retorno_total": "sí (neto del costo del ETF, 0,32 %/año)",
        "metodo": "cierre ajustado por dividendos de fin de mes.",
        "limitaciones": "ETF, no el índice; desde 2008-03.",
    },
    "rv_arg_merval": {
        "nombre": "Renta variable Argentina: Merval en USD (desde 1999)",
        "fuente": "PWOS: S&P Merval (merval, hasta 16-10-2026) y MSCI Merval (msci_merval, desde 19-10-2026), "
                  "divididos por el dólar de cada tramo: 1 a 1 hasta 2001-11 (convertibilidad), CCL implícito en "
                  "Galicia (GGAL.BA × 10 / ADR GGAL, yfinance) de 2001-12 a 2012-12 y USD_CCL de `precios` desde "
                  "2013-01",
        "retorno_total": "no (solo precio)",
        "metodo": "índice / dólar a fin de mes. El cambio de índice del 16-10-2026 se encadena por retornos: el "
                  "S&P Merval hasta el 16-10 y el MSCI Merval desde su base (100.000 el 16-10, con el CCL de ese "
                  "día), sin empalmar niveles (marca `cambio_de_indice`). Marcas por mes del dólar usado: "
                  "`dolar_1a1`, `dolar_ccl_implicito`; `cambio_de_dolar` en el primer mes de cada tramo (el "
                  "retorno de ese mes mezcla dos dólares).",
        "limitaciones": "Índice de precio, SIN dividendos: subestima el retorno total (ver `rv_arg_msci` y "
                        "`control_argt`). El CCL implícito sale de una sola acción: contra el CCL de PWOS "
                        "(2013-2026) el desvío mediano es 0,02 % y el 90 % de los meses queda dentro de ±3,6 %, "
                        "pero un mes puntual puede desviarse más (máximo observado 15 %). En diciembre de 2001 ya "
                        "da 1,45: el mercado se anticipó a la devaluación.",
        "confianza_forzada": "media",
    },
    "rv_arg_msci": {
        "nombre": "Renta variable Argentina: MSCI Argentina en USD (con dividendos)",
        "fuente": "MSCI, índice 903200, variante NETR (msci_argentina_usd_net), API del sitio público de MSCI",
        "retorno_total": "sí (dividendos netos de retenciones, reinvertidos)",
        "metodo": "cierre de fin de mes del índice en USD.",
        "limitaciones": "Desde 2001-01 (la variante con dividendos arranca en 2000-12). Otra composición que el "
                        "Merval: pocas acciones, elegidas con las reglas de MSCI. La API es la del sitio público de "
                        "MSCI, sin documentación: puede cambiar sin aviso. Si falla, el refresco sigue con el resto "
                        "de las fuentes, la falla queda anotada y los meses nuevos quedan sin dato (respaldo: "
                        "`rv_arg_merval`). Correlación con ARGT 0,90 y con el Merval en USD 0,85 (mensual).",
    },
    "rf_ust_10a": {
        "nombre": "Renta fija EE.UU.: Tesoro a 10 años (sintético, retorno total)",
        "fuente": "FRED DGS10 (dgs10_pct)",
        "retorno_total": "sí (cupón = rendimiento)",
        "metodo": "bono de plazo constante repreciado (el mismo método que la renta fija argentina): a fin de cada "
                  "mes se compra a la par un bono a 10 años con cupón igual al rendimiento y a fin del mes "
                  "siguiente se lo valúa con el rendimiento nuevo. DGS10 es rendimiento semestral equivalente: "
                  "se pasa a efectivo anual.",
        "limitaciones": "Modelo, no precios: sin costos ni el roll-down de la curva. Validado contra IEF, un ETF "
                        "de bonos de 7 a 10 años (menos duración que el sintético): ver `validacion`.",
    },
    "rf_ust_20a": {
        "nombre": "Renta fija EE.UU.: Tesoro a 20 años (sintético, retorno total)",
        "fuente": "FRED DGS20 (dgs20_pct)",
        "retorno_total": "sí (cupón = rendimiento)",
        "metodo": "igual que el de 10 años, con un bono a 20 años y DGS20. DGS20 no tiene huecos desde 1999: no "
                  "hace falta DGS30.",
        "limitaciones": "Modelo, no precios. Validado contra TLT, un ETF de bonos de más de 20 años (más duración "
                        "que el sintético): ver `validacion`.",
    },
    "carry_pesos": {
        "nombre": "Carry en pesos: plazo fijo a 30 días medido en USD",
        "fuente": "BCRA, variable 12 (tasa_depositos_30d_pct) + el mismo dólar por tramos que el Merval (1 a 1 "
                  "hasta 2001-11, CCL implícito en GGAL hasta 2012-12, USD_CCL de PWOS desde 2013-01)",
        "retorno_total": "sí (es una tasa)",
        "metodo": "retorno del mes = (1 + promedio de la TNA diaria del mes anterior / 12) × dólar a fin del mes "
                  "anterior / dólar a fin del mes − 1: se pasan los dólares a pesos, se cobra la tasa del plazo "
                  "fijo a 30 días y se vuelve a dólares. Marcas del dólar como en el Merval.",
        "limitaciones": "Tasa promedio del sistema, no la de un banco puntual; sin impuestos. De 2001-12 a 2002-12 "
                        "los depósitos estuvieron atrapados (corralito, corralón y CEDROs): el retorno de esos "
                        "meses es teórico (marca `corralito`). Sin LECAP: no hay historia pública gratuita de su "
                        "rendimiento. Desde 1999 (el ticket pedía desde 2003: con `desde=2003-01` se recorta).",
        "confianza_forzada": "media",
    },
    "real_estate_caba_gcba": {
        "nombre": "Real estate: CABA, precio de oferta de departamentos (GCBA, anual)",
        "fuente": "GCBA, Secretaría de Planeamiento: datos abiertos «Departamentos en venta», relevamiento de "
                  "diciembre (gcba_caba_oferta_usd_m2)",
        "retorno_total": "no (solo precio; la rentabilidad por alquiler va aparte, como contexto)",
        "metodo": "retorno anual = USD/m² de diciembre / USD/m² del diciembre anterior − 1. El USD/m² es el "
                  "promedio simple de los avisos de diciembre y reproduce la serie oficial publicada 2001-2011 "
                  "(±1 USD; 2008 da 1.595 contra 1.599 publicado: se usa el de los avisos, el mismo método todos "
                  "los años). "
                  "Los meses intermedios no tienen dato: no se interpola.",
        "limitaciones": "Precio de OFERTA, no de cierre; una foto por año (diciembre); la muestra y las fuentes de "
                        "los avisos cambian de un año a otro (entre 3.400 y 23.600 avisos). Corta en 2015: en 2016 "
                        "la fuente pasa a ser solo Zonaprop y el promedio salta 25 % (cambio de método). Otro "
                        "universo que IDECBA y UCEMA: no se empalman. Solo CABA.",
        "frecuencia": "anual",
        "confianza_forzada": "media",
    },
    "real_estate_caba_idecba": {
        "nombre": "Real estate: CABA, 2 ambientes usados (IDECBA, trimestral)",
        "fuente": "IDECBA, informe trimestral «Dinámica del mercado de venta de departamentos», avisos de "
                  "Argenprop (idecba_caba_usados_2amb_usd_m2)",
        "retorno_total": "no (solo precio)",
        "metodo": "retorno trimestral = USD/m² del trimestre / USD/m² del trimestre anterior − 1. El USD/m² es el "
                  "promedio de publicación de los departamentos usados de 2 ambientes de toda la Ciudad en el "
                  "trimestre. Cada dato se valida con dos cuadros del mismo informe. Los meses intermedios no "
                  "tienen dato.",
        "limitaciones": "Precio de oferta (no de cierre), solo usados de 2 ambientes, solo CABA. Es el promedio del "
                        "trimestre, no el cierre: suaviza la volatilidad. 2016-T1 sin dato (el informe no trae "
                        "cuadros validables). Otro universo que el GCBA y que UCEMA: no se empalman. En la crisis "
                        "de 2018-19 (2018-T2 a 2019-T4) marca apenas −3 %: es precio de OFERTA (lo que piden los "
                        "vendedores, que en USD baja lento) y no refleja el ajuste de los precios de cierre; no "
                        "leerlo como refugio (decisión del usuario del 25-11).",
        "frecuencia": "trimestral",
        "confianza_forzada": "media",
    },
    "control_argt": {
        "nombre": "Control: MSCI Argentina (ETF ARGT, con dividendos)",
        "fuente": "yfinance ARGT, cierre ajustado (argt_tr)",
        "retorno_total": "sí (neto del costo del ETF)",
        "metodo": "cierre ajustado de fin de mes. Serie de CONTROL para medir el faltante de dividendos del "
                  "Merval, no una clase de la cartera.",
        "limitaciones": "Otra composición que el Merval: MercadoLibre y ADRs pesan mucho.",
    },
    "real_estate_caba": {
        "nombre": "Real estate: CABA (precio de cierre + alquiler bruto)",
        "fuente": "UCEMA / RE/MAX M2 Real (ucema_caba_cierre_usd_m2) + Zonaprop CABA, rentabilidad bruta con el "
                  "MEP (zpindex_caba_rentabilidad_pct)",
        "retorno_total": "aproximado (alquiler bruto)",
        "metodo": "retorno = precio del mes / precio del mes anterior − 1 + rentabilidad bruta del mes anterior / "
                  "12. Si Zonaprop no publicó ese mes se usa la última publicada (hasta 6 meses de antigüedad, "
                  "marca `alquiler_arrastrado` con los meses); más vieja, el mes queda faltante.",
        "limitaciones": "Historia corta, solo CABA. El precio es el PROMEDIO de los cierres del mes (no fin de "
                        "mes): suaviza la volatilidad y la subestima. El alquiler es bruto (sin vacancia, "
                        "expensas ni impuestos) y de publicaciones, no de contratos.",
        "confianza_forzada": "baja",
    },
}


# ------------------------------------------------------------------ fechas
def fin_de_mes(mes: str) -> date:
    a, m = int(mes[:4]), int(mes[5:7])
    return date(a, m, calendar.monthrange(a, m)[1])


def mes_siguiente(mes: str) -> str:
    a, m = int(mes[:4]), int(mes[5:7])
    return f"{a + (m == 12)}-{m % 12 + 1:02d}"


def mes_anterior(mes: str) -> str:
    a, m = int(mes[:4]), int(mes[5:7])
    return f"{a - (m == 1)}-{(m - 2) % 12 + 1:02d}"


def meses_entre(desde: str, hasta: str) -> list[str]:
    out, m = [], desde
    while m <= hasta:
        out.append(m)
        m = mes_siguiente(m)
    return out


def ultimo_mes_cerrado(hoy: date) -> str:
    """El ultimo mes cuyo ultimo dia ya paso."""
    mes = hoy.strftime("%Y-%m")
    return mes if fin_de_mes(mes) < hoy else mes_anterior(mes)


def meses_de_diferencia(desde: str, hasta: str) -> int:
    return (int(hasta[:4]) - int(desde[:4])) * 12 + int(hasta[5:7]) - int(desde[5:7])


def sumar_meses(mes: str, n: int) -> str:
    total = int(mes[:4]) * 12 + int(mes[5:7]) - 1 + n
    return f"{total // 12}-{total % 12 + 1:02d}"


# ------------------------------------------------------- de diaria a mensual
def cierre_mensual(serie, tolerancia_dias: int = TOLERANCIA_CIERRE_DIAS) -> dict[str, float]:
    """{'AAAA-MM': ultimo valor del mes}, solo si cae en los ultimos
    `tolerancia_dias` dias del mes (si no, el mes no tiene cierre)."""
    ultimo: dict[str, tuple[str, float]] = {}
    for f, v in serie:
        if v is not None:
            ultimo[f[:7]] = (f, v)          # la serie viene ordenada: queda la ultima
    return {m: v for m, (f, v) in ultimo.items()
            if date.fromisoformat(f) >= fin_de_mes(m) - timedelta(days=tolerancia_dias - 1)}


def promedio_mensual(serie) -> dict[str, float]:
    suma: dict[str, list[float]] = {}
    for f, v in serie:
        if v is not None:
            suma.setdefault(f[:7], []).append(v)
    return {m: sum(vs) / len(vs) for m, vs in suma.items()}


def por_mes(serie) -> dict[str, float]:
    """Serie mensual fechada el dia 1 (o cualquier dia): {'AAAA-MM': valor}."""
    return {f[:7]: v for f, v in serie if v is not None}


# ------------------------------------------------------- renta fija sintetica
def precio_sucio_un_mes_despues(cupon: float, rendimiento: float, plazo: int) -> float:
    """Precio sucio (por 1 de nominal), un mes despues de la compra, de un bono
    con cupon anual `cupon` y `plazo` anios, valuado a `rendimiento` (anual,
    efectivo). Flujos en t = k - 1/12 (k = 1..plazo)."""
    desc = 1 + rendimiento
    flujos = sum(cupon / desc ** (k - 1 / 12) for k in range(1, plazo + 1))
    return flujos + 1 / desc ** (plazo - 1 / 12)


def retorno_bono_constante(y0: float, y1: float, plazo: int, en_default: bool = False) -> float:
    """Retorno de un mes del bono de plazo constante: comprado a la par con
    cupon = y0, valuado un mes despues a y1. En default (cupon 0) solo el cambio
    de precio: el mismo bono valuado a y1 menos valuado a y0."""
    sucio = precio_sucio_un_mes_despues(y0, y1, plazo)
    if en_default:
        return sucio - precio_sucio_un_mes_despues(y0, y0, plazo)
    return sucio - 1


def en_ventana_default(mes: str) -> bool:
    return any(a <= mes <= b for a, b in VENTANAS_DEFAULT)


# ------------------------------------------------------- armado por clase
def _retornos_de_niveles(niveles: dict[str, float]) -> dict[str, tuple[float | None, list]]:
    """{mes: (retorno, marcas)} para cada mes con nivel propio, desde el
    segundo mes con dato. Si el mes anterior no tiene nivel, faltante."""
    out = {}
    meses = sorted(niveles)
    if not meses:
        return out
    for m in meses_entre(mes_siguiente(meses[0]), meses[-1]):
        ant = niveles.get(mes_anterior(m))
        act = niveles.get(m)
        out[m] = ((act / ant - 1), []) if (ant and act is not None) else (None, ["faltante"])
    return out


def _retornos_tasa(tasas_pct: dict[str, float]) -> dict[str, tuple[float | None, list]]:
    """Retorno del mes = tasa (% anual) del mes anterior / 12."""
    out = {}
    meses = sorted(tasas_pct)
    if not meses:
        return out
    for m in meses_entre(mes_siguiente(meses[0]), mes_siguiente(meses[-1])):
        t = tasas_pct.get(mes_anterior(m))
        out[m] = (t / 100 / 12, []) if t is not None else (None, ["faltante"])
    return out


def _retornos_rf(con, plazo: int) -> dict[str, tuple[float | None, list]]:
    ust = cierre_mensual(im.leer_serie(con, "ust_10y_pct"))
    rp = cierre_mensual(im.leer_serie(con, "riesgo_pais"))
    rend = {m: (ust[m] + rp[m] / 100) / 100 for m in ust.keys() & rp.keys()}
    out = {}
    meses = sorted(rend)
    if not meses:
        return out
    for m in meses_entre(mes_siguiente(meses[0]), meses[-1]):
        y0, y1 = rend.get(mes_anterior(m)), rend.get(m)
        if y0 is None or y1 is None:
            out[m] = (None, ["faltante"])
            continue
        dflt = en_ventana_default(m)
        out[m] = (retorno_bono_constante(y0, y1, plazo, dflt), ["default"] if dflt else [])
    return out


def _retornos_merval(con) -> dict[str, tuple[float | None, list]]:
    sp_usd_diario = im.leer_serie(con, "merval_usd_ccl")
    sp_usd = cierre_mensual(sp_usd_diario)
    msci_usd = cierre_mensual(im.leer_serie(con, "msci_merval_usd_ccl"))
    mes_cambio = CAMBIO_MERVAL[:7]
    dolar = dolar_largo(con)
    niveles = {**_retornos_merval_previos(con, dolar),
               **{m: v for m, v in sp_usd.items() if INICIO_CCL_PWOS <= m < mes_cambio}}
    out = _retornos_de_niveles(niveles)
    for m, (r, marcas) in out.items():
        if m <= INICIO_CCL_PWOS:
            out[m] = (r, marcas + _marcas_dolar(dolar, m))
    # Mes del cambio: S&P hasta el 16-10, MSCI desde su base del 16-10.
    sp_dia = dict(sp_usd_diario).get(CAMBIO_MERVAL)
    sp_pesos = dict(im.leer_serie(con, "merval", CAMBIO_MERVAL, CAMBIO_MERVAL)).get(CAMBIO_MERVAL)
    ant = sp_usd.get(mes_anterior(mes_cambio))
    if not (sp_dia and sp_pesos and ant):
        if msci_usd or mes_cambio in sp_usd:
            out[mes_cambio] = (None, ["faltante", "cambio_de_indice"])
        return out
    ccl_dia = sp_pesos / sp_dia
    msci_base_usd = BASE_MSCI_MERVAL / ccl_dia
    if mes_cambio in msci_usd:
        out[mes_cambio] = ((sp_dia / ant) * (msci_usd[mes_cambio] / msci_base_usd) - 1, ["cambio_de_indice"])
    # Meses siguientes: solo MSCI.
    msci = {**{mes_cambio: msci_usd.get(mes_cambio)}, **{m: v for m, v in msci_usd.items() if m > mes_cambio}}
    if msci.get(mes_cambio) is not None:
        for m, r in _retornos_de_niveles(msci).items():
            out[m] = r
    return out


def _retornos_real_estate(con) -> dict[str, tuple[float | None, list]]:
    precio = por_mes(im.leer_serie(con, "ucema_caba_cierre_usd_m2"))
    rent = por_mes(im.leer_serie(con, "zpindex_caba_rentabilidad_pct"))
    meses_rent = sorted(rent)
    out = {}
    for m, (r_precio, marcas) in _retornos_de_niveles(precio).items():
        if r_precio is None:
            out[m] = (None, marcas)
            continue
        ref = mes_anterior(m)
        publicados = [x for x in meses_rent if x <= ref]
        if not publicados or meses_de_diferencia(publicados[-1], ref) > MAX_MESES_ALQUILER_ARRASTRADO:
            out[m] = (None, ["faltante", "sin_alquiler"])
            continue
        edad = meses_de_diferencia(publicados[-1], ref)
        marcas = [f"alquiler_arrastrado_{edad}m"] if edad else []
        out[m] = (r_precio + rent[publicados[-1]] / 100 / 12, marcas)
    return out


# ------------------------------------------------------- v2.68: dolar largo y clases nuevas
def _ccl_diario(con) -> list[tuple[str, float]]:
    """USD_CCL de `precios` (argentinadatos, desde 2013-01)."""
    return con.execute("SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id "
                       "WHERE a.ticker = 'USD_CCL' AND p.precio > 0 ORDER BY p.fecha;").fetchall()


def ccl_implicito_ggal(con) -> list[tuple[str, float]]:
    """CCL diario implicito en Galicia: precio local x 10 / ADR, los dias con los dos cierres."""
    local = dict(im.leer_serie(con, "ggal_ba_ars"))
    return [(f, local[f] * RATIO_ADR_GGAL / v) for f, v in im.leer_serie(con, "ggal_adr_usd")
            if v and local.get(f)]


def dolar_largo(con) -> dict[str, tuple[float, str]]:
    """{mes: (pesos por dolar a fin de mes, tramo)}: 'dolar_1a1' hasta 2001-11,
    'dolar_ccl_implicito' (GGAL) de 2001-12 a 2012-12, 'dolar_ccl' desde 2013-01."""
    out = {m: (1.0, "dolar_1a1") for m in meses_entre(PRIMER_NIVEL_LARGO, FIN_CONVERTIBILIDAD)}
    for m, v in cierre_mensual(ccl_implicito_ggal(con)).items():
        if FIN_CONVERTIBILIDAD < m < INICIO_CCL_PWOS:
            out[m] = (v, "dolar_ccl_implicito")
    for m, v in cierre_mensual(_ccl_diario(con)).items():
        if m >= INICIO_CCL_PWOS:
            out[m] = (v, "dolar_ccl")
    return out


def _marcas_dolar(dolar: dict, mes: str) -> list[str]:
    """Tramo del dolar del mes (salvo el CCL de PWOS) y `cambio_de_dolar` si el
    mes anterior usa otro tramo."""
    actual, anterior = dolar.get(mes), dolar.get(mes_anterior(mes))
    marcas = [actual[1]] if actual and actual[1] != "dolar_ccl" else []
    if actual and anterior and actual[1] != anterior[1]:
        marcas.append("cambio_de_dolar")
    return marcas


def _retornos_merval_previos(con, dolar: dict) -> dict[str, float]:
    """Niveles del Merval en USD antes del CCL de PWOS (1998-12 a 2012-12)."""
    pesos = cierre_mensual(im.leer_serie(con, "merval", f"{PRIMER_NIVEL_LARGO}-01", "2012-12-31"))
    return {m: v / dolar[m][0] for m, v in pesos.items() if m < INICIO_CCL_PWOS and m in dolar}


def _retornos_ust(con, clave: str, plazo: int) -> dict[str, tuple[float | None, list]]:
    """Bono sintetico de plazo constante con el rendimiento de FRED (semestral
    equivalente, pasado a efectivo anual)."""
    bey = cierre_mensual(im.leer_serie(con, clave, f"{PRIMER_NIVEL_LARGO}-01"))
    rend = {m: (1 + v / 100 / 2) ** 2 - 1 for m, v in bey.items()}
    out = {}
    meses = sorted(rend)
    if not meses:
        return out
    for m in meses_entre(mes_siguiente(meses[0]), meses[-1]):
        y0, y1 = rend.get(mes_anterior(m)), rend.get(m)
        out[m] = (retorno_bono_constante(y0, y1, plazo), []) if y0 is not None and y1 is not None \
            else (None, ["faltante"])
    return out


def _retornos_carry(con) -> dict[str, tuple[float | None, list]]:
    tasa = promedio_mensual(im.leer_serie(con, "tasa_depositos_30d_pct", f"{PRIMER_NIVEL_LARGO}-01"))
    dolar = dolar_largo(con)
    out = {}
    if not tasa or not dolar:
        return out
    for m in meses_entre(mes_siguiente(min(tasa)), max(dolar)):
        t, d0, d1 = tasa.get(mes_anterior(m)), dolar.get(mes_anterior(m)), dolar.get(m)
        if t is None or d0 is None or d1 is None:
            out[m] = (None, ["faltante"])
            continue
        marcas = _marcas_dolar(dolar, m)
        if VENTANA_CORRALITO[0] <= m <= VENTANA_CORRALITO[1]:
            marcas.append("corralito")
        out[m] = ((1 + t / 100 / 12) * d0[0] / d1[0] - 1, marcas)
    return out


def retornos_periodicos(niveles: dict[str, float], paso: int) -> dict[str, tuple[float | None, list]]:
    """Retorno de cada periodo (`paso` meses: 12 anual, 3 trimestral) contra el
    periodo anterior. Clave = ultimo mes del periodo. Sin el anterior: faltante."""
    meses = sorted(niveles)
    out = {}
    if not meses:
        return out
    m = sumar_meses(meses[0], paso)
    while m <= meses[-1]:
        ant, act = niveles.get(sumar_meses(m, -paso)), niveles.get(m)
        out[m] = (act / ant - 1, []) if ant and act is not None else (None, ["faltante"])
        m = sumar_meses(m, paso)
    return out


def retornos_por_clase(con) -> dict[str, dict[str, tuple[float | None, list]]]:
    return {
        "liquidez_tbill": _retornos_tasa(cierre_mensual(im.leer_serie(con, "tbill_3m"))),
        "liquidez_pf_usd": _retornos_tasa(promedio_mensual(im.leer_serie(con, "pf_usd_bcra"))),
        "rf_arg_7a": _retornos_rf(con, PLAZOS_RF["rf_arg_7a"]),
        "rf_arg_2a": _retornos_rf(con, PLAZOS_RF["rf_arg_2a"]),
        "rv_global_sp500": _retornos_de_niveles(cierre_mensual(im.leer_serie(con, "sp500_tr"))),
        "rv_global_acwi": _retornos_de_niveles(cierre_mensual(im.leer_serie(con, "acwi_tr"))),
        "rv_arg_merval": _retornos_merval(con),
        "control_argt": _retornos_de_niveles(cierre_mensual(im.leer_serie(con, "argt_tr"))),
        "real_estate_caba": _retornos_real_estate(con),
        "rv_arg_msci": _retornos_de_niveles(por_mes(im.leer_serie(con, "msci_argentina_usd_net"))),
        "rf_ust_10a": _retornos_ust(con, "dgs10_pct", 10),
        "rf_ust_20a": _retornos_ust(con, "dgs20_pct", 20),
        "carry_pesos": _retornos_carry(con),
        "real_estate_caba_gcba": retornos_periodicos(por_mes(im.leer_serie(con, "gcba_caba_oferta_usd_m2")), 12),
        "real_estate_caba_idecba": retornos_periodicos(
            por_mes(im.leer_serie(con, "idecba_caba_usados_2amb_usd_m2")), 3),
    }


def inflacion_mensual(con) -> dict[str, float]:
    cpi = por_mes(im.leer_serie(con, "us_cpi_nivel"))
    return {m: cpi[m] / cpi[mes_anterior(m)] - 1 for m in cpi if cpi.get(mes_anterior(m))}


# ------------------------------------------------------- salida
def confianza(meses_con_dato: int) -> str:
    if meses_con_dato >= CONFIANZA_ALTA:
        return "alta"
    return "media" if meses_con_dato >= CONFIANZA_MEDIA else "baja"


def armar_clase(clase_id: str, retornos: dict, inflacion: dict, hasta: str, desde: str | None = None,
                incluir_meses: bool = True) -> dict:
    meta = CLASES[clase_id]
    meses = sorted(m for m in retornos if m <= hasta and (desde is None or m >= desde))
    # Se recortan los faltantes de las puntas: el rango es del primer al ultimo mes con dato.
    con_dato = [m for m in meses if retornos[m][0] is not None]
    filas, faltantes, marcas_cuenta = [], [], {}
    indice, hay_huecos = 100.0, False
    if con_dato:
        for m in meses_entre(con_dato[0], con_dato[-1]):
            r, marcas = retornos.get(m, (None, ["faltante"]))
            marcas = list(marcas)
            if r is None:
                faltantes.append(m)
                hay_huecos = True
                real = None
            else:
                indice *= 1 + r
                pi = inflacion.get(m)
                real = (1 + r) / (1 + pi) - 1 if pi is not None else None
                if pi is None:
                    marcas.append("sin_cpi")
            for x in marcas:
                clave = "alquiler_arrastrado" if x.startswith("alquiler_arrastrado") else x
                marcas_cuenta[clave] = marcas_cuenta.get(clave, 0) + 1
            filas.append({"mes": m, "fecha": fin_de_mes(m).isoformat(),
                          "indice": round(indice, 6) if r is not None else None,
                          "retorno_nominal": r, "retorno_real": real, "marcas": marcas})
    n = len(con_dato)
    auto = confianza(n)
    forzada = meta.get("confianza_forzada")
    salida = {
        "clase": clase_id, "nombre": meta["nombre"], "fuente": meta["fuente"], "frecuencia": "mensual",
        "retorno_total": meta["retorno_total"], "metodo": meta["metodo"], "limitaciones": meta["limitaciones"],
        "desde": con_dato[0] if con_dato else None, "hasta": con_dato[-1] if con_dato else None,
        "meses_con_dato": n, "meses_faltantes": faltantes, "indice_con_huecos": hay_huecos,
        "marcas": marcas_cuenta,
        "confianza": forzada or auto,
        "confianza_motivo": (f"forzada a {forzada} (decisión del usuario; por la regla sería {auto}, {n} meses)"
                             if forzada else f"{n} meses con retorno (≥120 alta, 36-119 media, <36 baja)"),
    }
    if incluir_meses:
        salida["meses"] = filas
    return salida


def etiqueta_periodo(mes: str, frecuencia: str) -> str:
    return mes[:4] if frecuencia == "anual" else f"{mes[:4]}-T{int(mes[5:7]) // 3}"


def armar_clase_periodica(clase_id: str, retornos: dict, inflacion: dict, hasta: str, desde: str | None = None,
                          incluir_meses: bool = True) -> dict:
    """Clase anual o trimestral: una fila por periodo (fechada a fin del
    ultimo mes); el real usa la inflacion compuesta de los meses del periodo."""
    meta = CLASES[clase_id]
    frecuencia = meta["frecuencia"]
    paso = 12 if frecuencia == "anual" else 3
    periodos = sorted(m for m in retornos if m <= hasta and (desde is None or m >= desde))
    con_dato = [m for m in periodos if retornos[m][0] is not None]
    filas, faltantes, indice = [], [], 100.0
    for m in (periodos[periodos.index(con_dato[0]):periodos.index(con_dato[-1]) + 1] if con_dato else []):
        r, marcas = retornos[m]
        marcas = list(marcas)
        real = None
        if r is None:
            faltantes.append(etiqueta_periodo(m, frecuencia))
        else:
            indice *= 1 + r
            meses_periodo = [sumar_meses(m, -k) for k in range(paso)]
            if all(x in inflacion for x in meses_periodo):
                acum = 1.0
                for x in meses_periodo:
                    acum *= 1 + inflacion[x]
                real = (1 + r) / acum - 1
            else:
                marcas.append("sin_cpi")
        filas.append({"periodo": etiqueta_periodo(m, frecuencia), "mes": m, "fecha": fin_de_mes(m).isoformat(),
                      "indice": round(indice, 6) if r is not None else None,
                      "retorno_nominal": r, "retorno_real": real, "marcas": marcas})
    forzada = meta["confianza_forzada"]
    salida = {
        "clase": clase_id, "nombre": meta["nombre"], "fuente": meta["fuente"], "frecuencia": frecuencia,
        "retorno_total": meta["retorno_total"], "metodo": meta["metodo"], "limitaciones": meta["limitaciones"],
        "desde": etiqueta_periodo(con_dato[0], frecuencia) if con_dato else None,
        "hasta": etiqueta_periodo(con_dato[-1], frecuencia) if con_dato else None,
        "periodos_con_dato": len(con_dato), "periodos_faltantes": faltantes, "indice_con_huecos": bool(faltantes),
        "meses_intermedios": "sin dato (no se interpola)",
        "confianza": forzada,
        "confianza_motivo": f"asignada en la definición de la clase ({len(con_dato)} períodos {frecuencia}es con "
                            "retorno; la regla por meses no aplica a una serie no mensual)",
    }
    if incluir_meses:
        salida["meses"] = filas
    return salida


def _pearson(xs: list[float], ys: list[float]) -> float:
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / (sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)) ** 0.5


def validacion_contra_etf(sintetico: dict, etf: dict, nombre_etf: str, hasta: str) -> dict:
    """Correlacion mensual y diferencia de retorno anual (anios calendario
    completos) entre el sintetico y el ETF, desde INICIO_VALIDACION_ETF."""
    meses = [m for m in sorted(sintetico) if INICIO_VALIDACION_ETF <= m <= hasta
             and sintetico[m][0] is not None and etf.get(m, (None,))[0] is not None]
    if len(meses) < 24:
        return {"contra": nombre_etf, "estado": f"sin dato suficiente ({len(meses)} meses en común)"}
    xs, ys = [sintetico[m][0] for m in meses], [etf[m][0] for m in meses]

    def anualizado(rs):
        acum = 1.0
        for r in rs:
            acum *= 1 + r
        return acum ** (12 / len(rs)) - 1
    por_anio: dict[str, list[tuple[float, float]]] = {}
    for m, x, y in zip(meses, xs, ys):
        por_anio.setdefault(m[:4], []).append((x, y))
    difs = {}
    for anio, pares in por_anio.items():
        if len(pares) == 12:
            s = e = 1.0
            for x, y in pares:
                s, e = s * (1 + x), e * (1 + y)
            difs[anio] = (s - e) * 100
    peor = max(difs, key=lambda a: abs(difs[a])) if difs else None
    return {
        "contra": nombre_etf, "desde": meses[0], "hasta": meses[-1], "meses": len(meses),
        "correlacion_mensual": round(_pearson(xs, ys), 3),
        "retorno_anualizado_sintetico_pct": round(anualizado(xs) * 100, 2),
        "retorno_anualizado_etf_pct": round(anualizado(ys) * 100, 2),
        "anios_completos": len(difs),
        "diferencia_anual_media_pp": round(sum(difs.values()) / len(difs), 2) if difs else None,
        "diferencia_anual_mediana_abs_pp": round(statistics.median(abs(d) for d in difs.values()), 2) if difs else None,
        "diferencia_anual_max_abs_pp": round(abs(difs[peor]), 2) if peor else None,
        "anio_diferencia_max": peor,
        "lectura": "diferencia = sintético − ETF, en puntos porcentuales por año calendario",
    }


def rentabilidad_caba(con, hasta: str) -> dict:
    """Rentabilidad bruta por alquiler de CABA, 2 ambientes, desde 2010: tres
    tramos con fuentes distintas, sin empalmar. Contexto: no entra en retornos."""
    alquiler = por_mes(im.leer_serie(con, "idecba_caba_alquiler_2amb_ars"))
    dolar = dolar_largo(con)
    filas = []
    for f, unidad in im.leer_serie(con, "gcba_caba_2amb_unidad_usd"):
        m = f[:7]
        a, d = alquiler.get(m), dolar.get(m)
        filas.append({"periodo": m[:4], "mes": m, "frecuencia": "anual", "tramo": "gcba_mas_idecba",
                      "rentabilidad_bruta_pct": round(a * 12 / (unidad * d[0]) * 100, 2) if a and d else None})
    for f, unidad in im.leer_serie(con, "idecba_caba_usados_2amb_unidad_usd"):
        m = f[:7]
        if m >= INICIO_ZONAPROP_CABA:
            continue
        meses3 = [sumar_meses(m, -2), sumar_meses(m, -1), m]
        a, d = [alquiler.get(x) for x in meses3], [dolar.get(x) for x in meses3]
        ok = all(a) and all(d)
        filas.append({"periodo": etiqueta_periodo(m, "trimestral"), "mes": m, "frecuencia": "trimestral",
                      "tramo": "idecba",
                      "rentabilidad_bruta_pct": round(sum(a) / 3 * 12 / (unidad * sum(x[0] for x in d) / 3) * 100, 2)
                      if ok else None})
    for f, v in im.leer_serie(con, "zpindex_caba_rentabilidad_pct"):
        if f[:7] >= INICIO_ZONAPROP_CABA:
            filas.append({"periodo": f[:7], "mes": f[:7], "frecuencia": "mensual", "tramo": "zonaprop",
                          "rentabilidad_bruta_pct": round(v, 2)})
    filas = [x for x in filas if x["mes"] <= hasta]
    return {
        "nombre": "Rentabilidad bruta por alquiler, CABA, 2 ambientes (contexto)",
        "uso": "solo contexto: no entra en ningún retorno",
        "confianza": "baja",
        "tramos": {
            "gcba_mas_idecba": "2010-2015, anual (diciembre): alquiler publicado de 2 ambientes de IDECBA (Argenprop) "
                               "× 12 / (mediana del precio de los avisos de 2 ambientes del GCBA × dólar de fin de "
                               "diciembre). Mezcla dos fuentes de avisos.",
            "idecba": "2016-T2 a 2020-T2, trimestral: alquiler promedio del trimestre × 12 / (precio medio de una "
                      "unidad usada de 2 ambientes del informe de IDECBA × dólar promedio de fin de mes del "
                      "trimestre). El alquiler incluye unidades a estrenar; el precio, solo usadas.",
            "zonaprop": "desde 2020-07, mensual: la rentabilidad de Zonaprop CABA que ya calcula PWOS con el MEP "
                        "(zpindex_caba_rentabilidad_pct).",
        },
        "dolar": "el mismo por tramos que el Merval (CCL implícito en GGAL hasta 2012, CCL de PWOS desde 2013)",
        "limitaciones": "Precios de publicación, no de contratos ni de cierre; bruta (sin vacancia, expensas, "
                        "impuestos ni comisiones); tres fuentes distintas que no se empalman. Antes de 2010 no hay "
                        "una serie pública de alquileres.",
        "periodos": filas,
    }


def armar_cpi(con, hasta: str, desde: str | None, incluir_meses: bool) -> dict:
    cpi = por_mes(im.leer_serie(con, "us_cpi_nivel"))
    infl = inflacion_mensual(con)
    meses = sorted(m for m in infl if m <= hasta and (desde is None or m >= desde))
    out = {"clase": "referencia_cpi", "nombre": "Inflación de EE.UU. (CPI, nivel)",
           "fuente": "FRED CPIAUCNS (us_cpi_nivel)", "metodo": "inflación del mes = CPI del mes / CPI del mes "
           "anterior − 1 (sin desestacionalizar). Se usa para los retornos reales.",
           "desde": meses[0] if meses else None, "hasta": meses[-1] if meses else None,
           "meses_con_dato": len(meses), "confianza": confianza(len(meses))}
    if incluir_meses:
        out["meses"] = [{"mes": m, "fecha": fin_de_mes(m).isoformat(), "indice": cpi[m], "inflacion": infl[m]}
                        for m in meses]
    return out


def series(con, clase: str | None = None, desde: str | None = None, incluir_meses: bool = True,
           hoy: date | None = None) -> dict:
    """Respuesta de GET /api/series-clases-activo."""
    if clase is not None and clase not in CLASES:
        raise ValueError(f"clase desconocida: {clase!r} (validas: {', '.join(CLASES)})")
    hoy = hoy or configuracion.hoy()
    hasta = ultimo_mes_cerrado(hoy)
    desde = desde[:7] if desde else None
    retornos = retornos_por_clase(con)
    infl = inflacion_mensual(con)
    ids = [clase] if clase else list(CLASES)
    clases = []
    for i in ids:
        armar = armar_clase_periodica if CLASES[i].get("frecuencia", "mensual") != "mensual" else armar_clase
        clases.append(armar(i, retornos[i], infl, hasta, desde, incluir_meses))
    for c in clases:
        etf = VALIDACION_ETF.get(c["clase"])
        if etf:
            serie_etf = _retornos_de_niveles(cierre_mensual(im.leer_serie(con, etf[0])))
            c["validacion"] = validacion_contra_etf(retornos[c["clase"]], serie_etf, etf[1], hasta)
    return {
        "hoy": hoy.isoformat(), "ultimo_mes_cerrado": hasta,
        "calendario": "fin de mes; todo en USD; retornos en fracción (0,01 = 1 %). Las clases con `frecuencia` "
                      "anual o trimestral traen una fila por período (los meses intermedios no tienen dato).",
        "clases": clases,
        "referencia_cpi": armar_cpi(con, hasta, desde, incluir_meses),
        "rentabilidad_caba": rentabilidad_caba(con, hasta),
    }


def peor_12m(meses: list[dict]) -> tuple[str, float] | None:
    """(mes final, retorno) del peor periodo de 12 meses seguidos con dato."""
    peor = None
    for i in range(11, len(meses)):
        ventana = meses[i - 11:i + 1]
        if any(x["retorno_nominal"] is None for x in ventana):
            continue
        acum = 1.0
        for x in ventana:
            acum *= 1 + x["retorno_nominal"]
        if peor is None or acum - 1 < peor[1]:
            peor = (ventana[-1]["mes"], acum - 1)
    return peor
