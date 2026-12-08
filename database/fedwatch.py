"""
FedWatch propio (v2.72, 2026-12-04; Comité 004, hipótesis «la Fed sube en los
próximos 6 meses"): probabilidades de cada reunión del FOMC a partir de los
precios de liquidación de los futuros de fed funds a 30 días de CME, con la
metodología de CME FedWatch. Una sola cuenta para la tarjeta de la EFFR
(próxima reunión, cargar_benchmarks_macro.obtener_fed) y para las reuniones de
los próximos 6 meses (cargar_indicadores_macro, tabla `fedwatch_reuniones` y
serie `fed_subas_6m`).

Metodología:
- Futuro del mes M: tasa implícita = 100 - precio = PROMEDIO de la tasa
  efectiva de los días del mes.
- La decisión rige desde el día SIGUIENTE a la reunión (implementation note
  de la Fed): en un mes con reunión el día d, d días a la tasa previa y N - d
  a la posterior -> posterior = (implícita × N - previa × d) / (N - d).
  (Hasta el 04-12 la cuenta contaba el día de la reunión con la tasa nueva.)
- Tasa previa: la 1ra reunión usa la EFFR vigente (arreglo del 30-09, bug A:
  el futuro del mes anterior puede promediar otra reunión). Las siguientes, el
  futuro del mes anterior si ese mes no tiene reunión y es posterior a la
  reunión anterior (una medición limpia); si no, la posterior esperada de la
  reunión anterior (encadenado).
- Reunión en los últimos 2 días del mes: la posterior es el futuro del mes
  siguiente (si ese mes no tiene reunión).
- Probabilidades: árbol binario de CME. Cada reunión mueve m = (posterior -
  previa) / 0,25 escalones: piso(m) con probabilidad 1 - (m - piso) y piso + 1
  con (m - piso); se combina con la distribución de la reunión anterior. Los
  rangos y baja / sin cambio / suba son contra el rango objetivo VIGENTE.

Calendario: el oficial de la Fed (federalreserve.gov/monetarypolicy/
fomccalendars.htm). Si la página no responde, el de la librería cme-fedwatch
marcado como respaldo (al 04-12 la librería tenía mal la última reunión de 2027:
08-12 en vez de 16/17-11).
"""
from __future__ import annotations

import calendar
import math
import re
from datetime import date

FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
ESCALON = 0.25
MESES_EN = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}
MESES_EN |= {k[:3]: v for k, v in list(MESES_EN.items())}
_CONTRATO = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


# ------------------------------------------------------------ calendario
def parsear_calendario(html: str) -> list[dict]:
    """[{fecha: date (día de la decisión), sep: bool}] de la página oficial.
    Cada año es un bloque «AAAA FOMC Meetings»; cada reunión, un mes
    (`fomc-meeting__month`, p. ej. «March» o «Apr/May») y unos días
    (`fomc-meeting__date`, p. ej. «17-18*» o «30-1»; * = con proyecciones)."""
    out = []
    marcas = [(m.start(), int(m.group(1))) for m in re.finditer(r"(\d{4}) FOMC Meetings", html)]
    for k, (ini, anio) in enumerate(marcas):
        fin = marcas[k + 1][0] if k + 1 < len(marcas) else len(html)
        bloque = html[ini:fin]
        meses = re.findall(r'fomc-meeting__month[^>]*>\s*(?:<strong>)?\s*([^<]+?)\s*<', bloque)
        dias = re.findall(r'fomc-meeting__date[^>]*>\s*([^<]+?)\s*<', bloque)
        # Un año sin ningún «*» todavía no tiene marcadas las reuniones con proyecciones: sep = None.
        hay_marcas = any(d.strip().endswith("*") for d in dias)
        for mes_txt, dia_txt in zip(meses, dias):
            if not re.match(r"^\d{1,2}(-\d{1,2})?\*?$", dia_txt.strip()):
                continue                      # «(notation vote)», «(unscheduled)», etc.
            mes_fin = mes_txt.split("/")[-1].strip().lower()
            if mes_fin not in MESES_EN:
                continue
            dia_fin = int(dia_txt.strip().rstrip("*").split("-")[-1])
            out.append({"fecha": date(anio, MESES_EN[mes_fin], dia_fin),
                        "sep": dia_txt.strip().endswith("*") if hay_marcas else None})
    return sorted(out, key=lambda r: r["fecha"])


def calendario_fomc(timeout: int = 30) -> tuple[list[dict], str]:
    """(reuniones, origen): origen 'oficial' (página de la Fed) o 'respaldo'
    (lista de cme-fedwatch, sin marca de proyecciones) si la página falla."""
    try:
        import requests
        r = requests.get(FOMC_URL, headers={"User-Agent": "Mozilla/5.0 (PWOS fedwatch)"}, timeout=timeout)
        r.raise_for_status()
        reuniones = parsear_calendario(r.text)
        if len(reuniones) >= 8:
            return reuniones, "oficial"
    except Exception:
        pass
    from cme_fedwatch.fomc import FOMC_MEETINGS
    return [{"fecha": f, "sep": None} for f in FOMC_MEETINGS], "respaldo"


# ------------------------------------------------------------ cuenta
def contrato(d: date) -> str:
    """Clave de CME del mes: 'DEC 26'."""
    return f"{_CONTRATO[d.month - 1]} {d.year % 100:02d}"


def _mes_siguiente(d: date) -> date:
    return date(d.year + d.month // 12, d.month % 12 + 1, 1)


def _mes_anterior(d: date) -> date:
    return date(d.year - (d.month == 1), (d.month - 2) % 12 + 1, 1)


def rango(lower_bps: int) -> str:
    return f"{lower_bps / 100:.2f}%-{(lower_bps + 25) / 100:.2f}%"


def cadena(settle: dict[str, float], reuniones: list[date], effr: float, target_low_pct: float) -> list[dict]:
    """Una fila por reunión de `reuniones` (en orden, todas futuras), hasta la
    primera sin futuro en `settle` ({'DEC 26': 95.9275, ...}). Ver el
    docstring del módulo."""
    meses_con_reunion = {(r.year, r.month) for r in reuniones}
    base = round(target_low_pct * 100)
    dist = {0: 1.0}
    out, previa_post, mes_previo = [], None, None
    for k, reu in enumerate(reuniones):
        clave = contrato(reu)
        if clave not in settle:
            break
        n = calendar.monthrange(reu.year, reu.month)[1]
        implicita = 100.0 - settle[clave]
        # tasa previa
        if k == 0:
            previa, origen_previa = effr, "EFFR vigente"
        else:
            ant = _mes_anterior(reu)
            limpio = ((ant.year, ant.month) not in meses_con_reunion and contrato(ant) in settle
                      and (ant.year, ant.month) > mes_previo)
            if limpio:
                previa, origen_previa = 100.0 - settle[contrato(ant)], f"futuro {contrato(ant)}"
            else:
                previa, origen_previa = previa_post, "encadenada"
        # tasa posterior
        sig = _mes_siguiente(reu)
        if n - reu.day <= 2 and contrato(sig) in settle and (sig.year, sig.month) not in meses_con_reunion:
            post, origen_post = 100.0 - settle[contrato(sig)], f"futuro {contrato(sig)}"
        else:
            post, origen_post = (implicita * n - previa * reu.day) / (n - reu.day), f"futuro {clave}"
        m = (post - previa) / ESCALON
        piso = math.floor(m)
        p = m - piso
        nueva: dict[int, float] = {}
        for c, q in dist.items():
            for paso, pp in ((piso, 1.0 - p), (piso + 1, p)):
                if pp > 0:
                    nueva[c + paso] = nueva.get(c + paso, 0.0) + q * pp
        dist = {c: q for c, q in nueva.items() if q > 1e-9}
        probs = {rango(base + 25 * c): round(q * 100, 1) for c, q in sorted(dist.items()) if q * 100 >= 0.05}
        out.append({
            "reunion": reu.isoformat(), "contrato": clave,
            "tasa_previa": round(previa, 4), "origen_previa": origen_previa,
            "tasa_implicita_post": round(post, 4), "origen_post": origen_post,
            "movimientos": round(m, 4),
            "prob_baja": round(sum((q for c, q in dist.items() if c < 0), 0.0) * 100, 1),
            "prob_sin_cambio": round(dist.get(0, 0.0) * 100, 1),
            "prob_suba": round(sum((q for c, q in dist.items() if c > 0), 0.0) * 100, 1),
            "probabilidades": probs,
            "mas_probable": rango(base + 25 * max(dist, key=dist.get)),
        })
        previa_post, mes_previo = post, (reu.year, reu.month)
    return out


def subas_esperadas(filas: list[dict], effr: float) -> float | None:
    """(tasa implícita después de la última reunión - EFFR) / 0,25."""
    return (filas[-1]["tasa_implicita_post"] - effr) / ESCALON if filas else None


def sumar_meses(d: date, meses: int) -> date:
    y, m = divmod(d.month - 1 + meses, 12)
    anio, mes = d.year + y, m + 1
    return date(anio, mes, min(d.day, calendar.monthrange(anio, mes)[1]))
