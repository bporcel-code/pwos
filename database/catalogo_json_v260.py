"""
Script de unica vez (v2.60, 2026-11-20): agrega al catalogo JSON
(catalogos/indicadores_catalogo.json, la siembra de bases nuevas y de la demo)
las 6 altas de migrar_v260_cierres_inmobiliarios.py, despues del ultimo
zpindex. Re-ejecutable.

Uso:  python catalogo_json_v260.py [--verificar-ida-vuelta]
"""
import json
import sys
from pathlib import Path

from migrar_v260_cierres_inmobiliarios import COLUMNAS, NUEVOS

RUTA = Path(__file__).parent / "catalogos" / "indicadores_catalogo.json"


def volcar(datos) -> str:
    return json.dumps(datos, ensure_ascii=False, indent=1) + "\n"


def main():
    crudo = RUTA.read_text(encoding="utf-8")
    datos = json.loads(crudo)
    if "--verificar-ida-vuelta" in sys.argv:
        print("ida y vuelta identica:", volcar(datos) == crudo)
        return
    ids = [e["id"] for e in datos]
    pos = max(i for i, e in enumerate(ids) if e.startswith("zpindex")) + 1
    for fila in reversed(NUEVOS):
        if fila[0] in ids:
            continue
        datos.insert(pos, {c: v for c, v in zip(COLUMNAS, fila) if c != "max_dias_sin_dato"})
    RUTA.write_text(volcar(datos), encoding="utf-8")
    print(f"OK: {RUTA.name} con {len(datos)} indicadores")


if __name__ == "__main__":
    main()
