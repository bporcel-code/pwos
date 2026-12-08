"""
PWOS -- alternativas de liquidez en dolares sin riesgo de precio (v2.67, ticket
«Alternativas de liquidez en dolares»): caucion en dolares por broker, fondos
money market en dolares y plazo fijo en dolares, en un formato comparable
(TNA bruta, costo, TNA neta, plazo de salida, riesgo de precio).

Fuentes (publicas; fecha y fuente de cada dato en `liquidez_usd_tasas`):
  - caucion: Rava, `mercado.rava.com/api/prices/historico/ind/CAUCION USD {N}D`
    (el mismo endpoint no documentado que PWOS ya usa para bonos y MERVAL;
    TNA del ULTIMO OPERADO del dia: un dia sin operaciones no tiene dato).
  - money market: argentinadatos `fci/mercadoDinero/{ultimo,penultimo}`
    (cuotaparte y patrimonio en USD) y el supermercado de fondos de PPI
    (`rend_mes_pct`: rendimiento del ultimo mes que publica PPI, sin anualizar).
    Solo los fondos de `fci_fichas` (mapa explicito de nombres, ADR-013). La
    historia por fecha de argentinadatos viene incompleta: los rendimientos a
    7 y 30 dias salen de la historia que guarda PWOS desde la primera carga.
  - plazo fijo: BCRA var. 1194 (promedio del sistema, personas humanas) y la
    tasa de cada banco cargada a mano (origen 'manual', con su fecha).

Costos de la caucion: `aranceles_broker` categoria 'caucion_colocadora' (arancel
del broker y derecho de mercado de BYMA, como TNA equivalente). Si el broker
tiene una fila 'acordado' observada en un boleto/export, el arancel esta
confirmado; si no, se usa el 'general' publicado y sale «arancel a confirmar».

Sin dato = None y se dice (`estado: 'sin_dato'` y el motivo): nunca se estima.

CLI (lo corre n8n via POST /api/refrescar-liquidez-usd; a mano para ensayar):
    python liquidez_usd.py --db COPIA.db                       # todo
    python liquidez_usd.py --db COPIA.db --partes plazo_fijo   # solo una parte
    python liquidez_usd.py --db COPIA.db --mostrar             # solo imprime alternativas()
"""
import argparse
import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import requests

PARTES = ("caucion", "money_market", "plazo_fijo")
PLAZOS_CAUCION = (1, 7, 30)
ESPECIE_CAUCION = "CAUCION USD {}D"
RAVA_DIAS = 15
ARGENTINADATOS = "https://api.argentinadatos.com/v1/finanzas/fci/mercadoDinero/{}"
PPI_SUPERMERCADO = "https://www.portfoliopersonal.com/Cotizaciones/SupermercadoFCI"
BCRA_PF_USD = 1194
BCRA_DIAS = 30
IVA = 0.21
TIMEOUT_SEG = 30
UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")}

# Antiguedad maxima (dias corridos) antes de avisar «dato viejo». Caucion y money market se refrescan a
# diario (un fin de semana largo son 4 dias); plazo fijo, semanal.
MAX_DIAS_DATO = {"caucion": 5, "money_market": 5, "plazo_fijo": 10}
# Ventanas de los rendimientos del money market: (dias objetivo, tolerancia hacia atras por feriados).
VENTANAS_MM = {"1d": (1, 5), "7d": (7, 4), "30d": (30, 5)}

BANCO_PROMEDIO = "PROMEDIO SISTEMA (BCRA 1194)"
CAMPOS_DATO = ("tna", "vcp", "patrimonio", "rend_mes_pct")


def _hoy() -> date:
    from configuracion import hoy
    return hoy()


def _fecha(s) -> date:
    return s if isinstance(s, date) else date.fromisoformat(str(s)[:10])


# ---------------------------------------------------------------- descargas (red)

def descargar_caucion(plazo: int, dias: int = RAVA_DIAS) -> list[tuple[str, float]]:
    """[(fecha, tna %)] de Rava para la caucion en dolares a `plazo` dias."""
    from rava_client import BASE_URL, HEADERS
    especie = ESPECIE_CAUCION.format(plazo)
    r = requests.get(f"{BASE_URL}/api/prices/historico/ind/{especie}", params={"dias": dias}, headers=HEADERS,
                     timeout=TIMEOUT_SEG)
    if r.status_code == 429:
        raise RuntimeError(f"Rava limito los pedidos (HTTP 429) en {especie}")
    r.raise_for_status()
    datos = r.json().get("datos") or []
    return [(d["fecha"][:10], float(d["precio"])) for d in datos if d.get("precio") is not None]


def descargar_money_market() -> list[dict]:
    """Filas `ultimo` y `penultimo` de argentinadatos (todos los fondos de mercado de dinero)."""
    filas = []
    for cual in ("ultimo", "penultimo"):
        r = requests.get(ARGENTINADATOS.format(cual), headers=UA, timeout=TIMEOUT_SEG)
        r.raise_for_status()
        filas += r.json()
    return filas


def descargar_ppi() -> dict[str, dict]:
    """{nombre en PPI: fila} del supermercado de fondos de PPI (JSON embebido en la pagina publica)."""
    r = requests.get(PPI_SUPERMERCADO, headers=UA, timeout=TIMEOUT_SEG)
    r.raise_for_status()
    return fondos_ppi(r.text)


def fondos_ppi(html: str) -> dict[str, dict]:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise RuntimeError("la pagina del supermercado de PPI no trae __NEXT_DATA__ (¿cambio el sitio?)")
    fondos = {}

    def buscar(nodo):
        if isinstance(nodo, dict):
            if "withdrawalPeriod" in nodo and "performanceLastMonth" in nodo and "name" in nodo:
                fondos[nodo["name"]] = nodo
                return
            for v in nodo.values():
                buscar(v)
        elif isinstance(nodo, list):
            for v in nodo:
                buscar(v)

    buscar(json.loads(m.group(1)))
    if not fondos:
        raise RuntimeError("el supermercado de PPI no trae fondos (¿cambio el formato?)")
    return fondos


def descargar_pf_bcra(desde: date) -> list[tuple[str, float]]:
    from cargar_indicadores_macro import bcra_serie
    return sorted(bcra_serie(BCRA_PF_USD, desde.isoformat()))


# ---------------------------------------------------------------- escritura

def guardar(con, fila: dict) -> str:
    """Upsert por (tipo, instrumento, plazo, fecha, fuente). Un campo None nunca
    pisa un valor. Devuelve 'nueva', 'actualizada' o 'igual'. Sin commit."""
    plazo = fila.get("plazo_dias")
    previa = con.execute(
        "SELECT id, tna, vcp, patrimonio, rend_mes_pct FROM liquidez_usd_tasas WHERE tipo = ? AND instrumento = ? "
        "AND COALESCE(plazo_dias, -1) = COALESCE(?, -1) AND fecha = ? AND fuente = ?;",
        (fila["tipo"], fila["instrumento"], plazo, fila["fecha"], fila["fuente"])).fetchone()
    if previa is None:
        cols = ["fecha", "tipo", "instrumento", "plazo_dias", *CAMPOS_DATO, "fuente", "origen", "notas"]
        con.execute(f"INSERT INTO liquidez_usd_tasas ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))});",
                    [fila.get(c) for c in cols])
        return "nueva"
    cambios = {c: fila[c] for c, v in zip(CAMPOS_DATO, previa[1:]) if fila.get(c) is not None and fila[c] != v}
    if not cambios:
        return "igual"
    sets = ", ".join(f"{c} = ?" for c in cambios)
    con.execute(f"UPDATE liquidez_usd_tasas SET {sets}, cargado_en = CURRENT_TIMESTAMP WHERE id = ?;",
                [*cambios.values(), previa[0]])
    return "actualizada"


def _contar(resultados: list[str]) -> dict:
    return {k: resultados.count(k) for k in ("nueva", "actualizada", "igual")}


def refrescar_caucion(con, descargar=descargar_caucion) -> dict:
    res = []
    for plazo in PLAZOS_CAUCION:
        for fecha, tna in descargar(plazo):
            res.append(guardar(con, dict(fecha=fecha, tipo="caucion", instrumento=ESPECIE_CAUCION.format(plazo),
                                         plazo_dias=plazo, tna=tna, fuente="rava", origen="automatico")))
    if not res:
        raise RuntimeError("Rava no devolvio ninguna caucion en dolares")
    return _contar(res)


def refrescar_money_market(con, descargar_ad=descargar_money_market, descargar_pp=descargar_ppi, hoy=None) -> dict:
    """Cuotaparte/patrimonio (argentinadatos) y rendimiento del mes (PPI) de los
    fondos de `fci_fichas`. Un fondo de la ficha que no aparece en una fuente es
    un error (¿cambio el nombre?): se informa y no se adivina otro."""
    hoy = hoy or _hoy()
    fichas = con.execute("SELECT nombre_argentinadatos, nombre_ppi, plazo_rescate_dias FROM fci_fichas;").fetchall()
    if not fichas:
        raise RuntimeError("fci_fichas esta vacia: no hay fondos para seguir")
    res, errores = [], []
    ad = descargar_ad()
    por_nombre = {}
    for f in ad:
        por_nombre.setdefault(f["fondo"], []).append(f)
    for nombre_ad, nombre_ppi, plazo in fichas:
        filas = por_nombre.get(nombre_ad)
        if not filas:
            errores.append(f"argentinadatos no trae '{nombre_ad}'")
            continue
        for f in filas:
            if not f.get("vcp"):
                continue
            res.append(guardar(con, dict(fecha=f["fecha"][:10], tipo="money_market", instrumento=nombre_ad,
                                         plazo_dias=None, vcp=float(f["vcp"]),
                                         patrimonio=float(f["patrimonio"]) if f.get("patrimonio") is not None else None,
                                         fuente="argentinadatos", origen="automatico")))
    if any(n for _, n, _ in fichas):
        ppi = descargar_pp()
        for nombre_ad, nombre_ppi, plazo in fichas:
            if not nombre_ppi:
                continue
            p = ppi.get(nombre_ppi)
            if p is None:
                errores.append(f"el supermercado de PPI no trae '{nombre_ppi}'")
                continue
            if p.get("performanceLastMonth") is None:
                continue
            res.append(guardar(con, dict(fecha=hoy.isoformat(), tipo="money_market", instrumento=nombre_ad,
                                         plazo_dias=None, rend_mes_pct=float(p["performanceLastMonth"]),
                                         fuente="ppi", origen="automatico",
                                         notas="fecha = dia de la consulta (PPI no publica la fecha del dato)")))
    resumen = _contar(res)
    if errores:
        resumen["errores"] = errores
    return resumen


def refrescar_plazo_fijo(con, descargar=descargar_pf_bcra, hoy=None) -> dict:
    hoy = hoy or _hoy()
    res = [guardar(con, dict(fecha=fecha, tipo="plazo_fijo", instrumento=BANCO_PROMEDIO, plazo_dias=None, tna=float(v),
                             fuente="bcra", origen="automatico"))
           for fecha, v in descargar(hoy - timedelta(days=BCRA_DIAS))]
    if not res:
        raise RuntimeError(f"el BCRA no devolvio datos de la variable {BCRA_PF_USD} en los ultimos {BCRA_DIAS} dias")
    return _contar(res)


def refrescar(con, partes=PARTES, funciones=None) -> dict:
    """Corre cada parte por separado (una fuente caida no frena a las otras).
    `ok` es False si alguna parte fallo o informo errores. Sin commit.
    `funciones` ({parte: f(con)}) es para los tests."""
    funciones = funciones or {"caucion": refrescar_caucion, "money_market": refrescar_money_market,
                              "plazo_fijo": refrescar_plazo_fijo}
    out = {"ok": True, "partes": {}}
    for parte in partes:
        if parte not in funciones:
            raise ValueError(f"parte desconocida '{parte}' (validas: {', '.join(PARTES)})")
        con.execute("SAVEPOINT parte;")
        try:
            out["partes"][parte] = funciones[parte](con)
            con.execute("RELEASE parte;")
        except Exception as e:
            con.execute("ROLLBACK TO parte;")
            con.execute("RELEASE parte;")
            out["partes"][parte] = {"error": f"{type(e).__name__}: {e}"}
        if "error" in out["partes"][parte] or out["partes"][parte].get("errores"):
            out["ok"] = False
    return out


def cargar_pf_manual(con, banco: str, tna: float, fecha: str, plazo_dias: int = 30, notas: str | None = None,
                     hoy=None) -> dict:
    """Tasa de plazo fijo en dolares de un banco, cargada a mano desde el
    homebanking (origen 'manual'). Re-cargar el mismo banco/plazo/fecha
    corrige la tasa. Sin commit."""
    hoy = hoy or _hoy()
    banco = (banco or "").strip().upper()
    if not banco:
        raise ValueError("falta el banco")
    if banco == BANCO_PROMEDIO:
        raise ValueError("ese nombre es el del promedio del BCRA")
    if not 0 <= tna <= 20:
        raise ValueError("la TNA va en % anual (p. ej. 1.5) y entre 0 y 20")
    if not 1 <= plazo_dias <= 400:
        raise ValueError("el plazo va en dias, entre 1 y 400")
    try:
        f = date.fromisoformat(fecha)
    except (TypeError, ValueError):
        raise ValueError("la fecha va como AAAA-MM-DD")
    if f > hoy:
        raise ValueError("la fecha no puede ser futura")
    fila = dict(fecha=f.isoformat(), tipo="plazo_fijo", instrumento=banco, plazo_dias=plazo_dias, tna=float(tna),
                fuente="manual", origen="manual", notas=notas)
    return {"resultado": guardar(con, fila), "fila": fila}


# ---------------------------------------------------------------- lectura y comparacion

def _ultimo(con, tipo, instrumento, fuente, campo, plazo=...):
    sql = (f"SELECT fecha, {campo} FROM liquidez_usd_tasas WHERE tipo = ? AND instrumento = ? AND fuente = ? "
           f"AND {campo} IS NOT NULL")
    args = [tipo, instrumento, fuente]
    if plazo is not ...:
        sql += " AND COALESCE(plazo_dias, -1) = COALESCE(?, -1)"
        args.append(plazo)
    return con.execute(sql + " ORDER BY fecha DESC LIMIT 1;", args).fetchone()


def _avisar_viejo(tipo, fecha_dato, hoy) -> list[str]:
    edad = (hoy - _fecha(fecha_dato)).days
    return [f"dato viejo: {edad} dias (del {fecha_dato})"] if edad > MAX_DIAS_DATO[tipo] else []


def _arancel(con, entidad, perfil, concepto, hoy):
    """Fila vigente de caucion colocadora en USD (o '*') para la fecha."""
    return con.execute(
        "SELECT tna, iva, fuente_tipo, fuente_archivo, notas, perfil FROM aranceles_broker WHERE entidad = ? AND perfil = ? "
        "AND concepto = ? AND categoria = 'caucion_colocadora' AND moneda IN ('USD', '*') AND vigente_desde <= ? "
        "AND (vigente_hasta IS NULL OR vigente_hasta >= ?) ORDER BY moneda = 'USD' DESC, vigente_desde DESC LIMIT 1;",
        (entidad, perfil, concepto, hoy.isoformat(), hoy.isoformat())).fetchone()


def _con_iva(tna, iva):
    return tna * (1 + IVA) if iva else tna


def _alternativa(tipo, instrumento, entidad, *, plazo_dias, bruta, costo, salida, fecha_dato, fuente, avisos,
                 detalle=None, motivo_sin_dato=None):
    sin_dato = bruta is None
    return {
        "tipo": tipo, "instrumento": instrumento, "entidad": entidad, "plazo_dias": plazo_dias,
        "tna_bruta": None if sin_dato else round(bruta, 4),
        "costo_tna": None if costo is None else round(costo, 4),
        "tna_neta": None if sin_dato or costo is None else round(bruta - costo, 4),
        "plazo_salida_dias": salida, "riesgo_precio": False,
        "fecha_dato": fecha_dato, "fuente": fuente,
        "estado": "sin_dato" if sin_dato else "ok",
        "motivo_sin_dato": motivo_sin_dato if sin_dato else None,
        "avisos": avisos, "detalle": detalle or {},
    }


def alternativas_caucion(con, hoy) -> list[dict]:
    brokers = [r[0] for r in con.execute(
        "SELECT DISTINCT entidad FROM aranceles_broker WHERE categoria = 'caucion_colocadora' AND concepto = 'comision' "
        "ORDER BY entidad;")]
    derecho = _arancel(con, "BYMA", "mercado", "derecho_mercado", hoy)
    out = []
    for plazo in PLAZOS_CAUCION:
        especie = ESPECIE_CAUCION.format(plazo)
        dato = _ultimo(con, "caucion", especie, "rava", "tna", plazo)
        for broker in brokers:
            acordado = _arancel(con, broker, "acordado", "comision", hoy)
            arancel = acordado or _arancel(con, broker, "general", "comision", hoy)
            avisos = []
            if arancel is None:
                costo, det = None, {"arancel": "sin tarifario vigente"}
                avisos.append("sin arancel vigente en aranceles_broker: tasa neta sin dato")
            else:
                confirmado = arancel[5] == "acordado" and arancel[2] in ("observado", "boleto")
                if not confirmado:
                    avisos.append("arancel a confirmar (tarifa publicada; sin boleto de caucion en dolares)")
                costo_arancel = _con_iva(arancel[0], arancel[1])
                costo_derecho = _con_iva(derecho[0], derecho[1]) if derecho else None
                if derecho is None:
                    avisos.append("sin derecho de mercado vigente de BYMA: tasa neta sin dato")
                costo = None if costo_derecho is None else costo_arancel + costo_derecho
                det = {"arancel_tna": arancel[0], "arancel_iva": bool(arancel[1]), "arancel_perfil": arancel[5],
                       "arancel_confirmado": confirmado, "arancel_fuente": arancel[3] or arancel[4],
                       "derecho_mercado_tna": derecho[0] if derecho else None,
                       "derecho_mercado_iva": bool(derecho[1]) if derecho else None}
            if dato:
                avisos += _avisar_viejo("caucion", dato[0], hoy)
                if costo is not None and dato[1] - costo < 0:
                    avisos.append("tasa neta negativa: el costo supera la tasa de mercado")
            out.append(_alternativa(
                "caucion", especie, broker, plazo_dias=plazo, bruta=dato[1] if dato else None, costo=costo,
                salida=plazo, fecha_dato=dato[0] if dato else None, fuente="Rava (ultimo operado) + aranceles_broker",
                avisos=avisos, detalle=det,
                motivo_sin_dato=None if dato else f"Rava no tiene operaciones de {especie} cargadas"))
    return out


def rendimientos_mm(con, instrumento) -> dict:
    """TNA simple (%) a 1, 7 y 30 dias desde la cuotaparte guardada. Cada ventana
    busca el ultimo dato a >= N dias del ultimo y como mucho N + tolerancia
    (feriados); si no hay, None (sin dato)."""
    serie = con.execute("SELECT fecha, vcp FROM liquidez_usd_tasas WHERE tipo = 'money_market' AND instrumento = ? "
                        "AND fuente = 'argentinadatos' AND vcp IS NOT NULL ORDER BY fecha;", (instrumento,)).fetchall()
    out = {"fecha": None, "vcp": None, **{k: None for k in VENTANAS_MM}, "desde": {}}
    if not serie:
        return out
    f1, v1 = _fecha(serie[-1][0]), serie[-1][1]
    out["fecha"], out["vcp"] = f1.isoformat(), v1
    for clave, (n, tol) in VENTANAS_MM.items():
        candidatos = [(f, v) for f, v in serie[:-1] if n <= (f1 - _fecha(f)).days <= n + tol]
        if candidatos:
            f0, v0 = candidatos[-1]
            dias = (f1 - _fecha(f0)).days
            out[clave] = (v1 / v0 - 1) * 365 / dias * 100
            out["desde"][clave] = f0
    return out


def alternativas_money_market(con, hoy) -> list[dict]:
    cols = [r[1] for r in con.execute("PRAGMA table_info(fci_fichas);")]
    out = []
    for ficha in (dict(zip(cols, r)) for r in con.execute("SELECT * FROM fci_fichas ORDER BY fondo;")):
        nombre = ficha["nombre_argentinadatos"]
        rend = rendimientos_mm(con, nombre)
        pat = _ultimo(con, "money_market", nombre, "argentinadatos", "patrimonio")
        ppi = _ultimo(con, "money_market", nombre, "ppi", "rend_mes_pct")
        if rend["30d"] is not None:
            ventana, bruta = "30d", rend["30d"]
        elif rend["7d"] is not None:
            ventana, bruta = "7d", rend["7d"]
        else:
            ventana, bruta = ("1d", rend["1d"]) if rend["1d"] is not None else (None, None)
        avisos = []
        if ventana == "1d":
            avisos.append("rendimiento de 1 dia: ruidoso (la cuotaparte se publica con 3 decimales); "
                          "el de 7 dias sale con una semana de historia")
        if rend["fecha"]:
            avisos += _avisar_viejo("money_market", rend["fecha"], hoy)
        hon = None
        if ficha["honorarios_gerente_pct"] is not None and ficha["honorarios_depositaria_pct"] is not None:
            hon = ficha["honorarios_gerente_pct"] + _con_iva(ficha["honorarios_depositaria_pct"], ficha["depositaria_iva"])
        comision_entrada_salida = None
        if ficha["comision_suscripcion_pct"] is not None and ficha["comision_rescate_pct"] is not None:
            comision_entrada_salida = ficha["comision_suscripcion_pct"] + ficha["comision_rescate_pct"]
        if comision_entrada_salida:
            avisos.append(f"comision de suscripcion + rescate {comision_entrada_salida} % (no incluida en la TNA)")
        out.append(_alternativa(
            "money_market", f"{ficha['fondo']} - Clase {ficha['clase']}", ficha["sociedad_gerente"],
            plazo_dias=None, bruta=bruta, costo=0.0 if bruta is not None else None, salida=ficha["plazo_rescate_dias"],
            fecha_dato=rend["fecha"], fuente="argentinadatos (cuotaparte)", avisos=avisos,
            motivo_sin_dato=None if rend["fecha"] else "sin cuotapartes guardadas todavia",
            detalle={
                "ventana": ventana,
                "tna_1d": None if rend["1d"] is None else round(rend["1d"], 4),
                "tna_7d": None if rend["7d"] is None else round(rend["7d"], 4),
                "tna_30d": None if rend["30d"] is None else round(rend["30d"], 4),
                "desde": rend["desde"],
                "rend_mes_ppi_pct": ppi[1] if ppi else None, "rend_mes_ppi_fecha": ppi[0] if ppi else None,
                "patrimonio_usd": pat[1] if pat else None,
                "honorarios_anuales_pct": None if hon is None else round(hon, 4),
                "honorarios_nota": "ya descontados en la cuotaparte: la TNA es neta",
                "comision_suscripcion_pct": ficha["comision_suscripcion_pct"],
                "comision_rescate_pct": ficha["comision_rescate_pct"],
                "invierte_en": ficha["invierte_en"], "disponible_en": ficha["disponible_en"],
                "ficha_fecha": ficha["fecha_info"], "ficha_fuente": ficha["fuente_url"],
            }))
    return out


def alternativas_plazo_fijo(con, hoy) -> list[dict]:
    out = []
    instrumentos = [r[0] for r in con.execute(
        "SELECT DISTINCT instrumento FROM liquidez_usd_tasas WHERE tipo = 'plazo_fijo' AND fuente = 'manual' "
        "ORDER BY instrumento;")]
    prom = _ultimo(con, "plazo_fijo", BANCO_PROMEDIO, "bcra", "tna")
    out.append(_alternativa(
        "plazo_fijo", BANCO_PROMEDIO, "promedio del sistema", plazo_dias=None, bruta=prom[1] if prom else None,
        costo=0.0 if prom else None, salida=None, fecha_dato=prom[0] if prom else None,
        fuente=f"BCRA, variable {BCRA_PF_USD} (personas humanas)",
        avisos=(_avisar_viejo("plazo_fijo", prom[0], hoy) if prom else [])
        + ["promedio de todos los plazos y bancos: referencia, no se puede constituir a esta tasa"],
        motivo_sin_dato=None if prom else "sin datos del BCRA cargados"))
    for banco in instrumentos:
        f = con.execute("SELECT fecha, tna, plazo_dias, notas FROM liquidez_usd_tasas WHERE tipo = 'plazo_fijo' "
                        "AND fuente = 'manual' AND instrumento = ? ORDER BY fecha DESC, plazo_dias LIMIT 1;",
                        (banco,)).fetchone()
        out.append(_alternativa(
            "plazo_fijo", f"Plazo fijo {f[2]} dias", banco, plazo_dias=f[2], bruta=f[1], costo=0.0, salida=f[2],
            fecha_dato=f[0], fuente="carga manual (homebanking)", avisos=_avisar_viejo("plazo_fijo", f[0], hoy),
            detalle={"notas": f[3]}))
    return out


def alternativas(con, hoy=None) -> dict:
    """Todas las alternativas en formato comparable + la mejor tasa neta de cada tipo. Solo lectura."""
    hoy = hoy or _hoy()
    alts = alternativas_caucion(con, hoy) + alternativas_money_market(con, hoy) + alternativas_plazo_fijo(con, hoy)
    mejor = {}
    for tipo in PARTES:
        candidatas = [a for a in alts if a["tipo"] == tipo and a["tna_neta"] is not None
                      and not (tipo == "plazo_fijo" and a["instrumento"] == BANCO_PROMEDIO)]
        # Primero entre los datos frescos; un dato viejo solo gana si no hay ninguno fresco (y lo dice su aviso).
        frescas = [a for a in candidatas if not any(av.startswith("dato viejo") for av in a["avisos"])]
        pool = frescas or candidatas
        mejor[tipo] = max(pool, key=lambda a: a["tna_neta"]) if pool else None
    return {
        "fecha_calculo": hoy.isoformat(),
        "unidades": "TNA en % anual (2.2 = 2,2 %); plazos en dias corridos",
        "alternativas": alts,
        "mejor": mejor,
        "notas": [
            "Caucion: TNA del ultimo operado en Rava; costo = arancel del broker + derecho de mercado de BYMA (con IVA "
            "donde corresponde), como TNA equivalente. El derecho de BYMA se cobra en pesos al tipo de cambio del BNA.",
            "Money market: TNA simple desde la cuotaparte (honorarios ya descontados). 30 dias si hay historia, si no "
            "7, si no 1 (ruidoso). «Rend. del mes (PPI)» es el que publica PPI, sin anualizar.",
            "Plazo fijo: bancos cargados a mano con su fecha; el promedio del BCRA es solo referencia.",
        ],
    }


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=None, help="base (default: configuracion.ruta_db())")
    ap.add_argument("--partes", default=",".join(PARTES))
    ap.add_argument("--mostrar", action="store_true", help="no descarga: solo imprime alternativas()")
    a = ap.parse_args()
    if a.db is None:
        from configuracion import ruta_db
        a.db = ruta_db()
    con = sqlite3.connect(a.db, isolation_level=None)
    try:
        if not a.mostrar:
            con.execute("BEGIN;")
            res = refrescar(con, [p.strip() for p in a.partes.split(",") if p.strip()])
            con.execute("COMMIT;")
            ok = con.execute("PRAGMA integrity_check;").fetchone()[0]
            print(json.dumps(res, indent=2, ensure_ascii=False))
            print(f"integrity_check={ok}")
            if ok != "ok":
                raise SystemExit(2)
        print(json.dumps(alternativas(con), indent=2, ensure_ascii=False))
        if not a.mostrar and not res["ok"]:
            raise SystemExit(1)
    finally:
        con.close()


if __name__ == "__main__":
    main()
