"""
Script de unica vez (v2.70, 2026-11-26): agrega al catalogo JSON
(catalogos/indicadores_catalogo.json, la siembra de bases nuevas y de la demo)
las 12 altas de migrar_v270_flujos_dolares.py, al final, con el `grafico` de
las que van en barras (las anotaciones no van: son de cada usuario).
Re-ejecutable.

Uso:  python catalogo_json_v270.py
"""
import json

from catalogo_json_v260 import RUTA, volcar
from migrar_v260_cierres_inmobiliarios import COLUMNAS
from migrar_v270_flujos_dolares import GRAFICOS, NUEVOS


def main():
    datos = json.loads(RUTA.read_text(encoding="utf-8"))
    ids = {e["id"] for e in datos}
    for fila in NUEVOS:
        if fila[0] not in ids:
            e = {c: v for c, v in zip(COLUMNAS, fila) if c != "max_dias_sin_dato"}
            if fila[0] in GRAFICOS:
                e["grafico"] = GRAFICOS[fila[0]]
            datos.append(e)
    RUTA.write_text(volcar(datos), encoding="utf-8")
    print(f"OK: {RUTA.name} con {len(datos)} indicadores")


if __name__ == "__main__":
    main()
