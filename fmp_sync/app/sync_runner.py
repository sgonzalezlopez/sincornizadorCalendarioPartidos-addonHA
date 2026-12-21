"""Orquestación: ata descarga (fetch) + lógica (core) + calendario (gcal) y registra la ejecución."""

import os
import threading
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

import core
import fetch
import notify
import gcal

_run_lock = threading.Lock()

# Función sin argumentos a la que se llama al empezar y al terminar cada
# sincronización (la usa la publicación en Home Assistant).
on_change = None


def _notify_change():
    if on_change:
        try:
            on_change()
        except Exception:  # noqa: BLE001
            pass  # nunca debe afectar a la sincronización


def is_running():
    locked = _run_lock.acquire(blocking=False)
    if locked:
        _run_lock.release()
        return False
    return True


def list_teams(cfg, league_ids):
    """Devuelve {liga: [(id, 'FASE | nombre'), ...]} para ayudar a configurar."""
    session = fetch.new_session()
    api = fetch.get_api_config(cfg, session)
    permiso = fetch.get_permiso(cfg, session, jwt=api["token"])
    result = {}
    for liga in league_ids:
        games = fetch.fetch_games(cfg, api, liga, permiso, session)
        teams = {}
        fase = ""
        for g in games:
            if g.get("dia_partido") == "FASE":
                fase = g.get("home_name") or ""
                continue
            if not g.get("idp") or g.get("idp") == "0":
                continue
            teams[str(g.get("home_id"))] = f'{fase} | {g.get("home_name")}'
            teams[str(g.get("away_id"))] = f'{fase} | {g.get("away_name")}'
        result[liga] = sorted(teams.items(), key=lambda kv: kv[1])
    return result


def run_sync(store, trigger="auto"):
    """Ejecuta una sincronización completa y la registra. Devuelve el dict del run.
    trigger: 'auto' (planificador) o 'manual' (botón del panel)."""
    if not _run_lock.acquire(blocking=False):
        return {"status": "skipped", "message": "Ya hay una sincronización en curso."}
    run_id = store.start_run(trigger)
    _notify_change()
    log_lines = []

    def log(msg):
        stamp = datetime.now(ZoneInfo("Europe/Madrid")).strftime("%H:%M:%S")
        log_lines.append(f"[{stamp}] {msg}")

    counts = {"created": 0, "updated": 0, "deleted": 0, "matches": 0}
    try:
        cfg = store.get_config()
        _validate(cfg)
        tz = cfg["timezone"]
        pending_color = core.color_id(cfg.get("pending_color"))

        session = fetch.new_session()
        log("Leyendo configuración de la API en el portal…")
        api = fetch.get_api_config_cached(cfg, session, store, log)
        log("Pidiendo permiso temporal (sg_token)…")
        permiso = fetch.get_permiso(cfg, session, jwt=api["token"])

        wanted = {}
        leagues_ok = set()
        games_cache = {}
        for team in cfg["teams"]:
            for liga in team["leagues"]:
                if liga not in games_cache:
                    games_cache[liga] = fetch.fetch_games(cfg, api, liga, permiso, session)
                games = games_cache[liga]

                tkey = core.match_key(team["name"], liga)
                # 1) id guardado en el propio equipo (lo pone el navegador al seguirlo),
                # 2) id cacheado de una pasada anterior, 3) resolver por nombre.
                team_id = (team.get("ids") or {}).get(str(liga)) or store.get_team_id(tkey)
                if not team_id:
                    team_id = core.resolve_team_id(games, team["name"])
                    if team_id:
                        store.set_team_id(tkey, team_id)
                        log(f'Equipo "{team["name"]}" en liga {liga} -> id {team_id}')

                matches = core.extract_matches(
                    games, liga, team, team_id,
                    duration_min=cfg["duration_min"], tz=tz,
                    portal_url=cfg["portal_url"])
                if not matches:
                    log(f'Liga {liga}: sin partidos de "{team["name"]}" (no se borrará nada suyo).')
                    continue
                for m in matches:
                    wanted[m["key"]] = m
                leagues_ok.add(tkey)

        counts["matches"] = len(wanted)
        log(f"{len(wanted)} partidos a sincronizar. Conectando con Google Calendar…")
        service = gcal.build_service(cfg["service_account_file"])
        changes = []
        c, u, d = gcal.sync_calendar(service, cfg["calendar_id"], wanted,
                                     leagues_ok, tz, pending_color, log,
                                     reminder_min=cfg.get("reminder_min", 0),
                                     changes=changes)
        counts.update(created=c, updated=u, deleted=d)
        if cfg.get("notify_changes", True) and notify.channels(cfg):
            text = notify.format_changes(changes)
            if text:
                n = len(changes) if changes[0].get("type") != "carga" else changes[0]["count"]
                res = notify.send(cfg, f"Cambios en los partidos ({n})", text, urgent=False)
                errs = [f"{ch}: {e}" for ch, e in res if e]
                log("Aviso de cambios enviado." if not errs else "No se pudo avisar: " + "; ".join(errs))

        message = f"{len(wanted)} partidos ({c} nuevos, {u} actualizados, {d} borrados)."
        store.finish_run(run_id, "ok", counts, message, log_lines)
        return {"status": "ok", "message": message, "id": run_id}
    except Exception as e:  # noqa: BLE001
        why = fetch.describe_error(e)
        if why:
            e = type(e)(f"{why[:1].upper()}{why[1:]}. Detalle: {e}")
        log("ERROR: " + str(e))
        log(traceback.format_exc())
        store.finish_run(run_id, "error", counts, str(e), log_lines)
        return {"status": "error", "message": str(e), "id": run_id}
    finally:
        _run_lock.release()
        _notify_change()


def _validate(cfg):
    if not cfg.get("calendar_id"):
        raise RuntimeError("Falta el ID del calendario (ponlo en Configuración).")
    saf = cfg.get("service_account_file")
    if not saf or not os.path.exists(saf):
        raise RuntimeError(f"No encuentro el fichero de la cuenta de servicio: {saf}")
    if not cfg.get("teams"):
        raise RuntimeError("No hay equipos configurados.")
