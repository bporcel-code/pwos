"""
PWOS -- auditoria de comisiones: tarifario publicado (`aranceles_broker`)
contra lo cobrado (`costos_operacion`), operacion por operacion (ticket
"Comisiones por broker", etapa 3). Solo lee; no escribe nada.

Para cada compra/venta con costo:
  - categoria de tarifa: por tipo de activo, salvo `comisiones.
    categoria_por_ticker` en la configuracion (Boncaps -> titulo publico);
  - referencia: cuenta con asesor (`comisiones.con_asesor`) -> lo 'acordado'
    si hay fila para la fecha, si no la tarifa 'general'; sin asesor -> la
    'general'. Tope: el 'con_asesor' (o el "hasta X %" de la general);
  - arancel esperado = bruto x % (letras con TNA: x dias al vencimiento / 365;
    con minimo si lo hay) contra el arancel cobrado. Tolerancia: maximo entre
    0,02 % del bruto y ARS 10 (en USD, al MEP del dia) -> 'coincide', si no
    'cobrado_de_mas' / 'cobrado_de_menos'; por encima del tope -> 'sobre_tope';
    una tarifa que solo publica un tope ("hasta 1 %") -> 'dentro_del_tope';
  - derechos de mercado contra el cuadro de BYMA de la fecha (con o sin IVA:
    hay brokers que los informan con su IVA adentro);
  - no se audita (y se lista aparte): 'tarifa_asumida' (la formula confirmada
    con boletos: coincide por construccion), 'sin_desglose' (el broker da solo
    el total, sin el cuadro de derechos de esa epoca) y
    'sin_tarifario' (no hay version del tarifario para la fecha).

Resumen por broker: auditadas, % que coincide, cobrado de mas (USD), costo del
asesor (lo cobrado menos la tarifa general) y la alerta "revisar / reclamar"
(cobrado de mas > `comisiones.alerta_cobrado_de_mas_usd` o algo sobre el tope).

Uso (parado en database/): python auditoria_comisiones.py [--db COPIA.db] [--detalle]
"""
import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path

import configuracion
from dashboard import precio_fx_historico

RV, TP, ON, LE = "renta_variable", "titulo_publico", "on", "letra"
CATEGORIA_POR_TIPO = {"accion": RV, "cedear": RV, "bono_soberano": TP, "bono_provincial": TP, "bono_cer": TP,
                      "on": ON, "lecap": LE}
TOL_PCT = 0.02      # % del bruto
TOL_ARS = 10.0
AUDITADAS = ("coincide", "cobrado_de_mas", "cobrado_de_menos", "dentro_del_tope", "sobre_tope")


def _cfg():
    return configuracion.get("comisiones", default={}) or {}


def _aranceles(con):
    cols = [r[1] for r in con.execute("PRAGMA table_info(aranceles_broker)")]
    return [dict(zip(cols, r)) for r in con.execute("SELECT * FROM aranceles_broker")]


def _vigente(filas, entidad, concepto, perfil, categoria, moneda, operacion, fecha):
    cand = [f for f in filas if f["entidad"] == entidad and f["concepto"] == concepto and f["perfil"] == perfil
            and f["categoria"] == categoria and f["operacion"] == operacion and f["moneda"] in (moneda, "*")
            and f["vigente_desde"] <= fecha <= (f["vigente_hasta"] or "9999-12-31")]
    pool = [f for f in cand if f["moneda"] == moneda] or cand   # la moneda exacta gana sobre '*'
    return max(pool, key=lambda f: f["vigente_desde"]) if pool else None


def _vencimiento(con, activo_id, nombre):
    v = con.execute("SELECT MAX(fecha_pago) FROM cronograma_pagos_bonos WHERE activo_id = ?", (activo_id,)).fetchone()[0]
    if v:
        return v
    m = re.findall(r"(\d{2})/(\d{2})/(\d{2,4})", nombre or "")
    if m:
        d, mth, y = m[-1]
        return f"{int(y) + 2000 if len(y) == 2 else int(y):04d}-{mth}-{d}"
    return None


def _pct_de(fila, con, activo_id, nombre, fecha):
    """(% esperado, explicacion) de una fila de tarifa; (None, motivo) si no se puede."""
    if fila is None:
        return None, "sin tarifario de la fecha"
    if fila["pct"] is not None:
        return fila["pct"], f"{fila['pct']} %"
    if fila["tna"] is not None:
        venc = _vencimiento(con, activo_id, nombre)
        if not venc:
            return None, "TNA sin fecha de vencimiento"
        dias = (date.fromisoformat(venc) - date.fromisoformat(fecha)).days
        return fila["tna"] * dias / 365, f"{fila['tna']} % TNA x {dias} dias / 365"
    return None, f"solo tope {fila['pct_maximo']} %"


def auditar(con) -> dict:
    cfg = _cfg()
    override = cfg.get("categoria_por_ticker", {})
    asesor = set(cfg.get("con_asesor", []))
    umbral = float(cfg.get("alerta_cobrado_de_mas_usd", 10))
    tarifas = _aranceles(con)
    filas = con.execute(
        "SELECT o.id, c.nombre, m.fecha, a.id, a.ticker, a.nombre, a.tipo, m.tipo, co.moneda, co.monto_bruto, co.arancel, "
        "co.iva, co.derechos_mercado, co.derechos_moneda, co.costo_total, co.origen, co.operacion, co.fuente "
        "FROM costos_operacion co JOIN operaciones_activos o ON o.id = co.operacion_id "
        "JOIN movimientos m ON m.id = o.movimiento_id JOIN activos a ON a.id = o.activo_id "
        "JOIN contenedores c ON c.id = o.contenedor_id ORDER BY c.nombre, m.fecha, o.id").fetchall()
    resultados, avisos = [], []
    for (oid, broker, fecha, activo_id, ticker, nombre, tipo_activo, tipo_mov, moneda, bruto, arancel, iva, der, der_mon,
         total, origen, operacion, fuente) in filas:
        cat = override.get(ticker) or CATEGORIA_POR_TIPO.get(tipo_activo)
        if tipo_activo == "lecap" and ticker[:1] == "T" and ticker not in override:
            avisos.append(f"{ticker}: 'lecap' que empieza con T y no esta en comisiones.categoria_por_ticker (¿Boncap?)")
        mep = precio_fx_historico(con, "USD_MEP", fecha)
        a_usd = (lambda x: None if x is None else (x if moneda != "ARS" else (x / mep if mep else None)))
        r = dict(operacion_id=oid, broker=broker, fecha=fecha, ticker=ticker, categoria=cat, operacion=operacion,
                 tipo="compra" if tipo_mov == "compra_activo" else "venta", moneda=moneda, bruto=bruto, arancel=arancel,
                 origen=origen, fuente_cobro=fuente, con_asesor=broker in asesor)
        tol = max((bruto or 0) * TOL_PCT / 100, TOL_ARS if moneda == "ARS" else (TOL_ARS / mep if mep else 0.01))
        r["tolerancia"] = round(tol, 2)
        if origen == "tarifa_asumida":
            r["estado"] = "tarifa_asumida"
        elif arancel is None or bruto is None:
            r["estado"] = "sin_desglose"
        elif cat is None:
            r["estado"] = "sin_tarifario"
            r["explicacion"] = f"tipo de activo '{tipo_activo}' sin categoria de tarifa"
        else:
            general = _vigente(tarifas, broker, "comision", "general", cat, moneda, operacion, fecha)
            acordado = _vigente(tarifas, broker, "comision", "acordado", cat, moneda, operacion, fecha) if r["con_asesor"] else None
            ref, perfil = (acordado, "acordado") if acordado else (general, "general")
            tope_f = _vigente(tarifas, broker, "comision", "con_asesor", cat, moneda, operacion, fecha) if r["con_asesor"] else None
            tope = (tope_f or {}).get("pct_maximo") or (general or {}).get("pct_maximo")
            pct, expl = _pct_de(ref, con, activo_id, nombre, fecha)
            r.update(perfil_referencia=perfil if ref else None, pct_referencia=pct, explicacion=expl, tope_pct=tope,
                     fuente_tarifa=(ref or {}).get("fuente_archivo"), fuente_tipo_tarifa=(ref or {}).get("fuente_tipo"))
            if pct is not None:
                esperado = bruto * pct / 100
                if ref.get("minimo") and moneda == "ARS":
                    esperado = max(esperado, ref["minimo"])
                dif = arancel - esperado
                r.update(esperado=round(esperado, 2), diferencia=round(dif, 2), diferencia_usd=a_usd(dif),
                         estado="coincide" if abs(dif) <= tol else ("cobrado_de_mas" if dif > 0 else "cobrado_de_menos"))
            elif tope is not None:
                r["estado"] = "dentro_del_tope"
            else:
                r["estado"] = "sin_tarifario"
            if tope is not None and arancel > bruto * tope / 100 + tol:
                r["estado"] = "sobre_tope"
                r["diferencia"] = round(arancel - bruto * tope / 100, 2)
                r["diferencia_usd"] = a_usd(r["diferencia"])
            # costo del asesor: lo cobrado menos la tarifa general (si la general tiene un % para la fecha)
            if r["con_asesor"] and general is not None:
                pg, _ = _pct_de(general, con, activo_id, nombre, fecha)
                if pg is not None:
                    r["sobre_general_usd"] = a_usd(arancel - bruto * pg / 100)
        # derechos de mercado contra BYMA
        dm = _vigente(tarifas, "BYMA", "derecho_mercado", "mercado", cat, moneda, "secundario", fecha) if cat else None
        if der is None or bruto is None or operacion == "licitacion":
            r["derechos_estado"] = "no_aplica" if operacion == "licitacion" else "sin_desglose"
        elif dm is None:
            r["derechos_estado"] = "sin_tarifario"
        else:
            base = bruto * dm["pct"] / 100
            if der_mon != moneda:
                base = base * mep if (moneda == "USD" and der_mon == "ARS" and mep) else None
            tol_d = max(abs(base or 0) * 0.02, TOL_ARS if der_mon == "ARS" else 0.02)   # 2 % del concepto (redondeos)
            ok = base is not None and (abs(der - base) <= tol_d or (dm["iva"] and abs(der - base * 1.21) <= tol_d))
            r["derechos_estado"] = "coincide" if ok else "distinto"
            r["derechos_esperado"] = None if base is None else round(base, 2)
        resultados.append(r)
    return {"operaciones": resultados, "resumen": _resumen(resultados, umbral), "avisos": sorted(set(avisos))}


def _resumen(resultados, umbral):
    por = defaultdict(lambda: defaultdict(float))
    for r in resultados:
        p = por[r["broker"]]
        p["operaciones"] += 1
        p[r["estado"]] += 1
        if r["estado"] in AUDITADAS:
            p["auditadas"] += 1
        if r["estado"] in ("cobrado_de_mas", "sobre_tope") and r.get("diferencia_usd"):
            p["cobrado_de_mas_usd"] += r["diferencia_usd"]
        if r["estado"] == "cobrado_de_menos" and r.get("diferencia_usd"):
            p["cobrado_de_menos_usd"] += r["diferencia_usd"]
        if r.get("sobre_general_usd") is not None:
            p["costo_asesor_usd"] += r["sobre_general_usd"]
        if r.get("derechos_estado") == "distinto":
            p["derechos_distintos"] += 1
    out = {}
    for b, p in sorted(por.items()):
        aud = int(p["auditadas"])
        motivos = []
        if p["cobrado_de_mas_usd"] > umbral:
            motivos.append(f"cobrado de mas USD {p['cobrado_de_mas_usd']:.2f} (> {umbral:g})")
        if p["sobre_tope"]:
            motivos.append(f"{int(p['sobre_tope'])} operacion(es) por encima del tope publicado")
        out[b] = {
            "operaciones": int(p["operaciones"]), "auditadas": aud,
            "coinciden": int(p["coincide"] + p["dentro_del_tope"]),
            "pct_coinciden": round((p["coincide"] + p["dentro_del_tope"]) / aud * 100, 1) if aud else None,
            "cobrado_de_mas": int(p["cobrado_de_mas"]), "cobrado_de_menos": int(p["cobrado_de_menos"]),
            "sobre_tope": int(p["sobre_tope"]),
            "cobrado_de_mas_usd": round(p["cobrado_de_mas_usd"], 2), "cobrado_de_menos_usd": round(p["cobrado_de_menos_usd"], 2),
            "costo_asesor_usd": round(p["costo_asesor_usd"], 2),
            "sin_tarifario": int(p["sin_tarifario"]), "tarifa_asumida": int(p["tarifa_asumida"]),
            "sin_desglose": int(p["sin_desglose"]), "derechos_distintos": int(p["derechos_distintos"]),
            "alerta": "revisar / reclamar: " + "; ".join(motivos) if motivos else None,
        }
    return out


def _imprimir(res, detalle=False):
    print("RESUMEN POR BROKER")
    for b, s in res["resumen"].items():
        print(f"  {b:<18} ops {s['operaciones']:>3} | auditadas {s['auditadas']:>3} | coinciden {s['coinciden']:>3} "
              f"({s['pct_coinciden']}%) | de mas {s['cobrado_de_mas']} (USD {s['cobrado_de_mas_usd']}) | de menos "
              f"{s['cobrado_de_menos']} (USD {s['cobrado_de_menos_usd']}) | sobre tope {s['sobre_tope']} | costo asesor USD "
              f"{s['costo_asesor_usd']} | sin tarifario {s['sin_tarifario']} | tarifa asumida {s['tarifa_asumida']} | "
              f"sin desglose {s['sin_desglose']} | derechos distintos {s['derechos_distintos']}")
        if s["alerta"]:
            print(f"    ALERTA: {s['alerta']}")
    for a in res["avisos"]:
        print(f"  AVISO: {a}")
    print("\nNO COINCIDEN (auditadas)")
    for r in res["operaciones"]:
        if r["estado"] in ("cobrado_de_mas", "cobrado_de_menos", "sobre_tope") or (detalle and r["estado"] not in ("coincide",)):
            print(f"  {r['broker'][:11]:<11} {r['fecha']} {r['ticker']:<6} {r['categoria'] or '-':<14} {r['operacion']:<10} "
                  f"{r['estado']:<17} bruto {r['bruto']} arancel {r['arancel']} esperado {r.get('esperado')} "
                  f"({r.get('perfil_referencia')}: {r.get('explicacion')}) dif {r.get('diferencia')} {r['moneda']}")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=configuracion.ruta_db())
    ap.add_argument("--detalle", action="store_true")
    a = ap.parse_args()
    con = sqlite3.connect(f"file:{a.db.as_posix()}?mode=ro", uri=True)
    try:
        _imprimir(auditar(con), a.detalle)
    finally:
        con.close()
