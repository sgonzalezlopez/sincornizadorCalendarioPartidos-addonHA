"""
Vigilancia de cambios en la web de SIDGAD (la que usa la FMP).

El 9/12/2026 SIDGAD cambió cómo se pide el permiso a la API y el sincronizador
dejó de funcionar. Para detectarlo y arreglarlo rápido la próxima vez:

  capture()  descarga el portal y el JavaScript de SIDGAD y extrae la parte que
             habla con la API (permiso y construcción de URLs).
  compare()  la compara con la referencia guardada (la última que funcionaba)
             y devuelve un diff legible.
  check()    lo anterior + aviso al móvil una sola vez por cada cambio nuevo.

La referencia se guarda en la base de datos. Se actualiza sola la primera vez
y, después, a mano desde el panel («Marcar como referencia») una vez arreglado.
"""

import difflib
import hashlib
import re
from datetime import datetime, timezone

import fetch

# Ficheros de SIDGAD que se vigilan: core lleva el permiso y la llamada a la API;
# league monta las peticiones de calendario.
WATCHED_JS = ("sidgad-core.js", "sidgad-league.js")

# Palabras que delatan código relacionado con la API, por si cambia la estructura
# del fichero y ya no existe la sección "/* ===== API ===== */".
_API_WORDS = re.compile(
    r"sg_token|PERMISO|permiso|api\.sidgad|SIDGAD_API_CONFIG|[?&]st=|&se=|sv=|jwt|"
    r"fetch\(|XMLHttpRequest|headers|credentials|crypto|subtle|/calendar/|/leagues/",
)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _script_headers(cfg):
    h = fetch._headers(cfg)
    h.update({"Accept": "*/*", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"})
    h.pop("Origin", None)
    return h


def extract_api_section(js, max_lines=260):
    """La parte del JavaScript que trata con la API, como texto comparable."""
    lines = js.splitlines()
    # 1) Sección marcada por SIDGAD
    start = next((i for i, l in enumerate(lines) if re.search(r"=+\s*API\s*=+", l)), None)
    if start is not None:
        end = next((j for j in range(start + 1, len(lines))
                    if re.search(r"/\*\s*=+", lines[j])), len(lines))
        return "\n".join(lines[start:min(end, start + max_lines)]).strip()
    # 2) Si no existe: ventanas de ±6 líneas alrededor de las palabras clave
    keep = set()
    for i, l in enumerate(lines):
        if _API_WORDS.search(l):
            keep.update(range(max(0, i - 6), min(len(lines), i + 7)))
    out, prev = [], None
    for i in sorted(keep):
        if prev is not None and i != prev + 1:
            out.append("  /* … */")
        out.append(lines[i])
        prev = i
        if len(out) >= max_lines:
            break
    return "\n".join(out).strip()


def capture(cfg, session=None):
    """Foto actual de la web de SIDGAD en lo que afecta al sincronizador."""
    s = session or fetch.new_session()
    first = cfg["teams"][0]["leagues"][0] if cfg.get("teams") and cfg["teams"][0]["leagues"] else ""
    r = s.get(f'{cfg["portal_url"]}?liga={first}&vista=calendar',
              headers=fetch._headers(cfg), timeout=30)
    if r.status_code != 200:
        raise fetch.FmpError(f"El portal respondió {r.status_code}.")
    html = r.text
    m = fetch._CFG_RE.search(html)
    snap = {
        "captured": _now(),
        "api_config": m.group(1) if m else "(no encontrado)",
        "scripts": [],
        "files": {},
    }
    for src in re.findall(r'<script[^>]*src="([^"]+)"', html):
        name = src.split("?")[0].rsplit("/", 1)[-1]
        v = re.search(r"[?&]v=(\d+)", src)
        snap["scripts"].append(f"{name}" + (f"?v={v.group(1)}" if v else ""))
        if name in WATCHED_JS:
            url = src if src.startswith("http") else ("https:" + src if src.startswith("//")
                                                      else cfg["origin"] + "/" + src.lstrip("/"))
            rj = s.get(url, headers=_script_headers(cfg), timeout=30)
            if rj.status_code == 200:
                snap["files"][name] = {
                    "url": url,
                    "version": v.group(1) if v else "",
                    "sha": _sha(rj.text),
                    "api_section": extract_api_section(rj.text),
                }
            else:
                snap["files"][name] = {"url": url, "error": f"HTTP {rj.status_code}"}
    return snap


def version_date(v):
    try:
        return (datetime.fromtimestamp(int(v), timezone.utc).astimezone()
                .strftime("%d/%m/%Y %H:%M"))
    except (TypeError, ValueError):
        return "?"


def compare(ref, cur):
    """Diferencias relevantes entre la referencia y la foto actual.
    Devuelve {changed, summary:[...], diff: str}."""
    summary, diffs = [], []
    if not ref:
        return {"changed": False, "summary": ["Sin referencia guardada."], "diff": ""}
    if ref.get("api_config") != cur.get("api_config"):
        summary.append("Ha cambiado SIDGAD_API_CONFIG (url, cliente, versión o token).")
        diffs.append(_udiff(ref.get("api_config", ""), cur.get("api_config", ""),
                            "SIDGAD_API_CONFIG"))
    for name in sorted(set(ref.get("files", {})) | set(cur.get("files", {}))):
        a, b = ref.get("files", {}).get(name, {}), cur.get("files", {}).get(name, {})
        if not b:
            summary.append(f"{name} ya no se carga en el portal.")
            continue
        if "error" in b:
            summary.append(f"{name}: no se pudo descargar ({b['error']}).")
            continue
        if a.get("api_section") != b.get("api_section"):
            d = _udiff(a.get("api_section", ""), b.get("api_section", ""), name)
            n = sum(1 for l in d.splitlines() if l[:1] in "+-" and l[:3] not in ("+++", "---"))
            summary.append(f"{name}: CAMBIA el código de la API ({n} líneas; versión del "
                           f"{version_date(b.get('version'))}).")
            diffs.append(d)
        elif a.get("sha") != b.get("sha"):
            summary.append(f"{name}: nueva versión ({version_date(b.get('version'))}), "
                           "pero sin cambios en la parte de la API.")
    relevant = any("CAMBIA" in x or "SIDGAD_API_CONFIG" in x or "ya no se carga" in x
                   for x in summary)
    return {"changed": relevant, "summary": summary or ["Sin cambios."],
            "diff": "\n".join(diffs)}


def _udiff(a, b, name):
    return "".join(difflib.unified_diff(
        (a + "\n").splitlines(True), (b + "\n").splitlines(True),
        fromfile=f"{name} (referencia)", tofile=f"{name} (actual)", n=3))


def check(store, cfg, notify_fn=None, session=None):
    """Captura, compara con la referencia y avisa una vez por cada cambio nuevo.
    Guarda la última captura para el panel. Devuelve (snapshot, comparación)."""
    cur = capture(cfg, session)
    ref = store.get_value("sidgad_ref")
    if not ref:
        store.set_value("sidgad_ref", cur)  # primera vez: esta es la referencia
        ref = cur
    cmp_ = compare(ref, cur)
    store.set_value("sidgad_last", {"snapshot": cur, "compare": cmp_})
    if cmp_["changed"]:
        key = _sha(cmp_["diff"] + "|".join(cmp_["summary"]))
        if store.get_value("sidgad_notified") != key:
            store.set_value("sidgad_notified", key)
            if notify_fn:
                body = ("Ha cambiado la parte de la web de SIDGAD que usa el sincronizador. "
                        "Si la sincronización falla, este es el motivo probable.\n\n"
                        + "\n".join("• " + x for x in cmp_["summary"])
                        + "\n\nPanel → Diagnóstico → «Descargar informe» y pásaselo a Claude.\n\n"
                        + cmp_["diff"][:2500])
                notify_fn(cfg, "SIDGAD ha cambiado su web", body)
    return cur, cmp_


def accept_current(store):
    """Marca la última captura como la nueva referencia (tras arreglar el código)."""
    last = store.get_value("sidgad_last")
    if not last:
        return False
    store.set_value("sidgad_ref", last["snapshot"])
    store.set_value("sidgad_notified", None)
    store.set_value("sidgad_last", {"snapshot": last["snapshot"],
                                    "compare": compare(last["snapshot"], last["snapshot"])})
    return True
