"""
Script de unica vez (v2.59, 2026-11-19): aplica al catalogo JSON
(catalogos/indicadores_catalogo.json, la siembra de bases nuevas y de la
demo) los mismos cambios que migrar_v259_zpindex_historia.py hace en la base:
las 6 altas de Zonaprop y Cordoba activa y primera. Re-ejecutable.

Uso:  python catalogo_json_v259.py [--verificar-ida-vuelta]
"""
import json
import sys
from pathlib import Path

from migrar_v259_zpindex_historia import (COLUMNAS, NUEVOS, ORDEN_CORDOBA_VENTA, REACTIVAR,
                                          SERIE_ORIGEN_CORDOBA)

RUTA = Path(__file__).parent / "catalogos" / "indicadores_catalogo.json"


def volcar(datos) -> str:
    return json.dumps(datos, ensure_ascii=False, indent=1) + "\n"


def main():
    crudo = RUTA.read_text(encoding="utf-8")
    datos = json.loads(crudo)
    if "--verificar-ida-vuelta" in sys.argv:
        print("ida y vuelta identica:", volcar(datos) == crudo)
        return
    lista = datos if isinstance(datos, list) else datos["indicadores"]
    ids = [e["id"] for e in lista]
    for e in lista:
        if e["id"] == REACTIVAR:
            e.update({"activo": 1, "orden": ORDEN_CORDOBA_VENTA, "serie_origen": SERIE_ORIGEN_CORDOBA})
    # Las altas van despues de Rosario (ultimo zpindex del archivo), sin max_dias_sin_dato (como los zpindex).
    pos = ids.index("zpindex_rosario_venta_usd_m2") + 1
    for fila in reversed(NUEVOS):
        if fila[0] in ids:
            continue
        entrada = {c: v for c, v in zip(COLUMNAS, fila) if c != "max_dias_sin_dato"}
        entrada["semaforo"] = None
        lista.insert(pos, entrada)
    RUTA.write_text(volcar(datos), encoding="utf-8")
    print(f"OK: {RUTA.name} con {len(lista)} indicadores")


if __name__ == "__main__":
    main()
