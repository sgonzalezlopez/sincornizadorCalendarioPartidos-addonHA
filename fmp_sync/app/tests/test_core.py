"""Pruebas de la lógica pura (sin red). Ejecuta: python -m pytest  o  python tests/test_core.py"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import core  # noqa: E402

TZ = ZoneInfo("Europe/Madrid")


def _g(idp, dia, hora, home, away, hid, aid, result=""):
    return {"idp": idp, "dia_partido": dia, "hora_partido": hora, "home_name": home,
            "away_name": away, "home_id": hid, "away_id": aid, "result": result, "pista": "Pista 1"}


GAMES = [
    {"idp": "0", "dia_partido": "FASE", "hora_partido": "90001", "home_name": "GRUPO B"},
    {"idp": "0", "dia_partido": "JORNADA", "home_name": "JORNADA 6"},
    _g("1", "15/11/2026", "11:00", "CLUB FICTICIO BETA", "CLUB FICTICIO ALFA", "10", "20", "3:0"),  # jugado
    _g("2", "22/11/2026", "00:00", "CLUB FICTICIO ALFA", "CLUB FICTICIO GAMMA", "20", "40", ""),          # sin hora
    _g("3", "28/11/2026", "18:30", "CLUB FICTICIO ALFA", "CLUB FICTICIO DELTA", "20", "30", ""),          # futuro con hora
    _g("9", "00/00/0000", "00:00", "DESCANSO 1", "CLUB FICTICIO ALFA", "99", "20", ""),            # descanso -> fuera
]

TEAM = {"name": "CLUB FICTICIO ALFA", "prefix": "🏒 Liga ficticia: "}
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=TZ)


def test_resolve_team_id():
    assert core.resolve_team_id(GAMES, "CLUB FICTICIO ALFA") == "20"
    assert core.resolve_team_id(GAMES, "Club Ficticio Alfa") == "20"  # insensible a acentos/mayúsculas
    assert core.resolve_team_id(GAMES, "NO EXISTE") is None


def test_color_id():
    assert core.color_id("ORANGE") == "6"
    assert core.color_id("orange") == "6"
    assert core.color_id("") is None
    assert core.color_id("MARRON") is None


def test_extract():
    ms = core.extract_matches(GAMES, 90001, TEAM, "20", now=NOW, portal_url="https://x/")
    by = {m["idp"]: m for m in ms}
    assert set(by) == {"1", "2", "3"}  # descanso y separadores fuera

    # jugado -> resultado en el título, con hora
    assert by["1"]["title"] == "🏒 Liga ficticia: CLUB FICTICIO BETA 3–0 CLUB FICTICIO ALFA"
    assert by["1"]["all_day"] is False
    assert by["1"]["start_iso"] == "2026-11-15T11:00:00"
    assert by["1"]["end_iso"] == "2026-11-15T12:30:00"  # +90 min

    # sin hora -> "¿?", todo el día, fin exclusivo al día siguiente
    assert by["2"]["title"].startswith("¿? 🏒 Liga ficticia:")
    assert by["2"]["all_day"] is True
    assert by["2"]["start_date"] == "2026-11-22"
    assert by["2"]["end_date"] == "2026-11-23"

    # futuro con hora -> sin resultado aunque la API lo trajera
    assert by["3"]["title"] == "🏒 Liga ficticia: CLUB FICTICIO ALFA – CLUB FICTICIO DELTA"
    assert by["3"]["location"] == "Pista 1"

    # clave estable por equipo+idp
    assert by["3"]["key"] == core.match_key("CLUB FICTICIO ALFA", "3")


def test_empty_without_team_id():
    assert core.extract_matches(GAMES, 90001, TEAM, None, now=NOW) == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("TODAS LAS PRUEBAS OK")
