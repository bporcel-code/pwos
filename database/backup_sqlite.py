"""
PWOS -- Backup consistente de la base (2026-11-06, ticket de cargas cortadas).

Problema (02-11): los cargadores hacian el backup previo con `shutil.copy2`,
copiando el ARCHIVO de la base. Con `journal_mode=delete`, una copia hecha
mientras otro proceso escribe (n8n corre varios jobs a la misma hora: ese dia,
el snapshot de bonos 10 s antes) sale rota: el `integrity_check` de la copia
fallo, el cargador aborto y la corrida macro del dia no corrio. La base real
estaba sana.

`backup_consistente` usa la API de backup de SQLite (`Connection.backup`): toma
los bloqueos que corresponden y siempre deja una copia consistente, aunque haya
otro escritor. Despues verifica la copia con `integrity_check`; si no da "ok",
la borra y levanta un error (nunca se escribe sin un backup sano).
"""
import sqlite3
from pathlib import Path


def backup_consistente(db_path: Path, destino: Path) -> Path:
    """Copia `db_path` en `destino` con la API de backup de SQLite y verifica la
    copia. Devuelve `destino`. No toca la base de origen."""
    db_path, destino = Path(db_path), Path(destino)
    destino.parent.mkdir(parents=True, exist_ok=True)
    origen = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    copia = sqlite3.connect(destino)
    try:
        origen.backup(copia)
        ok = copia.execute("PRAGMA integrity_check;").fetchone()[0]
    except BaseException:
        copia.close()
        origen.close()
        destino.unlink(missing_ok=True)      # nunca queda una copia a medio hacer
        raise
    copia.close()
    origen.close()
    if ok != "ok":
        destino.unlink(missing_ok=True)
        raise RuntimeError(f"Backup corrupto (integrity_check={ok}), abortando")
    return destino
