"""
PWOS -- control diario de la captura del MEP (v2.70, 2026-11-26; punto 5 del
ticket «Indicadores de flujos de dólares (convicción A1)», pedido del usuario a
partir del pendiente 4 de «Brechas cambiarias»).

El job de precios de las 18:05 guarda como `USD_MEP` el campo `venta` de
dolarapi, que trae un spread variable: el 20-11-2026 quedo 1.743,1 contra
1.683,2 del MEP implicito AL30/AL30D (+3,6 %). Este control compara cada
captura de dolarapi con AL30 / AL30D de Rava del MISMO dia (cierres: campo
`precio`, el ultimo operado) y, si el desvio pasa de UMBRAL (2 %), la marca
como `captura_dudosa` en `precios_marcas` (no cambia el valor: el reemplazo es
decision del usuario) y el Dashboard la muestra como aviso (GET /api/avisos-precios).

- Dia sin rueda en Rava (fin de semana, feriado): no se controla.
- Fila que ya tiene la marca `reemplazado`: no se controla (ya se corrigio).
- Re-ejecutable: la marca es UNIQUE (activo, fecha, marca).

Uso (parado en database/):
    python control_mep.py --db COPIA.db --desde 2026-07-14            # revision (solo lectura)
    python control_mep.py --db COPIA.db --desde 2026-07-14 --apply    # backup + marca
"""
import argparse
import sqlite3
from datetime import date, datetime
from pathlib import Path

import requests

import configuracion
from backup_sqlite import backup_consistente
from rava_client import BASE_URL, HEADERS

UMBRAL = 0.02
DIAS_RAVA = 200
DIAS_AVISO = 10   # el Dashboard avisa las capturas dudosas de los ultimos DIAS_AVISO dias


def _rava(ticker: str, dias: int = DIAS_RAVA) -> dict[str, float]:
    r = requests.get(f"{BASE_URL}/api/prices/historico/arg/{ticker}", params={"dias": dias}, headers=HEADERS,
                     timeout=60)
    r.raise_for_status()
    return {d["fecha"][:10]: d["precio"] for d in r.json().get("datos", []) if d.get("precio")}


def implicitos_rava(dias: int = DIAS_RAVA) -> dict[str, tuple[float, float, float]]:
    """{fecha: (AL30, AL30D, AL30/AL30D)} en los dias con los dos cierres."""
    pesos, usd = _rava("AL30", dias), _rava("AL30D", dias)
    return {f: (pesos[f], usd[f], pesos[f] / usd[f]) for f in pesos if f in usd and usd[f]}


def capturas(con, desde: str, hasta: str | None = None) -> list[tuple[str, float]]:
    """(fecha, MEP) de las capturas de dolarapi sin marca 'reemplazado'."""
    return con.execute(
        "SELECT p.fecha, p.precio FROM precios p JOIN activos a ON a.id = p.activo_id "
        "WHERE a.ticker = 'USD_MEP' AND p.fuente = 'dolarapi' AND p.fecha >= ? AND p.fecha <= ? "
        "AND NOT EXISTS (SELECT 1 FROM precios_marcas m WHERE m.activo_id = p.activo_id AND m.fecha = p.fecha "
        "AND m.marca = 'reemplazado') ORDER BY p.fecha;", (desde, hasta or "9999-12-31")).fetchall()


def evaluar(caps: list[tuple[str, float]], impl: dict[str, tuple[float, float, float]]) -> list[dict]:
    out = []
    for f, mep in caps:
        if f not in impl:
            continue
        al30, al30d, ref = impl[f]
        desvio = mep / ref - 1
        out.append({"fecha": f, "mep": mep, "al30": al30, "al30d": al30d, "implicito": round(ref, 2),
                    "desvio_pct": round(desvio * 100, 2), "dudosa": abs(desvio) > UMBRAL})
    return out


def _detalle(r: dict) -> str:
    n = lambda x, d=1: f"{x:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return (f"captura de dolarapi {n(r['mep'])} contra el MEP implícito AL30/AL30D de Rava {n(r['implicito'], 2)} "
            f"(AL30 {n(r['al30'], 0)} / AL30D {n(r['al30d'], 3)}): {r['desvio_pct']:+.2f} %, más de "
            f"{UMBRAL * 100:.0f} %. El valor no se cambió")


def marcar(con, filas: list[dict]) -> int:
    """Inserta la marca `captura_dudosa` de las filas dudosas (sin transaccion propia)."""
    aid = con.execute("SELECT id FROM activos WHERE ticker = 'USD_MEP';").fetchone()[0]
    n = 0
    for r in filas:
        if r["dudosa"]:
            n += con.execute("INSERT INTO precios_marcas (activo_id, fecha, marca, detalle) VALUES (?, ?, "
                             "'captura_dudosa', ?) ON CONFLICT (activo_id, fecha, marca) DO NOTHING;",
                             (aid, r["fecha"], _detalle(r))).rowcount
    return n


def controlar_dia(db_path: Path, fecha: str) -> dict | None:
    """Lo llama el job de precios despues de guardar el MEP del dia (el backup del dia ya
    lo hizo el job). None si ese dia no hay captura de dolarapi o no hay rueda en Rava."""
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        filas = evaluar(capturas(con, fecha, fecha), implicitos_rava(10))
        if not filas:
            return None
        con.execute("BEGIN;")
        n = marcar(con, filas)
        con.execute("COMMIT;")
        return filas[0] | {"marcada": bool(n)}
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK;")
        raise
    finally:
        con.close()


def avisos(con, hoy: date | None = None, dias: int = DIAS_AVISO) -> list[dict]:
    """Capturas dudosas recientes para el Dashboard (sin las que despues se reemplazaron)."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='precios_marcas';").fetchone():
        return []
    desde = date.fromordinal((hoy or configuracion.hoy()).toordinal() - dias).isoformat()
    cols = ("ticker", "fecha", "detalle", "precio")
    return [dict(zip(cols, r)) for r in con.execute(
        "SELECT a.ticker, m.fecha, m.detalle, p.precio FROM precios_marcas m JOIN activos a ON a.id = m.activo_id "
        "LEFT JOIN precios p ON p.activo_id = m.activo_id AND p.fecha = m.fecha "
        "WHERE m.marca = 'captura_dudosa' AND m.fecha >= ? AND NOT EXISTS (SELECT 1 FROM precios_marcas r "
        "WHERE r.activo_id = m.activo_id AND r.fecha = m.fecha AND r.marca = 'reemplazado') "
        "ORDER BY m.fecha DESC;", (desde,))]


def revisar(db_path: Path, desde: str, aplicar: bool) -> list[dict]:
    ro = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    filas = evaluar(capturas(ro, desde), implicitos_rava())
    ro.close()
    print("fecha       dolarapi   AL30/AL30D  desvio")
    for r in filas:
        print(f"{r['fecha']}  {r['mep']:9.1f}  {r['implicito']:10.2f}  {r['desvio_pct']:+6.2f} %"
              f"{'   DUDOSA' if r['dudosa'] else ''}")
    dudosas = [r for r in filas if r["dudosa"]]
    print(f"\n{len(filas)} capturas controladas, {len(dudosas)} con desvio > {UMBRAL * 100:.0f} %.")
    if aplicar and dudosas:
        backup = Path(db_path).parent / "backups" / f"pwos.db.backup_control_mep_{datetime.now():%Y-%m-%d_%H%M%S}"
        backup_consistente(Path(db_path), backup)
        print(f"Backup: {backup}")
        con = sqlite3.connect(db_path, isolation_level=None)
        try:
            con.execute("BEGIN;")
            n = marcar(con, dudosas)
            fk = con.execute("PRAGMA foreign_key_check;").fetchall()
            if fk:
                raise RuntimeError(f"foreign_key_check: {fk[:5]}")
            con.execute("COMMIT;")
        except Exception:
            con.execute("ROLLBACK;")
            raise
        ok = con.execute("PRAGMA integrity_check;").fetchone()[0]
        con.close()
        if ok != "ok":
            raise RuntimeError(f"integrity_check={ok}")
        print(f"OK: {n} marcas nuevas (las ya marcadas se saltean); integrity_check=ok, foreign_key_check vacio.")
    return filas


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=configuracion.ruta_db())
    ap.add_argument("--desde", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    revisar(a.db, a.desde, a.apply)
