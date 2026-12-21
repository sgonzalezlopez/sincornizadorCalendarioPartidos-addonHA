"""Pruebas de la publicación en Home Assistant (sin red). Ejecuta: python tests/test_mqtt.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import diagnostico  # noqa: E402
import mqtt_ha  # noqa: E402
from store import Store  # noqa: E402


def _store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


def test_parse_host():
    assert mqtt_ha.parse_host("192.168.1.10") == ("192.168.1.10", 1883)
    assert mqtt_ha.parse_host(" mqtt://casa.local:1884/ ", 1883) == ("casa.local", 1884)
    assert mqtt_ha.parse_host("") == ("", 1883)


def test_state_sin_ejecuciones():
    st = mqtt_ha.build_state(_store(), "v", False, None)
    assert st["resultado"] is None and st["problema"] is None and st["partidos"] is None


def test_state_tras_error_conserva_los_partidos():
    s = _store()
    s.finish_run(s.start_run("auto"), "ok", {"matches": 12, "created": 2}, "bien", [])
    s.finish_run(s.start_run("auto"), "error", {}, "x" * 400, [])
    s.start_run("auto")  # una a medias no cuenta como la última
    st = mqtt_ha.build_state(s, "v", True, "2026-12-17T16:00:00+01:00")
    assert st["resultado"] == "Error" and st["problema"] is True and st["en_marcha"] is True
    assert st["partidos"] == 12 and st["nuevos"] == 0
    assert len(st["mensaje"]) == mqtt_ha.MAX_STATE
    assert st["ultima_correcta"] < st["ultima"]


def test_discovery_cubre_el_estado():
    d = mqtt_ha.discovery("v")["components"]
    keys = {k[len(mqtt_ha.NODE) + 1:] for k in d}
    assert keys - {"sincronizar"} == set(mqtt_ha.build_state(_store(), "v", False, None))


def test_sin_servidor_no_hace_nada():
    p = mqtt_ha.Publisher("v", dict, lambda: None)
    p.apply({"mqtt_host": ""})
    p.publish()
    assert p.status == "Sin configurar"


def test_el_informe_oculta_la_clave():
    s = _store()
    cfg = dict(s.get_config(), mqtt_user="usuarioX", mqtt_password="claveX")
    txt = diagnostico.report(s, cfg, [], {"error": "-"})
    assert "claveX" not in txt and "usuarioX" not in txt


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("TODAS LAS PRUEBAS OK")
