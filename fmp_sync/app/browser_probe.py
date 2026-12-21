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

PORTAL = "https://www.hockeypatines.fmp.es/"
TABLE = "table.sidgad-calendario-table"
DATE = re.compile(r"(?<!\d)\d{1,2}/\d{1,2}/\d{4}(?!\d)")
TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")


class ProbeError(RuntimeError):
    pass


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
    try:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.locator(TABLE + " tbody tr:has(td)").first.wait_for(
                state="visible", timeout=timeout_ms)
        except Exception as exc:
            if refusals:
                raise ProbeError(f"Acceso rechazado (HTTP {refusals[0]}). Se detiene la prueba.") from None
            raise ProbeError(f"No apareció la tabla del calendario ({type(exc).__name__}).") from None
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
            raise ProbeError("La tabla no se estabilizó; no se considera un resultado fiable.")
        if not rows:
            raise ProbeError("No hay filas visibles.")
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
    p.add_argument("--timeout", type=int, default=45, help="Espera máxima por operación, segundos.")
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
            browser = pw.chromium.launch(**options)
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
        print(f"No se pudo ejecutar Chromium ({type(exc).__name__}). "
              "Comprueba la instalación, arquitectura y DISPLAY.", file=sys.stderr)
        return 2
    print(json.dumps({"mode": "read_only_probe", "results": results}, ensure_ascii=False, indent=2))
    return 0 if results and all(r["status"] == "candidates" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
