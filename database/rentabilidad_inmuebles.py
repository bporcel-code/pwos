"""
PWOS -- rentabilidad real en USD de las propiedades (precios inmobiliarios,
etapa 3; definiciones del usuario del 2026-11-20). Solo lectura: todo se
calcula al vuelo con lo que ya esta en la base, sin tablas nuevas.

Por propiedad `activo_fisico` (un fondo_re reinvierte la renta dentro de su
saldo: ver flujo_inmueble.py) y por mes de alquiler cobrado:
  - alquiler en USD = `alquileres.monto_usd` (ya convertido con el MEP del dia
    de cobro y ya neto de `pct_propiedad`, como lo usa flujo_inmueble);
  - current yield = alquiler USD x 12 / (tasacion x pct_propiedad): la
    TASACION FIJA (la ultima de `valuaciones`) para toda la serie, decision del
    usuario; al lado, el indice de venta de Zonaprop Cordoba (USD/m2, edicion
    vigente a ese mes) para ver como se movio el mercado;
  - yield on cost = alquiler USD x 12 / costo. Costo = `inversion_inicial_usd`
    si esta cargado; si no, lo que se financio con deuda para comprarla
    (`pasivos.monto_original_usd`). Los dos los carga el usuario;
  - ultimos 12 meses: bruta y NETA PARCIAL (resta los `gastos_propiedad`
    cargados; los impuestos todavia no estan: "neta parcial (sin impuestos)").
    Con menos de 12 meses cobrados se anualiza lo que hay y se dice cuantos.

Cobro parcial: un mes cobrado por debajo del alquiler vigente del contrato
(`propiedades.alquiler_monto`, desde `alquiler_desde`) se marca; su yield
del mes queda subestimado (CASA 2026-10: 184.000 de 250.000).

Ajustes del contrato (config `real_estate.contratos`): cada cambio del monto
en pesos entre meses (sin contar los cobros parciales) es un ajuste. Se
compara con el IPC acumulado de 3 meses (`inflacion_mensual`, INDEC
nacional) en las DOS alineaciones posibles: trimestre que termina 1 mes antes
del ajuste (ago <- may-jun-jul) o 2 meses antes (ago <- abr-may-jun). La
diferencia se MARCA solo si el contrato tiene la alineacion confirmada
(`trimestre_termina_meses_antes`); sin confirmar, se muestran las dos.
Serrucho: por cada tramo entre ajustes, el alquiler en USD al principio y al
final del tramo y la descomposicion USD = ARS / MEP (MEP implicito =
monto / monto_usd del cobro).
"""
from datetime import date

import configuracion
import indicadores_macro as im

CLAVE_IPC = "inflacion_mensual"
CLAVE_INDICE_VENTA = "zpindex_cordoba_venta_usd_m2"
CLAVE_RENTA_ZONAPROP = "zpindex_cordoba_rentabilidad_pct"
TOLERANCIA_AJUSTE_PP = 0.1   # diferencia que se marca contra el contrato (redondeos del contrato)


def _mes_menos(periodo: str, n: int) -> str:
    y, m = map(int, periodo[:7].split("-"))
    t = y * 12 + (m - 1) - n
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def contrato(alias: str) -> dict | None:
    """El contrato de la propiedad en la configuracion, o None si no esta."""
    contratos = configuracion.get("real_estate", "contratos", default={}) or {}
    return contratos.get(alias)


def ipc_trimestral(ipc_mensual: dict[str, float], mes_ajuste: str, termina_meses_antes: int) -> float | None:
    """IPC acumulado (%) de los 3 meses que terminan `termina_meses_antes`
    antes del mes del ajuste. None si falta algun mes."""
    meses = [_mes_menos(mes_ajuste, termina_meses_antes + k) for k in range(3)]
    if not all(m in ipc_mensual for m in meses):
        return None
    acum = 1.0
    for m in meses:
        acum *= 1 + ipc_mensual[m] / 100
    return (acum - 1) * 100


def _valor_vigente(serie: list[tuple[str, float]], mes: str) -> tuple[str, float] | None:
    """El ultimo punto de la serie con fecha <= fin de ese mes."""
    previos = [(f, v) for f, v in serie if f[:7] <= mes]
    return previos[-1] if previos else None


def costo_usd(con, propiedad_id: int, inversion_inicial_usd: float | None) -> tuple[float | None, str | None]:
    if inversion_inicial_usd is not None:
        return inversion_inicial_usd, "inversión inicial"
    fila = con.execute("SELECT SUM(monto_original_usd) FROM pasivos WHERE propiedad_id = ?;",
                       (propiedad_id,)).fetchone()
    if fila and fila[0]:
        return fila[0], "deuda que financió la compra"
    return None, None


def rentabilidad_propiedad(con, propiedad_id: int, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    fila = con.execute(
        "SELECT alias, tipo, pct_propiedad, inversion_inicial_usd, alquiler_monto, alquiler_moneda, alquiler_desde "
        "FROM propiedades WHERE id = ?;", (propiedad_id,)).fetchone()
    if fila is None:
        raise ValueError(f"no existe la propiedad id={propiedad_id}")
    alias, tipo, pct, inversion_inicial, alq_contrato, alq_moneda, alq_desde = fila
    if tipo != "activo_fisico":
        raise ValueError(f"'{alias}' es {tipo!r}: la rentabilidad solo aplica a 'activo_fisico'")

    tasacion = con.execute("SELECT fecha, valor_usd, fuente FROM valuaciones WHERE propiedad_id = ? "
                           "ORDER BY fecha DESC, id DESC LIMIT 1;", (propiedad_id,)).fetchone()
    valor_mi_parte = tasacion[1] * pct / 100 if tasacion else None
    costo, costo_fuente = costo_usd(con, propiedad_id, inversion_inicial)

    indice = im.leer_serie(con, CLAVE_INDICE_VENTA)
    renta_zp = im.leer_serie(con, CLAVE_RENTA_ZONAPROP)
    cobros = con.execute("SELECT periodo, monto, moneda, monto_usd, fecha_cobro FROM alquileres "
                         "WHERE propiedad_id = ? ORDER BY periodo;", (propiedad_id,)).fetchall()
    gastos = con.execute("SELECT fecha, monto_usd FROM gastos_propiedad WHERE propiedad_id = ? ORDER BY fecha;",
                         (propiedad_id,)).fetchall()

    meses = []
    ultimo_completo = None   # monto del ultimo cobro completo (con ajuste por indice, el alquiler no baja)
    for i, (periodo, monto, moneda, monto_usd, fecha_cobro) in enumerate(cobros):
        # Parcial: por debajo del ultimo cobro completo, o el ULTIMO cobro por debajo del contrato vigente
        # (`alquiler_monto` es el monto de hoy: contra los meses viejos no sirve, tenian el monto anterior).
        es_ultimo = i == len(cobros) - 1
        parcial = bool((ultimo_completo is not None and monto < ultimo_completo - 0.5)
                       or (es_ultimo and alq_contrato and moneda == alq_moneda and monto < alq_contrato - 0.5))
        if not parcial:
            ultimo_completo = monto
        idx = _valor_vigente(indice, periodo)
        meses.append({
            "periodo": periodo, "monto": monto, "moneda": moneda, "alquiler_usd": monto_usd,
            "fecha_cobro": fecha_cobro,
            "mep_implicito": monto / monto_usd if moneda == "ARS" and monto_usd else None,
            "cobro_parcial": parcial,
            "current_yield_pct": monto_usd * 12 / valor_mi_parte * 100 if valor_mi_parte else None,
            "yield_on_cost_pct": monto_usd * 12 / costo * 100 if costo else None,
            "indice_venta_cordoba": idx[1] if idx else None,
            "indice_venta_cordoba_fecha": idx[0] if idx else None,
        })

    # Contrato vigente a MEP de hoy: la cifra util cuando todavia no hay meses
    # completos (CASA: un solo cobro, parcial). Ultimo MEP de `precios`.
    mep_hoy = con.execute("SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id "
                          "WHERE a.ticker = 'USD_MEP' AND p.fecha <= ? AND p.precio > 0 ORDER BY p.fecha DESC "
                          "LIMIT 1;", (hoy.isoformat(),)).fetchone()
    contrato_vigente = None
    if alq_contrato and mep_hoy:
        usd_mes = alq_contrato / mep_hoy[1] if alq_moneda == "ARS" else alq_contrato
        contrato_vigente = {"monto": alq_contrato, "moneda": alq_moneda, "mep": mep_hoy[1], "mep_fecha": mep_hoy[0],
                            "usd_mes": usd_mes,
                            "current_yield_pct": usd_mes * 12 / valor_mi_parte * 100 if valor_mi_parte else None,
                            "yield_on_cost_pct": usd_mes * 12 / costo * 100 if costo else None}

    return {
        "alias": alias, "pct_propiedad": pct,
        "contrato_vigente": contrato_vigente,
        "tasacion": ({"fecha": tasacion[0], "valor_usd": tasacion[1], "fuente": tasacion[2],
                      "valor_mi_parte_usd": valor_mi_parte} if tasacion else None),
        "costo_usd": costo, "costo_fuente": costo_fuente,
        "meses": meses,
        "ultimos_12m": _ultimos_12m(meses, gastos, valor_mi_parte, costo),
        "zonaprop_cordoba": {"rentabilidad_pct": renta_zp[-1][1] if renta_zp else None,
                             "fecha": renta_zp[-1][0] if renta_zp else None,
                             "indice_venta": indice[-1][1] if indice else None},
        "ajustes": _ajustes(con, alias, meses),
    }


def _ultimos_12m(meses: list[dict], gastos, valor_mi_parte, costo) -> dict | None:
    if not meses:
        return None
    ultimo = meses[-1]["periodo"]
    desde = _mes_menos(ultimo, 11)
    ventana = [m for m in meses if m["periodo"] >= desde]
    n = len(ventana)
    alquiler = sum(m["alquiler_usd"] for m in ventana)
    gasto = sum(v for f, v in gastos if desde <= f[:7] <= ultimo)
    factor = 12 / n                         # anualiza si hay menos de 12 meses cobrados
    bruto_anual, neto_anual = alquiler * factor, (alquiler - gasto) * factor

    def pct(x, base):
        return x / base * 100 if base else None
    return {
        "desde": desde, "hasta": ultimo, "meses_cobrados": n, "anualizado": n < 12,
        "cobros_parciales": sum(1 for m in ventana if m["cobro_parcial"]),
        "alquiler_usd": alquiler, "gastos_usd": gasto,
        "bruta": {"current_yield_pct": pct(bruto_anual, valor_mi_parte), "yield_on_cost_pct": pct(bruto_anual, costo)},
        "neta_parcial": {"current_yield_pct": pct(neto_anual, valor_mi_parte),
                         "yield_on_cost_pct": pct(neto_anual, costo),
                         "aclaracion": "neta parcial (sin impuestos): resta solo los gastos cargados"},
    }


def _ajustes(con, alias: str, meses: list[dict]) -> dict:
    cfg = contrato(alias) or {}
    alineacion = cfg.get("trimestre_termina_meses_antes")
    ipc = {f[:7]: v for f, v in im.leer_serie(con, cfg.get("indice", CLAVE_IPC))}
    completos = [m for m in meses if not m["cobro_parcial"]]
    ajustes = []
    for previo, m in zip(completos, completos[1:]):
        if m["moneda"] != previo["moneda"] or abs(m["monto"] - previo["monto"]) < 0.5:
            continue
        aplicado = (m["monto"] / previo["monto"] - 1) * 100
        ipc_1 = ipc_trimestral(ipc, m["periodo"], 1)
        ipc_2 = ipc_trimestral(ipc, m["periodo"], 2)
        corresponde = {1: ipc_1, 2: ipc_2}.get(alineacion)
        ajustes.append({
            "periodo": m["periodo"], "monto_anterior": previo["monto"], "monto": m["monto"],
            "aplicado_pct": aplicado,
            "ipc_3m_termina_1_mes_antes_pct": ipc_1, "ipc_3m_termina_2_meses_antes_pct": ipc_2,
            "corresponde_pct": corresponde,
            "diferencia_pp": aplicado - corresponde if corresponde is not None else None,
            "marcar": corresponde is not None and abs(aplicado - corresponde) > TOLERANCIA_AJUSTE_PP,
        })
    return {"contrato": cfg or None,
            "alineacion_confirmada": alineacion in (1, 2),
            "ajustes": ajustes,
            "tramos": _tramos(completos, ajustes),
            "punta_a_punta": _punta_a_punta(completos, ipc)}


def _tramos(completos: list[dict], ajustes: list[dict]) -> list[dict]:
    """Serrucho: cada tramo de monto constante en pesos, con el USD al principio
    y al final y lo que se perdio (o gano) en USD por el MEP dentro del tramo."""
    cortes = [completos[0]["periodo"]] + [a["periodo"] for a in ajustes] if completos else []
    tramos = []
    for i, inicio in enumerate(cortes):
        fin_excl = cortes[i + 1] if i + 1 < len(cortes) else None
        dentro = [m for m in completos if m["periodo"] >= inicio and (fin_excl is None or m["periodo"] < fin_excl)]
        if not dentro:
            continue
        a, b = dentro[0], dentro[-1]
        tramos.append({"desde": a["periodo"], "hasta": b["periodo"], "monto": a["monto"],
                       "usd_inicio": a["alquiler_usd"], "usd_fin": b["alquiler_usd"],
                       "variacion_usd_pct": (b["alquiler_usd"] / a["alquiler_usd"] - 1) * 100,
                       "variacion_mep_pct": ((b["mep_implicito"] / a["mep_implicito"] - 1) * 100
                                             if a["mep_implicito"] and b["mep_implicito"] else None)})
    return tramos


def _punta_a_punta(completos: list[dict], ipc: dict[str, float]) -> dict | None:
    """Primer vs. ultimo mes cobrado completo: pesos, MEP, USD e IPC del periodo
    (IPC acumulado de los meses entre los dos cobros)."""
    if len(completos) < 2:
        return None
    a, b = completos[0], completos[-1]
    ipc_acum, m = 1.0, a["periodo"]
    while m < b["periodo"]:
        m = _mes_menos(m, -1)
        if m not in ipc:
            ipc_acum = None
            break
        ipc_acum *= 1 + ipc[m] / 100
    return {"desde": a["periodo"], "hasta": b["periodo"],
            "pesos_pct": (b["monto"] / a["monto"] - 1) * 100,
            "mep_pct": ((b["mep_implicito"] / a["mep_implicito"] - 1) * 100
                        if a["mep_implicito"] and b["mep_implicito"] else None),
            "usd_pct": (b["alquiler_usd"] / a["alquiler_usd"] - 1) * 100,
            "ipc_pct": (ipc_acum - 1) * 100 if ipc_acum is not None else None}


def rentabilidad_inmuebles(con, hoy: date | None = None) -> list[dict]:
    ids = [r[0] for r in con.execute("SELECT id FROM propiedades WHERE tipo = 'activo_fisico' ORDER BY id;")]
    return [rentabilidad_propiedad(con, i, hoy) for i in ids]


if __name__ == "__main__":
    import argparse
    import sqlite3
    from pathlib import Path
    ap = argparse.ArgumentParser(description="Rentabilidad real en USD de las propiedades (solo lectura)")
    ap.add_argument("--db", type=Path, default=configuracion.ruta_db())
    con = sqlite3.connect(f"file:{ap.parse_args().db.as_posix()}?mode=ro", uri=True)
    for r in rentabilidad_inmuebles(con):
        t, u = r["tasacion"], r["ultimos_12m"]
        print(f"\n=== {r['alias']} ({r['pct_propiedad']:.0f}%) -- tasacion {t and t['valor_usd']:,} "
              f"(mi parte {t and t['valor_mi_parte_usd']:,.0f}), costo {r['costo_usd']} ({r['costo_fuente']})")
        print(f"{'periodo':<9}{'ARS':>11}{'USD':>8}{'current %':>11}{'on cost %':>11}{'Zonaprop Cba':>14}")
        for m in r["meses"]:
            cy = m["current_yield_pct"]
            yc = m["yield_on_cost_pct"]
            print(f"{m['periodo']:<9}{m['monto']:>11,.0f}{m['alquiler_usd']:>8.2f}"
                  f"{cy if cy is None else f'{cy:.2f}':>11}{yc if yc is None else f'{yc:.2f}':>11}"
                  f"{m['indice_venta_cordoba'] or '-':>14}{'  PARCIAL' if m['cobro_parcial'] else ''}")
        if u:
            print(f"Ultimos 12m {u['desde']}..{u['hasta']} ({u['meses_cobrados']} meses"
                  f"{', anualizado' if u['anualizado'] else ''}): alquiler {u['alquiler_usd']:.2f}, gastos "
                  f"{u['gastos_usd']:.2f} -> bruta {u['bruta']} | neta parcial (sin impuestos) "
                  f"{ {k: v for k, v in u['neta_parcial'].items() if k != 'aclaracion'} }")
        aj = r["ajustes"]
        print(f"Contrato: {aj['contrato']} (alineacion confirmada: {aj['alineacion_confirmada']})")
        for a in aj["ajustes"]:
            f = lambda x: '-' if x is None else f"{x:.2f}"
            print(f"  ajuste {a['periodo']}: aplicado {a['aplicado_pct']:.2f}% | IPC 3m fin -1: "
                  f"{f(a['ipc_3m_termina_1_mes_antes_pct'])} | fin -2: {f(a['ipc_3m_termina_2_meses_antes_pct'])}"
                  f"{' | MARCAR ' + f(a['diferencia_pp']) + ' pp' if a['marcar'] else ''}")
        for tr in aj["tramos"]:
            print(f"  tramo {tr['desde']}..{tr['hasta']}: USD {tr['usd_inicio']:.2f} -> {tr['usd_fin']:.2f} "
                  f"({tr['variacion_usd_pct']:+.1f}%), MEP {tr['variacion_mep_pct'] and round(tr['variacion_mep_pct'], 1)}%")
        if aj["punta_a_punta"]:
            p = aj["punta_a_punta"]
            print(f"  punta a punta {p['desde']}..{p['hasta']}: pesos {p['pesos_pct']:+.1f}%, IPC "
                  f"{p['ipc_pct'] and round(p['ipc_pct'], 1)}%, MEP {p['mep_pct'] and round(p['mep_pct'], 1)}%, "
                  f"USD {p['usd_pct']:+.1f}%")
        cv = r["contrato_vigente"]
        if cv:
            print(f"Contrato vigente {cv['monto']:,.0f} {cv['moneda']} / MEP {cv['mep']} ({cv['mep_fecha']}) = USD "
                  f"{cv['usd_mes']:.2f}/mes -> current {cv['current_yield_pct']:.2f}%, on cost "
                  f"{cv['yield_on_cost_pct']:.2f}%")
        print(f"Zonaprop Cordoba: rentabilidad {r['zonaprop_cordoba']}")
