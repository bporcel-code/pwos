"""
Demo: comisiones ficticias del inversor ficticio (panel «Comisiones por broker»).

Carga en la base de la demo:
  - `aranceles_broker`: tarifas inventadas de "Broker A" (con asesor: general
    0,5 %, acordado 0,6 %, tope 1 %) y "Broker B" (sin asesor, mas barato), y
    los derechos de mercado de BYMA (publicos).
  - `costos_operacion`: el costo de cada compra/venta del inversor, deducido de
    su monto (la caja de la demo no cambia: el monto ya es lo pagado). Dos
    operaciones de Broker B se cobran por encima de su tarifa, para que la
    auditoria de la demo muestre el caso "cobrado de mas".

Datos ficticios: no salen de ningun tarifario real.
"""
CATEGORIA = {"accion": "renta_variable", "cedear": "renta_variable", "bono_soberano": "titulo_publico",
             "bono_provincial": "titulo_publico", "bono_cer": "titulo_publico", "on": "on", "lecap": "letra"}
IVA = {"renta_variable": 1, "titulo_publico": 0, "on": 0, "letra": 0}
DESDE = "2024-01-01"
NOTA = "ficticio (demo)"
TARIFAS = {  # broker -> perfil -> categoria -> (pct, pct_maximo)
    "Broker A": {"general": {"renta_variable": 0.5, "titulo_publico": 0.5, "on": 0.5, "letra": 0.2},
                 "acordado": {"renta_variable": 0.6, "titulo_publico": 0.6, "on": 0.6, "letra": 0.25},
                 "con_asesor": {"renta_variable": 1.0, "titulo_publico": 1.0, "on": 1.0, "letra": 1.0}},
    "Broker B": {"general": {"renta_variable": 0.3, "titulo_publico": 0.4, "on": 0.4, "letra": 0.15}},
}
DERECHOS = {"renta_variable": 0.05, "titulo_publico": 0.01, "on": 0.01, "letra": 0.001}
COBRADO_DE_MAS = 0.55          # % que cobra Broker B en las operaciones "de mas"
N_DE_MAS = (2, 5)              # indices (en orden de fecha) de las operaciones de Broker B cobradas de mas


def cargar(con, log=print) -> None:
    filas = []
    for broker, perfiles in TARIFAS.items():
        for perfil, cats in perfiles.items():
            for cat, v in cats.items():
                filas.append((broker, "comision", perfil, cat, "*", "secundario",
                              None if perfil == "con_asesor" else v, v if perfil == "con_asesor" else None,
                              IVA[cat], DESDE, "oficial" if perfil != "acordado" else "observado", NOTA))
    for cat, v in DERECHOS.items():
        filas.append(("BYMA", "derecho_mercado", "mercado", cat, "*", "secundario", v, None, IVA[cat], DESDE, "oficial", NOTA))
    con.executemany("INSERT INTO aranceles_broker (entidad, concepto, perfil, categoria, moneda, operacion, pct, pct_maximo, "
                    "iva, vigente_desde, fuente_tipo, notas) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", filas)

    ops = con.execute(
        "SELECT o.id, c.nombre, m.fecha, m.tipo, m.monto, m.moneda, a.tipo FROM operaciones_activos o "
        "JOIN movimientos m ON m.id = o.movimiento_id JOIN activos a ON a.id = o.activo_id "
        "JOIN contenedores c ON c.id = o.contenedor_id WHERE m.tipo IN ('compra_activo', 'venta_activo') AND m.monto > 0 "
        "ORDER BY m.fecha, o.id").fetchall()
    n_b, costos = 0, []
    for oid, broker, fecha, tipo, monto, moneda, tipo_activo in ops:
        cat = CATEGORIA.get(tipo_activo)
        if broker not in TARIFAS or cat is None:
            continue
        perfil = "acordado" if "acordado" in TARIFAS[broker] else "general"
        pct = TARIFAS[broker][perfil][cat]
        if broker == "Broker B":
            if n_b in N_DE_MAS:
                pct = COBRADO_DE_MAS
            n_b += 1
        iva = 0.21 if IVA[cat] else 0.0
        tot = (pct + DERECHOS[cat]) * (1 + iva) / 100
        bruto = monto / (1 + tot) if tipo == "compra_activo" else monto / (1 - tot)
        arancel, der = bruto * pct / 100, bruto * DERECHOS[cat] / 100
        costos.append((oid, moneda, round(bruto, 2), round(abs(monto - bruto), 2), round(arancel, 2),
                       round((arancel + der) * iva, 2), round(der, 2), moneda, "export", "secundario", NOTA))
    con.executemany("INSERT INTO costos_operacion (operacion_id, moneda, monto_bruto, costo_total, arancel, iva, "
                    "derechos_mercado, derechos_moneda, origen, operacion, fuente) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    costos)
    log(f"  comisiones ficticias: {len(filas)} tarifas, {len(costos)} operaciones con costo "
        f"({len(N_DE_MAS)} de Broker B cobradas de mas a proposito)")
