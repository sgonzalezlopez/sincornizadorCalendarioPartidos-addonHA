"""Entrypoint HAOS: datos persistentes, importación única y usuario no root."""
import json
import os
import pwd
import shutil
import sqlite3
from pathlib import Path

DATA = Path("/data")
IMPORT = Path("/share/fmp-sync-import")
DB = DATA / "fmp-sync.db"
KEY = DATA / "service_account.json"

def migrate():
    if DB.exists() or KEY.exists():
        raise RuntimeError("Importación cancelada: ya hay datos persistentes; no se sobrescriben.")
    db, key = IMPORT / DB.name, IMPORT / KEY.name
    if not db.is_file() or not key.is_file() or db.is_symlink() or key.is_symlink():
        raise RuntimeError("Faltan los dos ficheros de migración en /share/fmp-sync-import.")
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Copia SQLite inválida.")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"settings", "runs", "team_ids"} <= tables:
            raise RuntimeError("La copia no corresponde al sincronizador FMP.")
    credentials = json.loads(key.read_text())
    if not credentials.get("client_email") or not credentials.get("private_key"):
        raise RuntimeError("Fichero de cuenta de servicio inválido.")
    for source, target in ((db, DB), (key, KEY)):
        tmp = target.with_suffix(".import")
        shutil.copyfile(source, tmp)
        tmp.chmod(0o600)
        os.replace(tmp, target)
    with sqlite3.connect(DB) as conn:
        row = conn.execute("SELECT v FROM settings WHERE k='config'").fetchone()
        if row:
            cfg = json.loads(row[0])
            cfg["service_account_file"] = str(KEY)
            conn.execute("UPDATE settings SET v=? WHERE k='config'", (json.dumps(cfg),))


def main():
    options = json.loads((DATA / "options.json").read_text())
    if options.get("import_on_start"):
        migrate()
        print("Importación completada. Desactiva import_on_start antes del próximo reinicio.")
    account = pwd.getpwnam("fmp")
    # El proceso web y el navegador no ejecutan como root.
    # No modificar permisos de options.json ni del recurso compartido.
    os.chown(DATA, account.pw_uid, account.pw_gid)
    for path in (DB, KEY):
        if path.exists():
            os.chown(path, account.pw_uid, account.pw_gid)
            path.chmod(0o600)
    os.umask(0o077)
    os.chdir(DATA)
    os.environ.update(FMP_DB=str(DB), FMP_PORT="8099", FMP_VERSION="0.1.3",
                      FMP_MODE="legacy" if options.get("mode") == "legacy" else "probe",
                      FMP_DEBUG="1" if options.get("debug") else "0",
                      FMP_PROBE_TIMEOUT=str(options.get("probe_timeout", 60)),
                      FMP_DEBUG_DIR=str(DATA / "probe-debug"),
                      HOME=account.pw_dir)
    print(f"[fmp] Opciones: mode={options.get('mode')} debug={bool(options.get('debug'))} "
          f"probe_timeout={options.get('probe_timeout', 60)} "
          f"import_on_start={bool(options.get('import_on_start'))}", flush=True)
    os.initgroups(account.pw_name, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    os.execv("/usr/local/bin/python", ["python", "/opt/fmp/ha_app.py"])

if __name__ == "__main__":
    main()
