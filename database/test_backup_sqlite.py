"""
Casos de prueba de backup_sqlite.py: el backup sale sano aunque otro proceso
tenga una escritura a medio hacer (el caso del 02-11-2026), y nunca incluye lo
que todavia no se commiteo.

Uso:
    python test_backup_sqlite.py
"""
import sqlite3
import tempfile
from pathlib import Path

from backup_sqlite import backup_consistente


def _base(carpeta: Path) -> Path:
    db = carpeta / "base.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT);")
    con.executemany("INSERT INTO t (x) VALUES (?);", [(f"fila {i}" * 20,) for i in range(5000)])
    con.commit()
    con.close()
    return db


def test_backup_con_escritura_abierta_en_otro_proceso():
    with tempfile.TemporaryDirectory() as d:
        db = _base(Path(d))
        escritor = sqlite3.connect(db, isolation_level=None)
        escritor.execute("BEGIN IMMEDIATE;")                     # otro job de n8n escribiendo
        escritor.executemany("INSERT INTO t (x) VALUES (?);", [("sin commit",)] * 3000)
        destino = backup_consistente(db, Path(d) / "backups" / "copia.db")
        escritor.execute("COMMIT;")
        escritor.close()
        copia = sqlite3.connect(destino)
        assert copia.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert copia.execute("SELECT COUNT(*) FROM t;").fetchone()[0] == 5000   # sin lo no commiteado
        copia.close()


# Los jobs que antes copiaban con shutil.copy2 (ticket del 2026-11-07): funcion
# de backup de cada uno, con la base temporal y la carpeta donde deja la copia.
def _backups_de_los_jobs(db: Path):
    import cargar_bonos_referencia_flujo
    import cargar_mercado_renta_fija_historico
    import cierres_mensuales
    import importador_precios
    from datetime import date

    def precios():
        importador_precios.DB_PATH = db
        importador_precios.hacer_backup(date(2026, 11, 7))

    def bonos_referencia():
        cargar_bonos_referencia_flujo.DB_PATH = db
        cargar_bonos_referencia_flujo.hacer_backup()

    return {
        "importador_precios": precios,
        "cargar_mercado_renta_fija_historico": lambda: cargar_mercado_renta_fija_historico.hacer_backup(db),
        "cargar_bonos_referencia_flujo": bonos_referencia,
        "cierres_mensuales": lambda: cierres_mensuales._backup(db),
    }


def test_backup_de_los_jobs_con_escritura_abierta_en_otro_proceso():
    """El mismo caso del 02-11, por cada job que antes usaba shutil.copy2."""
    import cargar_bonos_referencia_flujo
    import importador_precios
    originales = (importador_precios.DB_PATH, cargar_bonos_referencia_flujo.DB_PATH)
    try:
        for nombre in _backups_de_los_jobs(Path(".")):
            with tempfile.TemporaryDirectory() as d:
                db = _base(Path(d))
                escritor = sqlite3.connect(db, isolation_level=None)
                escritor.execute("BEGIN IMMEDIATE;")
                escritor.executemany("INSERT INTO t (x) VALUES (?);", [("sin commit",)] * 3000)
                _backups_de_los_jobs(db)[nombre]()
                escritor.execute("COMMIT;")
                escritor.close()
                copias = list((Path(d) / "backups").glob("*.db"))
                assert len(copias) == 1, (nombre, copias)
                copia = sqlite3.connect(copias[0])
                assert copia.execute("PRAGMA integrity_check;").fetchone()[0] == "ok", nombre
                assert copia.execute("SELECT COUNT(*) FROM t;").fetchone()[0] == 5000, nombre
                copia.close()
    finally:
        importador_precios.DB_PATH, cargar_bonos_referencia_flujo.DB_PATH = originales


def test_los_jobs_ya_no_copian_la_base_con_shutil():
    carpeta = Path(__file__).parent
    for nombre in _backups_de_los_jobs(Path(".")):
        texto = (carpeta / f"{nombre}.py").read_text(encoding="utf-8")
        assert "shutil.copy2(" not in texto and "backup_consistente(" in texto, nombre


def test_backup_de_algo_que_no_es_una_base_falla_y_no_deja_copia():
    with tempfile.TemporaryDirectory() as d:
        falso = Path(d) / "falso.db"
        falso.write_bytes(b"esto no es una base SQLite" * 100)
        destino = Path(d) / "copia.db"
        try:
            backup_consistente(falso, destino)
            raise AssertionError("no levanto")
        except sqlite3.DatabaseError:
            pass
        assert not destino.exists()


def main():
    pruebas = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    for p in pruebas:
        p()
        print(f"  OK  {p.__name__}")
    print(f"\nOK -- {len(pruebas)} casos de prueba de backup_sqlite.py")


if __name__ == "__main__":
    main()
