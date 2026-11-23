"""
PWOS -- linea de tiempo de la cartera (v2.62, 2026-11-21): conclusiones y
decisiones de la cartera de largo plazo, resumidas. El detalle sigue en el
vault de Obsidian; aca va una fila por evento con el link a la nota.

La tabla `bitacora_cartera` SOLO CRECE: dos triggers rechazan UPDATE y DELETE.
Una correccion o un cambio de estado es una fila nueva con `corrige_id` = la
fila que reemplaza. Al leer, la fila corregida queda como version vieja
(`corregida_por`); por defecto solo se listan las versiones vigentes de cada
evento (las que nadie corrigio). Cada fila se corrige una sola vez (indice
unico): siempre se corrige la ultima version.

`nota_vault` es la ruta de la nota DENTRO del vault (sin .md), p. ej.
"01 - Seguimiento/Comités/Comité 001 — 2026-10-19". El link obsidian:// lo
arma la pantalla con el nombre del vault de la configuracion del usuario
(`vault_obsidian`), asi el nombre no queda en el codigo. Si se carga un link
obsidian:// completo, se usa tal cual.
"""
from datetime import date

import configuracion

TIPOS = ("conclusion", "decision", "hipotesis", "comite", "regla")
ESTADOS = ("vigente", "en_observacion", "rota", "cerrada", "reemplazada")
MAX_TITULO = 200
MAX_RESUMEN = 1000

_COLUMNAS = ("id", "fecha", "tipo", "id_ref", "titulo", "resumen", "estado", "nota_vault", "corrige_id", "creado_en")


def _texto(valor, campo: str, obligatorio: bool, maximo: int | None = None) -> str | None:
    """Recorta espacios. El resumen conserva los saltos de linea; el resto queda en una linea."""
    t = "" if valor is None else str(valor).strip()
    if campo != "resumen":
        t = " ".join(t.split())
    if not t:
        if obligatorio:
            raise ValueError(f"{campo}: no puede estar vacio")
        return None
    if maximo and len(t) > maximo:
        raise ValueError(f"{campo}: maximo {maximo} caracteres (tiene {len(t)})")
    return t


def _fecha(valor) -> str:
    try:
        f = date.fromisoformat(str(valor).strip())
    except (TypeError, ValueError):
        raise ValueError(f"fecha invalida: {valor!r} (formato AAAA-MM-DD)")
    if f > configuracion.hoy():
        raise ValueError(f"fecha futura: {f.isoformat()} (la linea de tiempo registra eventos ya ocurridos)")
    return f.isoformat()


def _fila(r) -> dict:
    return dict(zip(_COLUMNAS + ("corregida_por",), r))


def obtener(con, evento_id: int) -> dict | None:
    r = con.execute(f"SELECT {', '.join('b.' + c for c in _COLUMNAS)}, "
                    "(SELECT c.id FROM bitacora_cartera c WHERE c.corrige_id = b.id) "
                    "FROM bitacora_cartera b WHERE b.id = ?;", (evento_id,)).fetchone()
    return _fila(r) if r else None


def guardar(con, *, fecha, tipo, titulo, resumen, estado="vigente", id_ref=None, nota_vault=None,
            corrige_id=None) -> dict:
    """Agrega un evento (nunca modifica uno existente) y lo devuelve. No hace commit."""
    if tipo not in TIPOS:
        raise ValueError(f"tipo invalido: {tipo!r} (validos: {', '.join(TIPOS)})")
    if estado not in ESTADOS:
        raise ValueError(f"estado invalido: {estado!r} (validos: {', '.join(ESTADOS)})")
    fecha = _fecha(fecha)
    titulo = _texto(titulo, "titulo", True, MAX_TITULO)
    resumen = _texto(resumen, "resumen", True, MAX_RESUMEN)
    id_ref = _texto(id_ref, "id_ref", False, 60)
    nota_vault = _texto(nota_vault, "nota_vault", False, 500)
    if nota_vault and not nota_vault.startswith("obsidian://"):
        nota_vault = nota_vault.replace("\\", "/").strip("/")
        if nota_vault.lower().endswith(".md"):
            nota_vault = nota_vault[:-3]
    if corrige_id is not None:
        previa = obtener(con, int(corrige_id))
        if previa is None:
            raise ValueError(f"corrige_id {corrige_id}: no existe ese evento")
        if previa["corregida_por"] is not None:
            raise ValueError(f"corrige_id {corrige_id}: ya fue corregido por el evento {previa['corregida_por']}; "
                             "se corrige la ultima version")
        if fecha < previa["fecha"]:
            raise ValueError(f"la correccion ({fecha}) no puede ser anterior al evento que corrige ({previa['fecha']})")
        corrige_id = previa["id"]
    cur = con.execute("INSERT INTO bitacora_cartera (fecha, tipo, id_ref, titulo, resumen, estado, nota_vault, "
                      "corrige_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
                      (fecha, tipo, id_ref, titulo, resumen, estado, nota_vault, corrige_id))
    return obtener(con, cur.lastrowid)


def listar(con, tipos=None, desde=None, hasta=None, historial: bool = False, limite: int | None = None) -> dict:
    """Eventos de la mas reciente a la mas vieja (fecha y, en el mismo dia, orden de carga).
    Sin `historial`, solo las versiones vigentes (las filas que nadie corrigio).
    `ultimo`: el evento vigente mas reciente, sin filtros (la linea fija del panel)."""
    tipos = [t for t in (tipos or []) if t]
    for t in tipos:
        if t not in TIPOS:
            raise ValueError(f"tipo invalido: {t!r} (validos: {', '.join(TIPOS)})")
    desde = _fecha_filtro(desde, "desde")
    hasta = _fecha_filtro(hasta, "hasta")
    if limite is not None and limite < 1:
        raise ValueError("limite: tiene que ser 1 o mas")
    base = (f"SELECT {', '.join('b.' + c for c in _COLUMNAS)}, c.id FROM bitacora_cartera b "
            "LEFT JOIN bitacora_cartera c ON c.corrige_id = b.id")
    donde, params = [], []
    if not historial:
        donde.append("c.id IS NULL")
    if tipos:
        donde.append(f"b.tipo IN ({', '.join('?' * len(tipos))})")
        params += tipos
    if desde:
        donde.append("b.fecha >= ?")
        params.append(desde)
    if hasta:
        donde.append("b.fecha <= ?")
        params.append(hasta)
    sql = base + (" WHERE " + " AND ".join(donde) if donde else "") + " ORDER BY b.fecha DESC, b.id DESC"
    filas = [_fila(r) for r in con.execute(sql, params)]
    total = len(filas)
    if limite:
        filas = filas[:limite]
    ultimo = con.execute(base + " WHERE c.id IS NULL ORDER BY b.fecha DESC, b.id DESC LIMIT 1;").fetchone()
    return {"eventos": filas, "total": total, "ultimo": _fila(ultimo) if ultimo else None,
            "tipos": list(TIPOS), "estados": list(ESTADOS)}


def _fecha_filtro(valor, campo: str) -> str | None:
    if valor in (None, ""):
        return None
    try:
        return date.fromisoformat(str(valor)).isoformat()
    except ValueError:
        raise ValueError(f"{campo}: fecha invalida {valor!r} (formato AAAA-MM-DD)")
