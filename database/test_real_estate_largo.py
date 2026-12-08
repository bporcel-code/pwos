"""
Casos de prueba de real_estate_largo.py (v2.68, 2026-11-25): resumen y
verificacion del CSV anual del GCBA, lectura de los informes trimestrales de
IDECBA en sus tres formatos (2016, 2017-2020-T1 y desde 2020-T2; nunca por
posicion: el par a estrenar/usados tiene que cerrar con un cuadro por
tamanio), trimestre de la portada, que informes se bajan, y el alquiler. Sin
red: textos y CSV armados en memoria con la forma de los reales.

Uso:
    python test_real_estate_largo.py      (o pytest)
"""
import real_estate_largo as rel


def _csv(filas: list[str]) -> bytes:
    return ("CALLE;NUMERO;M2;DOLARES;U_S_M2;AMBIENTES;BARRIO\n" + "\n".join(filas)).encode("latin-1")


def test_resumen_gcba_promedio_y_mediana_de_2_ambientes():
    r = rel.resumen_gcba(_csv(["A;1;50;100000;2000.0;2;PALERMO", "B;2;40;60000;1500.0;2;FLORES",
                               "C;3;45;90000;2000.0;2;BOEDO", "D;4;80;400000;5000,0;3;RECOLETA",
                               "E;5;;;;;"]))                       # fila vacia: no cuenta
    assert r["avisos"] == 4 and abs(r["usd_m2"] - 2625.0) < 1e-9
    assert r["unidad_2amb"] == 90000 and r["avisos_2amb"] == 3       # mediana, no promedio
    sin_amb = rel.resumen_gcba(_csv(["A;1;50;100000;2000.0;;PALERMO"]))
    assert sin_amb["unidad_2amb"] is None


def test_verificar_oficial_aborta_si_no_reproduce_la_serie_publicada():
    rel.verificar_oficial({2001: {"usd_m2": 890.9}, 2008: {"usd_m2": 1594.6}, 2013: {"usd_m2": 9999}})
    try:
        rel.verificar_oficial({2002: {"usd_m2": 520.0}})            # 3 % de diferencia
        raise AssertionError("tenia que abortar")
    except ValueError as e:
        assert "2002" in str(e)


def test_puntos_gcba_fechados_en_diciembre():
    p = rel.puntos_gcba({2009: {"usd_m2": 1692.84, "unidad_2amb": 80000.0},
                         2010: {"usd_m2": 1783.8, "unidad_2amb": 81200.0}})
    assert p["gcba_caba_oferta_usd_m2"] == [("2009-12-01", 1692.84), ("2010-12-01", 1783.8)]
    assert p["gcba_caba_2amb_unidad_usd"] == [("2010-12-01", 81200.0)]   # la mediana, solo desde 2010


# Informe 2017 a 2020-T1: cuadro con etiqueta + cuadros por tamanio en CUALQUIER orden.
TEXTO_2019 = """
2 ambientes a estrenar 3 266 0,4 45 /// 148 100 2 ambientes usados 2 831 -1,2 42 30 120 078
Promedio Ciudad 3.125 3.089 3,3
Promedio Ciudad 3.365 2.718 -0,5
Promedio Ciudad 3.266 2.831 -1,2
Promedio Ciudad 3.125 3.266 3.365
Promedio Ciudad 3.089 2.831 2.718
"""
# Informe desde 2020-T2: resumen de 6 cifras + cuadros por tamanio.
TEXTO_2026 = """
Total 3.105 3.215 3.349 2.561 2.343 2.160
Total 3.105 2.561 1,0 San Nicolas /// 1.950 -4,5
Total 3.215 2.343 1,4 Retiro /// 2.259 -2,5
Total 3.349 2.160 1,1
"""
# Informe 2016: la fila de la Ciudad compara con el anio anterior (anterior, actual, variacion).
TEXTO_2016 = """
2 ambientes a estrenar 2 .649 8,9 44 - 116 .774 3 ambientes a estrenar 2 .893 13,5 71 - 206 .546
2 ambientes usados 2 .393 5,4 43 26 102 .339 3 ambientes usados 2 .354 7,3 68 35 160 .495
Promedio Ciudad 2.434 2.649 8,9
Promedio Ciudad 2.270 2.393 5,4
"""


def test_cifras_idecba_formato_2017_2020_aunque_cambie_el_orden():
    c = rel.cifras_idecba(TEXTO_2019)
    assert c["problema"] is None and c["usados_2amb_usd_m2"] == 2831.0 and c["unidad_2amb_usd"] == 120078.0


def test_cifras_idecba_formato_desde_2020():
    c = rel.cifras_idecba(TEXTO_2026)
    assert c["problema"] is None and c["usados_2amb_usd_m2"] == 2343.0 and c["unidad_2amb_usd"] is None


def test_cifras_idecba_formato_2016_con_la_misma_variacion():
    c = rel.cifras_idecba(TEXTO_2016)
    assert c["problema"] is None and c["usados_2amb_usd_m2"] == 2393.0 and c["unidad_2amb_usd"] == 102339.0
    otra_variacion = TEXTO_2016.replace("2.393 5,4", "2.393 6,0")
    assert rel.cifras_idecba(otra_variacion)["usados_2amb_usd_m2"] is None


def test_cifras_idecba_sin_dato_si_los_cuadros_no_cierran():
    roto = TEXTO_2026.replace("Total 3.215 2.343 1,4", "Total 3.215 2.344 1,4")
    c = rel.cifras_idecba(roto)
    assert c["usados_2amb_usd_m2"] is None and "no aparece" in c["problema"]
    assert rel.cifras_idecba("texto sin cuadros")["problema"]


def test_unidad_descartada_si_el_m2_implicito_no_es_razonable():
    raro = TEXTO_2019.replace("42 30 120 078", "42 30 320 078")     # 113 m2 para un 2 ambientes: no
    c = rel.cifras_idecba(raro)
    assert c["usados_2amb_usd_m2"] == 2831.0 and c["unidad_2amb_usd"] is None


def test_trimestre_de_portada():
    assert rel.trimestre_de_portada("Dinámica del mercado de venta de departamentos. 1er. trimestre. Año 2016") == "2016-03"
    assert rel.trimestre_de_portada(":: Mayo de 2026 Dinámica ... 1er. trimestre de 2026 Informe 2030") == "2026-03"
    assert rel.trimestre_de_portada("3er trimestre de 2021") == "2021-09"
    assert rel.trimestre_de_portada("4to. trimestre de 2019") == "2019-12"
    assert rel.trimestre_de_portada("sin trimestre") is None


def test_que_informes_se_bajan():
    base = "https://www.estadisticaciudad.gob.ar/eyc/publicaciones/dinamica-del-mercado-de-venta-de-departamentos-"
    cargados = {"2019-06"}
    assert not rel.hay_que_bajar(base + "2do-trimestre-de-2019/", cargados)            # ya esta
    assert rel.hay_que_bajar(base + "3er-trimestre-de-2019/", cargados)                # falta
    assert rel.hay_que_bajar(base + "ciudad-de-buenos-aires-2do-trimestre-de-2021-2/", {"2021-06"})  # URL dudosa
    assert not rel.hay_que_bajar(base + "1er-trimestre-ano-2016/", set())              # antes del primero valido


def test_buscador_reintenta_un_500():
    import requests

    class Resp:
        def __init__(self, codigo, texto=""):
            self.status_code, self.text = codigo, texto

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"{self.status_code}")
    url = ("https://www.estadisticaciudad.gob.ar/eyc/publicaciones/"
           "dinamica-del-mercado-de-venta-de-departamentos-1er-trimestre-de-2017/")
    llamadas = []

    def obtener(u):
        llamadas.append(u)
        return Resp(500) if len(llamadas) == 1 else Resp(200, f'<a href="{url}">')
    esperas = []
    assert rel.publicaciones_idecba(obtener, dormir=esperas.append) == [url]
    assert esperas == [20] and len(llamadas) == len(rel.PAGINAS_BUSQUEDA) + 1
    try:
        rel.publicaciones_idecba(lambda u: Resp(500), dormir=lambda s: None)
        raise AssertionError("tres 500 seguidos tenian que propagarse")
    except requests.HTTPError:
        pass


def test_alquiler_de_2_ambientes():
    csv = "﻿anio;mes;ambientes;precio\n2010;3;1;1235\n2010;3;2;1725\n2026;8;2;811651\n2026;8;3;1271692\n"
    assert rel.alquiler_2amb(csv.encode("utf-8")) == [("2010-03-01", 1725.0), ("2026-08-01", 811651.0)]
    try:
        rel.alquiler_2amb(b"anio;mes;ambientes;precio\n2010;3;1;1235\n")
        raise AssertionError("tenia que fallar sin filas de 2 ambientes")
    except ValueError:
        pass


def main():
    pruebas = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    for p in pruebas:
        p()
        print(f"  OK  {p.__name__}")
    print(f"\nOK -- {len(pruebas)} casos de prueba de real_estate_largo (v2.68)")


if __name__ == "__main__":
    main()
