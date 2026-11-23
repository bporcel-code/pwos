"""
PWOS -- serie diaria del patrimonio (v2.63, 2026-11-21; ticket «Reordenar el
Dashboard», decisiones del usuario del 21-11).

Una fila por dia con el patrimonio BRUTO (el mismo `patrimonio_bruto_usd` del
snapshot diario de cartera = `total_activos_usd` de /api/resumen, al cierre) y
las deudas vigentes ESE dia (saldo de `pasivos` a la fecha). Neto = bruto -
deudas, igual que el patrimonio total del encabezado.

Origen de las filas:
- 'snapshot': la escribe el job diario de n8n que arma el snapshot
  (POST /api/patrimonio-diario), con la misma valuacion de cierre.
- 'json': carga inicial desde los snapshots JSON que ya existian
  (privado/herramientas/patrimonio_diario/carga_inicial.py). La fecha es la
  del NOMBRE del archivo (dia en que lo tomo n8n, hora local): la
  `fecha_snapshot` de adentro sale del contenedor en UTC y despues de las
  21 h local dice el dia siguiente. Los anteriores al 27/10 pueden tener el
  cierre del dia anterior (ESTADO, convenciones).

Una fila no se pisa: si el dia ya esta, se devuelve la existente (el job de
n8n tampoco reescribe el snapshot de un dia que ya existe).

Variaciones (encabezado del Dashboard): patrimonio de hoy contra la fila del
dia anterior, del mismo dia del mes anterior y de la misma fecha del ano
anterior. Si esa fecha no tiene fila se usa la anterior mas cercana dentro
de TOLERANCIA_DIAS (PC apagada, fin de semana largo); si no hay, None
("—" en pantalla): no se interpola ni se completa con los cierres manuales
(otro perimetro). Incluye aportes y retiros: NO es rendimiento.
"""
import calendar
from datetime import date, datetime, timedelta

import configuracion
from pasivos import saldo_total_pasivos_usd_a_fecha

TOLERANCIA_DIAS = 3
ZONA = "America/Argentina/Cordoba"
ORIGENES = ("snapshot", "json")


def hoy_local() -> date:
    """Fecha en Argentina. `date.today()` en el contenedor es UTC y despues de
    las 21 h local da el dia siguiente. En modo demo, la fecha de la demo."""
    if configuracion.es_demo():
        return configuracion.hoy()
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(ZONA)).date()
    except Exception:  # sin base de zonas horarias: la PC ya esta en hora local
        return date.today()


def _fila(r) -> dict:
    bruto, deudas = r[1], r[2]
    return {"fecha": r[0], "patrimonio_bruto_usd": bruto, "deudas_usd": deudas,
            "patrimonio_neto_usd": round(bruto - deudas, 2), "origen": r[3]}


def obtener(con, fecha: str) -> dict | None:
    r = con.execute("SELECT fecha, patrimonio_bruto_usd, deudas_usd, origen FROM patrimonio_diario "
                    "WHERE fecha = ?;", (fecha,)).fetchone()
    return _fila(r) if r else None


def registrar(con, *, fecha: str, patrimonio_bruto_usd: float, origen: str) -> tuple[dict, bool]:
    """Alta de un dia (sin commit). Devuelve (fila, nueva). Si el dia ya existe
    no se toca y nueva=False. Las deudas salen de `pasivos` a esa fecha."""
    if origen not in ORIGENES:
        raise ValueError(f"origen invalido: {origen!r}")
    date.fromisoformat(fecha)
    if fecha > hoy_local().isoformat():
        raise ValueError(f"fecha futura: {fecha}")
    if not patrimonio_bruto_usd or patrimonio_bruto_usd <= 0:
        raise ValueError(f"patrimonio bruto invalido: {patrimonio_bruto_usd!r}")
    existente = obtener(con, fecha)
    if existente:
        return existente, False
    deudas = saldo_total_pasivos_usd_a_fecha(con, fecha)
    con.execute("INSERT INTO patrimonio_diario (fecha, patrimonio_bruto_usd, deudas_usd, origen) "
                "VALUES (?, ?, ?, ?);", (fecha, round(patrimonio_bruto_usd, 2), deudas, origen))
    return obtener(con, fecha), True


def registrar_hoy(con) -> tuple[dict, bool]:
    """La fila de hoy con la valuacion del snapshot (al cierre). Sin commit."""
    from snapshot_portafolio import armar_snapshot
    snap = armar_snapshot(con)
    return registrar(con, fecha=hoy_local().isoformat(), patrimonio_bruto_usd=snap["patrimonio_bruto_usd"],
                     origen="snapshot")


def _restar_meses(d: date, meses: int) -> date:
    """Mismo dia `meses` atras; si ese mes es mas corto, su ultimo dia (31/03 -> 28/02)."""
    total = d.year * 12 + d.month - 1 - meses
    anio, mes = divmod(total, 12)
    mes += 1
    return date(anio, mes, min(d.day, calendar.monthrange(anio, mes)[1]))


def base_en(con, objetivo: date) -> dict | None:
    """Fila de `objetivo` o la anterior mas cercana dentro de TOLERANCIA_DIAS."""
    desde = (objetivo - timedelta(days=TOLERANCIA_DIAS)).isoformat()
    r = con.execute("SELECT fecha, patrimonio_bruto_usd, deudas_usd, origen FROM patrimonio_diario "
                    "WHERE fecha BETWEEN ? AND ? ORDER BY fecha DESC LIMIT 1;",
                    (desde, objetivo.isoformat())).fetchone()
    return _fila(r) | {"objetivo": objetivo.isoformat()} if r else None


def bases(con, hoy: date | None = None) -> dict:
    """Bases de las tres variaciones (None = sin base). La diaria es contra el
    dia anterior (nunca contra la fila de hoy, que ya tiene el cierre)."""
    hoy = hoy or hoy_local()
    n, desde, hasta = con.execute("SELECT COUNT(*), MIN(fecha), MAX(fecha) FROM patrimonio_diario;").fetchone()
    return {
        "hoy": hoy.isoformat(),
        "diaria": base_en(con, hoy - timedelta(days=1)),
        "mensual": base_en(con, _restar_meses(hoy, 1)),
        "anual": base_en(con, _restar_meses(hoy, 12)),
        "serie": {"filas": n, "desde": desde, "hasta": hasta},
        "tolerancia_dias": TOLERANCIA_DIAS,
    }


def variacion(actual_neto: float, base: dict | None) -> dict | None:
    """USD y % de `actual_neto` contra una base (lo mismo calcula app.js)."""
    if base is None or not base["patrimonio_neto_usd"]:
        return None
    usd = actual_neto - base["patrimonio_neto_usd"]
    return {"usd": round(usd, 2), "pct": round(usd / base["patrimonio_neto_usd"] * 100, 4)}
