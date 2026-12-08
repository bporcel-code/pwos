"""
Casos de prueba de mantenimiento_backups.py. La logica de decision
(`planificar`) sin disco; la compresion/borrado en una carpeta temporal.

Uso:
    python test_mantenimiento_backups.py
"""
import gzip
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import mantenimiento_backups as mb

AHORA = datetime(2026, 9, 30, 20, 0)


def b(nombre, dias_atras, tipo=None, comprimido=False, horas=0):
    fecha = AHORA - timedelta(days=dias_atras, hours=horas)
    return mb.Backup(nombre, tipo or nombre.split("_2")[0], fecha, 1000, comprimido)


def test_clasificar_nombres_reales():
    x = mb.clasificar("pwos_backup_pre-indicadores-macro_2026-09-30_184012.db", 1, AHORA)
    assert (x.tipo, x.fecha, x.comprimido) == ("pwos_backup_pre-indicadores-macro", datetime(2026, 9, 30, 18, 40, 12), False)
    x = mb.clasificar("pwos.db.backup_migrar_v239_2026-09-29_184839.gz", 1, AHORA)
    assert x.tipo == "pwos.db.backup_migrar_v239" and x.comprimido
    x = mb.clasificar("pwos_backup_pre-correccion-pf-billetera-2026-09-06.db", 1, AHORA)
    assert x.tipo == "pwos_backup_pre-correccion-pf-billetera" and x.fecha == datetime(2026, 9, 6)
    x = mb.clasificar("pwos_backup_pre-banco-historico.db", 1, AHORA)     # sin fecha: usa mtime
    assert x.tipo == "pwos_backup_pre-banco-historico" and x.fecha == AHORA


def test_referencia_7_diarios_4_semanales_12_mensuales():
    # el backup del dia (precios) durante 400 dias
    t = mb.TIPO_REFERENCIA
    bs = [b(f"{t}_{i:03d}", i, tipo=t) for i in range(400)]
    plan = mb.planificar(bs, AHORA)
    conservados = [x for x in bs if plan[x.nombre] != "borrar"]
    assert all(plan[x.nombre] != "borrar" for x in bs[:7])
    viejos = [x for x in conservados if (AHORA - x.fecha).days > 6]
    # fuera de los 7: el ultimo de cada semana (4 semanas) o de cada mes (12 meses), nada de mas de ~1 anio
    for x in viejos:
        semana = max(y.fecha for y in bs if y.fecha.isocalendar()[:2] == x.fecha.isocalendar()[:2]) == x.fecha
        mes = max(y.fecha for y in bs if (y.fecha.year, y.fecha.month) == (x.fecha.year, x.fecha.month)) == x.fecha
        assert (semana and (AHORA - x.fecha).days <= 28) or (mes and (AHORA - x.fecha).days <= 372), x.nombre
    assert max((AHORA - x.fecha).days for x in conservados) <= 372
    assert 18 <= len(conservados) <= 24, len(conservados)


def test_otros_recurrentes_ultimos_3():
    bs = [b(f"pre-macro_{i:02d}", i + 2, tipo="pwos_backup_pre-indicadores-macro") for i in range(20)]
    plan = mb.planificar(bs, AHORA)
    assert [plan[x.nombre] != "borrar" for x in bs] == [True] * 3 + [False] * 17


def test_unico_30_dias_y_siempre_el_ultimo_de_cada_tipo():
    ancla = b("ancla_hoy", 0, tipo="ancla")                   # el mas nuevo de la carpeta (queda sin comprimir)
    bs = [b("migrar_v200_x", 200, tipo="migrar_v200"),        # unico y viejo, pero es el unico de su tipo
          b("migrar_v210_x", 10, tipo="migrar_v210"), ancla]
    plan = mb.planificar(bs, AHORA)
    assert plan["migrar_v200_x"] == "comprimir"                # nunca se queda un tipo sin backup
    assert plan["migrar_v210_x"] == "comprimir"
    bs = [b("corr_a", 31, tipo="corr"), b("corr_b", 31, tipo="corr", horas=1), ancla]   # mismo dia -> unico
    plan = mb.planificar(bs, AHORA)
    assert (plan["corr_a"], plan["corr_b"]) == ("comprimir", "borrar")             # el mas reciente queda
    bs = [b("corr_a", 29, tipo="corr"), b("corr_b", 29, tipo="corr", horas=1), ancla]
    plan = mb.planificar(bs, AHORA)
    assert (plan["corr_a"], plan["corr_b"]) == ("comprimir", "comprimir")          # dentro de los 30 dias


def test_menos_de_24h_no_se_borra_y_se_comprime_desde_2h():
    bs = [b("pre-x_a", 0, tipo="pre-x", horas=1), b("pre-x_b", 0, tipo="pre-x", horas=3),
          b("pre-x_c", 0, tipo="pre-x", horas=20), b("pre-x_d", 0, tipo="pre-x", horas=22),
          b("otro_hoy", 0, tipo="otro", horas=0.5)]
    plan = mb.planificar(bs, AHORA)
    assert plan["otro_hoy"] == "conservar"                     # el mas nuevo de la carpeta: sin comprimir
    assert plan["pre-x_a"] == "conservar"                      # menos de 2 h
    assert plan["pre-x_b"] == plan["pre-x_c"] == plan["pre-x_d"] == "comprimir"   # < 24 h: no se borra


def test_ya_comprimido_no_se_recomprime():
    plan = mb.planificar([b("pre-y_a.gz", 3, tipo="pre-y", comprimido=True)], AHORA)
    assert plan["pre-y_a.gz"] == "conservar"


def _base(d, nombre, filas, romper=False):
    con = sqlite3.connect(d / nombre)
    con.execute("CREATE TABLE t (x TEXT)")
    con.executemany("INSERT INTO t VALUES (?)", [("dato repetido " * 20,)] * filas)
    con.commit()
    con.close()
    if romper:
        datos = bytearray((d / nombre).read_bytes())
        datos[4096:8192] = bytes([0xFF]) * 4096                 # pagina de datos pisada
        (d / nombre).write_bytes(bytes(datos))


def test_aplicar_en_carpeta_temporal():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        _base(d, "pwos_backup_pre-z_2026-09-20_100000.db", 2000)   # recurrente, dentro de los 3: comprimir
        _base(d, "pwos_backup_pre-z_2026-09-30_190000.db", 2000)   # el mas nuevo de la carpeta: conservar
        _base(d, "pwos_backup_pre-w_2026-01-01_100000.db", 10)     # unico viejo pero ultimo de su tipo: comprimir
        _base(d, "pwos_backup_pre-w_2026-01-01_090000.db", 10)     # unico, > 30 dias, no es el ultimo: borrar
        (d / "notas.txt").write_text("no es un backup")              # se ignora

        sim = mb.ejecutar(d, aplicar=False, ahora=AHORA)
        assert (sim["borrar"], sim["comprimir"], sim["conservar"]) == (1, 2, 1), sim
        assert "integrity_check=ok" in sim["verificacion"] and sim["espacio"]["total_gb"] > 0
        assert len(list(d.iterdir())) == 5                          # la simulacion no toca nada

        r = mb.ejecutar(d, aplicar=True, ahora=AHORA)
        assert not r["errores"], r["errores"]
        nombres = sorted(p.name for p in d.iterdir())
        assert nombres == ["mantenimiento_backups.log", "notas.txt",
                           "pwos_backup_pre-w_2026-01-01_100000.db.gz",
                           "pwos_backup_pre-z_2026-09-20_100000.db.gz",
                           "pwos_backup_pre-z_2026-09-30_190000.db"], nombres
        restaurado = mb.descomprimir(d / "pwos_backup_pre-z_2026-09-20_100000.db.gz")
        con = sqlite3.connect(restaurado)
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2000
        con.close()
        assert r["mb_liberados"] > 0
        # segunda corrida, con el .db restaurado al lado de su .gz: no se
        # recomprime (pisaria el .gz) y no hay nada mas que hacer
        r2 = mb.ejecutar(d, aplicar=True, ahora=AHORA)
        assert (r2["borrar"], r2["comprimir"]) == (0, 0), r2
        assert (d / "pwos_backup_pre-z_2026-09-20_100000.db.gz").exists() and restaurado.exists()


def test_no_borra_nada_si_el_mas_nuevo_no_pasa_integrity_check():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        _base(d, "pwos_backup_pre-w_2026-01-01_090000.db", 10)     # se borraria
        _base(d, "pwos_backup_pre-w_2026-01-01_100000.db", 10)
        _base(d, "pwos_backup_pre-z_2026-09-30_190000.db", 2000, romper=True)   # el mas nuevo, roto
        r = mb.ejecutar(d, aplicar=True, ahora=AHORA)
        assert r["borrar"] == 0 and any("no se borra nada" in e for e in r["errores"]), r
        viejo = d / "pwos_backup_pre-w_2026-01-01_090000.db"
        assert viejo.exists() or viejo.with_name(viejo.name + ".gz").exists()   # sigue (comprimido o no)


def test_espacio_y_umbral():
    with tempfile.TemporaryDirectory() as d:
        e = mb.espacio(Path(d))
        assert e["umbral_gb"] == mb.UMBRAL_LIBRE_GB and e["bajo"] == (e["libre_gb"] < mb.UMBRAL_LIBRE_GB)


def test_gzip_corrupto_no_borra_el_original():
    with tempfile.TemporaryDirectory() as d:
        ruta = Path(d) / "pwos_backup_pre-q_2026-09-01_100000.db"
        ruta.write_bytes(b"x" * 10000)
        original = gzip.open
        # simula un .gz que al releerlo da menos bytes
        class Corto:
            def __init__(self, *a, **k): self.f = original(*a, **k); self.modo = a[1] if len(a) > 1 else k.get("mode", "rb")
            def __enter__(self): self.f.__enter__(); return self
            def __exit__(self, *a): return self.f.__exit__(*a)
            def write(self, x): return self.f.write(x)
            def read(self, n=-1):
                datos = self.f.read(n)
                return datos[:-1] if datos else datos
        mb.gzip.open = Corto
        try:
            try:
                mb._comprimir(ruta)
            except RuntimeError:
                pass
            else:
                raise AssertionError("deberia fallar la verificacion")
        finally:
            mb.gzip.open = original
        assert ruta.exists() and not ruta.with_name(ruta.name + ".gz").exists()


def main():
    pruebas = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    for p in pruebas:
        p()
        print(f"  OK  {p.__name__}")
    print(f"\nOK -- {len(pruebas)} casos de prueba de mantenimiento_backups.py")


if __name__ == "__main__":
    main()


def test_resumen_carpeta_sin_carpeta_no_inventa(tmp_path):
    r = mb.resumen_carpeta(tmp_path / "no_existe")
    assert r["libre_gb"] is None and r["bajo"] is False and r["backups"] == 0


def test_resumen_carpeta_cuenta_backups(tmp_path):
    (tmp_path / "pwos_backup_x_2026-12-08_120000.db").write_bytes(b"0" * 2_000_000)
    (tmp_path / "pwos_backup_y.db.tmp").write_bytes(b"0")
    (tmp_path / "otro.txt").write_text("x")
    r = mb.resumen_carpeta(tmp_path)
    assert r["backups"] == 1 and r["backups_mb"] == 2.0 and r["libre_gb"] is not None
