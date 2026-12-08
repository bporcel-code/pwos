"""
Sistema de alerta temprana de la deuda argentina con el metodo KLR (enfoque de
senales; Comite 004 punto 6, D-013; aprobado por el usuario el 05-12, D-023, que reemplaza la regla puente de D-013; v2.73).
Guia: vault, «04 - Aprendizajes/Alerta temprana con el método KLR».

Seis TESTIGOS, todos indicadores que ya estan en PWOS. La configuracion
(familia, umbral KLR, direccion, ruido/senal, si cuenta para el nivel, rezago
de publicacion) vive en la tabla `klr_testigos`, no aca: se recalibra ahi. Es
un dato APARTE del semaforo (indicadores_anotaciones): no lo reemplaza.

Reglas (decisiones del usuario del 05-12, D-023):
- Testigo prendido: valor >= umbral (direccion 'mayor_igual') o <= umbral
  ('menor_igual'), con el ultimo valor VIGENTE:
    * mensual / trimestral: atraso contado por PERIODO, hasta 3 meses (en
      diciembre valen septiembre, octubre y noviembre; en enero ya no
      septiembre);
    * diaria: hasta el maximo de dias sin dato del catalogo (el mismo del
      «dato vencido» de la tarjeta).
  Sin valor vigente = «sin dato»: ni prendido ni apagado.
- Transformacion (`klr_testigos.transformacion`): 'nivel' = el valor; 'cambio_3p'
  = valor del periodo - valor de 3 periodos antes (compras de personas desde la
  correccion del 05-12: la aceleracion, no el nivel). Si falta el periodo de 3
  antes, «sin dato» (no cuenta como prendido).
- El ITCRM (cronico) se muestra prendido pero NO cuenta para ningun nivel
  (`cuenta_para_nivel` = 0).
- Nivel base: 0 = ningun testigo que cuente prendido; 1 = uno; 2 = dos de una
  familia o uno de cada familia (con los que cuentan, cualquier par).
- Nivel 3 = Nivel 2 al cierre de DOS MESES CALENDARIO SEGUIDOS: hoy en Nivel 2
  y el ultimo dia guardado de cada uno de los dos meses anteriores tambien en
  Nivel 2. (Si hoy baja de 2, manda el nivel de hoy.)
- Nivel de cada dia en `klr_nivel_diario`: 'diario' lo escribe el refresco
  macro (solo HOY, nunca otro dia); 'reconstruido' es la historia desde 2008
  con los datos ya revisados y el rezago de publicacion de cada testigo
  (`reconstruir`); nunca pisa una fila diaria.
"""
from __future__ import annotations

import bisect
import json
from datetime import date, datetime, timedelta

import configuracion
import indicadores_macro as im

FAMILIAS = {"D": "dólares", "P": "precios"}
SIGNO = {"mayor_igual": "≥", "menor_igual": "≤"}
MESES_ATRASO = 3
DESDE_RECONSTRUCCION = date(2008, 1, 1)
NIVEL_TEXTO = {
    0: "ningún testigo prendido",
    1: "un testigo prendido",
    2: "dos testigos prendidos (de una familia o uno de cada una)",
    3: "Nivel 2 al cierre de dos meses seguidos",
}


# ------------------------------------------------------------ configuracion
def hay_tablas(con) -> bool:
    return con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
                       "AND name IN ('klr_testigos', 'klr_nivel_diario');").fetchone()[0] == 2


def testigos(con) -> list[dict]:
    """Los testigos activos de `klr_testigos`, en orden, con lo del catalogo que
    hace falta (nombre, frecuencia, maximo de dias sin dato efectivo)."""
    if not hay_tablas(con):
        return []
    cols = ["indicador_id", "familia", "umbral", "direccion", "transformacion", "ruido_senal", "cuenta_para_nivel",
            "rezago_dias", "nota", "nombre", "frecuencia", "max_dias_sin_dato"]
    filas = con.execute("""
        SELECT t.indicador_id, t.familia, t.umbral, t.direccion, t.transformacion, t.ruido_senal, t.cuenta_para_nivel,
               t.rezago_dias,
               t.nota, c.nombre, c.frecuencia, c.max_dias_sin_dato
        FROM klr_testigos t JOIN indicadores_catalogo c ON c.id = t.indicador_id
        WHERE t.activo = 1 ORDER BY t.orden;""").fetchall()
    out = []
    for f in filas:
        t = dict(zip(cols, f))
        t["max_dias"] = t["max_dias_sin_dato"] or im.MAX_DIAS_SIN_DATO[t["frecuencia"]]
        t["cuenta_para_nivel"] = bool(t["cuenta_para_nivel"])
        out.append(t)
    return out


# ------------------------------------------------------------ reglas
def prendido(valor: float | None, umbral: float, direccion: str) -> bool | None:
    if valor is None:
        return None
    return valor >= umbral if direccion == "mayor_igual" else valor <= umbral


def _meses(d: date) -> int:
    return d.year * 12 + d.month


def vigente(fecha: str, frecuencia: str, max_dias: int, d: date, rezago: int = 0) -> bool:
    """¿El dato de `fecha` vale el dia `d`? Mensual/trimestral: por periodo, hasta
    MESES_ATRASO meses. Diaria (y semanal): hasta `max_dias` (+ el rezago de
    publicacion, al reconstruir)."""
    f = date.fromisoformat(fecha[:10])
    if frecuencia in ("mensual", "trimestral", "anual"):
        return _meses(d) - _meses(f) <= MESES_ATRASO
    return (d - f).days <= max_dias + rezago


def _periodo(fecha: str, frecuencia: str) -> int:
    f = date.fromisoformat(fecha[:10])
    if frecuencia == "mensual":
        return f.year * 12 + f.month
    if frecuencia == "trimestral":
        return f.year * 4 + (f.month - 1) // 3
    raise ValueError(f"cambio_3p solo para series mensuales o trimestrales, no {frecuencia}")


def serie_testigo(t: dict, serie: list[tuple[str, float]]) -> list[tuple[str, float | None, float]]:
    """[(fecha, valor que se compara con el umbral, nivel)]. 'cambio_3p': valor del
    periodo - valor de 3 periodos antes; None si ese periodo no esta."""
    if t["transformacion"] == "nivel":
        return [(f, v, v) for f, v in serie]
    por_periodo = {_periodo(f, t["frecuencia"]): v for f, v in serie}
    out = []
    for f, v in serie:
        ant = por_periodo.get(_periodo(f, t["frecuencia"]) - 3)
        # 4 decimales (como upsert_serie): que un cambio de justo el umbral no quede afuera por el float.
        out.append((f, None if ant is None else round(v - ant, 4), v))
    return out


def disponible_desde(fecha: str, frecuencia: str, rezago: int) -> date:
    """Primer dia en que el dato se conocia (reconstruccion): fin del periodo +
    rezago de publicacion (diaria: la fecha del dato + rezago)."""
    f = date.fromisoformat(fecha[:10])
    fin = f if frecuencia in ("diaria", "semanal") else im.fin_periodo(f, frecuencia)
    return fin + timedelta(days=rezago)


def evaluar(t: dict, punto: tuple[str, float | None, float] | None, d: date, rezago: int = 0) -> dict:
    """Estado de un testigo el dia `d` con el ultimo punto conocido de su
    serie_testigo: (fecha, valor comparado con el umbral, nivel)."""
    base = {"indicador_id": t["indicador_id"], "nombre": t["nombre"], "familia": t["familia"],
            "familia_texto": FAMILIAS[t["familia"]], "marca": f"🔔{t['familia']}", "umbral": t["umbral"],
            "direccion": t["direccion"], "signo": SIGNO[t["direccion"]], "transformacion": t["transformacion"],
            "ruido_senal": t["ruido_senal"], "cuenta_para_nivel": t["cuenta_para_nivel"], "nota": t["nota"]}
    if punto is None:
        return {**base, "valor": None, "nivel": None, "fecha": None, "prendido": None, "motivo": "sin datos"}
    fecha, valor, niv = punto
    if not vigente(fecha, t["frecuencia"], t["max_dias"], d, rezago):
        regla = (f"más de {MESES_ATRASO} meses de atraso" if t["frecuencia"] in ("mensual", "trimestral", "anual")
                 else f"más de {t['max_dias']} días sin dato")
        return {**base, "valor": valor, "nivel": niv, "fecha": fecha, "prendido": None,
                "motivo": f"sin dato vigente ({regla})"}
    if valor is None:
        return {**base, "valor": None, "nivel": niv, "fecha": fecha, "prendido": None,
                "motivo": "sin dato (falta el período de 3 antes)"}
    return {**base, "valor": valor, "nivel": niv, "fecha": fecha,
            "prendido": prendido(valor, t["umbral"], t["direccion"]), "motivo": None}


def nivel_base(estados: list[dict]) -> int:
    cuentan = [e for e in estados if e["prendido"] and e["cuenta_para_nivel"]]
    por_familia = {f: sum(e["familia"] == f for e in cuentan) for f in FAMILIAS}
    if any(n >= 2 for n in por_familia.values()) or all(n >= 1 for n in por_familia.values()):
        return 2
    return 1 if cuentan else 0


def nivel(base: int, cierres: list[int | None]) -> int:
    """3 si hoy es Nivel 2 y los cierres de los dos meses anteriores tambien."""
    return 3 if base == 2 and len(cierres) == 2 and all(c == 2 for c in cierres) else base


def _meses_anteriores(d: date, n: int = 2) -> list[tuple[int, int]]:
    out, y, m = [], d.year, d.month
    for _ in range(n):
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        out.append((y, m))
    return out


# ------------------------------------------------------------ estado de hoy
def cierre_mes(con, anio: int, mes: int) -> dict | None:
    """El ultimo dia guardado del mes (si el refresco no corrio el ultimo dia,
    el anterior guardado de ese mes)."""
    f = con.execute("SELECT fecha, nivel_base, nivel, origen FROM klr_nivel_diario WHERE fecha LIKE ? "
                    "ORDER BY fecha DESC LIMIT 1;", (f"{anio:04d}-{mes:02d}-%",)).fetchone()
    return dict(zip(("fecha", "nivel_base", "nivel", "origen"), f)) if f else None


def estado(con, hoy: date | None = None) -> dict | None:
    """Nivel de hoy, al vuelo, con los testigos y los cierres de los dos meses
    anteriores. None si la base no tiene las tablas (anterior a la v2.73)."""
    ts = testigos(con)
    if not ts:            # base anterior a la v2.73 o sin testigos configurados (demo)
        return None
    hoy = hoy or configuracion.hoy()
    estados = []
    for t in ts:
        serie = serie_testigo(t, [p for p in im.leer_serie(con, t["indicador_id"]) if p[0][:10] <= hoy.isoformat()])
        estados.append(evaluar(t, serie[-1] if serie else None, hoy))
    base = nivel_base(estados)
    cierres = [cierre_mes(con, y, m) for y, m in _meses_anteriores(hoy)]
    n = nivel(base, [c["nivel_base"] if c else None for c in cierres])
    return {"fecha": hoy.isoformat(), "nivel": n, "nivel_base": base, "texto": NIVEL_TEXTO[n],
            "testigos": estados,
            "prendidos": [e["indicador_id"] for e in estados if e["prendido"]],
            "cuentan": [e["indicador_id"] for e in estados if e["prendido"] and e["cuenta_para_nivel"]],
            "sin_dato": [e["indicador_id"] for e in estados if e["prendido"] is None],
            "cierres": [{"mes": f"{y:04d}-{m:02d}", **(c or {"fecha": None, "nivel_base": None, "nivel": None,
                                                             "origen": None})}
                        for (y, m), c in zip(_meses_anteriores(hoy), cierres)]}


def marcas(est: dict | None) -> dict[str, dict]:
    """{indicador_id: estado del testigo} para la tarjeta (marca 🔔 y detalle)."""
    return {e["indicador_id"]: e for e in (est or {}).get("testigos", [])}


def _json_testigos(estados: list[dict]) -> str:
    return json.dumps([{"id": e["indicador_id"], "valor": None if e["valor"] is None else round(e["valor"], 4),
                        **({"nivel": None if e["nivel"] is None else round(e["nivel"], 4)}
                           if e["transformacion"] != "nivel" else {}),
                        "fecha": e["fecha"], "prendido": e["prendido"]} for e in estados],
                      ensure_ascii=False, separators=(",", ":"))


def guardar_dia(con, hoy: date | None = None) -> str:
    """Fila 'diario' de HOY (la del refresco macro). Sin transaccion propia.
    Si ya esta y cambio, se actualiza (ultima corrida del dia); nunca toca
    otro dia."""
    if not hay_tablas(con):
        return "klr_nivel_diario: la base no tiene las tablas de la v2.73, no se guarda"
    est = estado(con, hoy)
    if est is None:
        return "klr_nivel_diario: sin testigos configurados, no se guarda"
    fila = (est["nivel_base"], est["nivel"], _json_testigos(est["testigos"]))
    previa = con.execute("SELECT nivel_base, nivel, testigos_json, origen FROM klr_nivel_diario WHERE fecha = ?;",
                         (est["fecha"],)).fetchone()
    if previa is None:
        con.execute("INSERT INTO klr_nivel_diario (fecha, nivel_base, nivel, testigos_json, origen) "
                    "VALUES (?, ?, ?, ?, 'diario');", (est["fecha"], *fila))
        accion = "nueva"
    elif tuple(previa[:3]) != fila or previa[3] != "diario":
        con.execute("UPDATE klr_nivel_diario SET nivel_base = ?, nivel = ?, testigos_json = ?, origen = 'diario', "
                    "actualizado_en = ? WHERE fecha = ?;", (*fila, datetime.now().isoformat(timespec="seconds"),
                                                           est["fecha"]))
        accion = "actualizada"
    else:
        accion = "sin cambio"
    prendidos = ", ".join(est["prendidos"]) or "ninguno"
    return f"klr_nivel_diario {est['fecha']}: Nivel {est['nivel']} ({accion}); prendidos: {prendidos}"


def historia_mensual(con, meses: int = 24) -> list[dict]:
    """Cierre de cada mes (ultimo dia guardado), del mas viejo al mas nuevo."""
    if not hay_tablas(con):
        return []
    filas = con.execute("""
        SELECT k.fecha, k.nivel_base, k.nivel, k.origen FROM klr_nivel_diario k
        JOIN (SELECT MAX(fecha) AS f FROM klr_nivel_diario GROUP BY substr(fecha, 1, 7)) u ON u.f = k.fecha
        ORDER BY k.fecha DESC LIMIT ?;""", (meses,)).fetchall()
    return [{"mes": f[:7], "fecha": f, "nivel_base": b, "nivel": n, "origen": o} for f, b, n, o in reversed(filas)]


# ------------------------------------------------------------ reconstruccion
def reconstruir(con, desde: date = DESDE_RECONSTRUCCION, hasta: date | None = None, rehacer: bool = False) -> dict:
    """Historia del nivel dia por dia: cada testigo con el ultimo dato que se
    conocia ese dia (fin del periodo + `rezago_dias`), con las series de hoy
    (ya revisadas). Inserta solo los dias que faltan; `rehacer` borra antes
    las filas 'reconstruido' del rango (nunca las 'diario'). Sin transaccion
    propia. `hasta` por defecto = ayer."""
    hasta = hasta or (configuracion.hoy() - timedelta(days=1))
    ts = testigos(con)
    datos = {}
    for t in ts:
        pts = sorted((disponible_desde(f, t["frecuencia"], t["rezago_dias"]), f, v, niv)
                     for f, v, niv in serie_testigo(t, im.leer_serie(con, t["indicador_id"])))
        datos[t["indicador_id"]] = ([p[0] for p in pts], pts)
    borradas = 0
    if rehacer:
        borradas = con.execute("DELETE FROM klr_nivel_diario WHERE origen = 'reconstruido' AND fecha BETWEEN ? AND ?;",
                               (desde.isoformat(), hasta.isoformat())).rowcount
    existentes = {f: (b, o) for f, b, o in con.execute(
        "SELECT fecha, nivel_base, origen FROM klr_nivel_diario WHERE fecha BETWEEN ? AND ?;",
        ((desde - timedelta(days=70)).isoformat(), hasta.isoformat()))}
    ult_mes: dict[tuple[int, int], int] = {}   # nivel base del ultimo dia visto de cada mes (los dias van en orden)
    por_nivel = {0: 0, 1: 0, 2: 0, 3: 0}
    d = desde - timedelta(days=62)        # dos meses antes, para los cierres de los primeros dias
    filas = []
    while d <= hasta:
        iso = d.isoformat()
        if iso in existentes:
            base = existentes[iso][0]
        else:
            estados = []
            for t in ts:
                fechas, pts = datos[t["indicador_id"]]
                k = bisect.bisect_right(fechas, d)
                estados.append(evaluar(t, pts[k - 1][1:] if k else None, d, t["rezago_dias"]))
            base = nivel_base(estados)
            if d >= desde:
                n = nivel(base, [ult_mes.get(ym) for ym in _meses_anteriores(d)])
                filas.append((iso, base, n, _json_testigos(estados)))
                por_nivel[n] += 1
        ult_mes[(d.year, d.month)] = base
        d += timedelta(days=1)
    con.executemany("INSERT INTO klr_nivel_diario (fecha, nivel_base, nivel, testigos_json, origen) "
                    "VALUES (?, ?, ?, ?, 'reconstruido');", filas)
    return {"nuevas": len(filas), "borradas": borradas, "por_nivel": por_nivel, "desde": desde.isoformat(),
            "hasta": hasta.isoformat()}
