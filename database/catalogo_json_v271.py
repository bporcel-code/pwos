"""
Script de unica vez (v2.71, 2026-12-04): agrega al catalogo JSON
(catalogos/indicadores_catalogo.json, la siembra de bases nuevas y de la demo)
las 9 altas de migrar_v271_vix_dxy_tasas_ar.py, al final (las anotaciones no
van: son de cada usuario). Re-ejecutable.

Uso:  python catalogo_json_v271.py
"""
import json

from catalogo_json_v260 import RUTA, volcar
from migrar_v260_cierres_inmobiliarios import COLUMNAS
from migrar_v271_vix_dxy_tasas_ar import NUEVOS


def main():
    datos = json.loads(RUTA.read_text(encoding="utf-8"))
    ids = {e["id"] for e in datos}
    for fila in NUEVOS:
        if fila[0] not in ids:
            datos.append({c: v for c, v in zip(COLUMNAS, fila) if c != "max_dias_sin_dato" or v is not None})
    RUTA.write_text(volcar(datos), encoding="utf-8")
    print(f"OK: {RUTA.name} con {len(datos)} indicadores")


if __name__ == "__main__":
    main()
