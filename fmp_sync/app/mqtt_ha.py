"""
Publica el estado del sincronizador en Home Assistant por MQTT (opcional).

Usa el descubrimiento automático: al conectar aparece solo en Home Assistant un
dispositivo «Sincronizador de hockey» con sus sensores y un botón para sincronizar.
No hace falta tocar YAML.

Si la app se cae o se apaga la Raspberry, el propio servidor MQTT publica
«offline» (última voluntad) y Home Assistant marca el dispositivo como no disponible.

Sin servidor configurado no hace nada, y ningún fallo de MQTT afecta a la
sincronización: aquí no se lanza ninguna excepción hacia fuera.
"""

import json
import threading

NODE = "fmp_sync"
T_STATUS = f"{NODE}/status"     # online / offline
T_STATE = f"{NODE}/state"       # JSON con todo el estado
T_CMD = f"{NODE}/sync/set"      # orden de sincronizar
T_DISCOVERY = f"homeassistant/device/{NODE}/config"
PAYLOAD_SYNC = "PRESS"
MAX_STATE = 250                 # Home Assistant admite 255 caracteres por estado


def parse_host(raw, port=1883):
    """Admite «192.168.1.10», «mqtt://192.168.1.10:1883»… Devuelve (host, puerto)."""
    h = (raw or "").strip()
    if "://" in h:
        h = h.split("://", 1)[1]
    h = h.split("/", 1)[0]
    if h.count(":") == 1:
        h, p = h.split(":")
        if p.isdigit():
            port = int(p)
    return h, int(port or 1883)


def discovery(version):
    """Mensaje de descubrimiento del dispositivo completo."""
    def comp(platform, key, name, **extra):
        c = {"p": platform, "unique_id": f"{NODE}_{key}", "name": name,
             "default_entity_id": f"{platform}.{NODE}_{key}",
             "availability_topic": T_STATUS}
        if platform != "button":
            c["state_topic"] = T_STATE
            c["value_template"] = "{{ value_json.%s }}" % key
        c.update(extra)
        return c

    def onoff(key):
        return ("{% if value_json." + key + " is none %}None{% else %}"
                "{{ 'ON' if value_json." + key + " else 'OFF' }}{% endif %}")

    diag = {"entity_category": "diagnostic"}
    cmps = [
        comp("sensor", "resultado", "Resultado", device_class="enum",
             options=["Correcta", "Error"], icon="mdi:calendar-sync"),
        comp("binary_sensor", "problema", "Problema", device_class="problem",
             value_template=onoff("problema")),
        comp("binary_sensor", "en_marcha", "En marcha", device_class="running",
             value_template=onoff("en_marcha")),
        comp("sensor", "mensaje", "Mensaje", icon="mdi:message-text-outline"),
        comp("sensor", "ultima", "Última sincronización", device_class="timestamp"),
        comp("sensor", "ultima_correcta", "Última correcta", device_class="timestamp"),
        comp("sensor", "siguiente", "Siguiente sincronización", device_class="timestamp"),
        comp("sensor", "partidos", "Partidos", icon="mdi:hockey-sticks",
             state_class="measurement"),
        comp("sensor", "nuevos", "Nuevos", icon="mdi:calendar-plus"),
        comp("sensor", "actualizados", "Actualizados", icon="mdi:calendar-edit"),
        comp("sensor", "borrados", "Borrados", icon="mdi:calendar-remove"),
        comp("binary_sensor", "sidgad_cambio", "Cambios en la web de SIDGAD",
             device_class="problem", value_template=onoff("sidgad_cambio"), **diag),
        comp("sensor", "version", "Versión", icon="mdi:source-branch", **diag),
        comp("button", "sincronizar", "Sincronizar ahora", icon="mdi:sync",
             command_topic=T_CMD, payload_press=PAYLOAD_SYNC),
    ]
    return {
        "device": {"identifiers": [NODE], "name": "Sincronizador de hockey",
                   "manufacturer": "sincronizadorPartidosHockey",
                   "model": "FMP → Google Calendar", "sw_version": version},
        "origin": {"name": "sincronizadorPartidosHockey", "sw_version": version},
        "components": {c["unique_id"]: c for c in cmps},
    }


def build_state(store, version, running, siguiente):
    """Estado a publicar. `siguiente`: fecha ISO con zona, o None."""
    last = store.last_finished_run() or {}
    good = store.last_ok_run() or {}
    status = last.get("status")
    msg = last.get("message") or ""
    sidgad = (store.get_value("sidgad_last") or {}).get("compare", {}).get("changed")
    return {
        "resultado": {"ok": "Correcta", "error": "Error"}.get(status),
        "problema": None if not status else status != "ok",
        "en_marcha": bool(running),
        "mensaje": (msg if len(msg) <= MAX_STATE else msg[:MAX_STATE - 1] + "…") or None,
        "ultima": last.get("finished"),
        "ultima_correcta": good.get("finished"),
        "siguiente": siguiente,
        # En una ejecución fallida el recuento queda a 0: se mantiene el de la última buena.
        "partidos": good.get("matches"),
        "nuevos": last.get("created"),
        "actualizados": last.get("updated"),
        "borrados": last.get("deleted"),
        "sidgad_cambio": sidgad,
        "version": version,
    }


class Publisher:
    """Mantiene la conexión con el servidor MQTT y publica el estado.

    state_fn():  devuelve el dict a publicar (ver build_state).
    sync_fn():   se llama al pulsar el botón en Home Assistant; no debe bloquear."""

    def __init__(self, version, state_fn, sync_fn):
        self._version = version
        self._state_fn = state_fn
        self._sync_fn = sync_fn
        self._lock = threading.Lock()
        self._client = None
        self._settings = None
        self._status = "Sin configurar"

    @property
    def status(self):
        """Texto para la pantalla de Configuración."""
        return self._status

    def apply(self, cfg):
        """Conecta, reconecta o desconecta según la configuración guardada."""
        try:
            host, port = parse_host(cfg.get("mqtt_host"), cfg.get("mqtt_port"))
            new = (host, port, (cfg.get("mqtt_user") or "").strip(),
                   cfg.get("mqtt_password") or "") if host else None
            with self._lock:
                if new == self._settings and (self._client or not new):
                    return
                # Si se ha vaciado el servidor, se retira también de Home Assistant.
                self._stop(remove=new is None)
                self._settings = new
                if new:
                    self._start(*new)
                else:
                    self._status = "Sin configurar"
        except Exception as e:  # noqa: BLE001
            self._status = f"Error: {e}"

    def publish(self):
        """Publica el estado actual (si hay conexión)."""
        c = self._client
        if c is None or not c.is_connected():
            return
        try:
            c.publish(T_STATE, json.dumps(self._state_fn(), ensure_ascii=False), qos=1, retain=True)
        except Exception as e:  # noqa: BLE001
            self._status = f"Error al publicar: {e}"

    # ---- interno ----
    def _start(self, host, port, user, password):
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self._status = ("Falta la librería paho-mqtt: ejecuta "
                            "./venv/bin/pip install -r requirements.txt y reinicia")
            return
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=NODE)
        if user:
            c.username_pw_set(user, password or None)
        c.will_set(T_STATUS, "offline", qos=1, retain=True)
        c.reconnect_delay_set(min_delay=2, max_delay=120)
        c.on_connect = self._on_connect
        c.on_connect_fail = self._on_connect_fail
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        self._status = f"Conectando con {host}:{port}…"
        self._client = c
        c.connect_async(host, port, keepalive=60)
        c.loop_start()

    def _stop(self, remove=False):
        c, self._client = self._client, None
        if c is None:
            return
        try:
            if c.is_connected():
                msgs = [c.publish(T_STATUS, "offline", qos=1, retain=True)]
                if remove:  # un mensaje vacío borra el dispositivo en Home Assistant
                    msgs = [c.publish(t, "", qos=1, retain=True)
                            for t in (T_DISCOVERY, T_STATE, T_STATUS)]
                for m in msgs:
                    m.wait_for_publish(timeout=3)
            c.disconnect()
        except Exception:  # noqa: BLE001
            pass  # se corta la conexión justo ahora: da igual, se está cerrando
        finally:
            c.loop_stop()

    def _on_connect(self, client, userdata, flags, reason, props):
        if client is not self._client:
            return
        if reason.is_failure:
            self._status = f"El servidor rechaza la conexión: {reason}"
            return
        self._status = "Conectado"
        client.subscribe(T_CMD, qos=1)
        client.publish(T_DISCOVERY, json.dumps(discovery(self._version), ensure_ascii=False),
                       qos=1, retain=True)
        client.publish(T_STATUS, "online", qos=1, retain=True)
        self.publish()

    def _on_connect_fail(self, client, userdata):
        if client is self._client:
            self._status = "No se puede llegar al servidor; se seguirá intentando"

    def _on_disconnect(self, client, userdata, flags, reason, props):
        # Si el rechazo fue por usuario o contraseña, se conserva ese mensaje.
        if client is self._client and not self._status.startswith("El servidor rechaza"):
            self._status = "Desconectado; reintentando"

    def _on_message(self, client, userdata, msg):
        # Una orden retenida se repetiría en cada reconexión: se ignora.
        if msg.retain or msg.topic != T_CMD or msg.payload.decode("utf-8", "replace") != PAYLOAD_SYNC:
            return
        try:
            self._sync_fn()
        except Exception as e:  # noqa: BLE001
            self._status = f"Error al sincronizar desde Home Assistant: {e}"
