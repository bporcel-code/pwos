"""Ticket de ETF, Fase 4 (v2.77): exposicion consolidada del bloque de acciones.

Abre cada ETF por dentro (composicion_etf, que llena cargar_composicion_etf.py) y lo suma a las acciones
sueltas, para ver el bloque como un todo:
  - peso por pais (sobre todo el % en EE.UU.) y por sector (sobre todo la salud total, con el detalle por via);
  - las 10 mayores empresas sumando todas las vias (Lilly en ACWI + VIG + XLV);
  - alertas: un sector por encima del tope de parametros_rv (tope_sector_rv_pct, 25 % en el marco) y las 3
    mayores de un fondo por encima de su maximo (XLV > 40 %).

Componentes: la cartera actual (valor en USD de tenencias_rv) y/o un plan (pesos en % x monto). Pais y sector se
normalizan por el total de cada componente (las filas de un fondo pueden sumar 99,8 %); las tenencias no (son % del
fondo). Lo que no tiene composicion cargada va al cajon «Sin desglose». Solo informativo: no decide nada.
"""
from __future__ import annotations

from datetime import date

import configuracion
from parametros_rv import leer_parametros

SIN_DESGLOSE = "Sin desglose"
# Cajones que no son acciones: no cuentan para el tope de sector.
NO_SECTOR_DE_ACCIONES = {"Caja y derivados", "Otros", "Sin clasificar", "Oro", "Bonos del Tesoro EE.UU.", "Cripto",
                         "Materias primas", SIN_DESGLOSE}
SALUD = "Salud"
EEUU = "Estados Unidos"
TOP3_MAXIMO_PCT = {"XLV": 40.0}   # alerta: las 3 mayores del fondo por encima de este %
DIAS_COMPOSICION_VIEJA = 60       # Vanguard publica mensual con ~5 semanas de atraso
N_TOP = 10


def _r(x: float | None, n: int = 2) -> float | None:
    return None if x is None else round(x, n)


def leer_composicion(con, ticker: str) -> dict | None:
    cab = con.execute(
        "SELECT ticker, fecha_dato, fuente, cobertura, n_tenencias, peso_tenencias_pct, nota "
        "FROM composicion_etf_cabecera WHERE ticker = ?;", (ticker,)).fetchone()
    if cab is None:
        return None
    filas = con.execute(
        "SELECT tipo, clave, nombre, peso_pct FROM composicion_etf WHERE ticker = ? ORDER BY peso_pct DESC, clave;",
        (ticker,)).fetchall()
    out = dict(zip(("ticker", "fecha_dato", "fuente", "cobertura", "n_tenencias", "peso_tenencias_pct", "nota"), cab))
    out["tenencias"] = [(c, n, p) for t, c, n, p in filas if t == "tenencia"]
    out["sectores"] = [(c, p) for t, c, _, p in filas if t == "sector"]
    out["paises"] = [(c, p) for t, c, _, p in filas if t == "pais"]
    return out


def _normalizado(filas: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Fracciones que suman 1 (los pesos negativos de derivados se dejan, pero no pueden dejar el total en 0)."""
    total = sum(p for _, p in filas)
    if total <= 0:
        return []
    return [(c, p / total) for c, p in filas]


def _pct(filas: list[tuple[str, float]], clave: str) -> float:
    return sum(f for c, f in _normalizado(filas) if c == clave) * 100


def top3_pct(comp: dict) -> float:
    return sum(p for _, _, p in comp["tenencias"][:3])


def resumen_composicion(comp: dict, hoy: date | None = None) -> dict:
    """Ficha de un fondo (o accion): 10 mayores, reparto por pais y sector, % EE.UU., salud y top 3."""
    hoy = hoy or configuracion.hoy()
    dias = (hoy - date.fromisoformat(comp["fecha_dato"])).days
    t3 = top3_pct(comp)
    maximo = TOP3_MAXIMO_PCT.get(comp["ticker"])
    return {
        "ticker": comp["ticker"], "fecha_dato": comp["fecha_dato"], "dias": dias,
        "vieja": dias > DIAS_COMPOSICION_VIEJA, "fuente": comp["fuente"], "cobertura": comp["cobertura"],
        "n_tenencias": comp["n_tenencias"], "nota": comp["nota"],
        "top10": [{"clave": c, "nombre": n, "pct": _r(p)} for c, n, p in comp["tenencias"][:N_TOP]],
        "top10_pct": _r(sum(p for _, _, p in comp["tenencias"][:N_TOP])),
        "top3_pct": _r(t3), "top3_maximo_pct": maximo, "supera_top3": maximo is not None and t3 > maximo,
        "pct_eeuu": _r(_pct(comp["paises"], EEUU)), "pct_salud": _r(_pct(comp["sectores"], SALUD)),
        "paises": [{"pais": c, "pct": _r(p)} for c, p in comp["paises"]],
        "sectores": [{"sector": c, "pct": _r(p)} for c, p in comp["sectores"]],
    }


def componentes(cartera: dict[str, float] | None, plan: dict[str, float] | None,
                monto_plan_usd: float | None) -> dict[str, dict]:
    """{ticker: {"usd", "origen"}}. `plan` en % (suma 100). ValueError con mensaje para el usuario."""
    out: dict[str, dict] = {}
    for t, usd in (cartera or {}).items():
        if usd and usd > 0:
            out[t] = {"usd": float(usd), "origen": {"cartera"}}
    if plan:
        if any(p < 0 for p in plan.values()):
            raise ValueError("Los pesos del plan no pueden ser negativos.")
        total = sum(plan.values())
        if abs(total - 100) > 0.5:
            raise ValueError(f"Los pesos del plan suman {total:g} %: tienen que sumar 100 %.")
        if monto_plan_usd is None:
            if out:
                raise ValueError("Para sumar el plan a la cartera hace falta el monto del plan en USD.")
            monto_plan_usd = 100.0   # solo el plan: el monto no cambia los porcentajes
        if monto_plan_usd <= 0:
            raise ValueError("El monto del plan tiene que ser mayor que 0.")
        for t, p in plan.items():
            if p <= 0:
                continue
            c = out.setdefault(t, {"usd": 0.0, "origen": set()})
            c["usd"] += monto_plan_usd * p / 100
            c["origen"].add("plan")
    if not out:
        raise ValueError("No hay componentes: la cartera no tiene acciones valuadas y no se indicó un plan.")
    return out


def exposicion(con, cartera: dict[str, float] | None = None, plan: dict[str, float] | None = None,
               monto_plan_usd: float | None = None, hoy: date | None = None) -> dict:
    hoy = hoy or configuracion.hoy()
    tope_sector = leer_parametros(con)["tope_sector_rv_pct"]
    comps = componentes(cartera, plan, monto_plan_usd)
    total = sum(c["usd"] for c in comps.values())

    paises: dict[str, float] = {}
    sectores: dict[str, float] = {}
    salud_via: dict[str, float] = {}
    empresas: dict[str, dict] = {}
    filas_comp, avisos, alertas = [], [], []

    for t, c in sorted(comps.items(), key=lambda kv: -kv[1]["usd"]):
        usd = c["usd"]
        comp = leer_composicion(con, t)
        fila = {"ticker": t, "origen": sorted(c["origen"]), "usd": _r(usd), "pct_bloque": _r(usd / total * 100)}
        if comp is None:
            fila["sin_desglose"] = True
            paises[SIN_DESGLOSE] = paises.get(SIN_DESGLOSE, 0.0) + usd
            sectores[SIN_DESGLOSE] = sectores.get(SIN_DESGLOSE, 0.0) + usd
            avisos.append(f"{t}: sin composición cargada; su {fila['pct_bloque']:.1f} % va a «{SIN_DESGLOSE}».")
            filas_comp.append(fila)
            continue
        res = resumen_composicion(comp, hoy)
        fila.update({k: res[k] for k in ("fecha_dato", "dias", "vieja", "fuente", "cobertura", "n_tenencias",
                                          "top3_pct", "top3_maximo_pct", "supera_top3", "pct_eeuu", "pct_salud")},
                    sin_desglose=False)
        filas_comp.append(fila)
        reparto_pais = _normalizado(comp["paises"]) or [(SIN_DESGLOSE, 1.0)]
        reparto_sector = _normalizado(comp["sectores"]) or [(SIN_DESGLOSE, 1.0)]
        for p, f in reparto_pais:
            paises[p] = paises.get(p, 0.0) + usd * f
        for s, f in reparto_sector:
            sectores[s] = sectores.get(s, 0.0) + usd * f
            if s == SALUD:
                salud_via[t] = salud_via.get(t, 0.0) + usd * f
        for clave, nombre, peso in comp["tenencias"]:
            e = empresas.setdefault(clave, {"clave": clave, "nombre": nombre, "usd": 0.0, "vias": {}})
            e["nombre"] = e["nombre"] or nombre
            e["usd"] += usd * peso / 100
            e["vias"][t] = e["vias"].get(t, 0.0) + usd * peso / 100
        if comp["cobertura"] == "parcial":
            avisos.append(f"{t}: composición parcial ({comp['fuente']}); el top 10 de empresas puede quedarse corto.")
        if res["vieja"]:
            avisos.append(f"{t}: composición del {comp['fecha_dato']} ({res['dias']} días).")
        if res["supera_top3"]:
            alertas.append({"tipo": "top3_fondo", "ticker": t, "valor_pct": res["top3_pct"],
                            "tope_pct": res["top3_maximo_pct"],
                            "mensaje": f"Las 3 mayores de {t} suman {res['top3_pct']:.1f} % del fondo "
                                       f"(máximo {res['top3_maximo_pct']:g} %)."})

    lista_sectores = []
    for s, usd in sorted(sectores.items(), key=lambda kv: -kv[1]):
        pct = usd / total * 100
        es_acciones = s not in NO_SECTOR_DE_ACCIONES
        supera = es_acciones and pct > tope_sector
        lista_sectores.append({"sector": s, "usd": _r(usd), "pct": _r(pct), "es_acciones": es_acciones,
                               "supera_tope": supera})
        if supera:
            alertas.insert(0, {"tipo": "tope_sector", "sector": s, "valor_pct": _r(pct), "tope_pct": tope_sector,
                               "mensaje": f"{s} pesa {pct:.1f} % del bloque (tope {tope_sector:g} %)."})

    salud_usd = sectores.get(SALUD, 0.0)
    top = sorted(empresas.values(), key=lambda e: -e["usd"])[:N_TOP]
    return {
        "fecha_calculo": hoy.isoformat(),
        "total_usd": _r(total),
        "componentes": filas_comp,
        "pct_eeuu": _r(paises.get(EEUU, 0.0) / total * 100),
        "paises": [{"pais": p, "usd": _r(u), "pct": _r(u / total * 100)}
                   for p, u in sorted(paises.items(), key=lambda kv: -kv[1])],
        "sectores": lista_sectores,
        "salud": {"usd": _r(salud_usd), "pct": _r(salud_usd / total * 100),
                  "supera_tope": salud_usd / total * 100 > tope_sector,
                  "por_via": [{"ticker": t, "usd": _r(u), "pct_bloque": _r(u / total * 100)}
                              for t, u in sorted(salud_via.items(), key=lambda kv: -kv[1])]},
        "top_empresas": [{"clave": e["clave"], "nombre": e["nombre"], "usd": _r(e["usd"]),
                          "pct": _r(e["usd"] / total * 100),
                          "vias": [{"ticker": t, "pct_bloque": _r(u / total * 100)}
                                   for t, u in sorted(e["vias"].items(), key=lambda kv: -kv[1])]}
                         for e in top],
        "alertas": alertas,
        "avisos": avisos,
        "parametros": {"tope_sector_pct": tope_sector, "top3_maximo_pct": TOP3_MAXIMO_PCT,
                       "dias_composicion_vieja": DIAS_COMPOSICION_VIEJA,
                       "monto_plan_usd": monto_plan_usd if plan else None},
    }
