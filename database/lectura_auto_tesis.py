"""
PWOS -- Lectura automatica de los indicadores de tesis (ticket ETF, Fase 6b, v2.80).

Un indicador de `tesis_indicadores` con `clave_auto` se lee solo: la clave
dice de que dato que PWOS ya calcula sale el valor. Una vez por semana
(job de n8n -> POST /api/refrescar-indicadores-tesis) se carga una lectura
con fecha de hoy en cada indicador activo con clave; si el dato falta, no
se carga nada y el informe dice por que (nunca se inventa un valor).

Formato de la clave: `nombre` o `nombre:parametro`.

  per_vs_promedio_20_pct            P/E del ETF / su promedio de 20 anios, en % (valuacion_etf: misma base y fuente
                                    que el semaforo de la solapa)
  per_historia_vs_promedio_20_pct:S P/E del ultimo mes de la serie S de per_etf_historia / promedio de sus ultimos
                                    240 meses, recortando 10 % por punta (el metodo de worldperatio), en %
  macro:C                           ultimo valor (de los ultimos 45 dias) del indicador macro C, guardado o derivado
                                    (indicadores_macro.leer_serie; p. ej. ccl_mep_brecha_pct, prima_riesgo_acciones)
  liquidez_spread_20_pct            spread promedio del registro de liquidez, segmento en pesos (hasta 20 ruedas)
  costo_entrada_sin_comision_pct    mitad del spread + prima, promedios del registro, segmento en pesos
  composicion_top10_pct             peso de las 10 mayores tenencias del fondo
  composicion_top3_pct              peso de las 3 mayores
  composicion_sector_pct:S          peso del sector S (nombre como en composicion_etf, p. ej. Tecnología)
  ratio_descuento_pct:E/R           descuento del P/E de E contra R: (1 - cociente de hoy) x 100 (ratios_valuacion)
  dividendo_crec_5a_pct             crecimiento compuesto del dividendo por cuota en 5 anios completos
  dividendo_anios_baja              anios completos seguidos, contando desde el ultimo, en que el dividendo por
                                    cuota bajo contra el anio anterior (0 si el ultimo subio o quedo igual)
  plan_pct_fuera_eeuu               % fuera de EE.UU. del plan de RV de la configuracion (`plan_rv`)
  plan_pct_sector:S                 % del sector S en ese plan
  captura_baja_vs_acwi_pct          captura a la baja contra ACWI: retorno medio del fondo en los meses en que ACWI
                                    cae mas de 3 %, sobre el de ACWI, en % (riesgo_etf; < 100 = cae menos que ACWI)

El ticker es el del indicador (para las claves que dependen del fondo).
"""
import argparse
import sqlite3
import statistics
from datetime import date, timedelta
from pathlib import Path

import configuracion
import exposicion_rv
import indicadores_macro
import indicadores_rv
import liquidez_cedear
import ratios_valuacion
import riesgo_etf
import valuacion_etf

RECORTE_PUNTA = 0.10
MESES_20 = 240
DIAS_MACRO = 45   # una serie macro sin dato en 45 dias no es una lectura de hoy

# nombre -> (lleva parametro, descripcion corta para la pantalla)
CLAVES = {
    "per_vs_promedio_20_pct": (False, "P/E contra su promedio de 20 años (valuación del ETF)"),
    "per_historia_vs_promedio_20_pct": (True, "P/E de una serie histórica contra su promedio de 20 años"),
    "macro": (True, "último valor de una serie macro"),
    "liquidez_spread_20_pct": (False, "spread promedio del registro de liquidez, en pesos"),
    "costo_entrada_sin_comision_pct": (False, "mitad del spread + prima, registro de liquidez, en pesos"),
    "composicion_top10_pct": (False, "peso de las 10 mayores del fondo"),
    "composicion_top3_pct": (False, "peso de las 3 mayores del fondo"),
    "composicion_sector_pct": (True, "peso de un sector en el fondo"),
    "ratio_descuento_pct": (True, "descuento del P/E contra una referencia"),
    "dividendo_crec_5a_pct": (False, "crecimiento compuesto del dividendo a 5 años"),
    "dividendo_anios_baja": (False, "años seguidos con baja del dividendo"),
    "plan_pct_fuera_eeuu": (False, "% fuera de EE.UU. del plan de RV"),
    "plan_pct_sector": (True, "% de un sector en el plan de RV"),
    "captura_baja_vs_acwi_pct": (False, "captura a la baja contra ACWI (meses con ACWI < −3 %)"),
}


def partir(clave: str) -> tuple[str, str | None]:
    nombre, _, param = clave.partition(":")
    return nombre.strip(), (param.strip() or None)


def validar_clave(clave: str) -> None:
    nombre, param = partir(clave)
    if nombre not in CLAVES:
        raise ValueError(f"clave automatica desconocida: {nombre!r} (validas: {', '.join(sorted(CLAVES))})")
    lleva = CLAVES[nombre][0]
    if lleva and not param:
        raise ValueError(f"la clave {nombre!r} necesita un parametro (formato {nombre}:VALOR)")
    if not lleva and param:
        raise ValueError(f"la clave {nombre!r} no lleva parametro")
    if nombre == "ratio_descuento_pct" and "/" not in param:
        raise ValueError("ratio_descuento_pct lleva ETF/REFERENCIA, p. ej. EFA/SPY")


def describir(clave: str | None) -> str | None:
    if not clave:
        return None
    nombre, param = partir(clave)
    desc = CLAVES.get(nombre, (False, nombre))[1]
    return f"{desc} ({param})" if param else desc


def _r(x: float | None, n: int = 2) -> float | None:
    return None if x is None else round(x, n)


def _sin(motivo: str) -> dict:
    return {"valor": None, "detalle": motivo, "fecha_dato": None}


def _ok(valor: float, detalle: str, fecha_dato: str | None) -> dict:
    return {"valor": _r(valor, 2), "detalle": detalle, "fecha_dato": fecha_dato}


def media_recortada(valores: list[float], recorte: float = RECORTE_PUNTA) -> float:
    v = sorted(valores)
    k = int(len(v) * recorte)
    return statistics.mean(v[k:len(v) - k] if len(v) - 2 * k > 0 else v)


def anios_seguidos_con_baja(por_anio: list[dict]) -> int | None:
    """Sobre `valuacion_etf.dividendos(...)["por_anio"]`: solo anios completos. None si hay menos de 2."""
    completos = [x for x in por_anio if not x["parcial"]]
    if len(completos) < 2:
        return None
    n = 0
    for previo, actual in zip(reversed(completos[:-1]), reversed(completos)):
        if actual["dividendo_usd"] < previo["dividendo_usd"]:
            n += 1
        else:
            break
    return n


def _plan_exposicion(con, ctx: dict, hoy: date) -> dict:
    if "plan" not in ctx:
        plan = configuracion.get("plan_rv")
        if not plan:
            ctx["plan"] = {"error": "falta `plan_rv` en la configuración (pesos del plan de RV en %)"}
        else:
            try:
                pesos = {k: float(v) for k, v in plan.items() if not k.startswith("_")}
                ctx["plan"] = exposicion_rv.exposicion(con, plan=pesos, hoy=hoy)
            except ValueError as e:
                ctx["plan"] = {"error": f"plan_rv inválido: {e}"}
    return ctx["plan"]


def leer(con, clave: str, ticker: str, hoy: date | None = None, ctx: dict | None = None) -> dict:
    """{"valor", "detalle", "fecha_dato"}; valor None con el motivo en `detalle` si falta el dato."""
    hoy = hoy or configuracion.hoy()
    ctx = {} if ctx is None else ctx
    validar_clave(clave)
    nombre, param = partir(clave)

    if nombre == "per_vs_promedio_20_pct":
        s = valuacion_etf.semaforo_per(con, ticker, hoy)
        if s["ratio_pct"] is None:
            return _sin("; ".join(a["mensaje"] for a in s["avisos"]) or "sin P/E o sin promedio de 20 años")
        return _ok(s["ratio_pct"], f"P/E {s['per']['per']:g} ({s['per']['fuente']}) / promedio "
                                   f"{s['promedio_20']['per_promedio']:g} ({s['promedio_20']['fuente']})", s["per"]["fecha"])

    if nombre == "per_historia_vs_promedio_20_pct":
        serie = ratios_valuacion.serie(con, param)
        meses = sorted(serie["puntos"])
        if len(meses) < MESES_20:
            return _sin(f"la serie {param} tiene {len(meses)} meses (hacen falta {MESES_20})")
        valores = [serie["puntos"][m] for m in meses[-MESES_20:]]
        prom = media_recortada(valores)
        return _ok(valores[-1] / prom * 100, f"{param}: P/E {valores[-1]:g} ({meses[-1]}) / promedio 20 años "
                                             f"recortado {prom:.2f}", meses[-1])

    if nombre == "macro":
        desde = (hoy - timedelta(days=DIAS_MACRO)).isoformat()
        serie = indicadores_macro.leer_serie(con, param, desde=desde, hasta=hoy.isoformat())
        if not serie:
            return _sin(f"sin datos de {param} en los últimos {DIAS_MACRO} días")
        fecha, valor = serie[-1]
        return _ok(valor, f"{param} del {fecha}", fecha)

    if nombre in ("liquidez_spread_20_pct", "costo_entrada_sin_comision_pct"):
        if "liquidez" not in ctx:
            ctx["liquidez"] = liquidez_cedear.promedios(con)
        p = ctx["liquidez"].get(ticker, {}).get("ARS")
        if not p or p.get("spread_pct") is None:
            return _sin(f"sin registro de liquidez de {ticker} en pesos")
        ruedas = f"{p['ruedas']} de {p['ruedas_objetivo']} ruedas, hasta {p['hasta']}"
        if nombre == "liquidez_spread_20_pct":
            return _ok(p["spread_pct"], f"spread promedio en pesos ({ruedas})", p["hasta"])
        if p.get("prima_pct") is None:
            return _sin(f"el registro de {ticker} no tiene prima (falta el precio en Nueva York)")
        return _ok(p["spread_pct"] / 2 + p["prima_pct"],
                   f"mitad del spread {p['spread_pct'] / 2:.2f} + prima {p['prima_pct']:.2f} ({ruedas})", p["hasta"])

    if nombre.startswith("composicion_"):
        comp = exposicion_rv.leer_composicion(con, ticker)
        if comp is None:
            return _sin(f"sin composición cargada de {ticker}")
        res = exposicion_rv.resumen_composicion(comp, hoy)
        nota = f"{res['fuente']}, al {res['fecha_dato']}" + (" (vieja)" if res["vieja"] else "")
        if nombre == "composicion_top10_pct":
            return _ok(res["top10_pct"], f"10 mayores ({nota})", res["fecha_dato"])
        if nombre == "composicion_top3_pct":
            return _ok(res["top3_pct"], f"3 mayores ({nota})", res["fecha_dato"])
        sector = next((x["pct"] for x in res["sectores"] if x["sector"] == param), None)
        if sector is None:
            return _sin(f"{ticker} no informa el sector «{param}»")
        return _ok(sector, f"{param} ({nota})", res["fecha_dato"])

    if nombre == "ratio_descuento_pct":
        etf, ref = (x.strip() for x in param.split("/", 1))
        r = ratios_valuacion.ratio(con, etf, ref)
        if r["estado"] != "ok":
            return _sin(r.get("mensaje", "sin ratio"))
        return _ok((1 - r["hoy"]) * 100, f"{etf} ÷ {ref} = {r['hoy']:g} ({r['mes_hoy']})", r["mes_hoy"])

    if nombre in ("dividendo_crec_5a_pct", "dividendo_anios_baja"):
        d = valuacion_etf.dividendos(con, ticker, hoy)
        completos = [x for x in d["por_anio"] if not x["parcial"]]
        ultimo = str(completos[-1]["anio"]) if completos else None
        if nombre == "dividendo_crec_5a_pct":
            if d["crecimiento_compuesto_5a_pct"] is None:
                return _sin(f"menos de 6 años completos de dividendos de {ticker}")
            return _ok(d["crecimiento_compuesto_5a_pct"], f"5 años hasta {ultimo}", ultimo)
        n = anios_seguidos_con_baja(d["por_anio"])
        if n is None:
            return _sin(f"menos de 2 años completos de dividendos de {ticker}")
        return _ok(n, f"contando desde {ultimo} hacia atrás", ultimo)

    if nombre in ("plan_pct_fuera_eeuu", "plan_pct_sector"):
        e = _plan_exposicion(con, ctx, hoy)
        if "error" in e:
            return _sin(e["error"])
        sin_desglose = [c["ticker"] for c in e["componentes"] if c.get("sin_desglose")]
        nota = "plan " + ", ".join(f"{c['ticker']} {c['pct_bloque']:g}" for c in e["componentes"])
        if sin_desglose:
            return _sin(f"sin composición de {', '.join(sin_desglose)}: el % del plan no es confiable")
        if nombre == "plan_pct_fuera_eeuu":
            return _ok(100 - e["pct_eeuu"], f"fuera de EE.UU. ({nota})", e["fecha_calculo"])
        sector = next((x["pct"] for x in e["sectores"] if x["sector"] == param), 0.0)
        return _ok(sector, f"{param} ({nota})", e["fecha_calculo"])

    if nombre == "captura_baja_vs_acwi_pct":
        bench = riesgo_etf.BENCHMARK
        if "mensuales" not in ctx:
            ctx["mensuales"] = {}
        for t in (ticker, bench):
            if t not in ctx["mensuales"]:
                diaria = riesgo_etf.series_diarias(con, [t]).get(t)
                ctx["mensuales"][t] = (riesgo_etf.retornos_mensuales(diaria, hoy)
                                       if diaria is not None and not diaria.empty else None)
        r, rb = ctx["mensuales"][ticker], ctx["mensuales"][bench]
        if r is None or rb is None:
            return _sin(f"sin serie de precios de {ticker if r is None else bench}")
        cb = riesgo_etf.contra_benchmark(r, rb)
        if cb["captura_baja_pct"] is None:
            return _sin(f"sin meses con {bench} cayendo más de 3 % en la ventana común")
        return _ok(cb["captura_baja_pct"], f"{cb['meses_baja']} meses con {bench} < −3 % ({cb['desde']} → {cb['hasta']})",
                   cb["hasta"])

    raise ValueError(f"clave sin implementar: {nombre}")   # no deberia pasar: validar_clave filtra


def refrescar(con, hoy: date | None = None, escribir: bool = True) -> dict:
    """Una lectura con fecha de hoy en cada indicador activo con clave_auto."""
    hoy = hoy or configuracion.hoy()
    ctx: dict = {}
    filas = []
    for ind in indicadores_rv.indicadores_activos(con):
        if not ind["clave_auto"]:
            continue
        try:
            r = leer(con, ind["clave_auto"], ind["ticker"], hoy, ctx)
        except Exception as e:   # un dato roto no frena a los demas
            r = _sin(f"error: {e}")
        estado = None
        if r["valor"] is not None and escribir:
            estado = indicadores_rv.cargar_lectura(con, ind["id"], hoy, r["valor"], hoy=hoy)
        elif r["valor"] is not None:
            estado = indicadores_rv.calcular_estado(ind["direccion"], ind["umbral_verde"], ind["umbral_rojo"], r["valor"],
                                                    ind["umbral_verde_alto"], ind["umbral_rojo_alto"])
        filas.append({"id": ind["id"], "ticker": ind["ticker"], "nombre": ind["nombre"], "clave": ind["clave_auto"],
                      **r, "estado": estado})
    return {"fecha": hoy.isoformat(), "escrito": escribir, "leidos": sum(1 for f in filas if f["valor"] is not None),
            "sin_dato": sum(1 for f in filas if f["valor"] is None), "indicadores": filas}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Lee los indicadores de tesis automaticos y carga la lectura de hoy.")
    ap.add_argument("--db", type=Path, default=configuracion.ruta_db())
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    ap.add_argument("--dry-run", action="store_true", help="muestra lo que leeria, sin escribir")
    a = ap.parse_args(argv)
    db = configuracion.exigir_copia(a.db) if a.ensayo else a.db
    con = sqlite3.connect(db)
    try:
        r = refrescar(con, escribir=not a.dry_run)
    finally:
        con.close()
    for f in r["indicadores"]:
        valor = "sin dato" if f["valor"] is None else f"{f['valor']:g} -> {f['estado']}"
        print(f"{f['ticker']:<6} {f['nombre'][:48]:<48} {valor}  ({f['detalle']})")
    print(f"{r['leidos']} leidos, {r['sin_dato']} sin dato{' (dry-run: nada escrito)' if a.dry_run else ''}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
