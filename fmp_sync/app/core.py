"""
Lógica pura del sincronizador FMP: no depende de red ni de Google.
Se puede probar de forma aislada (ver tests/test_core.py).
"""

import re
import unicodedata
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

# Colores de evento de Google Calendar (colorId de la API v3).
COLOR_IDS = {
    "PALE_BLUE": "1", "PALE_GREEN": "2", "MAUVE": "3", "PALE_RED": "4",
    "YELLOW": "5", "ORANGE": "6", "CYAN": "7", "GRAY": "8",
    "BLUE": "9", "GREEN": "10", "RED": "11",
}


def color_id(name):
    """Devuelve el colorId de Google para un nombre, o None si está vacío/mal escrito."""
    if not name:
        return None
    return COLOR_IDS.get(str(name).strip().upper())


def norm(s):
    """Normaliza un nombre de equipo: sin acentos, mayúsculas, espacios colapsados."""
    s = str(s or "")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s).strip().upper()


def match_key(team_name, value):
    return norm(team_name) + "|" + str(value)


_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
_RESULT_RE = re.compile(r"^\s*\d+\s*:\s*\d+\s*$")


def resolve_team_id(games, team_name):
    """Busca el id del equipo por su nombre en los partidos de una competición."""
    target = norm(team_name)
    for g in games:
        if not g.get("idp") or g.get("idp") == "0":
            continue
        if norm(g.get("home_name")) == target:
            return str(g.get("home_id"))
        if norm(g.get("away_name")) == target:
            return str(g.get("away_id"))
    return None


def extract_matches(games, liga_id, team, team_id, *, duration_min=90,
                    tz="Europe/Madrid", portal_url="", now=None):
    """
    Convierte la respuesta de la API en una lista de partidos listos para el calendario.

    team:      dict con name y prefix.
    team_id:   id del equipo en esta competición (str). Si None, no devuelve nada.
    Devuelve una lista de dicts (uno por partido).
    """
    if not team_id:
        return []

    zone = ZoneInfo(tz)
    now = now or datetime.now(zone)
    prefix = team.get("prefix") or "🏒 "
    liga_id = str(liga_id)
    team_id = str(team_id)
    equipo = norm(team["name"])

    out = []
    fase = ""
    jornada = ""
    for g in games:
        dia = g.get("dia_partido")
        if dia == "FASE":
            fase = g.get("home_name") or ""
            continue
        if dia == "JORNADA":
            jornada = g.get("home_name") or ""
            continue
        if not g.get("idp") or g.get("idp") == "0":
            continue
        if str(g.get("home_id")) != team_id and str(g.get("away_id")) != team_id:
            continue
        home = g.get("home_name") or ""
        away = g.get("away_name") or ""
        if home.upper().startswith("DESCANSO") or away.upper().startswith("DESCANSO"):
            continue
        if not dia or not _DATE_RE.match(dia) or dia == "00/00/0000":
            continue

        hora = g.get("hora_partido") or ""
        has_time = bool(_TIME_RE.match(hora)) and hora != "00:00"

        if has_time:
            start = datetime.strptime(dia + " " + hora, "%d/%m/%Y %H:%M").replace(tzinfo=zone)
            end = start + timedelta(minutes=duration_min)
            played = end < now
        else:
            start = datetime.strptime(dia, "%d/%m/%Y").date()
            end = start + timedelta(days=1)  # fin exclusivo para eventos de todo el día
            played = start < now.date()

        result_raw = g.get("result") or ""
        result = None
        if played and _RESULT_RE.match(result_raw):
            result = re.sub(r"\s", "", result_raw).replace(":", "–")

        pairing = f"{home} {result} {away}" if result else f"{home} – {away}"
        title = ("" if has_time else "¿? ") + prefix + pairing

        desc_lines = [fase, jornada]
        if not has_time:
            desc_lines.append("Hora pendiente de confirmar.")
        desc_lines += [
            "",
            f"Calendario oficial: {portal_url}?liga={liga_id}&vista=calendar",
            "",
            "Evento sincronizado automáticamente: los cambios manuales se sobrescribirán.",
        ]
        description = _join_desc(desc_lines)

        m = {
            "key": match_key(team["name"], g.get("idp")),
            "idp": str(g.get("idp")),
            "liga": liga_id,
            "equipo": equipo,
            "all_day": not has_time,
            "title": title,
            "location": g.get("pista") or "",
            "description": description,
        }
        if has_time:
            m["start_iso"] = start.strftime("%Y-%m-%dT%H:%M:%S")
            m["end_iso"] = end.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            m["start_date"] = start.strftime("%Y-%m-%d")
            m["end_date"] = end.strftime("%Y-%m-%d")
        out.append(m)
    return out


def _join_desc(lines):
    """Une líneas quitando líneas en blanco duplicadas y los bordes."""
    cleaned = []
    for i, line in enumerate(lines):
        if line == "" and (i == 0 or (cleaned and cleaned[-1] == "")):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()
