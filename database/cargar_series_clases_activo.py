"""
PWOS -- series crudas para las series mensuales en USD por clase de activo
(v2.61, 2026-11-21; ticket del paso 3.2 de la asignacion estrategica). Toda la
historia en cada corrida (son chicas, y los cierres ajustados de los ETF se
reescalan hacia atras con cada dividendo: una revision pisa, ver upsert_serie).

| clave        | fuente                                   | que es                                   |
|--------------|------------------------------------------|------------------------------------------|
| sp500_tr     | yfinance ^SP500TR, cierre                | S&P 500 con dividendos reinvertidos      |
| acwi_tr      | yfinance ACWI, cierre AJUSTADO           | MSCI ACWI (ETF, neto de su costo)        |
| argt_tr      | yfinance ARGT, cierre AJUSTADO           | MSCI Argentina (ETF): control dividendos |
| us_cpi_nivel | FRED CPIAUCNS                            | CPI de EE.UU. en nivel, mensual          |
| pf_usd_bcra  | BCRA API v4, variable 1194               | plazo fijo en USD, personas humanas, TNA |

v2.68 (2026-11-25, ticket «Series de clases de activo v2»):

| clave                          | fuente                                | que es                            |
|--------------------------------|---------------------------------------|-----------------------------------|
| dgs10_pct, dgs20_pct           | FRED DGS10, DGS20                     | Tesoro de EE.UU. 10 y 20 anios    |
| ief_tr, tlt_tr                 | yfinance IEF, TLT, cierre AJUSTADO    | validacion de los sinteticos      |
| msci_argentina_usd_net         | MSCI, indice 903200, NETR, fin de mes | MSCI Argentina en USD con divid.  |
| ggal_ba_ars, ggal_adr_usd      | yfinance GGAL.BA y GGAL, cierre       | CCL implicito antes de 2013       |
| tasa_depositos_30d_pct         | BCRA API v4, variable 12              | plazo fijo en pesos a 30 dias     |
| idecba_caba_alquiler_2amb_ars  | GCBA datos abiertos, «alquileres»     | alquiler publicado, 2 ambientes   |
| idecba_caba_usados_2amb_*      | IDECBA, informes trimestrales (PDF)   | USD/m2 y unidad, 2 amb. usados    |

Informes de IDECBA: solo se bajan los trimestres que faltan en la base (mas las
publicaciones con el trimestre mal en la URL, que se leen de la portada); ver
real_estate_largo.py. El GCBA anual 2001-2015 es una carga unica
(cargar_real_estate_largo.py): esa fuente ya no se actualiza.

El resto de los insumos ya estaba en PWOS (tbill_3m, ust_10y_pct, riesgo_pais,
merval, msci_merval, USD_CCL de `precios`, UCEMA y Zonaprop): no se tocan.

Una fuente que falla no corta las demas: queda como error en
`indicadores_cargas` (origen 'clases_activo') y la corrida termina con codigo 1.
Antes de darla por fallida se reintenta (`ESPERAS_REINTENTO_SEG`): yfinance a
veces devuelve vacio un ticker que anda a los pocos minutos (paso con ^SP500TR
el 2026-11-21, en la primera carga en V:).

Uso:
    python cargar_series_clases_activo.py [--db RUTA] [--ensayo]
"""
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

import cargas_macro as cm
import configuracion
import indicadores_macro as im
import real_estate_largo as rel
from backup_sqlite import backup_consistente
from cargar_indicadores_macro import bcra_serie, fred_serie

DB_PATH = configuracion.ruta_db()
ORIGEN = "clases_activo"

YF_TOTAL_RETURN = {"sp500_tr": ("^SP500TR", False),          # ya es un indice de retorno total
                   "ggal_ba_ars": ("GGAL.BA", False),          # v2.68: cierres sin ajustar (CCL implicito)
                   "ggal_adr_usd": ("GGAL", False)}
YF_AJUSTADOS = {"acwi_tr": ("ACWI", True), "argt_tr": ("ARGT", True),   # cierre ajustado por dividendos
                "ief_tr": ("IEF", True), "tlt_tr": ("TLT", True)}
FRED = {"us_cpi_nivel": "CPIAUCNS", "dgs10_pct": "DGS10", "dgs20_pct": "DGS20"}
BCRA = {"pf_usd_bcra": (1194, None), "tasa_depositos_30d_pct": (12, "1998-01-01")}
MSCI = {"msci_argentina_usd_net": ("903200", "NETR")}
CLAVE_ALQUILER = "idecba_caba_alquiler_2amb_ars"
CLAVES_IDECBA = ("idecba_caba_usados_2amb_usd_m2", "idecba_caba_usados_2amb_unidad_usd")
CLAVES = (tuple(YF_TOTAL_RETURN) + tuple(YF_AJUSTADOS) + tuple(FRED) + tuple(BCRA) + tuple(MSCI)
          + (CLAVE_ALQUILER,) + CLAVES_IDECBA)
URL_MSCI = "https://app2.msci.com/products/service/index/indexmaster/getLevelDataForGraph"
MSCI_DESDE = "19981231"     # la fecha mas vieja que acepta la API (con NETR devuelve desde 2000-12)
# Esperas entre intentos de una misma fuente (3 intentos en total; peor caso ~1,5 min de espera).
ESPERAS_REINTENTO_SEG = (30, 60)


def yf_historia(ticker: str, ajustado: bool) -> list[tuple[str, float]]:
    """Cierres diarios de toda la historia. `ajustado`: el Close de yfinance con
    auto_adjust=True (dividendos y splits reinvertidos hacia atras)."""
    import yfinance as yf
    hist = yf.Ticker(ticker).history(period="max", auto_adjust=ajustado)
    if hist.empty:
        raise RuntimeError(f"yfinance no devolvio datos para {ticker}")
    return [(ts.date().isoformat(), float(c)) for ts, c in hist["Close"].dropna().items()]


def msci_historia(codigo: str, variante: str) -> list[tuple[str, float]]:
    """Cierres de fin de mes del indice en USD (API publica del sitio de MSCI)."""
    r = requests.get(URL_MSCI, params={"currency_symbol": "USD", "index_variant": variante,
                                       "start_date": MSCI_DESDE, "end_date": datetime.now().strftime("%Y%m%d"),
                                       "data_frequency": "END_OF_MONTH", "index_codes": codigo},
                     headers=rel.UA, timeout=60)
    r.raise_for_status()
    j = r.json()
    if j.get("msci_index_code") != codigo or "indexes" not in j:
        raise RuntimeError(f"MSCI respondio sin datos para {codigo}/{variante}: {str(j)[:200]}")
    return [(f"{str(x['calc_date'])[:4]}-{str(x['calc_date'])[4:6]}-{str(x['calc_date'])[6:8]}",
             float(x["level_eod"])) for x in j["indexes"]["INDEX_LEVELS"]]


def fuentes() -> dict:
    """{clave: funcion sin argumentos que devuelve [(fecha, valor)]}."""
    out = {}
    for clave, (ticker, ajustado) in {**YF_TOTAL_RETURN, **YF_AJUSTADOS}.items():
        out[clave] = lambda t=ticker, a=ajustado: yf_historia(t, a)
    for clave, serie in FRED.items():
        out[clave] = lambda s=serie: fred_serie(s, None)
    for clave, (var, desde) in BCRA.items():
        out[clave] = lambda v=var, d=desde: sorted(bcra_serie(v, d))
    for clave, (codigo, variante) in MSCI.items():
        out[clave] = lambda c=codigo, v=variante: msci_historia(c, v)
    out[CLAVE_ALQUILER] = rel.descargar_alquiler
    return out


def trimestres_cargados(db_path: Path) -> set[str]:
    """Meses 'AAAA-MM' de IDECBA que ya estan en la base (no se vuelven a bajar)."""
    con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        return {f[:7] for (f,) in con.execute("SELECT fecha FROM macro_historico WHERE clave = ?;",
                                               (CLAVES_IDECBA[0],))}
    finally:
        con.close()


def cargar_idecba(db_path: Path, lotes: dict, fallas: dict, descargar=None) -> None:
    """Informes trimestrales nuevos. Un trimestre que no valida queda como
    falla (con el detalle); los demas se cargan igual."""
    descargar = descargar or rel.descargar_idecba
    try:
        r = descargar(trimestres_cargados(db_path))
    except Exception as e:
        fallas[CLAVES_IDECBA[0]] = f"{type(e).__name__}: {e}"
        print(f"  FALLO IDECBA: {fallas[CLAVES_IDECBA[0]]}")
        return
    for clave, serie in rel.puntos_idecba(r["puntos"]).items():
        if serie:
            lotes[clave] = serie
    if r["problemas"]:
        fallas[CLAVES_IDECBA[0]] = "; ".join(r["problemas"])[:900]
        print(f"  IDECBA con problemas: {fallas[CLAVES_IDECBA[0]]}")
    print(f"  IDECBA: {len(r['puntos'])} informes leidos")


def con_reintentos(clave: str, fuente, esperas=ESPERAS_REINTENTO_SEG, dormir=time.sleep) -> list:
    """Corre `fuente()`; si falla o vuelve vacia, espera y reintenta. Si el
    ultimo intento tambien falla, propaga el error."""
    for intento, espera in enumerate((*esperas, None), start=1):
        try:
            serie = fuente()
            if not serie:
                raise RuntimeError("la fuente no devolvio puntos")
            return serie
        except Exception as e:
            if espera is None:
                raise
            print(f"  {clave}: intento {intento} fallo ({type(e).__name__}: {e}); reintento en {espera} s")
            dormir(espera)


def cargar(db_path: Path = DB_PATH, ensayo: bool = False) -> dict:
    lotes, fallas = {}, {}
    for clave, fuente in fuentes().items():
        try:
            lotes[clave] = con_reintentos(clave, fuente)
        except Exception as e:
            fallas[clave] = f"{type(e).__name__}: {e}"
            print(f"  FALLO {clave}: {fallas[clave]}")
    cargar_idecba(db_path, lotes, fallas)
    if not ensayo:
        destino = db_path.parent / "backups" / f"pwos_backup_pre-clases-activo_{datetime.now():%Y-%m-%d_%H%M%S}.db"
        destino.parent.mkdir(parents=True, exist_ok=True)
        backup_consistente(db_path, destino)
        print(f"Backup OK: {destino.name} (integrity_check=ok)")
    con = sqlite3.connect(db_path, isolation_level=None)
    resumen = {"cargadas": {}, "fallas": fallas}
    try:
        con.execute("BEGIN;")
        for clave, serie in lotes.items():
            r = im.upsert_serie(con, clave, serie, origen=ORIGEN)
            resumen["cargadas"][clave] = r
            print(f"  {clave}: {len(serie)} puntos {serie[0][0]}..{serie[-1][0]} -> nuevas {r['filas_nuevas']}, "
                  f"actualizadas {r['filas_actualizadas']}, sin cambio {r['sin_cambio']}")
        for clave, error in fallas.items():
            cm.registrar_error(con, [clave], ORIGEN, error)
        con.execute("ROLLBACK;" if ensayo else "COMMIT;")
        print("\nENSAYO: rollback, no se escribio nada." if ensayo else "\nCarga OK.")
    except Exception as e:
        con.execute("ROLLBACK;")
        print(f"\nCARGA ABORTADA, rollback aplicado. Motivo: {e}")
        raise
    finally:
        con.close()
    return resumen


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--ensayo", action="store_true", help="todo en una transaccion y ROLLBACK")
    a = ap.parse_args()
    sys.exit(1 if cargar(a.db, ensayo=a.ensayo)["fallas"] else 0)
