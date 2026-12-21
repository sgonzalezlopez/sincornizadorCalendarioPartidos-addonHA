"""Servidor del add-on; Ingress y modo de prueba sin escrituras."""
import hmac
import os
import re
import secrets
import subprocess
import sys
import threading
from pathlib import Path

from flask import abort, redirect, render_template, request, send_file, session, url_for
from waitress import serve
import app as original

app = original.app
PROBE = os.environ.get("FMP_MODE", "probe") != "legacy"
app.config.update(SESSION_COOKIE_NAME="fmp_ha_session", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax")
_lock = threading.Lock()
BASE = Path(__file__).resolve().parent
PROBE_TIMEOUT = max(10, min(120, int(os.environ.get("FMP_PROBE_TIMEOUT", "60"))))
DEBUG_DIR = Path(os.environ.get("FMP_DEBUG_DIR", "/data/probe-debug"))


def log(msg):
    print(f"[fmp] {msg}", flush=True)


class IngressOnly:
    def __init__(self, inner):
        self.inner = inner

    def __call__(self, env, start_response):
        if env.get("REMOTE_ADDR") != "172.30.32.2":
            start_response("403 Forbidden", [("Content-Type", "text/plain")])
            return [b"Ingress only"]
        path = env.get("HTTP_X_INGRESS_PATH", "")
        if path:
            if not re.fullmatch(r"/api/hassio_ingress/[A-Za-z0-9_-]+/?", path):
                start_response("400 Bad Request", [("Content-Type", "text/plain")])
                return [b"Invalid ingress path"]
            env["SCRIPT_NAME"] = path.rstrip("/")
        return self.inner(env, start_response)


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


@app.context_processor
def context():
    return {"csrf_token": csrf_token, "probe_mode": PROBE}


@app.before_request
def guard():
    if request.method == "POST":
        expected = session.get("csrf", "")
        actual = request.form.get("csrf_token", "")
        if not expected or not hmac.compare_digest(expected, actual):
            abort(403)
    # Container upgrades are handled in Supervisor. Manual deletion is disabled
    # until reconciliation and source completeness have been validated.
    if request.endpoint in {"actualizar", "borrar_eventos"}:
        abort(403)
    if PROBE and request.endpoint in {
        "sync_now", "notificar_prueba", "teams", "diagnostico_view",
        "diagnostico_informe", "diagnostico_referencia"
    }:
        abort(403)


def _probe_worker():
    try:
        from browser_probe import configured_targets
        from browser_probe import ProbeError
        try:
            targets = configured_targets(original.store.get_config())
        except ProbeError as exc:
            original.store.set_value("browser_probe_result", {
                "exit_code": 1, "output": "", "log": str(exc)})
            return
        log(f"Prueba Chromium iniciada: {len(targets)} liga(s), timeout {PROBE_TIMEOUT}s por paso")
        total = min(1800, max(160, (2 * PROBE_TIMEOUT + 40) * len(targets) + 60))
        proc = subprocess.run(
            [sys.executable, str(BASE / "browser_probe.py"), "--db", original.DB_PATH,
             "--headless", "--timeout", str(PROBE_TIMEOUT)],
            capture_output=True, text=True, timeout=total,
        )
        # Volcar las trazas al log del complemento (Ajustes → Apps → FMP Hockey Sync → Registro)
        for line in proc.stderr.splitlines():
            print(line, flush=True)
        log(f"Prueba Chromium terminada con código {proc.returncode}")
        original.store.set_value("browser_probe_result", {
            "exit_code": proc.returncode, "output": proc.stdout[-60000:],
            "log": proc.stderr[-20000:]})
    except subprocess.TimeoutExpired as exc:
        err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        for line in err.splitlines():
            print(line, flush=True)
        log(f"Prueba Chromium abortada: superó {exc.timeout}s en total")
        original.store.set_value("browser_probe_result", {
            "exit_code": 2, "output": "",
            "log": (err[-18000:] + f"\nTiempo total de prueba agotado ({exc.timeout}s)")})
    except Exception as exc:
        import traceback
        log("Error lanzando la prueba Chromium:\n" + traceback.format_exc())
        original.store.set_value("browser_probe_result", {"exit_code": 2, "output": "",
                                                           "log": f"{type(exc).__name__}: {exc}"})
    finally:
        _lock.release()


@app.route("/browser-test", methods=["GET", "POST"])
def browser_test():
    if request.method == "POST":
        if _lock.acquire(blocking=False):
            threading.Thread(target=_probe_worker, daemon=True).start()
        return redirect(url_for("browser_test"))
    files = sorted(DEBUG_DIR.glob("liga*"), reverse=True)[:10] if DEBUG_DIR.is_dir() else []
    return render_template("browser_test.html", running=_lock.locked(),
                           result=original.store.get_value("browser_probe_result"),
                           debug_files=[f.name for f in files], probe_timeout=PROBE_TIMEOUT)


@app.route("/browser-test/debug/<name>")
def browser_debug_file(name):
    if not re.fullmatch(r"liga\d{1,15}-\d{8}-\d{6}\.(png|txt)", name):
        abort(404)
    path = DEBUG_DIR / name
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="image/png" if name.endswith(".png") else "text/plain")


def main():
    log(f"Arrancando FMP Hockey Sync {os.environ.get('FMP_VERSION', '?')} "
        f"modo={'probe' if PROBE else 'legacy'} debug={os.environ.get('FMP_DEBUG', '0')} "
        f"timeout_prueba={PROBE_TIMEOUT}s")
    if not PROBE:
        original.start_background()
    serve(IngressOnly(app), host="0.0.0.0", port=8099, threads=4)


if __name__ == "__main__":
    main()
