"""
Script de unica vez (v2.68, 2026-11-25): agrega al catalogo JSON
(catalogos/indicadores_catalogo.json, la siembra de bases nuevas y de la demo)
las 13 altas inactivas de migrar_v268_clases_activo_v2.py, al final.
Re-ejecutable.

Uso:  python catalogo_json_v268.py
"""
import json

from catalogo_json_v260 import RUTA, volcar
from migrar_v260_cierres_inmobiliarios import COLUMNAS
from migrar_v268_clases_activo_v2 import NUEVOS


def main():
    datos = json.loads(RUTA.read_text(encoding="utf-8"))
    ids = {e["id"] for e in datos}
    for fila in NUEVOS:
        if fila[0] not in ids:
            datos.append({c: v for c, v in zip(COLUMNAS, fila) if c != "max_dias_sin_dato"})
    RUTA.write_text(volcar(datos), encoding="utf-8")
    print(f"OK: {RUTA.name} con {len(datos)} indicadores")


if __name__ == "__main__":
    main()
