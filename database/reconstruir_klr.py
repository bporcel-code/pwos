"""
Historia del nivel del sistema de alerta temprana (KLR, v2.73; decision del
usuario del 05-12, D-023: reconstruir desde 2008, marcada 'reconstruido').

Cada dia desde 2008-01-01 hasta ayer, con el ultimo dato de cada testigo que
se conocia ese dia (fin del periodo + `klr_testigos.rezago_dias`) y las mismas
reglas que el nivel de hoy (alerta_klr.py). Salvedad: usa las series de hoy,
ya revisadas (no lo que se publico en su momento).

Inserta solo los dias que faltan; nunca pisa una fila 'diario'. Despues de
recalibrar `klr_testigos`, `--rehacer` borra y vuelve a armar las filas
'reconstruido' del rango.

Backup + una transaccion + integrity_check y foreign_key_check.

Uso:
    python reconstruir_klr.py                         # base real (V:)
    python reconstruir_klr.py --ensayo --db COPIA.db
    python reconstruir_klr.py --rehacer               # despues de recalibrar
"""
import argparse
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

import alerta_klr
import configuracion
from backup_sqlite import backup_consistente

DB_PATH = configuracion.ruta_db()


def hacer_backup(db_path: Path) -> None:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"pwos_backup_pre-reconstruir-klr_{datetime.now():%Y-%m-%d_%H%M%S}.db"
    backup_consistente(db_path, backup_path)
    print(f"Backup OK: {backup_path.name} (integrity_check=ok)")


def correr(db_path: Path, desde: date, rehacer: bool) -> dict:
    hacer_backup(db_path)
    con = sqlite3.connect(db_path, isolation_level=None)
    con.execute("PRAGMA foreign_keys = ON;")
    try:
        if not alerta_klr.hay_tablas(con):
            raise SystemExit("La base no tiene las tablas de la v2.73: correr antes migrar_v273_alerta_klr.py")
        con.execute("BEGIN;")
        diarias = con.execute("SELECT COUNT(*), TOTAL(nivel) FROM klr_nivel_diario WHERE origen = 'diario';").fetchone()
        r = alerta_klr.reconstruir(con, desde=desde, rehacer=rehacer)
        if con.execute("SELECT COUNT(*), TOTAL(nivel) FROM klr_nivel_diario WHERE origen = 'diario';").fetchone() != diarias:
            raise RuntimeError("cambio una fila 'diario'")
        ok = con.execute("PRAGMA integrity_check;").fetchone()[0]
        fk = con.execute("PRAGMA foreign_key_check;").fetchall()
        if ok != "ok" or fk:
            raise RuntimeError(f"integrity_check={ok}, foreign_key_check={fk[:5]}")
        con.execute("COMMIT;")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK;")
        raise
    finally:
        con.close()
    print(f"klr_nivel_diario {r['desde']} a {r['hasta']}: {r['nuevas']} nuevas ({r['borradas']} borradas); "
          f"dias por nivel: {r['por_nivel']}")
    return r


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--desde", type=date.fromisoformat, default=alerta_klr.DESDE_RECONSTRUCCION)
    ap.add_argument("--rehacer", action="store_true", help="borra y rearma las filas 'reconstruido' del rango")
    ap.add_argument("--ensayo", action="store_true", help="se niega a correr sobre la base real")
    a = ap.parse_args()
    correr(configuracion.exigir_copia(a.db) if a.ensayo else a.db, a.desde, a.rehacer)
