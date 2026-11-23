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
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

import configuracion
import indicadores_macro as im

TOLERANCIA_CIERRE_DIAS = 7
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
        "nombre": "Renta variable Argentina: Merval en USD CCL",
        "fuente": "PWOS: S&P Merval (merval, hasta 16-10-2026) y MSCI Merval (msci_merval, desde 19-10-2026), "
                  "divididos por el USD_CCL de `precios`",
        "retorno_total": "no (solo precio)",
        "metodo": "índice / CCL a fin de mes. El cambio de índice del 16-10-2026 se encadena por retornos: el "
                  "S&P Merval hasta el 16-10 y el MSCI Merval desde su base (100.000 el 16-10, con el CCL de ese "
                  "día), sin empalmar niveles (marca `cambio_de_indice`).",
        "limitaciones": "Índices de precio: subestiman el retorno en la rentabilidad por dividendo (ver "
                        "`control_argt`). El CCL de PWOS arranca en 2013-01.",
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
    niveles = {m: v for m, v in sp_usd.items() if m < mes_cambio}
    out = _retornos_de_niveles(niveles)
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
        "clase": clase_id, "nombre": meta["nombre"], "fuente": meta["fuente"],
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
    return {
        "hoy": hoy.isoformat(), "ultimo_mes_cerrado": hasta,
        "calendario": "fin de mes; todo en USD; retornos en fracción (0,01 = 1 %)",
        "clases": [armar_clase(i, retornos[i], infl, hasta, desde, incluir_meses) for i in ids],
        "referencia_cpi": armar_cpi(con, hasta, desde, incluir_meses),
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
