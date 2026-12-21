"""Prueba de solo lectura del calendario público de la FMP.

No utiliza la API interna, no modifica Calendar ni configura el servicio.
Usar únicamente si el portal permite la navegación automatizada.
"""
import argparse
import json
import os
import sqlite3
import re
import sys
import unicodedata
from datetime import datetime
from urllib.parse import urlencode, urlsplit
import time
from pathlib import Path

PORTAL = "https://www.hockeypatines.fmp.es/"
TABLE = "table.sidgad-calendario-table"
DATE = re.compile(r"(?<!\d)\d{1,2}/\d{1,2}/\d{4}(?!\d)")
TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")


class ProbeError(RuntimeError):
    pass


DEBUG = os.environ.get("FMP_DEBUG", "0") == "1"
DEBUG_DIR = Path(os.environ.get("FMP_DEBUG_DIR", "/data/probe-debug"))
_T0 = time.monotonic()


def log(msg, *, debug=False):
    """Traza a stderr (log del complemento). Nunca URLs completas, tokens ni cookies."""
    if debug and not DEBUG:
        return
    print(f"[probe +{time.monotonic() - _T0:6.1f}s] {msg}", file=sys.stderr, flush=True)


def safe_url(raw):
    """host + ruta, sin query ni fragmento; trozos largos (posibles tokens) ocultos."""
    u = urlsplit(raw)
    if u.scheme in ("blob", "data"):
        return u.scheme + ":…"
    parts = ["…" if len(x) > 24 else x for x in u.path.split("/")]
    return f"{u.hostname or ''}{'/'.join(parts)}"


def redact(text):
    """Una línea, sin cadenas largas que puedan ser tokens."""
    text = " ".join(text.split())
    return re.sub(r"[A-Za-z0-9_\-]{32,}", "…", text)


def inspect_blocked(page, league, urls):
    """Vuelve a pedir recursos bloqueados (ORB) para ver qué devuelve realmente el servidor.

    Solo registra código HTTP, Content-Type, tamaño, redirección y el inicio del cuerpo.
    Usa el mismo contexto (cookies) y la página actual como Referer; no cambia la navegación.
    """
    for url in urls[:3]:
        try:
            r = page.request.get(url, headers={"Referer": page.url}, timeout=15000,
                                 max_redirects=0, fail_on_status_code=False)
            body = r.body()
            headers = r.headers
            log(f"liga {league}: ORB → {safe_url(url)}: HTTP {r.status}, "
                f"content-type={headers.get('content-type', '¿?')!r}, "
                f"bytes={len(body)}, location={safe_url(headers['location']) if 'location' in headers else '-'}, "
                f"server={headers.get('server', '-')!r}, cf-ray={'sí' if 'cf-ray' in headers else 'no'}")
            log(f"liga {league}: ORB → inicio del cuerpo: {redact(body[:300].decode('utf-8', 'replace'))[:200]!r}")
        except Exception as exc:  # noqa: BLE001
            log(f"liga {league}: ORB → no se pudo volver a pedir {safe_url(url)} "
                f"({type(exc).__name__}: {str(exc).splitlines()[0][:150] if str(exc) else ''})")


def save_debug(page, league, reason):
    """Guarda captura y texto visible al fallar para ver en qué estado quedó la página."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(DEBUG_DIR, 0o700)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = DEBUG_DIR / f"liga{league}-{stamp}"
        page.screenshot(path=str(base) + ".png", full_page=True, timeout=10000)
        text = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
        info = page.evaluate("""() => ({
            title: document.title,
            readyState: document.readyState,
            tables: document.querySelectorAll('table').length,
            calendarTables: document.querySelectorAll('table.sidgad-calendario-table').length,
            visibleCalendarRows: Array.from(document.querySelectorAll(
                'table.sidgad-calendario-table tbody tr')).filter(r => r.getClientRects().length).length,
            spinners: Array.from(document.querySelectorAll('.sidgad-spinner, .sidgad-loading-texto'))
                .filter(e => e.getClientRects().length).length,
            iframes: document.querySelectorAll('iframe').length,
        })""")
        Path(str(base) + ".txt").write_text(
            f"motivo: {reason}\n{json.dumps(info, ensure_ascii=False)}\n\n{text[:20000]}",
            encoding="utf-8")
        for f in (str(base) + ".png", str(base) + ".txt"):
            os.chmod(f, 0o600)
        log(f"liga {league}: estado DOM {json.dumps(info, ensure_ascii=False)}")
        log(f"liga {league}: texto visible (inicio): {' | '.join(text.split())[:400]!r}")
        log(f"liga {league}: captura guardada en {base}.png")
        # conservar solo las 20 más recientes
        for old in sorted(DEBUG_DIR.glob("liga*"))[:-40]:
            old.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        log(f"liga {league}: no se pudo guardar diagnóstico ({type(exc).__name__}: {exc})")


def norm(text):
    return " ".join("".join(c for c in unicodedata.normalize("NFD", text)
                            if not unicodedata.combining(c)).upper().split())


def configured_targets(config, requested=None):
    """Genera objetivos únicos desde la configuración local, nunca desde constantes."""
    targets = {}
    teams = config.get("teams", [])
    if not isinstance(teams, list):
        raise ProbeError("La lista local de equipos no es válida.")
    for item in teams:
        if not isinstance(item, dict):
            raise ProbeError("Equipo mal configurado.")
        name = item.get("name")
        leagues = item.get("leagues")
        if not isinstance(name, str) or not name.strip() or not isinstance(leagues, list):
            raise ProbeError("Equipo o ligas mal configurados.")
        for raw in leagues:
            league = str(raw)
            if not re.fullmatch(r"[1-9]\d{0,14}", league):
                raise ProbeError("Identificador de liga no válido.")
            names = targets.setdefault(league, [])
            if not any(norm(n) == norm(name) for n in names):
                names.append(name.strip())
    if requested:
        unknown = set(requested) - targets.keys()
        if unknown:
            raise ProbeError("La liga solicitada no está configurada localmente.")
        targets = {league: targets[league] for league in dict.fromkeys(requested)}
    if not targets:
        raise ProbeError("No hay equipos y ligas configurados. Añádelos en Configuración.")
    return targets


def load_config(db_path):
    """Abre SQLite en solo lectura: sin crear ni modificar el fichero."""
    from pathlib import Path
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as db:
            row = db.execute("SELECT v FROM settings WHERE k='config'").fetchone()
        if row is None:
            raise ProbeError("No existe la configuración local.")
        config = json.loads(row[0])
        if not isinstance(config, dict):
            raise ProbeError("Configuración local no válida.")
        return config
    except (sqlite3.Error, ValueError, OSError):
        raise ProbeError("No se pudo leer la configuración SQLite local.") from None


def classify_rows(rows, team):
    """Solo candidatas: no deduce fechas de encabezados ni IDs de partidos."""
    matches, skipped = [], {"other": 0, "rest": 0, "missing_date": 0}
    target = norm(team)
    for cells in rows:
        lines = [norm(line) for cell in cells for line in cell.splitlines() if line.strip()]
        if target not in lines:
            skipped["other"] += 1
            continue
        if any(line.startswith("DESCANSO") for line in lines):
            skipped["rest"] += 1
            continue
        date = None
        for found in DATE.findall(" ".join(cells)):
            try:
                date = datetime.strptime(found, "%d/%m/%Y").date().isoformat()
                break
            except ValueError:
                continue
        if date is None:
            skipped["missing_date"] += 1
            continue
        # Solo tomar la hora cuando ocupa una celda propia para evitar confundir marcadores.
        clock = None
        for cell in cells:
            s = cell.strip()
            if TIME.fullmatch(s):
                try:
                    parsed = datetime.strptime(s, "%H:%M").strftime("%H:%M")
                    if parsed != "00:00":
                        clock = parsed
                    break
                except ValueError:
                    continue
        matches.append({"date": date, "time_candidate": clock, "cells": cells})
    return matches, skipped


def read_league(context, league, teams, timeout_ms):
    page = context.new_page()
    refusals = []
    stats = {"responses": 0, "errors": 0, "failed": 0}
    orb_blocked = []

    def on_any_response(response):
        stats["responses"] += 1
        status = response.status
        rtype = response.request.resource_type
        if status >= 400:
            stats["errors"] += 1
            log(f"liga {league}: HTTP {status} {rtype} {safe_url(response.url)}")
        elif rtype in ("document", "xhr", "fetch"):
            log(f"liga {league}: HTTP {status} {rtype} {safe_url(response.url)}", debug=True)
        elif "sidgad" in (urlsplit(response.url).hostname or "") and rtype in ("script", "stylesheet"):
            log(f"liga {league}: HTTP {status} {rtype} {safe_url(response.url)} "
                f"content-type={response.headers.get('content-type', '¿?')!r}", debug=True)

    def on_failed(request):
        stats["failed"] += 1
        if "ORB" in (request.failure or "") and request.url not in orb_blocked:
            orb_blocked.append(request.url)
        log(f"liga {league}: petición fallida {request.resource_type} "
            f"{safe_url(request.url)} ({request.failure})")

    def on_console(msg):
        if msg.type in ("error", "warning") or DEBUG:
            log(f"liga {league}: consola[{msg.type}] {msg.text[:300]}")

    page.on("response", on_any_response)
    page.on("requestfailed", on_failed)
    page.on("console", on_console)
    page.on("pageerror", lambda exc: log(f"liga {league}: error JS {str(exc)[:300]}"))
    page.on("crash", lambda _p: log(f"liga {league}: la pestaña de Chromium se ha bloqueado (crash)"))

    def check_response(response):
        # Solo códigos de denegación del documento o de servicios de datos de SIDGAD.
        # Nunca registrar URLs completas, tokens, cookies ni cuerpos de red.
        url = urlsplit(response.url)
        relevant = (url.hostname == "api.sidgad.com" or
                    (url.hostname == "www.server2.sidgad.es" and
                     url.path.endswith("/sg_token.php")) or
                    response.request.resource_type == "document")
        if relevant and response.status in (401, 403, 410, 429):
            refusals.append(response.status)
    page.on("response", check_response)
    url = PORTAL + "?" + urlencode({"liga": league, "vista": "calendar"})
    log(f"liga {league}: abriendo calendario (timeout {timeout_ms // 1000}s)")
    try:
        stage = "carga de la página"
        try:
            t = time.monotonic()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            log(f"liga {league}: documento cargado en {time.monotonic() - t:.1f}s "
                f"(HTTP {resp.status if resp else '¿?'})")
            page.wait_for_timeout(1500)
            if orb_blocked:
                log(f"liga {league}: {len(orb_blocked)} recursos bloqueados por ORB; "
                    "comprobando qué devuelve el servidor")
                inspect_blocked(page, league, orb_blocked)
            stage = "espera de la tabla"
            t = time.monotonic()
            page.locator(TABLE + " tbody tr:has(td)").first.wait_for(
                state="visible", timeout=timeout_ms)
            log(f"liga {league}: tabla visible en {time.monotonic() - t:.1f}s")
        except Exception as exc:
            log(f"liga {league}: fallo en {stage}: {type(exc).__name__}: "
                f"{str(exc).splitlines()[0][:200] if str(exc) else ''}")
            log(f"liga {league}: respuestas={stats['responses']} errores_http={stats['errors']} "
                f"fallidas={stats['failed']}")
            save_debug(page, league, f"{stage}: {type(exc).__name__}")
            if refusals:
                raise ProbeError(f"Acceso rechazado (HTTP {refusals[0]}). Se detiene la prueba.") from None
            raise ProbeError(f"No apareció la tabla del calendario ({type(exc).__name__} "
                             f"en {stage}). Revisa el log del complemento.") from None
        if refusals:
            raise ProbeError(f"Acceso rechazado (HTTP {refusals[0]}). Se detiene la prueba.")
        # Esperar brevemente a que el contenido deje de cambiar, sin recargar la web.
        previous = None
        for _ in range(8):
            rows = page.locator(TABLE + " tbody tr").evaluate_all(
                """rows => rows.filter(r => r.getClientRects().length)
                    .map(r => Array.from(r.querySelectorAll(':scope > td'))
                         .map(c => c.innerText.trim()))
                    .filter(cells => cells.length > 1)""")
            if refusals:
                raise ProbeError(f"Acceso rechazado (HTTP {refusals[0]}). Se detiene la prueba.")
            if rows and rows == previous:
                break
            previous = rows
            page.wait_for_timeout(500)
        else:
            save_debug(page, league, "tabla inestable")
            raise ProbeError("La tabla no se estabilizó; no se considera un resultado fiable.")
        if not rows:
            save_debug(page, league, "sin filas visibles")
            raise ProbeError("No hay filas visibles.")
        log(f"liga {league}: {len(rows)} filas visibles leídas")
        results = []
        for team in teams:
            matches, skipped = classify_rows(rows, team)
            results.append({"league": league, "team": team,
                            "status": "candidates" if matches else "no_candidates",
                            "visible_rows": len(rows), "candidate_count": len(matches),
                            "skipped": skipped, "candidates": matches, "sample_rows": rows[:8]})
        return results
    finally:
        page.close()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default=os.environ.get("FMP_DB", "/data/fmp-sync.db"),
                   help="Base de datos SQLite local, se abre en solo lectura.")
    p.add_argument("--league", action="append",
                   help="Liga configurada a probar. Por defecto, todas las configuradas.")
    p.add_argument("--headless", action="store_true", help="Sin ventana (por ejemplo, SSH).")
    p.add_argument("--chromium-path", help="Chromium ya instalado en el sistema.")
    p.add_argument("--timeout", type=int, default=int(os.environ.get("FMP_PROBE_TIMEOUT", "45")), help="Espera máxima por operación, segundos.")
    args = p.parse_args(argv)
    if not 5 <= args.timeout <= 120:
        p.error("--timeout debe estar entre 5 y 120 segundos")
    try:
        targets = configured_targets(load_config(args.db), args.league)
    except ProbeError as exc:
        print(json.dumps({"mode": "read_only_probe", "results": [], "error": str(exc)},
                         ensure_ascii=False))
        return 1
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Falta Playwright: instala requirements-browser.txt.", file=sys.stderr)
        return 2
    results = []
    try:
        with sync_playwright() as pw:
            options = {"headless": args.headless, "chromium_sandbox": True}
            if args.chromium_path:
                options["executable_path"] = args.chromium_path
            log(f"Lanzando Chromium (headless={args.headless}, ligas={list(targets)})")
            t = time.monotonic()
            browser = pw.chromium.launch(**options)
            log(f"Chromium {browser.version} listo en {time.monotonic() - t:.1f}s")
            try:
                context = browser.new_context()
                try:
                    for league, teams in targets.items():
                        print(f"Leyendo liga {league}…", file=sys.stderr)
                        try:
                            results.extend(read_league(context, league, teams, args.timeout * 1000))
                        except ProbeError as exc:
                            results.extend({"league": league, "team": team, "status": "error",
                                            "message": str(exc)} for team in teams)
                            break  # sin reintentar ni continuar si falla o se deniega el acceso
                finally:
                    context.close()
            finally:
                browser.close()
    except Exception as exc:
        # No imprimir información potencialmente sensible de la sesión.
        first = str(exc).splitlines()[0][:300] if str(exc) else ""
        print(f"No se pudo ejecutar Chromium ({type(exc).__name__}: {first}). "
              "Comprueba la instalación, arquitectura, sandbox y memoria.", file=sys.stderr)
        return 2
    print(json.dumps({"mode": "read_only_probe", "results": results}, ensure_ascii=False, indent=2))
    return 0 if results and all(r["status"] == "candidates" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
