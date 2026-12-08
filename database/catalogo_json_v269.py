"""
Script de unica vez (v2.69, 2026-11-26): agrega al catalogo JSON
(catalogos/indicadores_catalogo.json, la siembra de bases nuevas y de la demo)
las 4 altas de migrar_v269_brechas_cambiarias.py, al final, y la serie_origen
nueva de la brecha CCL/MEP (las anotaciones no van: son de cada usuario).
Re-ejecutable.

Uso:  python catalogo_json_v269.py
"""
import json

from catalogo_json_v260 import RUTA, volcar
from migrar_v260_cierres_inmobiliarios import COLUMNAS
from migrar_v269_brechas_cambiarias import CCL_ID, CCL_SERIE_ORIGEN, NUEVOS


def main():
    datos = json.loads(RUTA.read_text(encoding="utf-8"))
    ids = {e["id"] for e in datos}
    for fila in NUEVOS:
        if fila[0] not in ids:
            datos.append({c: v for c, v in zip(COLUMNAS, fila) if c != "max_dias_sin_dato"})
    for e in datos:
        if e["id"] == CCL_ID:
            e["serie_origen"] = CCL_SERIE_ORIGEN
    RUTA.write_text(volcar(datos), encoding="utf-8")
    print(f"OK: {RUTA.name} con {len(datos)} indicadores")


if __name__ == "__main__":
    main()
