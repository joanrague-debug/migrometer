#!/usr/bin/env python3
"""Migrometer ES · barrido diario automático (GitHub Actions + API de Claude).

Busca en la prensa española las llegadas irregulares desde el último barrido,
añade solo lo que tiene una fuente leída de verdad y actualiza docs/data.json.

Reglas que el propio programa hace cumplir (no se fía solo del modelo):
- Cada report debe llevar una URL que la búsqueda o la lectura web haya devuelto
  realmente en esta ejecución. Si no, se descarta (nada inventado).
- Una misma URL nunca puede contar dos veces; un medio solo tiene un report por
  llegada (una actualización sustituye a la anterior).
- Nunca se borra nada. Los eventos marcados "approx" (decisión editorial) no se
  modifican: como mucho se les añade un report de un medio nuevo.
- Prensa ("events") y cifras oficiales ("official") nunca se mezclan.
- Si algo falla, no se escribe nada y lastSweepDate no avanza: el siguiente
  barrido recupera los días pendientes.

Uso:  ANTHROPIC_API_KEY=... python3 tools/barrido_api.py [--dry-run]
"""
import json, os, re, subprocess, sys, time, urllib.error, urllib.request
import datetime as dt
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "docs", "data.json")
TZ = ZoneInfo("Europe/Madrid")
MODEL = os.environ.get("MODEL") or "claude-sonnet-5-5"
API_VERSION = os.environ.get("ANTHROPIC_VERSION") or "2026-10-21"
MAX_DAYS = 21
DRY = "--dry-run" in sys.argv

ZONES = ["el-hierro", "la-palma", "la-gomera", "tenerife", "gran-canaria", "fuerteventura", "lanzarote", "canarias",
         "ceuta", "melilla", "almeria", "alboran", "granada", "malaga", "cadiz", "huelva", "murcia", "alicante",
         "valencia", "formentera", "ibiza", "cabrera", "mallorca", "menorca", "baleares", "otras"]
ISLANDS = {"canarias": ["el-hierro", "la-palma", "la-gomera", "tenerife", "gran-canaria", "fuerteventura", "lanzarote"],
           "baleares": ["formentera", "ibiza", "cabrera", "mallorca", "menorca"]}
REGION = {z: g for g, zs in ISLANDS.items() for z in zs + [g]}
BOATS = ["cayuco", "patera", "neumática", "lancha", "embarcación", "a nado", "valla terrestre", "otro", ""]
STAT_INT = ["deaths", "missing", "women", "minors", "men", "pregnant", "injured"]
OFF_KEYS = ["canarias", "ceuta_mar", "ceuta_tierra", "melilla_mar", "melilla_tierra", "peninsula", "baleares"]

LOG = []
def log(msg):
    LOG.append(msg); print(msg, flush=True)


def now_iso():
    return dt.datetime.now(TZ).replace(microsecond=0).isoformat()


def norm_url(u):
    u = (u or "").strip()
    u = re.sub(r"#.*$", "", u)
    u = re.sub(r"[?&](utm_[^=&]+|amp|outputType)=[^&]*", "", u)
    u = re.sub(r"/amp/?$", "", u)
    u = re.sub(r"^https?://(www\.|m\.)?", "", u, flags=re.I)
    return u.rstrip("/").lower()


def is_date(s):
    return isinstance(s, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) is not None


def as_int(v):
    if isinstance(v, bool): return None
    if isinstance(v, int) and v >= 0: return v
    if isinstance(v, float) and v.is_integer() and v >= 0: return int(v)
    return None


# ───────────────────────── Llamada a la API ─────────────────────────
def api(messages, system, tools):
    body = json.dumps({"model": MODEL, "max_tokens": 16000, "system": system,
                       "messages": messages, "tools": tools}).encode()
    for attempt in range(4):
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST", headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": API_VERSION,
            "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf8", "replace")[:500]
            if e.code in (429, 500, 502, 503, 529) and attempt < 3:
                log(f"API {e.code}, reintento en {30 * (attempt + 1)} s"); time.sleep(30 * (attempt + 1)); continue
            raise SystemExit(f"Error de la API ({e.code}): {txt}")
        except urllib.error.URLError as e:
            if attempt < 3: time.sleep(20); continue
            raise SystemExit(f"Sin conexión con la API: {e}")


def collect_urls(content, seen):
    """Guarda todas las URL que la búsqueda o la lectura web han devuelto de verdad."""
    for b in content:
        t = b.get("type")
        if t == "web_search_tool_result" and isinstance(b.get("content"), list):
            for r in b["content"]:
                if r.get("url"): seen.add(norm_url(r["url"]))
        elif t == "web_fetch_tool_result":
            c = b.get("content") or {}
            if c.get("type") == "web_fetch_result" and c.get("url"): seen.add(norm_url(c["url"]))


def run_model(system, prompt):
    tools = [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 30,
         "user_location": {"type": "approximate", "country": "ES", "timezone": "Europe/Madrid"}},
        {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 30, "max_content_tokens": 25000},
    ]
    messages = [{"role": "user", "content": prompt}]
    seen, usage = set(), {"input_tokens": 0, "output_tokens": 0, "searches": 0}
    for _ in range(12):
        r = api(messages, system, tools)
        u = r.get("usage") or {}
        usage["input_tokens"] += u.get("input_tokens", 0) or 0
        usage["output_tokens"] += u.get("output_tokens", 0) or 0
        usage["searches"] += ((u.get("server_tool_use") or {}).get("web_search_requests", 0) or 0)
        collect_urls(r.get("content", []), seen)
        messages.append({"role": "assistant", "content": r.get("content", [])})
        if r.get("stop_reason") == "pause_turn":
            continue  # el servidor pausa los turnos largos: se reenvía tal cual para continuar
        text = "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text")
        return text, seen, usage
    raise SystemExit("El modelo no terminó tras 12 continuaciones")


def parse_json(text):
    m = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
    raw = m[-1] if m else text[text.find("{"): text.rfind("}") + 1]
    try:
        return json.loads(raw)
    except Exception as e:
        raise SystemExit(f"La respuesta no es un JSON válido: {e}\n{text[-1500:]}")


# ───────────────────────── Instrucciones ─────────────────────────
SYSTEM = """Eres el documentalista del panel «Migrometer ES», que cuenta las llegadas irregulares de personas migrantes a España según la prensa española. Trabajas en español.
REGLA ABSOLUTA 1: NO INVENTES NUNCA ninguna cifra, fecha, fuente ni URL. Solo vale lo que está escrito en una noticia que hayas abierto o visto en los resultados de búsqueda. Cada report debe llevar la URL exacta de la noticia.
REGLA ABSOLUTA 2: UNA MISMA NOTICIA O LLEGADA NUNCA PUEDE SUMAR DOS VECES.

FUENTES: televisiones (RTVE, RTVC, Antena 3, laSexta, Telecinco, Cuatro, Canal Sur, IB3, À Punt, 7TV Murcia, RTVCE, TV Melilla) y periódicos y agencias españoles (EFE, Europa Press, Atlántico Hoy, Canarias7, La Provincia, El Día, Diario de Avisos, El País, El Mundo, ABC, La Vanguardia, 20minutos, elDiario.es, Cadena SER, El Faro de Ceuta, El Faro de Melilla, Diario de Almería, Ideal, La Verdad, Información, Diario de Mallorca, Última Hora, Diario de Ibiza, Europa Sur…). Una noticia que cita a Salvamento Marítimo o a la Delegación del Gobierno sobre una llegada concreta es prensa.
PRIORIDAD: Canarias (por islas), Ceuta y Melilla; sin olvidar Almería, Granada/Motril, Málaga, Cádiz/Estrecho, Huelva, Alborán, Murcia, Alicante, Valencia y Baleares.
BÚSQUEDA: busca por zona y por día («cayuco La Restinga», «patera Almería», «llegan migrantes Lanzarote», «Salvamento Marítimo rescata patera Baleares», «fallecidos cayuco», «naufragio patera»…). Abre con web_fetch las noticias para leer la fecha real y las cifras exactas. Descarta artículos antiguos reindexados.

MODELO DE DATOS (un evento por llegada, o por jornada en una zona):
{"id":"ev-AAAAMMDD-<zona>" (si ya existe otro de esa zona y día y es una llegada distinta: -2, -3…), "date":"AAAA-MM-DD" (fecha de la LLEGADA), "time":"HH:MM" o "", "zone": una de [el-hierro, la-palma, la-gomera, tenerife, gran-canaria, fuerteventura, lanzarote, canarias, ceuta, melilla, almeria, alboran, granada, malaga, cadiz, huelva, murcia, alicante, valencia, formentera, ibiza, cabrera, mallorca, menorca, baleares, otras], "boatType": uno de [cayuco, patera, neumática, lancha, embarcación, a nado, valla terrestre, otro] o "", "sm": true si la noticia menciona Salvamento Marítimo/Salvamar/Guardamar, si no null, "notes": texto breve y factual, "reports":[REPORT,…]}
REPORT = {"source": medio (y agencia entre paréntesis si la cita, p. ej. "Canarias7 (EFE)"), "url": URL exacta, "count": entero de personas llegadas con vida, "boats": entero o null, "note": opcional, "stats": {"deaths","missing","women","minors","men","pregnant","injured": enteros exactos; "nationalities":[{"country":..., "count": entero o null}]} (omite stats si no hay)}
- «Al menos», «casi», «unos», «más de», «aproximadamente» NO son cifras exactas: no las pongas en count; cítalas en note.
- Varias fuentes con cifras distintas para la misma llegada = varios reports del MISMO evento (el panel calcula la media).
- Un mismo medio, un solo report por evento. Dos medios con el mismo teletipo = dos reports del mismo evento.
- No crees un evento genérico "canarias"/"baleares" si hay eventos por isla ese día. No crees un evento de jornada y a la vez eventos sueltos de la misma zona y día.
- Las crónicas que repiten cifras de días ya registrados no son eventos nuevos. Los balances anuales de prensa no son eventos.
- Fallecidos: muertos en una embarcación que llega o es rescatada por servicios españoles, o cuerpos hallados en costas o aguas españolas. Sin supervivientes: count 0 y stats.deaths.
- No registres salidas frustradas, interceptaciones fuera de España ni rescates sin llegada a España.

CIFRAS OFICIALES (aparte, nunca mezcladas con la prensa): si el Ministerio del Interior ha publicado un informe quincenal de inmigración irregular posterior al último guardado (https://www.interior.gob.es/opencms/es/prensa/balances-e-informes/), léelo con web_fetch (es un PDF) y devuélvelo en "official" con esta forma: {"source":"Ministerio del Interior · Informe quincenal de inmigración irregular","url":URL del PDF,"from":"AAAA-01-01","to":fecha de corte,"provisional":true,"total":{"v","prev"},"maritime":{"v","prev"},"land":{"v","prev"},"rows":[{"key":"canarias","label":"Canarias (marítima)","group":"canarias","v","prev"},{"key":"ceuta_mar","label":"Ceuta (marítima)","group":"ceuta",…},{"key":"ceuta_tierra","label":"Ceuta (terrestre)","group":"ceuta",…},{"key":"melilla_mar","label":"Melilla (marítima)","group":"melilla",…},{"key":"melilla_tierra","label":"Melilla (terrestre)","group":"melilla",…},{"key":"peninsula","label":"Península (marítima)","group":"peninsula",…},{"key":"baleares","label":"Baleares (marítima)","group":"peninsula",…}]}. Si no puedes leer alguna cifra con seguridad, no lo devuelvas.

RESPUESTA FINAL: termina con un único bloque ```json con {"events":[…], "official":[…], "summary":"resumen breve en español: periodo, llegadas por zona y fecha, víctimas, discrepancias, noticias descartadas y por qué"}.
En "events" pon SOLO los eventos nuevos y los ya existentes a los que añadas o corrijas reports (con su mismo id y la lista completa de reports que conozcas). Si no encuentras nada nuevo, devuelve "events": []."""


def build_prompt(data, start, end):
    lo = (dt.date.fromisoformat(start) - dt.timedelta(days=1)).isoformat()
    known = []
    for e in data["events"]:
        if e.get("date", "") >= lo:
            known.append({"id": e["id"], "date": e["date"], "zone": e.get("zone"), "boatType": e.get("boatType"),
                          "approx": bool(e.get("approx")),
                          "reports": [{"source": r.get("source"), "url": r.get("url"), "count": r.get("count")}
                                      for r in e.get("reports", [])]})
    last_off = max((o.get("to", "") for o in data.get("official", [])), default="ninguno")
    return (f"Hoy es {dt.datetime.now(TZ).date().isoformat()} (hora de Madrid).\n"
            f"Periodo a revisar: del {start} al {end}, ambos incluidos.\n"
            f"Último informe oficial guardado: corte a {last_off}.\n\n"
            "Eventos ya registrados en ese periodo (no los dupliques; si una URL ya figura, esa noticia ya está contada):\n"
            + json.dumps(known, ensure_ascii=False) +
            "\n\nHaz el barrido y responde con el bloque JSON final.")


# ───────────────────────── Validación y fusión ─────────────────────────
def clean_report(r, seen, used):
    if not isinstance(r, dict): return None, "report no válido"
    url = (r.get("url") or "").strip()
    src = (r.get("source") or "").strip()
    if not url.startswith("https://") or not src: return None, f"sin URL https o sin medio: {url or src}"
    if norm_url(url) not in seen: return None, f"URL no devuelta por la búsqueda (descartada): {url}"
    out = {"source": src[:120], "url": url}
    c = as_int(r.get("count"))
    if c is not None: out["count"] = c
    b = as_int(r.get("boats"))
    out["boats"] = b
    if r.get("note"): out["note"] = str(r["note"])[:600]
    st = r.get("stats")
    if isinstance(st, dict):
        s2 = {k: as_int(st[k]) for k in STAT_INT if as_int(st.get(k)) is not None}
        nats = []
        for n in st.get("nationalities") or []:
            if isinstance(n, dict) and n.get("country"):
                nats.append({"country": str(n["country"])[:80], "count": as_int(n.get("count"))})
        if nats: s2["nationalities"] = nats
        if s2: out["stats"] = s2
    if "count" not in out and not out.get("stats"):
        return None, f"sin cifra exacta: {url}"
    return out, None


def merge(data, res, seen, start, end):
    evs = data["events"]
    by_id = {e["id"]: e for e in evs}
    used = {}  # url normalizada -> id del evento
    for e in evs:
        for r in e.get("reports", []):
            used.setdefault(norm_url(r.get("url")), e["id"])
    lo = (dt.date.fromisoformat(start) - dt.timedelta(days=1)).isoformat()
    added, updated = [], []
    for ne in res.get("events") or []:
        if not isinstance(ne, dict): continue
        date, zone = ne.get("date"), ne.get("zone")
        if not is_date(date) or not (lo <= date <= end):
            log(f"· Descartado (fecha fuera del periodo): {ne.get('id')} {date}"); continue
        if zone not in ZONES:
            log(f"· Descartado (zona desconocida): {ne.get('id')} {zone}"); continue
        reps = []
        for r in ne.get("reports") or []:
            cr, why = clean_report(r, seen, used)
            if why: log("· " + why); continue
            reps.append(cr)
        if not reps:
            log(f"· Descartado (sin reports válidos): {ne.get('id')}"); continue
        eid = ne.get("id") if isinstance(ne.get("id"), str) else ""
        cur = by_id.get(eid)
        if cur and (cur.get("date") != date or cur.get("zone") != zone):
            cur = None; eid = ""  # el id no corresponde: se trata como nuevo
        if cur is None:
            # ¿alguna de sus URL ya cuenta en otro evento? Entonces es la misma noticia: se suma a ese evento.
            hit = next((used[norm_url(r["url"])] for r in reps if norm_url(r["url"]) in used), None)
            if hit:
                cur = by_id[hit]
                if cur.get("date") != date or REGION.get(cur.get("zone"), cur.get("zone")) != REGION.get(zone, zone):
                    log(f"· Descartado (noticia ya contada en {hit}): {ne.get('id')}"); continue
        if cur is None:
            reg = REGION.get(zone, zone)
            same_day = [e for e in evs if e.get("date") == date]
            if zone in ISLANDS and any(e.get("zone") in ISLANDS[zone] for e in same_day):
                log(f"· Descartado (evento genérico {zone} con eventos por isla el {date})"); continue
            if zone in REGION and zone not in ISLANDS and any(e.get("zone") == reg for e in same_day):
                log(f"· Aviso: hay un evento genérico «{reg}» el {date}; revisar si es el mismo recuento")
            base = f"ev-{date.replace('-', '')}-{zone}"; eid = base; k = 2
            while eid in by_id: eid = f"{base}-{k}"; k += 1
            ev = {"id": eid, "date": date, "time": ne.get("time") if isinstance(ne.get("time"), str) and re.fullmatch(r"\d{2}:\d{2}", ne.get("time") or "") else "",
                  "zone": zone, "boatType": ne.get("boatType") if ne.get("boatType") in BOATS else "",
                  "sm": True if ne.get("sm") is True else None, "notes": str(ne.get("notes") or "")[:1500],
                  "reports": [], "createdAt": now_iso()}
            for r in reps:
                u = norm_url(r["url"])
                if u in used: continue
                if any(x["source"] == r["source"] for x in ev["reports"]): continue
                ev["reports"].append(r); used[u] = eid
            if ev["reports"]:
                evs.append(ev); by_id[eid] = ev; added.append(ev)
            continue
        # Evento existente: añadir o sustituir reports
        changed = False
        for r in reps:
            u = norm_url(r["url"])
            if u in used and used[u] != cur["id"]:
                log(f"· Report descartado (URL ya contada en {used[u]}): {r['url']}"); continue
            same = next((i for i, x in enumerate(cur["reports"]) if x.get("source") == r["source"] or norm_url(x.get("url")) == u), None)
            if cur.get("approx"):
                if same is None:
                    cur["reports"].append(r); used[u] = cur["id"]; changed = True
                continue
            if same is None:
                cur["reports"].append(r); changed = True
            elif cur["reports"][same] != r:
                cur["reports"][same] = r; changed = True
            used[u] = cur["id"]
        if changed:
            if not cur.get("approx"):
                if ne.get("notes") and len(str(ne["notes"])) > len(cur.get("notes") or ""): cur["notes"] = str(ne["notes"])[:1500]
                if cur.get("sm") is None and ne.get("sm") is True: cur["sm"] = True
                if not cur.get("boatType") and ne.get("boatType") in BOATS: cur["boatType"] = ne["boatType"]
            updated.append(cur)
    return added, updated


def check_official(o, seen, have):
    try:
        if not isinstance(o, dict) or not is_date(o.get("to")) or o["to"] in have: return None
        if not str(o.get("url", "")).startswith("https://") or norm_url(o["url"]) not in seen: return None
        rows = {r["key"]: r for r in o.get("rows", []) if isinstance(r, dict) and r.get("key") in OFF_KEYS}
        if set(rows) != set(OFF_KEYS): return None
        tv = as_int(o["total"]["v"])
        if tv is None or sum(as_int(rows[k]["v"]) or 0 for k in OFF_KEYS) != tv: return None
        o["from"] = o["to"][:4] + "-01-01"; o["provisional"] = True
        return o
    except Exception:
        return None


# ───────────────────────── Programa ─────────────────────────
def main():
    if not os.environ.get("ANTHROPIC_API_KEY"): raise SystemExit("Falta el secreto ANTHROPIC_API_KEY")
    data = json.load(open(DATA, encoding="utf8"))
    today = dt.datetime.now(TZ).date()
    last = data.get("lastSweepDate")
    if not is_date(last):
        last = max((e["date"] for e in data["events"]), default=(today - dt.timedelta(days=1)).isoformat())
    start = dt.date.fromisoformat(last)
    end = min(today, start + dt.timedelta(days=MAX_DAYS - 1))
    start_s, end_s = start.isoformat(), end.isoformat()
    log(f"Barrido del {start_s} al {end_s} · modelo {MODEL}")

    text, seen, usage = run_model(SYSTEM, build_prompt(data, start_s, end_s))
    res = parse_json(text)
    added, updated = merge(data, res, seen, start_s, end_s)

    have = {o.get("to") for o in data.get("official", [])}
    new_off = [o for o in (check_official(o, seen, have) for o in res.get("official") or []) if o]
    for o in new_off: data["official"].append(o)
    data["official"].sort(key=lambda o: o.get("to", ""))

    data["lastSweepDate"] = end_s
    data["updatedAt"] = now_iso()
    cost = usage["input_tokens"] / 1e6 * 2 + usage["output_tokens"] / 1e6 * 10 + usage["searches"] * 0.01
    log(f"Eventos nuevos: {len(added)} · actualizados: {len(updated)} · informes oficiales nuevos: {len(new_off)}")
    for e in added + updated:
        log(f"  {e['date']} {e['zone']}: " + ", ".join(f"{r['source']} {r.get('count', '—')}" for r in e["reports"]))
    log(f"Uso: {usage['input_tokens']} tokens de entrada, {usage['output_tokens']} de salida, {usage['searches']} búsquedas "
        f"(≈ {cost:.2f} $ con tarifas de Sonnet 5.5; orientativo)")
    log("Resumen del modelo: " + str(res.get("summary", ""))[:3000])

    if DRY:
        log("Prueba (--dry-run): no se escribe nada"); return
    with open(DATA, "w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True); f.write("\n")
    subprocess.run([sys.executable, os.path.join(ROOT, "tools", "seo.py"), "docs"], cwd=ROOT, check=True)
    sm = os.environ.get("GITHUB_STEP_SUMMARY")
    if sm:
        with open(sm, "a", encoding="utf8") as f: f.write("## Barrido Migrometer\n\n```\n" + "\n".join(LOG) + "\n```\n")


if __name__ == "__main__":
    main()
