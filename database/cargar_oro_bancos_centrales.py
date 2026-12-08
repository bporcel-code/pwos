"""
PWOS -- Compras netas de oro de los bancos centrales (v2.72, carga manual;
2026-12-05). Fuente: Consejo Mundial del Oro, Gold Demand Trends, el Excel de
tablas del trimestre ("GDT Tables_Q326_EN.xlsx") que el usuario baja de Goldhub y
deja en database/descargas/WGC/ (no hay descarga automatica: el archivo pide
registro).

Que lee: la hoja "Gold Balance", fila "Central Bank and Other Institutions",
el bloque TRIMESTRAL (encabezados Q1'10 ... Q3'26), en toneladas. Fecha = 1ro
del trimestre (misma convencion que COFER y las trimestrales de FRED). El
bloque anual de la misma hoja y la hoja "Exec Summary" se usan solo como
CONTROL (si no cierran, no se carga nada):
  - cada anio completo del bloque trimestral suma lo mismo que su columna
    anual (tolerancia 0,05 t);
  - el ultimo trimestre coincide con la columna del trimestre de "Exec Summary".
Una celda vacia se descarta (queda «sin dato»); nunca se interpola.

Carga: backup + una transaccion, `upsert_serie(origen='manual')` (re-ejecutable:
la segunda corrida da 0 nuevas / 0 actualizadas; si el WGC revisa un
trimestre, se actualiza y se cuenta). integrity_check y foreign_key_check
antes del COMMIT.

Uso:
    python cargar_oro_bancos_centrales.py                  # el GDT Tables_*.xlsx mas nuevo de descargas/WGC
    python cargar_oro_bancos_centrales.py --archivo RUTA
    python cargar_oro_bancos_centrales.py --ensayo --db COPIA   # se niega a correr sobre la base real
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

import configuracion
import indicadores_macro as im
from backup_sqlite import backup_consistente

DB_PATH = configuracion.ruta_db()
DIR_WGC = Path(__file__).parent / "descargas" / "WGC"
INDICADOR = "oro_compras_bc_t"
HOJA = "Gold Balance"
FILA = "Central Bank and Other Institutions"
TOLERANCIA_T = 0.05
_TRIM = re.compile(r"^Q([1-4])'(\d{2})$")


def archivo_mas_nuevo(carpeta: Path = DIR_WGC) -> Path:
    candidatos = sorted(carpeta.glob("GDT Tables_*.xlsx"), key=lambda p: p.stat().st_mtime)
    if not candidatos:
        raise SystemExit(f"No hay 'GDT Tables_*.xlsx' en {carpeta}")
    return candidatos[-1]


def _fecha_trim(q: int, aa: int) -> str:
    return date(2000 + aa, 3 * (q - 1) + 1, 1).isoformat()


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def leer(ruta: Path) -> dict:
    """{'trimestral': [(fecha, t)], 'anual': {anio: t}, 'exec': (etiqueta, t) | None,
    'al': 'Data as of ...'}. Falla si la hoja o la fila no estan."""
    import openpyxl
    wb = openpyxl.load_workbook(ruta, read_only=True, data_only=True)
    if HOJA not in wb.sheetnames:
        raise ValueError(f"{ruta.name}: falta la hoja {HOJA!r}")
    filas = [list(r) for r in wb[HOJA].iter_rows(values_only=True)]
    enc_i = next((i for i, r in enumerate(filas) if sum(isinstance(v, str) and bool(_TRIM.match(v)) for v in r) >= 4), None)
    if enc_i is None:
        raise ValueError(f"{HOJA}: no encuentro la fila de encabezados con los trimestres")
    enc = filas[enc_i]
    datos = [r for r in filas if any(isinstance(v, str) and v.strip() == FILA for v in r)]
    if len(datos) != 1:
        raise ValueError(f"{HOJA}: la fila {FILA!r} aparece {len(datos)} veces (esperaba 1)")
    fila = datos[0]
    trimestral, anual = [], {}
    for j, h in enumerate(enc):
        v = _num(fila[j]) if j < len(fila) else None
        if isinstance(h, str) and (m := _TRIM.match(h.strip())):
            if v is not None:
                trimestral.append((_fecha_trim(int(m.group(1)), int(m.group(2))), v))
        elif isinstance(h, int) and 1990 <= h <= 2100 and v is not None:
            anual[h] = v
    al = next((v.strip() for r in filas for v in r if isinstance(v, str) and v.strip().startswith("Data as of")), None)
    # Exec Summary: tabla anual a la izquierda y trimestral a la derecha (Q3'25 | Q3'26).
    # El trimestre actual es la ultima columna con encabezado Qn'aa; se lee en la fila de los bancos centrales.
    exec_ = None
    if "Exec Summary" in wb.sheetnames:
        es = [list(r) for r in wb["Exec Summary"].iter_rows(values_only=True)]
        cab = next((r for r in es if any(isinstance(v, str) and _TRIM.match(v.strip()) for v in r)), None)
        fil = next((r for r in es if any(isinstance(v, str) and v.strip() == FILA for v in r)), None)
        if cab and fil:
            j = max(k for k, v in enumerate(cab) if isinstance(v, str) and _TRIM.match(v.strip()))
            if j < len(fil) and _num(fil[j]) is not None:
                exec_ = (cab[j].strip(), float(fil[j]))
    wb.close()
    return {"trimestral": sorted(trimestral), "anual": anual, "exec": exec_, "al": al}


def controlar(d: dict) -> list[str]:
    """Lista de problemas (vacia = OK)."""
    prob = []
    tri = d["trimestral"]
    if not tri:
        return ["no hay ningun trimestre con dato"]
    por_anio: dict[int, list[float]] = {}
    for f, v in tri:
        por_anio.setdefault(int(f[:4]), []).append(v)
    for anio, total in d["anual"].items():
        vals = por_anio.get(anio, [])
        if len(vals) == 4 and abs(sum(vals) - total) > TOLERANCIA_T:
            prob.append(f"{anio}: los 4 trimestres suman {sum(vals):.2f} t y la columna anual dice {total:.2f} t")
    if d["exec"] is not None:
        etiqueta, v = d["exec"]
        m = _TRIM.match(etiqueta or "")
        ult_f, ult_v = tri[-1]
        if not m or _fecha_trim(int(m.group(1)), int(m.group(2))) != ult_f or abs(v - ult_v) > TOLERANCIA_T:
            prob.append(f"Exec Summary {etiqueta} = {v:.2f} t no coincide con el ultimo trimestre ({ult_f} = {ult_v:.2f} t)")
    else:
        prob.append("no encuentro el control de la hoja 'Exec Summary'")
    return prob


def hacer_backup(db_path: Path) -> None:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"pwos_backup_pre-oro-bancos-centrales_{datetime.now():%Y-%m-%d_%H%M%S}.db"
    backup_consistente(db_path, backup_path)
    print(f"Backup OK: {backup_path.name} (integrity_check=ok)")


def cargar(db_path: Path, ruta: Path) -> dict:
    d = leer(ruta)
    prob = controlar(d)
    print(f"Archivo: {ruta.name} ({d['al']}); {len(d['trimestral'])} trimestres, "
          f"{d['trimestral'][0][0]} a {d['trimestral'][-1][0]}; ultimo = {d['trimestral'][-1][1]:.2f} t; "
          f"control Exec Summary: {d['exec']}")
    if prob:
        raise SystemExit("Controles del Excel con problemas, no se carga nada:\n  - " + "\n  - ".join(prob))
    print(f"Controles OK: {len(d['anual'])} anios contra la columna anual, ultimo trimestre contra Exec Summary.")
    hacer_backup(db_path)
    con = sqlite3.connect(db_path, isolation_level=None)
    con.execute("PRAGMA foreign_keys = ON;")
    try:
        con.execute("BEGIN;")
        res = im.upsert_serie(con, INDICADOR, d["trimestral"], origen="manual")
        ok = con.execute("PRAGMA integrity_check;").fetchone()[0]
        fk = con.execute("PRAGMA foreign_key_check;").fetchall()
        if ok != "ok" or fk:
            raise RuntimeError(f"integrity_check={ok}, foreign_key_check={fk[:5]}")
        con.execute("COMMIT;")
    except BaseException:
        con.execute("ROLLBACK;")
        raise
    finally:
        con.close()
    print(f"{INDICADOR}: {res}")
    return res


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--archivo", type=Path)
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    a = ap.parse_args()
    cargar(configuracion.exigir_copia(a.db) if a.ensayo else a.db, a.archivo or archivo_mas_nuevo())
