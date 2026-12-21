"""
Diagnóstico de la conexión con la FMP / SIDGAD, paso a paso.

Uso en la Raspberry:   ./venv/bin/python diagnostico.py
También desde el panel: pestaña «Diagnóstico».

Repite lo que hace el sincronizador, comprobando cada pieza por separado, y
para cada fallo dice qué significa. Pensado para cuando SIDGAD cambia su web.
"""

import re
import socket
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import fetch

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"

# Lo que el código actual espera de la web de SIDGAD (sidgad-core.js). Si alguna
# marca desaparece, es probable que hayan cambiado el mecanismo del permiso.
MARCAS_JS = {
    "sg_token.php": "URL del permiso",
    "?jwt=": "el permiso se pide con el token de la API (v2)",
    "t2": "campo t2 del permiso v2",
    "sv=2": "parámetro sv=2 en las llamadas a la API",
}


def _short(r, n=160):
    return fetch._body(r, n)


def run(cfg, session=None, store=None):
    """Devuelve una lista de (estado, título, detalle)."""
    s = session or fetch.new_session()
    out = []

    def add(state, title, detail=""):
        out.append((state, title, detail))

    def get(url, **kw):
        t0 = time.monotonic()
        r = s.get(url, headers=kw.pop("headers", fetch._headers(cfg)), timeout=30, **kw)
        return r, int((time.monotonic() - t0) * 1000)

    # 1. DNS (en una Raspberry con Pi-hole, una lista de bloqueo puede tumbarlo)
    hosts = {urlsplit(cfg["portal_url"]).hostname, urlsplit(cfg["token_url"]).hostname,
             "api.sidgad.com"}
    for h in sorted(hosts):
        try:
            ip = socket.gethostbyname(h)
            bad = ip.startswith("0.") or ip.startswith("127.")
            add(FAIL if bad else OK, f"DNS {h}", f"{ip}" + (
                " — resuelve a una IP nula: ¿lo está bloqueando Pi-hole?" if bad else ""))
        except OSError as e:
            add(FAIL, f"DNS {h}", f"No resuelve ({e}). Sin DNS no hay nada que hacer.")

    # 2. Portal y configuración pública de la API
    api = None
    try:
        api = fetch.get_api_config(cfg, s)
        add(OK, "Portal: configuración de la API",
            f'{api["url"]}/{api["cliente"]}/{api["version"]}/{api["idm"]} · token {api["token"][:8]}…')
    except Exception as e:  # noqa: BLE001
        why = fetch.describe_error(e)
        cached = fetch._cached_api_config(store) if store else None
        if why:
            detail = f"Falla el portal: {why}. Detalle: {str(e)[:200]}"
        else:
            detail = (f"{e} → si dice 'No encuentro SIDGAD_API_CONFIG', la web ha cambiado "
                      "de estructura.")
        if cached:
            api = {k: v for k, v in cached.items() if not k.startswith("_")}
            add(WARN, "Portal: configuración de la API", detail + " La sincronización sigue "
                f"funcionando con la configuración guardada el {cached.get('_saved', '?')}.")
        else:
            add(FAIL, "Portal: configuración de la API", detail)

    # 3. Versión del JavaScript de SIDGAD y marcas que el código espera
    try:
        first = cfg["teams"][0]["leagues"][0] if cfg.get("teams") else ""
        r, _ = get(f'{cfg["portal_url"]}?liga={first}&vista=calendar')
        m = re.search(r'src="([^"]*sidgad-core\.js[^"]*)"', r.text)
        if not m:
            add(WARN, "JavaScript de SIDGAD", "No encuentro sidgad-core.js en el portal.")
        else:
            js_url = m.group(1)
            v = re.search(r"[?&]v=(\d{9,})", js_url)
            when = (datetime.fromtimestamp(int(v.group(1)), timezone.utc)
                    .astimezone().strftime("%d/%m/%Y %H:%M") if v else "?")
            h = fetch._headers(cfg)
            h.update({"Accept": "*/*", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"})
            h.pop("Origin", None)
            rj, _ = get(js_url, headers=h)
            if rj.status_code != 200:
                add(WARN, "JavaScript de SIDGAD", f"versión del {when}; no se pudo descargar "
                    f"(HTTP {rj.status_code}).")
            else:
                missing = [f"{k} ({d})" for k, d in MARCAS_JS.items() if k not in rj.text]
                if missing:
                    add(WARN, "JavaScript de SIDGAD",
                        f"versión del {when}. FALTAN marcas que el código espera: "
                        + "; ".join(missing) + ". Probablemente han cambiado cómo se pide "
                        "el permiso: revisa la función sidgadPedirPermiso en sidgad-core.js.")
                else:
                    add(OK, "JavaScript de SIDGAD",
                        f"versión del {when}; el mecanismo del permiso es el esperado (v2).")
    except Exception as e:  # noqa: BLE001
        add(WARN, "JavaScript de SIDGAD", (fetch.describe_error(e) or str(e))[:250])

    # 4. Permisos (el antiguo y el v2)
    permiso = None
    for label, jwt in (("antiguo (sin jwt)", None), ("v2 (con jwt)", api and api["token"])):
        if label.startswith("v2") and not jwt:
            continue
        try:
            p = fetch.get_permiso(cfg, s, jwt=jwt)
            caduca = datetime.fromtimestamp(int(p[1]), timezone.utc).astimezone().strftime("%H:%M")
            state = OK if (p[2] == 2 or not jwt) else WARN
            extra = "" if state == OK else " — pedido con jwt pero NO trae t2: ¿otro cambio?"
            add(state, f"Permiso {label}", f"versión {p[2]}, caduca a las {caduca}{extra}")
            if jwt:
                permiso = p
        except Exception as e:  # noqa: BLE001
            add(FAIL, f"Permiso {label}", f"{e} → si es 403 de nginx, rechazan el "
                "User-Agent/cabeceras o la IP en server2.")

    if not api:
        return out
    base = f'{api["url"]}/{api["cliente"]}/{api["version"]}/{api["idm"]}'

    # 5. ¿Llegamos a la API? (descarta bloqueo de IP)
    try:
        r, ms = get(api["url"] + "/")
        add(OK if r.status_code < 400 else FAIL, "API alcanzable (raíz)",
            f"HTTP {r.status_code} en {ms} ms" + (
                "" if r.status_code < 400 else " → si TODO da 403, puede ser un bloqueo de IP."))
    except Exception as e:  # noqa: BLE001
        add(FAIL, "API alcanzable (raíz)", str(e))

    # 6. Calendario de cada liga configurada
    ligas = []
    for t in cfg.get("teams", []):
        for l in t.get("leagues", []):
            ligas.append((l, t))
    for liga, team in ligas:
        title = f'Liga {liga} ({team["name"]})'
        if not permiso:
            add(FAIL, title, "Sin permiso v2 no se puede probar.")
            continue
        try:
            games = fetch.fetch_games(cfg, api, liga, permiso, s)
            partidos = [g for g in games if g.get("idp") and g.get("idp") != "0"]
            tid = (team.get("ids") or {}).get(str(liga))
            mios = [g for g in partidos if tid and tid in (str(g.get("home_id")), str(g.get("away_id")))]
            state = OK if partidos else WARN
            del_equipo = f"{len(mios)} del equipo" if tid else "id del equipo no guardado"
            add(state, title, f"{len(partidos)} partidos en la liga, {del_equipo}" + (
                "" if partidos else " → la liga existe pero no devuelve partidos."))
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            hint = ""
            if "403" in msg and "nginx" in msg:
                hint = (" → 403 de nginx: firma del permiso rechazada (mira el paso del "
                        "JavaScript: ¿ha cambiado el permiso?) o cliente bloqueado.")
            elif "INVALID" in msg.upper():
                hint = " → la API rechaza el Origin/dominio: revisa 'origin' en la config."
            add(FAIL, title, msg[:300] + hint)

    # 7. Prueba de control: la misma llamada sin permiso. Si también da 403 de
    # nginx, la firma se comprueba en nginx; si da otra cosa, informa de qué pide.
    if ligas:
        try:
            r, _ = get(f"{base}/calendar/?id={ligas[0][0]}&jwt={api['token']}")
            add(INFO, "Control: calendario SIN permiso", f"HTTP {r.status_code}: {_short(r)}")
        except Exception as e:  # noqa: BLE001
            add(INFO, "Control: calendario SIN permiso", str(e))

    # 8. Catálogo de competiciones (lo usa la pestaña «Competiciones y equipos»)
    try:
        comps = fetch.get_catalog(cfg, s, store)
        add(OK, "Catálogo de competiciones", f"{len(comps)} competiciones")
    except Exception as e:  # noqa: BLE001
        add(FAIL, "Catálogo de competiciones", str(e)[:300])

    return out


ICON = {OK: "✅", WARN: "⚠️", FAIL: "❌", INFO: "ℹ️"}

_SECRETS = ("telegram_token", "ntfy_url", "telegram_chat_id",
            "mqtt_user", "mqtt_password")


def full(store, cfg, notify_fn=None):
    """Diagnóstico + vigilancia de cambios en SIDGAD. Devuelve (results, watch)
    donde watch = {"snapshot":…, "compare":…} o {"error": "..."}."""
    import sidgad_watch
    results = run(cfg, store=store)
    try:
        snap, cmp_ = sidgad_watch.check(store, cfg, notify_fn)
        watch = {"snapshot": snap, "compare": cmp_}
        state = WARN if cmp_["changed"] else OK
        results.insert(3, (state, "Cambios en SIDGAD respecto a la referencia",
                           " ".join(cmp_["summary"])))
    except Exception as e:  # noqa: BLE001
        watch = {"error": str(e)}
        results.insert(3, (WARN, "Cambios en SIDGAD respecto a la referencia",
                           f"No se pudo comprobar: {fetch.describe_error(e) or str(e)[:250]}"))
    return results, watch


def report(store, cfg, results, watch):
    """Informe en texto con todo lo necesario para arreglar un fallo de la API
    sin tener que ir pidiendo datos: pensado para pegárselo a Claude."""
    import json
    import updater
    try:
        h = updater.current()["head"]
        version = f'{h["hash"]} ({h["date"]}) {h["subject"]}'
    except Exception:  # noqa: BLE001
        version = "desconocida"
    L = []
    w = L.append
    w("INFORME DE DIAGNÓSTICO · SINCRONIZADOR FMP → GOOGLE CALENDAR")
    w(f"Fecha: {datetime.now().strftime('%d/%m/%Y %H:%M')} · Versión instalada: {version}")
    w("Repositorio: github.com/sgonzalezlopez/sincronizadorPartidosHockey "
      "(el acceso a la API está en fetch.py; la vigilancia en sidgad_watch.py)")
    w("Contexto: la app imita al navegador para leer la API de SIDGAD. Si SIDGAD cambia su")
    w("JavaScript, hay que reproducir el cambio en fetch.py. Abajo van el código actual de")
    w("SIDGAD que habla con la API y su diferencia con la última versión que funcionaba.")
    w("")
    w("== 1. RESULTADO DEL DIAGNÓSTICO")
    for state, title, detail in results:
        w(f"[{state}] {title}" + (f": {detail}" if detail else ""))
    w("")
    w("== 2. CAMBIOS EN SIDGAD RESPECTO A LA REFERENCIA")
    ref = store.get_value("sidgad_ref") or {}
    w(f"Referencia capturada: {ref.get('captured', '—')}")
    if "error" in watch:
        w(f"No se pudo capturar: {watch['error']}")
    else:
        for x in watch["compare"]["summary"]:
            w("• " + x)
        if watch["compare"]["diff"]:
            w("")
            w(watch["compare"]["diff"])
        snap = watch["snapshot"]
        w("")
        w("== 3. CÓDIGO ACTUAL DE SIDGAD RELACIONADO CON LA API")
        w(f"SIDGAD_API_CONFIG = {snap.get('api_config')}")
        w("Scripts del portal: " + ", ".join(snap.get("scripts", [])))
        for name, f in snap.get("files", {}).items():
            w("")
            if "error" in f:
                w(f"--- {name}: {f['error']}")
                continue
            w(f"--- {name} · versión {f.get('version')} ({_vdate(f.get('version'))}) · {f.get('url')}")
            w(f.get("api_section", ""))
    w("")
    w("== 4. ÚLTIMAS EJECUCIONES CON ERROR")
    errs = [r for r in store.recent_runs(30) if r.get("status") == "error"][:3]
    if not errs:
        w("Ninguna en las últimas 30.")
    for r in errs:
        w(f"--- #{r['id']} · {r.get('started')} · {r.get('trigger')} · {r.get('message')}")
        w("\n".join((r.get("log") or "").splitlines()[-25:]))
    w("")
    w("== 5. CONFIGURACIÓN (sin secretos)")
    safe = {k: ("(configurado)" if (k in _SECRETS and v) else v) for k, v in cfg.items()}
    w(json.dumps(safe, ensure_ascii=False, indent=1))
    return "\n".join(L)


def _vdate(v):
    import sidgad_watch
    return sidgad_watch.version_date(v)


def main():
    import argparse
    import os
    import sidgad_watch
    from store import Store
    ap = argparse.ArgumentParser(description="Diagnóstico de la conexión con la FMP/SIDGAD.")
    ap.add_argument("--informe", nargs="?", const="informe-diagnostico.txt",
                    help="guarda el informe completo (para pasárselo a Claude)")
    ap.add_argument("--referencia", action="store_true",
                    help="marca la web actual de SIDGAD como referencia (tras arreglar el código)")
    args = ap.parse_args()
    base = os.path.dirname(os.path.abspath(__file__))
    store = Store(os.environ.get("FMP_DB", os.path.join(base, "fmp-sync.db")))
    cfg = store.get_config()
    print(f"Diagnóstico FMP · {datetime.now().strftime('%d/%m/%Y %H:%M')}\n")
    results, watch = full(store, cfg)
    for state, title, detail in results:
        print(f"{ICON[state]} {title}")
        if detail:
            print(f"     {detail}")
    if watch.get("compare", {}).get("diff"):
        print("\n" + watch["compare"]["diff"])
    if args.referencia:
        print("\nReferencia actualizada." if sidgad_watch.accept_current(store)
              else "\nNo hay captura que marcar.")
    if args.informe:
        with open(args.informe, "w", encoding="utf-8") as f:
            f.write(report(store, cfg, results, watch))
        print(f"\nInforme guardado en {args.informe}")
    fails = sum(1 for r in results if r[0] == FAIL)
    print(f"\n{'Todo correcto.' if not fails else f'{fails} fallo(s).'}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
