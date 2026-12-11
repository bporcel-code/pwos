"""
PWOS -- Riesgo y correlacion de ETF y CEDEARs contra ACWI (ticket «Adaptar la
solapa Acciones para ETF», Fase 2, 2026-12-09). Modulo PURO: solo lee
`precios_candidatas` (cierres diarios en USD AJUSTADOS por dividendos, historia
completa desde la v2.75, ver cargar_precios_rv.py). Diagnostico, no decide nada.

Universo: toda la `watchlist_rv` (candidatas y referencias) + los subyacentes de
los CEDEARs con posicion vigente. Las acciones locales no entran (no estan en
`precios_candidatas`).

Metodo (el del estudio red team del 08-12, que reproduce con ±1 punto):
  - Retornos MENSUALES en USD: ultimo cierre de cada mes, solo meses completos
    (el mes en curso no entra).
  - Beta, correlacion, capturas, retorno anual y volatilidad: en la ventana
    COMUN de cada activo con ACWI (para ACWI, toda su historia: desde 04-2008).
    Captura en baja = promedio del activo en los meses en que ACWI cae mas de
    3 %, dividido por el promedio de ACWI en esos meses (en alza, > +3 %).
  - Caida maxima y meses hasta recuperar el pico: con cierres DIARIOS y toda la
    historia del activo (VIG: pico 10-2007, antes de que existiera ACWI).
  - Caidas en crisis: pico a piso con cierres diarios DENTRO de cada ventana
    fija (CRISIS). Si el activo empieza despues del inicio de la ventana la caida
    sale marcada `parcial` (ACWI en 2008: empieza en 03-2008, despues del pico).
  - Confianza baja: menos de MIN_MESES_CONFIANZA meses en la ventana (marco,
    seccion 8): el numero sale igual, con la marca.
  - Mezcla: cierres diarios, rebalanceo al primer dia habil de cada mes, ventana
    comun a todos los componentes; volatilidad = desvio diario x raiz(252) (la
    misma base que la tabla de mezclas del estudio), retorno anual compuesto.
"""
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

import configuracion

BENCHMARK = "ACWI"
UMBRAL_CAPTURA = 0.03
MIN_MESES_CONFIANZA = 36
MIN_MESES_PAR = 24            # minimo de meses en comun para mostrar una correlacion
DIAS_HABILES_ANIO = 252
TOLERANCIA_INICIO_DIAS = 5    # empezar hasta 5 dias despues del inicio de la ventana no la hace parcial

# (clave, nombre, desde, hasta); hasta None = hoy. Fechas: pico y piso del S&P 500 (decision del usuario, 09-12).
CRISIS = [
    ("puntocom", "Punto com 2000–02", "2000-03-24", "2002-10-09"),
    ("credito_2008", "Crédito 2008–09", "2007-10-09", "2009-03-09"),
    ("euro_2011", "Euro 2011", "2011-05-02", "2011-10-03"),
    ("china_2015", "China 2015–16", "2015-05-21", "2016-02-11"),
    ("tasas_2018", "Tasas fines de 2018", "2018-09-20", "2018-12-24"),
    ("covid_2020", "COVID 2020", "2020-02-19", "2020-03-23"),
    ("inflacion_2022", "Inflación 2022", "2022-01-03", "2022-10-12"),
    ("aranceles_2025", "Aranceles 2025", "2025-02-19", "2025-04-08"),
    ("correccion_2026", "Corrección en curso", "2026-08-13", None),
]


def _r(x, nd=4):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else round(float(x), nd)


def _pct(x, nd=2):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else round(float(x) * 100, nd)


# --- datos -------------------------------------------------------------------
def universo(con) -> list[dict]:
    """[{ticker, origen: 'watchlist'|'cartera', rol, tipo_instrumento}] sin repetidos."""
    salida, vistos = [], set()
    tipos = dict(con.execute("SELECT ticker, tipo_instrumento FROM fundamentales_rv;").fetchall())
    for t, rol in con.execute("SELECT ticker, rol FROM watchlist_rv ORDER BY rol, ticker;"):
        salida.append({"ticker": t, "origen": "watchlist", "rol": rol, "tipo_instrumento": tipos.get(t)})
        vistos.add(t)
    for (t,) in con.execute(
            "SELECT DISTINCT a.ticker FROM vista_posiciones vp JOIN activos a ON a.id = vp.activo_id "
            "WHERE a.tipo = 'cedear' ORDER BY a.ticker;"):
        if t not in vistos:
            salida.append({"ticker": t, "origen": "cartera", "rol": None, "tipo_instrumento": tipos.get(t)})
            vistos.add(t)
    return salida


def series_diarias(con, tickers: list[str]) -> dict[str, pd.Series]:
    """{ticker: serie diaria en USD ajustada}; un ticker sin filas no aparece."""
    if not tickers:
        return {}
    marcas = ",".join("?" * len(tickers))
    df = pd.read_sql_query(f"SELECT ticker, fecha, cierre_usd FROM precios_candidatas WHERE ticker IN ({marcas}) "
                           "ORDER BY ticker, fecha;", con, params=tickers)
    df["fecha"] = pd.to_datetime(df["fecha"])
    return {t: g.set_index("fecha")["cierre_usd"].astype(float) for t, g in df.groupby("ticker")}


def fin_ultimo_mes_completo(hoy: date) -> pd.Timestamp:
    return pd.Timestamp(hoy).normalize().replace(day=1) - pd.Timedelta(days=1)


def retornos_mensuales(diaria: pd.Series, hoy: date) -> pd.Series:
    mensual = diaria.resample("ME").last().dropna()
    mensual = mensual[mensual.index <= fin_ultimo_mes_completo(hoy)]
    return mensual.pct_change().dropna()


def medida_mensual(serie: pd.Series, hoy: date) -> dict:
    """La misma serie medida a fin de mes (solo meses completos): volatilidad
    con retornos mensuales x raiz(12) y caida maxima entre cierres de mes. Es la
    base del red team y de las fichas; la diaria ve el pico y el piso reales y
    da numeros mas altos (decision del usuario 10-12: mostrar las dos)."""
    mensual = serie.resample("ME").last().dropna()
    mensual = mensual[mensual.index <= fin_ultimo_mes_completo(hoy)]
    ret = mensual.pct_change().dropna()
    if len(ret) < 2:
        return {"meses": len(ret), "volatilidad_pct": None, "caida_max_pct": None, "pico": None, "piso": None,
                "hasta": None}
    dd = mensual / mensual.cummax() - 1
    piso = dd.idxmin()
    pico = mensual.loc[:piso].idxmax()
    return {"meses": len(ret), "volatilidad_pct": _pct(ret.std() * np.sqrt(12)), "caida_max_pct": _pct(dd.min()),
            "pico": pico.strftime("%Y-%m"), "piso": piso.strftime("%Y-%m"), "hasta": mensual.index[-1].strftime("%Y-%m")}


# --- metricas de un activo -----------------------------------------------------
def caida_maxima(diaria: pd.Series) -> dict:
    """Caida maxima con cierres diarios y meses desde el pico hasta volver a el."""
    if diaria.empty:
        return {"caida_max_pct": None, "pico": None, "piso": None, "meses_hasta_recuperar": None, "recuperado": None}
    dd = diaria / diaria.cummax() - 1
    piso = dd.idxmin()
    pico = diaria.loc[:piso].idxmax()
    despues = diaria.loc[piso:]
    vuelta = despues[despues >= diaria.loc[pico]]
    recuperado = not vuelta.empty
    fin = vuelta.index[0] if recuperado else diaria.index[-1]
    return {"caida_max_pct": _pct(dd.min()), "pico": pico.strftime("%Y-%m-%d"), "piso": piso.strftime("%Y-%m-%d"),
            "meses_hasta_recuperar": int(round((fin - pico).days / 30.44)), "recuperado": recuperado}


def contra_benchmark(r: pd.Series, rb: pd.Series) -> dict:
    """Beta, correlacion, capturas, retorno anual y volatilidad en la ventana comun."""
    par = pd.concat([r.rename("a"), rb.rename("b")], axis=1, sort=True).dropna()
    n = len(par)
    base = {"meses": n, "desde": None, "hasta": None, "beta": None, "correlacion": None, "captura_baja_pct": None,
            "captura_alza_pct": None, "retorno_anual_pct": None, "volatilidad_pct": None,
            "meses_baja": 0, "meses_alza": 0}
    if n < 2:
        return base
    a, b = par["a"], par["b"]
    base.update(desde=par.index[0].strftime("%Y-%m"), hasta=par.index[-1].strftime("%Y-%m"))
    base["retorno_anual_pct"] = _pct((1 + a).prod() ** (12 / n) - 1)
    base["volatilidad_pct"] = _pct(a.std() * np.sqrt(12))
    if b.var() > 0:
        base["beta"] = _r(a.cov(b) / b.var(), 2)
        base["correlacion"] = _r(a.corr(b), 2)
    baja, alza = par[b < -UMBRAL_CAPTURA], par[b > UMBRAL_CAPTURA]
    base["meses_baja"], base["meses_alza"] = len(baja), len(alza)
    if len(baja):
        base["captura_baja_pct"] = _pct(baja["a"].mean() / baja["b"].mean(), 0)
    if len(alza):
        base["captura_alza_pct"] = _pct(alza["a"].mean() / alza["b"].mean(), 0)
    return base


def caidas_en_crisis(diaria: pd.Series, hoy: date) -> dict:
    """{clave: {caida_pct, parcial}} o None si el activo no cubre la ventana."""
    out = {}
    for clave, _, desde, hasta in CRISIS:
        d0, d1 = pd.Timestamp(desde), pd.Timestamp(hasta or hoy)
        tramo = diaria.loc[d0:d1]
        if tramo.empty or diaria.index[0] > d1:
            out[clave] = None
            continue
        parcial = bool(diaria.index[0] > d0 + pd.Timedelta(days=TOLERANCIA_INICIO_DIAS))
        out[clave] = {"caida_pct": _pct((tramo / tramo.cummax() - 1).min(), 1), "parcial": parcial}
    return out


# --- matriz y mezcla -----------------------------------------------------------
def matriz_correlacion(mensuales: dict[str, pd.Series], desde: pd.Timestamp | None) -> dict:
    tickers = list(mensuales)
    if not tickers:
        return {"tickers": [], "valores": [], "desde": None}
    df = pd.concat(mensuales, axis=1, sort=True)
    if desde is not None:
        df = df[df.index >= desde]
    corr = df.corr(min_periods=MIN_MESES_PAR)
    return {"tickers": tickers, "desde": df.index[0].strftime("%Y-%m") if len(df) else None,
            "hasta": df.index[-1].strftime("%Y-%m") if len(df) else None,
            "valores": [[_r(corr.loc[f, c], 2) if pd.notna(corr.loc[f, c]) else None for c in tickers] for f in tickers]}


def parsear_pesos(texto: str) -> dict[str, float]:
    """'ACWI:50,VIG:25' -> {'ACWI': 50.0, 'VIG': 25.0}. ValueError si no se entiende."""
    pesos: dict[str, float] = {}
    for parte in (texto or "").split(","):
        if not parte.strip():
            continue
        ticker, sep, valor = parte.partition(":")
        ticker = ticker.strip().upper()
        if not sep or not ticker:
            raise ValueError(f"No entiendo «{parte.strip()}»: el formato es TICKER:PESO, separado por comas.")
        try:
            peso = float(valor.strip().replace("%", ""))
        except ValueError:
            raise ValueError(f"Peso inválido para {ticker}: «{valor.strip()}».") from None
        if ticker in pesos:
            raise ValueError(f"{ticker} aparece dos veces.")
        pesos[ticker] = peso
    return pesos


def simular_mezcla(diarias: dict[str, pd.Series], pesos: dict[str, float], desde: str | None = None,
                   hoy: date | None = None) -> dict:
    """`pesos` en %, deben sumar 100. Rebalanceo mensual. ValueError con mensaje para el usuario."""
    hoy = hoy or configuracion.hoy()
    if not pesos:
        raise ValueError("La mezcla no tiene componentes.")
    if any(p < 0 for p in pesos.values()):
        raise ValueError("Los pesos no pueden ser negativos.")
    total = sum(pesos.values())
    if abs(total - 100) > 0.5:
        raise ValueError(f"Los pesos suman {total:g} %: tienen que sumar 100 %.")
    faltan = [t for t in pesos if t not in diarias]
    if faltan:
        raise ValueError(f"Sin serie de precios para: {', '.join(faltan)} (cargala con la watchlist).")
    df = pd.concat({t: diarias[t] for t in pesos}, axis=1, join="inner").sort_index()
    if desde:
        df = df[df.index >= pd.Timestamp(desde)]
    df = df[df.index <= pd.Timestamp(hoy)]
    if len(df) < 2:
        raise ValueError("No hay fechas en común suficientes para esa mezcla.")
    w = np.array([pesos[t] / total for t in df.columns])
    precios = df.to_numpy()
    valor = np.empty(len(df))
    unidades = w / precios[0]
    valor[0] = 1.0
    meses = df.index.to_period("M")
    for i in range(1, len(df)):
        valor[i] = float(unidades @ precios[i])
        if i + 1 < len(df) and meses[i + 1] != meses[i]:
            unidades = valor[i] * w / precios[i]   # rebalanceo al cierre del ultimo dia del mes
    serie = pd.Series(valor, index=df.index)
    anios = (df.index[-1] - df.index[0]).days / 365.25
    ret_d = serie.pct_change().dropna()
    cm = caida_maxima(serie)
    return {
        "pesos_pct": {t: round(pesos[t] / total * 100, 2) for t in df.columns},
        "desde": df.index[0].strftime("%Y-%m-%d"), "hasta": df.index[-1].strftime("%Y-%m-%d"),
        "dias": len(df),
        "limitada_por": max(pesos, key=lambda t: diarias[t].index[0]),
        "retorno_anual_pct": _pct(serie.iloc[-1] ** (1 / anios) - 1) if anios > 0 else None,
        "volatilidad_pct": _pct(ret_d.std() * np.sqrt(DIAS_HABILES_ANIO)),
        "caida_max_pct": cm["caida_max_pct"], "pico": cm["pico"], "piso": cm["piso"],
        "meses_hasta_recuperar": cm["meses_hasta_recuperar"], "recuperado": cm["recuperado"],
        "crisis": caidas_en_crisis(serie, hoy),
        "mensual": medida_mensual(serie, hoy),
        "confianza_baja": bool(anios * 12 < MIN_MESES_CONFIANZA),
        "base": "Cierres diarios en USD ajustados por dividendos, rebalanceo mensual, sin comisiones ni brecha CCL/MEP. "
                "«mensual»: la misma mezcla medida a fin de mes (meses completos), la base del red team y las fichas. "
                "Diagnóstico, no pronóstico.",
    }


# --- analisis completo -------------------------------------------------------------
@dataclass
class _Datos:
    universo: list[dict]
    diarias: dict[str, pd.Series]
    mensuales: dict[str, pd.Series]


def _datos(con, hoy: date) -> _Datos:
    u = universo(con)
    diarias = series_diarias(con, [x["ticker"] for x in u])
    mensuales = {t: retornos_mensuales(s, hoy) for t, s in diarias.items()}
    return _Datos(u, diarias, mensuales)


def analisis_etf(con, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    d = _datos(con, hoy)
    rb = d.mensuales.get(BENCHMARK)
    activos = []
    for x in d.universo:
        t = x["ticker"]
        fila = dict(x)
        diaria = d.diarias.get(t)
        if diaria is None or diaria.empty:
            fila.update(sin_datos=True)
            activos.append(fila)
            continue
        cb = contra_benchmark(d.mensuales[t], rb) if rb is not None else {}
        fila.update(sin_datos=False, inicio=diaria.index[0].strftime("%Y-%m-%d"),
                    contra_acwi=cb, confianza_baja=bool((cb.get("meses") or 0) < MIN_MESES_CONFIANZA),
                    **caida_maxima(diaria), crisis=caidas_en_crisis(diaria, hoy))
        activos.append(fila)
    desde_matriz = d.mensuales[BENCHMARK].index[0] if rb is not None and len(rb) else None
    return {
        "benchmark": BENCHMARK,
        "base": "Retornos mensuales en USD con dividendos (cierre ajustado de Yahoo), solo meses completos. Beta, "
                "correlación, capturas, retorno y volatilidad en la ventana común con ACWI; caída máxima y crisis "
                "con cierres diarios.",
        "umbral_captura_pct": UMBRAL_CAPTURA * 100,
        "min_meses_confianza": MIN_MESES_CONFIANZA,
        "crisis_ventanas": [{"clave": c, "nombre": n, "desde": a, "hasta": b} for c, n, a, b in CRISIS],
        "activos": activos,
        "matriz_correlacion": matriz_correlacion({t: s for t, s in d.mensuales.items() if len(s)}, desde_matriz),
    }


def mezcla(con, pesos: dict[str, float], desde: str | None = None, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    return simular_mezcla(series_diarias(con, list(pesos)), pesos, desde, hoy)
