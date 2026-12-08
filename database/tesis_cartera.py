"""
PWOS -- Tesis/metas de la cartera completa (2026-09-12, pedido del
usuario: "para plantear metas y objetivos" a nivel de todo el portafolio,
visible siempre en la solapa Dashboard). Wrapper delgado sobre
`tesis_bitacora.py` -- mismos campos que `tesis_bonos`/`tesis_acciones`
(tesis/riesgos/conviccion/estado + reflexion_final al cerrar), pero SIN
columna `ticker`: aca no hay nocion de "micro" -- esa granularidad ya
la cubren las otras 2 bitacoras. Cada fila es una entrada sobre la
cartera como un todo (ej. una meta de patrimonio, un cambio de
estrategia, una reflexion sobre asignacion de activos).

Bitacora cronologica: cerrar una entrada no la borra, le agrega
`reflexion_final` + `fecha_reflexion` (UPDATE de la misma fila). Sin
filtros server-side -- el front trae todo y filtra en JS, mismo
criterio que las otras 2 bitacoras.

`proxima_revision` (v2.74, 2026-12-08): fecha de la proxima revision de la
tesis; la tarjeta la marca cuando ya paso. Exclusiva de esta tabla, por eso
se maneja aca con una consulta propia despues del modulo compartido (mismo
patron que `contenedor_cobro` en tesis_inmuebles.py).
"""
from datetime import date

from tesis_bitacora import (
    VALORES_CONVICCION,
    VALORES_ESTADO,
    crear_tesis as _crear_tesis,
    actualizar_tesis as _actualizar_tesis,
    eliminar_tesis as _eliminar_tesis,
    listar_tesis as _listar_tesis,
)

TABLA = "tesis_cartera"


def _normalizar_fecha(valor: str | None) -> str | None:
    """"" -> None (borra); si no, tiene que ser AAAA-MM-DD valida."""
    if valor is None or not valor.strip():
        return None
    try:
        return date.fromisoformat(valor.strip()).isoformat()
    except ValueError:
        raise ValueError(f"proxima_revision invalida: {valor!r} (formato AAAA-MM-DD)")


def crear_tesis(con, *, fecha: str, tesis: str,
                riesgos: str | None = None, conviccion: str | None = None,
                proxima_revision: str | None = None) -> int:
    proxima = _normalizar_fecha(proxima_revision)  # valida antes de escribir
    tesis_id = _crear_tesis(con, TABLA, con_ticker=False, ticker=None, fecha=fecha,
                             tesis=tesis, riesgos=riesgos, conviccion=conviccion)
    if proxima is not None:
        con.execute(f"UPDATE {TABLA} SET proxima_revision = ? WHERE id = ?;", (proxima, tesis_id))
        con.commit()
    return tesis_id


def actualizar_tesis(con, tesis_id: int, **campos) -> None:
    campos.pop("ticker", None)
    proxima_revision = campos.pop("proxima_revision", None)
    proxima = _normalizar_fecha(proxima_revision) if proxima_revision is not None else None
    _actualizar_tesis(con, TABLA, tesis_id, con_ticker=False, **campos)
    if proxima_revision is not None:  # None = no tocar; "" = borrar
        con.execute(
            f"UPDATE {TABLA} SET proxima_revision = ?, actualizado_en = CURRENT_TIMESTAMP WHERE id = ?;",
            (proxima, tesis_id),
        )
        con.commit()


def eliminar_tesis(con, tesis_id: int) -> None:
    _eliminar_tesis(con, TABLA, tesis_id)


def listar_tesis(con) -> list[dict]:
    filas = _listar_tesis(con, TABLA, con_ticker=False)
    # Una base anterior a la v2.74 (p. ej. un demo.db viejo) no tiene la columna: sin fecha.
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({TABLA});")}
    proximas = (dict(con.execute(f"SELECT id, proxima_revision FROM {TABLA};").fetchall())
                if "proxima_revision" in cols else {})
    for fila in filas:
        fila["proxima_revision"] = proximas.get(fila["id"])
    return filas
