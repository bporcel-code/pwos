"""
PWOS -- Alarmas de la tesis de cartera medidas sobre la cartera misma
(2026-12-08, ticket «Tesis de la cartera: alarmas de ritmo, concentracion y
caida»; tesis_cartera id 3, Comite 004). `tesis_umbrales` solo aceptaba
indicadores macro (indicadores_catalogo); estos son indicadores de CARTERA,
con id `cartera_*`, calculados al vuelo, sin serie guardada. Un umbral sobre
ellos se escribe igual que uno macro (indicador/operador/valor/accion) y lo
evalua alertas_umbrales.chequear_umbrales con el valor de `valores_actuales`.

1. Ritmo (`cartera_ritmo_trimestres_debajo`): el ingreso de los ultimos 3
   meses (ingreso_cartera: sin amortizaciones, sin el interes en pesos) x 4,
   contra la trayectoria hacia la meta de largo plazo. La trayectoria es del
   usuario y vive en la configuracion (`metas_renta.trayectoria`: fecha e
   ingreso anual de base, aporte anual, tasa y meta): ingreso siguiente =
   ingreso + tasa x (aporte + ingreso) por año, lineal dentro de cada año.
   Sin trayectoria configurada, el ritmo queda sin dato. Se evalua al cierre
   de cada trimestre calendario desde la base; el valor es la cantidad de
   trimestres SEGUIDOS por debajo (hasta el ultimo cerrado). Alarma: 2.
2. Concentracion:
   - `cartera_posicion_max_pct`: la mayor posicion del mercado financiero en
     % del patrimonio bruto (mismo peso que snapshot_portafolio; el real
     estate no compite como posicion). Alarma: > 5 %.
   - `cartera_custodio_max_pct`: el mayor custodio (efectivo + posiciones
     del contenedor) en % del patrimonio financiero = liquidez + mercado
     financiero, sin real estate (H-C4, decision del usuario 08-12). Tope 50 %.
3. Caida (`cartera_caida_max_12m_pct`): caida maxima de los ultimos 12
   meses del indice de rendimientos mensuales (rendimiento.
   serie_rendimiento_mensual: time-weighted, descuenta aportes y retiros).
   Granularidad mensual: una caida dentro del mes que se recupera antes del
   cierre no se ve. Alarma desde 25 % (inclusive), tope 30 % (Marco A2).
"""
from datetime import date

import configuracion
import ingreso_cartera
from dashboard import obtener_precio_fx, valorizar_posiciones
from propiedades import listar_propiedades
from rendimiento import serie_rendimiento_mensual
from snapshot_portafolio import armar_snapshot, TIPO_FONDO_RE


def config_trayectoria() -> dict | None:
    """Trayectoria hacia la meta de largo plazo, de `metas_renta.trayectoria`
    en la configuracion del usuario. None si no esta (o le falta un campo)."""
    cfg = configuracion.get("metas_renta", default={}) or {}
    tr = cfg.get("trayectoria") or {}
    try:
        out = {"base_fecha": date.fromisoformat(tr["base_fecha"]), "base_usd_anio": float(tr["base_usd_anio"]),
               "aporte_usd_anio": float(tr["aporte_usd_anio"]), "tasa_anual": float(tr["tasa_anual"])}
    except (KeyError, TypeError, ValueError):
        return None
    meta = next((m for m in cfg.get("metas", []) if m.get("id") == tr.get("meta")), None)
    out["meta_nombre"] = meta["nombre"] if meta else None
    out["meta_usd_anio"] = float(meta["usd_mes"]) * 12 if meta else None
    return out


TOPE_CAIDA_PCT = 30.0

# id -> nombre, unidad, inclusivo (igual al umbral cruza)
INDICADORES = {
    "cartera_ritmo_trimestres_debajo": {
        "nombre": "Ritmo: trimestres seguidos debajo de la trayectoria a la meta", "unidad": "trimestres",
        "inclusivo": False},
    "cartera_posicion_max_pct": {
        "nombre": "Mayor posición del mercado financiero", "unidad": "% del patrimonio", "inclusivo": False},
    "cartera_custodio_max_pct": {
        "nombre": "Mayor custodio (H-C4)", "unidad": "% del patrimonio financiero", "inclusivo": False},
    "cartera_caida_max_12m_pct": {
        "nombre": "Caída máxima de 12 meses", "unidad": "%", "inclusivo": True},
}


def _n(x: float, dec: int = 0) -> str:
    """Numero con formato argentino: 52.007 / 69,5."""
    return f"{x:,.{dec}f}".replace(",", "|").replace(".", ",").replace("|", ".")


def _f(iso: str) -> str:
    """AAAA-MM-DD -> DD-MM-AAAA."""
    return f"{iso[8:10]}-{iso[5:7]}-{iso[:4]}"


def es_indicador_cartera(indicador: str) -> bool:
    return indicador in INDICADORES


def catalogo() -> list[dict]:
    """Mismo formato que indicadores_macro.catalogo, para el selector del front."""
    return [{"id": k, "nombre": v["nombre"], "unidad": v["unidad"], "seccion": "Cartera"}
            for k, v in INDICADORES.items()]


# ---------------------------------------------------------------- ritmo

def trayectoria(fecha: date, tr: dict) -> float:
    """Ingreso anual esperado en `fecha` (USD/año) segun la trayectoria `tr`
    (config_trayectoria). Antes de la base, la base."""
    anios = (fecha - tr["base_fecha"]).days / 365.25
    if anios <= 0:
        return tr["base_usd_anio"]
    n, frac = int(anios), anios - int(anios)
    ingreso = tr["base_usd_anio"]
    for _ in range(n):
        ingreso += tr["tasa_anual"] * (tr["aporte_usd_anio"] + ingreso)
    siguiente = ingreso + tr["tasa_anual"] * (tr["aporte_usd_anio"] + ingreso)
    return ingreso + frac * (siguiente - ingreso)


def _cierres_trimestre(desde: date, hasta: date) -> list[date]:
    """Fin de cada trimestre calendario en (desde, hasta]."""
    fines = []
    anio = desde.year
    while True:
        for mes, dia in ((3, 31), (6, 30), (9, 30), (12, 31)):
            f = date(anio, mes, dia)
            if f > hasta:
                return fines
            if f > desde:
                fines.append(f)
        anio += 1


def ritmo(con, hoy: date, mep=None, ccl=None, tr: dict | None = None) -> dict:
    tr = tr or config_trayectoria()
    if tr is None:
        return {"valor": None, "detalle": "sin dato: falta la trayectoria en la configuracion (metas_renta.trayectoria)",
                "trimestres": [], "actual": None}

    def medir(fin: date) -> dict:
        r = ingreso_cartera.ultimos_meses(con, 3, fin, mep, ccl)
        anualizado = r["total_usd"] * 4
        esperado = trayectoria(fin, tr)
        return {"fecha": fin.isoformat(), "ingreso_3m_usd": r["total_usd"], "anualizado_usd": round(anualizado, 2),
                "trayectoria_usd": round(esperado, 2), "pct_trayectoria": round(anualizado / esperado * 100, 1),
                "debajo": anualizado < esperado}

    trimestres = [medir(f) for f in _cierres_trimestre(tr["base_fecha"], hoy)]
    seguidos = 0
    for t in reversed(trimestres):
        if not t["debajo"]:
            break
        seguidos += 1
    actual = medir(hoy)
    a_meta = f" a la {tr['meta_nombre']}" if tr.get("meta_nombre") else ""
    if trimestres:
        detalle = (f"{seguidos} trimestre{'s' if seguidos != 1 else ''} seguido{'s' if seguidos != 1 else ''} debajo. "
                   f"Hoy: USD {_n(actual['anualizado_usd'])}/año (3 meses x 4) = {_n(actual['pct_trayectoria'])} % "
                   f"de la trayectoria{a_meta} (USD {_n(actual['trayectoria_usd'])})")
    else:
        detalle = (f"Primer trimestre a evaluar: cierra el {_cierres_trimestre(hoy, date(hoy.year + 1, 12, 31))[0]:%d-%m-%Y}. "
                   f"Hoy: USD {_n(actual['anualizado_usd'])}/año (3 meses x 4) = {_n(actual['pct_trayectoria'])} % "
                   f"de la trayectoria{a_meta} (USD {_n(actual['trayectoria_usd'])})")
    return {"valor": seguidos, "detalle": detalle, "trimestres": trimestres, "actual": actual}


# ---------------------------------------------------------- concentracion

def concentracion(con, snapshot: dict, mep=None, ccl=None) -> dict:
    bruto = snapshot["patrimonio_bruto_usd"]
    financiero = snapshot["liquidez"]["total_usd"] + snapshot["mercado_financiero"]["total_usd"]

    con_precio = [p for p in snapshot["mercado_financiero"]["posiciones"] if p["valor_usd"] is not None]
    mayor = max(con_precio, key=lambda p: p["valor_usd"], default=None)
    posicion = None
    if mayor and bruto:
        pct = mayor["valor_usd"] / bruto * 100
        posicion = {"valor": round(pct, 2), "ticker": mayor["ticker"], "valor_usd": mayor["valor_usd"],
                    "detalle": f"{mayor['ticker']}: USD {_n(mayor['valor_usd'])} = {_n(pct, 1)} % del patrimonio "
                               f"({_n(mayor['valor_usd'] / financiero * 100, 1)} % del financiero)"}

    # Custodio: efectivo (ya sin los fondos de real estate) + posiciones del contenedor.
    fondos_re = {p["alias"] for p in listar_propiedades(con) if p["tipo"] == TIPO_FONDO_RE}
    por_custodio: dict[str, float] = {}
    for f in snapshot["liquidez"]["detalle"]:
        por_custodio[f["contenedor"]] = por_custodio.get(f["contenedor"], 0.0) + f["valor_usd"]
    mep = mep or obtener_precio_fx(con, "USD_MEP")
    ccl = ccl or obtener_precio_fx(con, "USD_CCL")
    for p in valorizar_posiciones(con, mep, ccl):
        if p["valor_usd"] is None or p["contenedor"] in fondos_re:
            continue
        por_custodio[p["contenedor"]] = por_custodio.get(p["contenedor"], 0.0) + p["valor_usd"]
    ranking = sorted(por_custodio.items(), key=lambda kv: -kv[1])
    custodio = None
    if ranking and financiero:
        nombre, valor = ranking[0]
        pct = valor / financiero * 100
        segundo = f"; le sigue {ranking[1][0]} con {_n(ranking[1][1] / financiero * 100, 1)} %" if len(ranking) > 1 else ""
        custodio = {"valor": round(pct, 2), "custodio": nombre, "valor_usd": round(valor, 2),
                    "detalle": f"{nombre}: USD {_n(valor)} de USD {_n(financiero)} = {_n(pct, 1)} %{segundo}",
                    "ranking": [{"custodio": c, "valor_usd": round(v, 2), "pct": round(v / financiero * 100, 2)}
                                for c, v in ranking]}
    return {"posicion": posicion, "custodio": custodio, "patrimonio_financiero_usd": round(financiero, 2)}


# ------------------------------------------------------------------ caida

def caida(con, hoy: date) -> dict:
    desde = ingreso_cartera.desde_meses_antes(hoy, 12).isoformat()
    tramos = [t for t in serie_rendimiento_mensual(con)
              if t.get("completo") and t.get("rendimiento_pct") is not None and t["fecha_fin"] >= desde]
    if not tramos:
        return {"valor": None, "detalle": "Sin meses completos en la serie de rendimiento."}
    indice, pico, maxima, fecha_pico, tramo_max = 1.0, 1.0, 0.0, tramos[0]["fecha_inicio"], None
    for t in tramos:
        indice *= 1 + t["rendimiento_pct"] / 100
        if indice > pico:
            pico, fecha_pico = indice, t["fecha_fin"]
        dd = (1 - indice / pico) * 100
        if dd > maxima:
            maxima, tramo_max = dd, (fecha_pico, t["fecha_fin"])
    actual = (1 - indice / pico) * 100
    meses = len(tramos)
    aviso = "" if meses >= 12 else f" Todavía no hay 12 meses: {meses} en la serie."
    periodo = f" (del {_f(tramo_max[0])} al {_f(tramo_max[1])})" if tramo_max else ""
    return {"valor": round(maxima, 2), "actual_pct": round(actual, 2), "meses": meses,
            "desde": tramos[0]["fecha_inicio"], "hasta": tramos[-1]["fecha_fin"],
            "detalle": (f"Máxima {_n(maxima, 1)} %{periodo}; hoy {_n(actual, 1)} % debajo del pico. "
                        f"Meses cerrados del {_f(tramos[0]['fecha_inicio'])} al {_f(tramos[-1]['fecha_fin'])}; "
                        f"tope {_n(TOPE_CAIDA_PCT)} %.{aviso}")}


# ----------------------------------------------------------------- todas

def valores_actuales(con, hoy: date | None = None, indicadores=None) -> dict:
    """{indicador_id: {"valor", "fecha", "detalle"}} -- solo calcula los
    pedidos (cada uno lee la cartera entera)."""
    hoy = hoy or configuracion.hoy()
    pedidos = set(indicadores) if indicadores is not None else set(INDICADORES)
    out = {}
    mep = obtener_precio_fx(con, "USD_MEP")
    ccl = obtener_precio_fx(con, "USD_CCL")
    if "cartera_ritmo_trimestres_debajo" in pedidos:
        r = ritmo(con, hoy, mep, ccl)
        out["cartera_ritmo_trimestres_debajo"] = ({"valor": r["valor"], "fecha": hoy.isoformat(), "detalle": r["detalle"]}
                                                  if r["valor"] is not None else None)
    if pedidos & {"cartera_posicion_max_pct", "cartera_custodio_max_pct"}:
        c = concentracion(con, armar_snapshot(con), mep, ccl)
        for clave, parte in (("cartera_posicion_max_pct", c["posicion"]), ("cartera_custodio_max_pct", c["custodio"])):
            if clave in pedidos:
                out[clave] = ({"valor": parte["valor"], "fecha": hoy.isoformat(), "detalle": parte["detalle"]}
                              if parte else None)
    if "cartera_caida_max_12m_pct" in pedidos:
        d = caida(con, hoy)
        out["cartera_caida_max_12m_pct"] = ({"valor": d["valor"], "fecha": d.get("hasta"), "detalle": d["detalle"]}
                                            if d["valor"] is not None else None)
    return out
