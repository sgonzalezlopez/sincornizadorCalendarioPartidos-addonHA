"""Almacén en SQLite: configuración, ids de equipo detectados e historial de ejecuciones."""

import json
import sqlite3
import threading
from datetime import datetime, timezone

_LOCK = threading.Lock()

DEFAULT_CONFIG = {
    "portal_url": "https://www.hockeypatines.fmp.es/",
    "origin": "https://www.hockeypatines.fmp.es",
    "token_url": "https://www.server2.sidgad.es/sg_token.php",
    "user_agent": ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "calendar_id": "",
    "service_account_file": "service_account.json",
    "duration_min": 90,
    "timezone": "Europe/Madrid",
    "pending_color": "ORANGE",
    "reminder_min": 30,
    "sync_every_hours": 4,
    "sync_on_start": True,
    "notify_changes": True,    # avisar al móvil de partidos nuevos, cambiados o eliminados     # al arrancar: sincronizar y avisar al móvil
    "retries": 2,              # reintentos de una sincronización automática fallida
    "retry_wait_min": 15,      # minutos entre reintentos
    "ntfy_url": "",            # p. ej. https://ntfy.sh/mi-tema-secreto
    "telegram_token": "",
    "telegram_chat_id": "",
    "mqtt_host": "",           # servidor MQTT de Home Assistant (vacío = no se usa)
    "mqtt_port": 1883,
    "mqtt_user": "",
    "mqtt_password": "",
    "teams": [],
}


class Store:
    def __init__(self, path):
        self.path = path
        self._init()

    def _conn(self):
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def _init(self):
        with _LOCK, self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS team_ids (k TEXT PRIMARY KEY, v TEXT)")
            c.execute("""CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started TEXT, finished TEXT, status TEXT, trigger TEXT,
                created INTEGER DEFAULT 0, updated INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0,
                matches INTEGER DEFAULT 0, message TEXT, log TEXT)""")
            # Migración para bases de datos antiguas sin la columna 'trigger'
            cols = [r[1] for r in c.execute("PRAGMA table_info(runs)").fetchall()]
            if "trigger" not in cols:
                c.execute("ALTER TABLE runs ADD COLUMN trigger TEXT")
            row = c.execute("SELECT v FROM settings WHERE k='config'").fetchone()
            if not row:
                c.execute("INSERT INTO settings (k, v) VALUES ('config', ?)",
                          (json.dumps(DEFAULT_CONFIG),))

    # ---- configuración ----
    def get_config(self):
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT v FROM settings WHERE k='config'").fetchone()
        cfg = dict(DEFAULT_CONFIG)
        if row:
            cfg.update(json.loads(row["v"]))
        return cfg

    def save_config(self, cfg):
        with _LOCK, self._conn() as c:
            c.execute("INSERT INTO settings (k, v) VALUES ('config', ?) "
                      "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (json.dumps(cfg),))

    # ---- valores sueltos (estado interno) ----
    def get_value(self, key, default=None):
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT v FROM settings WHERE k=?", ("v:" + key,)).fetchone()
        return json.loads(row["v"]) if row else default

    def set_value(self, key, value):
        with _LOCK, self._conn() as c:
            c.execute("INSERT INTO settings (k, v) VALUES (?, ?) "
                      "ON CONFLICT(k) DO UPDATE SET v=excluded.v", ("v:" + key, json.dumps(value)))

    # ---- ids de equipo (cache por equipo+liga) ----
    def get_team_id(self, key):
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT v FROM team_ids WHERE k=?", (key,)).fetchone()
        return row["v"] if row else None

    def set_team_id(self, key, value):
        with _LOCK, self._conn() as c:
            c.execute("INSERT INTO team_ids (k, v) VALUES (?, ?) "
                      "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(value)))

    # ---- historial de ejecuciones ----
    def start_run(self, trigger="auto"):
        with _LOCK, self._conn() as c:
            cur = c.execute("INSERT INTO runs (started, status, trigger) VALUES (?, 'running', ?)",
                            (datetime.now(timezone.utc).isoformat(), trigger))
            return cur.lastrowid

    def finish_run(self, run_id, status, counts, message, log_lines):
        with _LOCK, self._conn() as c:
            c.execute("""UPDATE runs SET finished=?, status=?, created=?, updated=?, deleted=?,
                         matches=?, message=?, log=? WHERE id=?""",
                      (datetime.now(timezone.utc).isoformat(), status,
                       counts.get("created", 0), counts.get("updated", 0),
                       counts.get("deleted", 0), counts.get("matches", 0),
                       message, "\n".join(log_lines), run_id))
            # conservar solo las últimas 100 ejecuciones
            c.execute("DELETE FROM runs WHERE id NOT IN "
                      "(SELECT id FROM runs ORDER BY id DESC LIMIT 100)")

    def recent_runs(self, limit=25):
        with _LOCK, self._conn() as c:
            rows = c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get_run(self, run_id):
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def last_finished_run(self):
        """La última sincronización terminada, del tipo que sea (ok o error)."""
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT * FROM runs WHERE finished IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def last_ok_run(self):
        """La última sincronización que terminó bien."""
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT * FROM runs WHERE status='ok' AND finished IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def last_auto_run(self):
        """La última sincronización automática ya terminada (ok o error)."""
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT * FROM runs WHERE (trigger IN ('auto', 'inicio') OR trigger LIKE 'retry%') AND finished IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None
