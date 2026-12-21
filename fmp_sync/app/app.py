"""
Aplicación web de gestión del sincronizador de partidos FMP -> Google Calendar.

Corre como servicio en la Raspberry. Sirve un panel para ver las ejecuciones,
ajustar la configuración, buscar equipos y lanzar sincronizaciones a mano,
y un planificador interno que sincroniza cada X horas.

Variables de entorno opcionales:
  FMP_PORT       puerto (por defecto 8077)
  FMP_DB         ruta de la base de datos SQLite (por defecto fmp-sync.db junto a este fichero)
  FMP_WEB_USER   usuario para proteger el panel (opcional)
  FMP_WEB_PASS   contraseña para proteger el panel (opcional)
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from flask import (Flask, Response, redirect, render_template,
                   request, url_for, flash)
from apscheduler.schedulers.background import BackgroundScheduler

import re

import core
import fetch
import gcal
import sync_runner
import updater
import notify
import mqtt_ha
import diagnostico
import sidgad_watch
from store import Store

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FMP_DB", os.path.join(BASE, "fmp-sync.db"))
PORT = int(os.environ.get("FMP_PORT", "8077"))
TZ = ZoneInfo("Europe/Madrid")

store = Store(DB_PATH)
app = Flask(__name__)
app.secret_key = os.environ.get("FMP_SECRET", os.urandom(16).hex())

scheduler = BackgroundScheduler(timezone="Europe/Madrid")


def _version_arranque():
    """Versión (commit) con la que arrancó la app, para verla en el pie de página."""
    try:
        h = updater.current()["head"]
        return f'{h["hash"]} · {h["date"]}'
    except Exception:  # noqa: BLE001
        return "desconocida"


VERSION = os.environ.get('FMP_VERSION') or _version_arranque()


@app.context_processor
def _inject_version():
    return {"app_version": VERSION}


# --------------------------------------------------------------------------- #
# Autenticación opcional (HTTP basic)                                         #
# --------------------------------------------------------------------------- #
def check_auth():
    user = os.environ.get("FMP_WEB_USER")
    pw = os.environ.get("FMP_WEB_PASS")
    if not user and not pw:
        return True
    auth = request.authorization
    return auth and auth.username == user and auth.password == pw


def requires_auth(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not check_auth():
            return Response("Autenticación requerida", 401,
                            {"WWW-Authenticate": 'Basic realm="FMP Sync"'})
        return f(*a, **kw)
    return wrapper


# --------------------------------------------------------------------------- #
# Planificador                                                                #
# --------------------------------------------------------------------------- #
def _scheduled_sync(attempt=0):
    """Sincronización automática. Si falla, se reintenta hasta cfg['retries'] veces
    (cada cfg['retry_wait_min'] minutos); solo si fallan todos se avisa al móvil.
    Las sincronizaciones manuales no se reintentan ni avisan."""
    cfg = store.get_config()
    trigger = "auto" if attempt == 0 else f"retry{attempt}"
    res = sync_runner.run_sync(store, trigger=trigger)
    status = res.get("status")
    if status == "skipped":
        return  # ya había otra en marcha; esa decidirá
    if status == "ok":
        if scheduler.get_job("retry"):
            scheduler.remove_job("retry")
        if store.get_value("alert_open"):
            store.set_value("alert_open", False)
            notify.send(cfg, "Sincronizador FMP recuperado",
                        f"La ejecución #{res.get('id')} ha ido bien: {res.get('message')}",
                        urgent=False)
        return

    retries = max(0, int(cfg.get("retries", 0) or 0))
    if attempt < retries:
        wait = max(1, int(cfg.get("retry_wait_min", 15) or 15))
        scheduler.add_job(_scheduled_sync, "date", id="retry", replace_existing=True,
                          run_date=datetime.now(TZ) + timedelta(minutes=wait),
                          kwargs={"attempt": attempt + 1})
        return

    # Fallaron el intento inicial y todos los reintentos: avisar (una sola vez
    # hasta que se recupere, para no mandar un aviso cada 4 horas).
    if not store.get_value("alert_open"):
        store.set_value("alert_open", True)
        intentos = f" tras {retries} reintento(s)" if retries else ""
        notify.send(cfg, "Error en el sincronizador FMP",
                    f"La sincronización automática ha fallado{intentos}.\n"
                    f"Ejecución #{res.get('id')}: {res.get('message')}\n"
                    "Lanzando diagnóstico automático…")
        _auto_diagnostico(cfg)


def _auto_diagnostico(cfg):
    """Diagnóstico completo cuando fallan todos los reintentos. Envía el resultado
    como aviso y deja el informe listo en Panel → Diagnóstico → Descargar informe."""
    try:
        results, watch = diagnostico.full(store, cfg, notify.send)
        store.set_value("ultimo_informe", diagnostico.report(store, cfg, results, watch))
    except Exception as e:  # noqa: BLE001
        notify.send(cfg, "Diagnóstico automático: no se pudo ejecutar", str(e))
        return
    icon = diagnostico.ICON
    bad = [r for r in results if r[0] in (diagnostico.FAIL, diagnostico.WARN)]
    n_ok = sum(1 for r in results if r[0] == diagnostico.OK)
    lines = [f"{icon[st]} {t}" + (f": {d}" if d else "") for st, t, d in bad]
    if not bad:
        lines = ["Todas las comprobaciones han ido bien: el fallo no se reproduce ahora "
                 "(¿algo puntual?)."]
    body = ("\n\n".join(lines)[:3000]
            + f"\n\n({n_ok} comprobaciones correctas)"
            + "\nInforme completo: Panel → Diagnóstico → «Descargar informe»; pásaselo a Claude.")
    notify.send(cfg, "Diagnóstico automático del sincronizador", body)


def _watch_job():
    """Revisión periódica de la web de SIDGAD aunque la sincronización vaya bien."""
    try:
        sidgad_watch.check(store, store.get_config(), notify.send)
    except Exception:  # noqa: BLE001
        pass  # sin red o portal caído: ya lo dirá la sincronización
    ha.publish()


def _startup_sync():
    """Sincronización al arrancar la app (también tras «Actualizar y reiniciar»).
    Siempre avisa al móvil con la versión y el resultado; si falla, sigue los
    mismos reintentos que las automáticas."""
    cfg = store.get_config()
    res = sync_runner.run_sync(store, trigger="inicio")
    status = res.get("status")
    if status == "skipped":
        return
    ok = status == "ok"
    retries = max(0, int(cfg.get("retries", 0) or 0))
    if ok:
        resultado = f"Sincronización correcta: {res.get('message')}"
    else:
        resultado = f"La sincronización ha FALLADO: {res.get('message')}"
        if retries:
            wait = max(1, int(cfg.get("retry_wait_min", 15) or 15))
            resultado += f"\nSe reintentará hasta {retries} vez/veces, cada {wait} min."
    notify.send(cfg, "Sincronizador FMP arrancado",
                f"Versión {VERSION}.\n{resultado}\nEjecución #{res.get('id')}.",
                urgent=not ok)

    if ok:
        store.set_value("alert_open", False)  # este aviso ya cuenta como recuperación
        if scheduler.get_job("retry"):
            scheduler.remove_job("retry")
    elif retries:
        scheduler.add_job(_scheduled_sync, "date", id="retry", replace_existing=True,
                          run_date=datetime.now(TZ) + timedelta(
                              minutes=max(1, int(cfg.get("retry_wait_min", 15) or 15))),
                          kwargs={"attempt": 1})
    else:
        store.set_value("alert_open", True)  # ya se ha avisado del error
        _auto_diagnostico(cfg)  # sin reintentos, este fallo es el definitivo


def next_retry():
    job = scheduler.get_job("retry")
    if not job or not job.next_run_time:
        return None
    return job.next_run_time.astimezone(TZ).strftime("%d/%m %H:%M")


def reschedule():
    cfg = store.get_config()
    hours = max(1, int(cfg.get("sync_every_hours", 4)))
    if scheduler.get_job("sync"):
        scheduler.reschedule_job("sync", trigger="interval", hours=hours)
    else:
        scheduler.add_job(_scheduled_sync, "interval", hours=hours, id="sync",
                          max_instances=1, coalesce=True)


def next_run():
    job = scheduler.get_job("sync")
    if not job or not job.next_run_time:
        return None
    return job.next_run_time.astimezone(TZ).strftime("%d/%m/%Y %H:%M")


# --------------------------------------------------------------------------- #
# Home Assistant (MQTT)                                                       #
# --------------------------------------------------------------------------- #
def _launch_manual_sync():
    """Lanza una sincronización manual en segundo plano. False si ya hay una en curso."""
    if sync_runner.is_running():
        return False
    threading.Thread(target=sync_runner.run_sync, args=(store,),
                     kwargs={"trigger": "manual"}, daemon=True).start()
    return True


def _ha_state():
    # Lo próximo que toque: la pasada normal o un reintento pendiente.
    runs = [j.next_run_time for j in map(scheduler.get_job, ("sync", "retry"))
            if j and j.next_run_time]
    return mqtt_ha.build_state(store, VERSION, sync_runner.is_running(),
                               min(runs).isoformat() if runs else None)


ha = mqtt_ha.Publisher(VERSION, _ha_state, _launch_manual_sync)
sync_runner.on_change = ha.publish


# --------------------------------------------------------------------------- #
# Rutas                                                                       #
# --------------------------------------------------------------------------- #
@app.route("/")
@requires_auth
def dashboard():
    cfg = store.get_config()
    sa_ok = bool(cfg.get("service_account_file") and os.path.exists(cfg["service_account_file"]))
    return render_template("dashboard.html", cfg=cfg, runs=store.recent_runs(25),
                           next_run=next_run(), running=sync_runner.is_running(),
                           sa_ok=sa_ok, last_auto=store.last_auto_run(),
                           next_retry=next_retry())


@app.route("/estado")
@requires_auth
def estado():
    return {"running": sync_runner.is_running()}


@app.route("/sync-now", methods=["POST"])
@requires_auth
def sync_now():
    if not _launch_manual_sync():
        flash("Ya hay una sincronización en curso.", "warn")
    else:
        for _ in range(20):  # hasta 1 s para que el hilo tome el control
            if sync_runner.is_running():
                break
            time.sleep(0.05)
        flash("Sincronización lanzada. El resultado aparecerá aquí al terminar.", "ok")
    return redirect(url_for("dashboard"))


@app.route("/borrar-eventos", methods=["POST"])
@requires_auth
def borrar_eventos():
    cfg = store.get_config()
    try:
        service = gcal.build_service(cfg["service_account_file"])
        n = gcal.delete_all_managed(service, cfg["calendar_id"])
        flash(f"Borrados {n} eventos del sincronizador.", "ok")
    except Exception as e:  # noqa: BLE001
        flash("No se pudo borrar: " + str(e), "error")
    return redirect(url_for("dashboard"))


@app.route("/config", methods=["GET", "POST"])
@requires_auth
def config():
    cfg = store.get_config()
    if request.method == "POST":
        try:
            # Reconstruir la lista de equipos desde la tabla editable
            teams = []
            for i in range(int(request.form.get("team_count", "0"))):
                if request.form.get(f"delete_{i}"):
                    continue
                name = request.form.get(f"tname_{i}", "").strip()
                if not name:
                    continue
                leagues = [int(x) for x in json.loads(request.form.get(f"tleagues_{i}", "[]"))]
                ids = json.loads(request.form.get(f"tids_{i}", "{}"))
                pref = request.form.get(f"prefix_{i}", "")  # sin strip: conserva el espacio final
                entry = {"name": name, "leagues": leagues,
                         "prefix": pref if pref.strip() else "🏒 "}
                if ids:
                    entry["ids"] = ids
                teams.append(entry)
            # Una instalación nueva puede configurar equipos sin consultar el catálogo.
            new_name = request.form.get("new_team_name", "").strip()
            new_leagues = request.form.get("new_team_leagues", "").strip()
            new_prefix = request.form.get("new_team_prefix", "")
            if new_name or new_leagues or new_prefix.strip():
                if not new_name or not new_leagues:
                    raise ValueError("Indica nombre de equipo e identificador de liga.")
                parts = [x.strip() for x in new_leagues.split(",")]
                if any(not re.fullmatch(r"[1-9]\d{0,14}", x) for x in parts):
                    raise ValueError("Los IDs de liga deben ser números positivos separados por comas.")
                leagues = list(dict.fromkeys(int(x) for x in parts))
                existing = {(core.norm(t["name"]), int(l)) for t in teams for l in t["leagues"]}
                if any((core.norm(new_name), l) in existing for l in leagues):
                    raise ValueError("Ya sigues ese equipo en alguna de las ligas indicadas.")
                teams.append({"name": new_name, "leagues": leagues,
                              "prefix": new_prefix if new_prefix.strip() else "🏒 "})
            cfg["teams"] = teams
            cfg["calendar_id"] = request.form["calendar_id"].strip()
            cfg["service_account_file"] = request.form["service_account_file"].strip()
            cfg["duration_min"] = int(request.form["duration_min"])
            cfg["reminder_min"] = int(request.form["reminder_min"] or 0)
            cfg["pending_color"] = request.form["pending_color"].strip().upper()
            cfg["sync_every_hours"] = max(1, int(request.form["sync_every_hours"]))
            cfg["timezone"] = request.form["timezone"].strip() or "Europe/Madrid"
            cfg["user_agent"] = request.form["user_agent"].strip()
            cfg["sync_on_start"] = bool(request.form.get("sync_on_start"))
            cfg["notify_changes"] = bool(request.form.get("notify_changes"))
            cfg["retries"] = max(0, min(10, int(request.form.get("retries") or 0)))
            cfg["retry_wait_min"] = max(1, int(request.form.get("retry_wait_min") or 15))
            for k in ("ntfy_url", "telegram_token", "telegram_chat_id"):
                cfg[k] = request.form.get(k, "").strip()
            cfg["mqtt_host"], cfg["mqtt_port"] = mqtt_ha.parse_host(
                request.form.get("mqtt_host"), int(request.form.get("mqtt_port") or 1883))
            cfg["mqtt_user"] = request.form.get("mqtt_user", "").strip()
            # La contraseña no se enseña en el formulario: vacía = conservar la guardada.
            if not cfg["mqtt_user"]:
                cfg["mqtt_password"] = ""
            elif request.form.get("mqtt_password"):
                cfg["mqtt_password"] = request.form["mqtt_password"]
            store.save_config(cfg)
            if os.environ.get('FMP_MODE') != 'probe':
                reschedule()
                ha.apply(cfg)
                ha.publish()
            flash("Configuración guardada.", "ok")
            return redirect(url_for("config"))
        except Exception as e:  # noqa: BLE001
            flash("No se pudo guardar: " + str(e), "error")
    return render_template("config.html", cfg=cfg, colors=list(core.COLOR_IDS.keys()),
                           mqtt_status=ha.status)


@app.route("/notificar-prueba", methods=["POST"])
@requires_auth
def notificar_prueba():
    cfg = store.get_config()
    if not notify.channels(cfg):
        flash("No hay ningún canal de aviso configurado (guarda primero ntfy o Telegram).", "warn")
        return redirect(url_for("config"))
    for canal, err in notify.send(cfg, "Prueba del sincronizador FMP",
                                  "Si ves esto, los avisos de error llegarán bien.", urgent=False):
        if err:
            flash(f"{canal}: no se pudo enviar ({err})", "error")
        else:
            flash(f"{canal}: aviso de prueba enviado.", "ok")
    return redirect(url_for("config"))


def _auto_prefix(comp_name):
    """Prefijo corto para el título del evento a partir del nombre de la competición."""
    n = re.sub(r"^CTO\s+AUT\s+", "", comp_name or "", flags=re.I).strip()
    n = re.sub(r"\s+", " ", n)
    for a, b in (("AUTONÓMICA", "Aut."), ("AUTONOMICA", "Aut."), ("MASCULINA", "Masc."),
                 ("FEMENINA", "Fem."), ("DIVISIÓN", "Div."), ("DIVISION", "Div.")):
        n = re.sub(a, b, n, flags=re.I)
    n = n.title()
    return ("🏒 " + n + ": ") if n else "🏒 "


def _followed_set(cfg):
    """Conjunto de (nombre normalizado, idc) que ya se siguen."""
    return {(core.norm(t["name"]), str(l)) for t in cfg["teams"] for l in t.get("leagues", [])}


def _follow(cfg, name, idc, team_id, comp_name, prefix=""):
    # Se conserva el prefijo tal cual (suele acabar en espacio, p. ej. "🏒 Liga: ");
    # solo si viene vacío se usa el automático.
    prefix = prefix if (prefix or "").strip() else _auto_prefix(comp_name)
    for t in cfg["teams"]:
        if core.norm(t["name"]) == core.norm(name) and int(idc) in t.get("leagues", []):
            t["prefix"] = prefix  # permite editar el prefijo de uno ya seguido
            if team_id:
                t.setdefault("ids", {})[idc] = team_id
            return
    entry = {"name": name, "leagues": [int(idc)], "prefix": prefix}
    if team_id:
        entry["ids"] = {idc: team_id}
    cfg["teams"].append(entry)


def _unfollow(cfg, name, idc):
    kept = []
    for t in cfg["teams"]:
        if core.norm(t["name"]) == core.norm(name) and int(idc) in t.get("leagues", []):
            t["leagues"] = [l for l in t["leagues"] if l != int(idc)]
            if t.get("ids"):
                t["ids"].pop(idc, None)
            if t["leagues"]:
                kept.append(t)  # aún sigue a este equipo en otra competición
        else:
            kept.append(t)
    cfg["teams"] = kept


@app.route("/teams", methods=["GET", "POST"])
@requires_auth
def teams():
    cfg = store.get_config()
    if request.method == "POST":
        action = request.form.get("action")
        idc = request.form.get("idc", "").strip()
        name = request.form.get("name", "").strip()
        team_id = request.form.get("team_id", "").strip()
        comp_name = request.form.get("comp_name", "").strip()
        prefix = request.form.get("prefix", "")
        season = request.form.get("season", "")
        try:
            if action == "follow":
                _follow(cfg, name, idc, team_id, comp_name, prefix)
                flash(f"Guardado: {name}.", "ok")
            elif action == "unfollow":
                _unfollow(cfg, name, idc)
                flash(f"Has dejado de seguir a {name}.", "ok")
            store.save_config(cfg)
        except Exception as e:  # noqa: BLE001
            flash("No se pudo guardar: " + str(e), "error")
        return redirect(url_for("teams", season=season))

    error, seasons, comps, sel = None, [], [], None
    try:
        catalog = fetch.get_catalog(cfg, store=store)
        seasons = sorted({(c["season_id"], c["season_name"]) for c in catalog},
                         key=lambda s: int(s[0]), reverse=True)
        sel = request.args.get("season") or (seasons[0][0] if seasons else "")
        comps = sorted([c for c in catalog if c["season_id"] == sel], key=lambda c: c["name"])
        # prefijo actual de cada equipo seguido, por (nombre normalizado, idc)
        cur_prefix = {}
        for t in cfg["teams"]:
            for l in t.get("leagues", []):
                cur_prefix[(core.norm(t["name"]), str(l))] = t.get("prefix", "")
        for c in comps:
            c["prefix_default"] = _auto_prefix(c["name"])
            for t in c["teams"]:
                fkey = (core.norm(t["name"]), c["idc"])
                t["followed"] = fkey in cur_prefix
                t["prefix_value"] = cur_prefix.get(fkey) or c["prefix_default"]
    except Exception as e:  # noqa: BLE001
        error = str(e)
    return render_template("teams.html", error=error, seasons=seasons, comps=comps, season=sel)


@app.route("/actualizar", methods=["GET", "POST"])
@requires_auth
def actualizar():
    if request.method == "POST":
        try:
            applied, log = updater.update()
        except updater.UpdateError as e:
            flash("No se pudo actualizar: " + str(e), "error")
            return redirect(url_for("actualizar"))
        if not applied:
            flash("Ya estás en la última versión.", "ok")
            return redirect(url_for("actualizar"))
        # Reinicia cuando acabe la sincronización en curso, si la hay.
        updater.restart(wait_for=sync_runner.is_running)
        return render_template("actualizar.html", restarting=True, applied=applied, log=log)

    info, error = None, None
    try:
        info = updater.status() if request.args.get("buscar") else updater.current()
    except updater.UpdateError as e:
        error = str(e)
    return render_template("actualizar.html", info=info, error=error,
                           checked=bool(request.args.get("buscar")))


@app.route("/diagnostico")
@requires_auth
def diagnostico_view():
    results = watch = informe = None
    if request.args.get("ejecutar"):
        cfg = store.get_config()
        results, watch = diagnostico.full(store, cfg, notify.send)
        informe = diagnostico.report(store, cfg, results, watch)
        store.set_value("ultimo_informe", informe)
    ref = store.get_value("sidgad_ref") or {}
    return render_template("diagnostico.html", results=results, watch=watch, informe=informe,
                           ref_fecha=ref.get("captured"))


@app.route("/diagnostico/informe.txt")
@requires_auth
def diagnostico_informe():
    informe = store.get_value("ultimo_informe")
    if not informe:
        cfg = store.get_config()
        results, watch = diagnostico.full(store, cfg, notify.send)
        informe = diagnostico.report(store, cfg, results, watch)
    name = f"diagnostico-fmp-{datetime.now(TZ).strftime('%Y%m%d-%H%M')}.txt"
    return Response(informe, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/diagnostico/referencia", methods=["POST"])
@requires_auth
def diagnostico_referencia():
    if sidgad_watch.accept_current(store):
        flash("La web actual de SIDGAD queda como referencia.", "ok")
    else:
        flash("Ejecuta primero el diagnóstico.", "warn")
    return redirect(url_for("diagnostico_view", ejecutar=1))


@app.route("/runs/<int:run_id>")
@requires_auth
def run_detail(run_id):
    run = store.get_run(run_id)
    if not run:
        return redirect(url_for("dashboard"))
    return render_template("run.html", run=run)


@app.template_filter("localtime")
def localtime(iso):
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso).astimezone(TZ).strftime("%d/%m %H:%M:%S")
    except ValueError:
        return iso


def start_background():
    reschedule()
    if store.get_config().get("sync_on_start", True):
        # Unos segundos de margen para que la red esté lista tras arrancar la Raspberry.
        scheduler.add_job(_startup_sync, "date", id="startup", replace_existing=True,
                          run_date=datetime.now(TZ) + timedelta(seconds=20))
    # Vigilar la web de SIDGAD cada 12 h (la primera, al minuto y medio de arrancar).
    scheduler.add_job(_watch_job, "interval", hours=12, id="watch", replace_existing=True,
                      next_run_time=datetime.now(TZ) + timedelta(seconds=90))
    # Refresco periódico del estado en Home Assistant (hora de la siguiente pasada, etc.).
    scheduler.add_job(ha.publish, "interval", minutes=5, id="ha", replace_existing=True,
                      max_instances=1, coalesce=True)
    scheduler.start()
    ha.apply(store.get_config())


def main():
    start_background()
    app.run(host="0.0.0.0", port=PORT, threaded=True)


if __name__ == "__main__":
    main()
