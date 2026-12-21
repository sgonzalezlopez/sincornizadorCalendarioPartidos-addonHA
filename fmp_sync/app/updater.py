"""
Actualización de la aplicación desde el panel (sin entrar por SSH).

  status()   -> consulta GitHub (git fetch) y dice si hay commits nuevos.
  update()   -> git pull --ff-only, reinstala dependencias si cambió
                requirements.txt y deja el reinicio preparado.
  restart()  -> vuelve a arrancar el propio proceso (os.execv), con o sin systemd
                y sin necesitar sudo.

Requisitos en la Raspberry: que la carpeta sea un clon de git y que `git pull`
funcione sin pedir contraseña (clave SSH o credenciales guardadas). Si git
pidiera contraseña, falla con un mensaje en vez de quedarse colgado.
"""

import os
import subprocess
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
_lock = threading.Lock()


class UpdateError(RuntimeError):
    pass


def _git(*args, timeout=60, strip=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        r = subprocess.run(["git", *args], cwd=BASE, env=env, timeout=timeout,
                           capture_output=True, text=True)
    except FileNotFoundError:
        raise UpdateError("No encuentro el comando git en la Raspberry.")
    except subprocess.TimeoutExpired:
        raise UpdateError(f"git {args[0]} tardó demasiado (¿sin conexión a GitHub?).")
    if r.returncode != 0:
        raise UpdateError(f"git {args[0]} falló: {(r.stderr or r.stdout).strip()[-500:]}")
    return r.stdout.strip() if strip else r.stdout


def _commits(rango):
    out = _git("log", "--format=%h|%ad|%s", "--date=format:%d/%m/%Y %H:%M", rango)
    return [dict(zip(("hash", "date", "subject"), l.split("|", 2)))
            for l in out.splitlines() if l]


def current():
    """Versión instalada, sin tocar la red."""
    if not os.path.isdir(os.path.join(BASE, ".git")):
        raise UpdateError("Esta carpeta no es un clon de git; no se puede actualizar desde aquí.")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    head = _commits("-1")[0]
    # Sin strip: cada línea de --porcelain empieza por dos columnas de estado
    # (" M fichero"); quitar el espacio inicial cortaba la primera letra del nombre.
    out = _git("status", "--porcelain", "--untracked-files=no", strip=False)
    dirty = [l[3:].strip() for l in out.splitlines() if len(l) > 3]
    return {"branch": branch, "head": head, "dirty": dirty}


def status():
    """Versión instalada + commits pendientes en GitHub (hace git fetch)."""
    info = current()
    _git("fetch", "--quiet", "origin", info["branch"], timeout=90)
    upstream = f'origin/{info["branch"]}'
    info["pending"] = _commits(f"HEAD..{upstream}")
    info["ahead"] = int(_git("rev-list", "--count", f"{upstream}..HEAD") or 0)
    # Los ficheros tocados a mano solo estorban si la actualización también los
    # cambia (p. ej. fmp-sync.service adaptado a tu usuario no estorba).
    incoming = set(_git("diff", "--name-only", f"HEAD...{upstream}").splitlines())
    info["conflicts"] = [f for f in info["dirty"] if f in incoming]
    return info


def update():
    """Trae los cambios. Devuelve (lista de commits aplicados, líneas de log)."""
    if not _lock.acquire(blocking=False):
        raise UpdateError("Ya hay una actualización en curso.")
    try:
        log = []
        info = status()
        if info["conflicts"]:
            raise UpdateError("La actualización cambia ficheros que están modificados a mano "
                              "en la Raspberry: " + ", ".join(info["conflicts"])
                              + ". Guarda una copia de tus cambios y deshazlos "
                              "(git checkout -- <fichero>) antes de actualizar.")
        if not info["pending"]:
            return [], ["Ya estás en la última versión."]
        before = _git("rev-parse", "HEAD")
        log.append(_git("pull", "--ff-only", "origin", info["branch"], timeout=120))
        changed = _git("diff", "--name-only", before, "HEAD").splitlines()
        if "requirements.txt" in changed:
            log.append("requirements.txt ha cambiado: instalando dependencias…")
            r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                                os.path.join(BASE, "requirements.txt")],
                               cwd=BASE, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                log.append("AVISO: pip falló: " + (r.stderr or r.stdout).strip()[-500:])
        return info["pending"], log
    finally:
        _lock.release()


def restart(delay=1.5, wait_for=None):
    """Reinicia el proceso en segundo plano, tras dejar responder a la petición.
    wait_for: función que devuelve True mientras haya trabajo en curso (p. ej. una
    sincronización); se espera a que acabe, hasta 5 minutos."""
    def _go():
        time.sleep(delay)
        limit = time.time() + 300
        while wait_for and wait_for() and time.time() < limit:
            time.sleep(2)
        sys.stdout.flush()
        sys.stderr.flush()
        # Cierra todo lo heredable (el socket del puerto incluido) para que la
        # nueva instancia pueda volver a escuchar en el mismo puerto.
        os.closerange(3, 4096)
        os.execv(sys.executable, [sys.executable, *sys.argv])
    threading.Thread(target=_go, daemon=True).start()
