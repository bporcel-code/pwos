"""
PWOS -- carga UNICA del real estate de CABA del GCBA, 2001-2015 (v2.68,
2026-11-25; ticket «Series de clases de activo v2», punto 5). La fuente
(datos abiertos «Departamentos en venta», relevamiento anual de diciembre) ya
no se actualiza: por eso no entra en el refresco mensual.

Baja los 15 CSV, verifica 2001-2011 contra la serie oficial publicada (aborta
si no coincide) y carga:
  - gcba_caba_oferta_usd_m2: promedio de USD/m2 de los avisos, 2001-2015.
  - gcba_caba_2amb_unidad_usd: mediana del precio de los avisos de 2 ambientes,
    2010-2015 (rentabilidad, contexto).
Origen 'backfill'. Backup + una transaccion; re-ejecutable (upsert_serie: una
fila igual no se toca).

Uso:
    python cargar_real_estate_largo.py [--db RUTA] [--ensayo]
"""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import configuracion
import indicadores_macro as im
import real_estate_largo as rel
from backup_sqlite import backup_consistente

DB_PATH = configuracion.ruta_db()
ORIGEN = "backfill"


def cargar(db_path: Path = DB_PATH, ensayo: bool = False, descargar=None) -> dict:
    resumenes = (descargar or rel.descargar_gcba)()
    for anio, r in sorted(resumenes.items()):
        oficial = rel.OFICIAL_2001_2011.get(anio)
        print(f"  {anio}: {r['avisos']:>6} avisos  USD/m2 {r['usd_m2']:8.1f}"
              + (f"  (oficial {oficial})" if oficial else "")
              + (f"  | 2 amb: {r['avisos_2amb']} avisos, mediana USD {r['unidad_2amb']:,.0f}"
                 if anio in rel.ANIOS_GCBA_2AMB and r["unidad_2amb"] else ""))
    puntos = rel.puntos_gcba(resumenes)
    if not ensayo:
        destino = db_path.parent / "backups" / f"pwos_backup_pre-real-estate-largo_{datetime.now():%Y-%m-%d_%H%M%S}.db"
        destino.parent.mkdir(parents=True, exist_ok=True)
        backup_consistente(db_path, destino)
        print(f"Backup OK: {destino.name} (integrity_check=ok)")
    con = sqlite3.connect(db_path, isolation_level=None)
    resumen = {}
    try:
        con.execute("BEGIN;")
        for clave, serie in puntos.items():
            resumen[clave] = im.upsert_serie(con, clave, serie, origen=ORIGEN)
            r = resumen[clave]
            print(f"  {clave}: {len(serie)} puntos {serie[0][0]}..{serie[-1][0]} -> nuevas {r['filas_nuevas']}, "
                  f"actualizadas {r['filas_actualizadas']}, sin cambio {r['sin_cambio']}")
        con.execute("ROLLBACK;" if ensayo else "COMMIT;")
        print("\nENSAYO: rollback, no se escribio nada." if ensayo else "\nCarga OK.")
    except Exception as e:
        con.execute("ROLLBACK;")
        print(f"\nCARGA ABORTADA, rollback aplicado. Motivo: {e}")
        raise
    finally:
        con.close()
    return resumen


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="todo en una transaccion y ROLLBACK")
    a = ap.parse_args()
    cargar(a.db, ensayo=a.ensayo)
    sys.exit(0)
