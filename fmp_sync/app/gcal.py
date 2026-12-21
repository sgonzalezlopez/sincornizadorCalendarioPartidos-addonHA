"""
Escritura en Google Calendar con una cuenta de servicio.

Cada evento creado lleva propiedades privadas (fmpIdp, fmpLiga, fmpEquipo, las
mismas que usaba la versión de Apps Script) que permiten reencontrarlo para
actualizarlo o borrarlo sin tocar los eventos que no son nuestros. Al listar se
reconocen también las marcas antiguas del Pi (fmp_idp, …), de modo que los
eventos creados por cualquiera de las dos versiones se detectan y, si hay dos con
la misma clave (equipo|idp), se elimina el duplicado automáticamente.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SCOPES = ["https://www.googleapis.com/auth/calendar"]


def build_service(service_account_file):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_file(
        service_account_file, scopes=SCOPES)
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def service_account_email(service_account_file):
    """El email de la cuenta de servicio (con el que hay que compartir el calendario)."""
    import json
    with open(service_account_file, "r", encoding="utf-8") as f:
        return json.load(f).get("client_email", "")


def _reminders(reminder_min):
    """Avisos del evento. reminder_min > 0 -> un aviso emergente; 0/None -> ninguno."""
    try:
        mins = int(reminder_min)
    except (TypeError, ValueError):
        mins = 0
    if mins > 0:
        return {"useDefault": False, "overrides": [{"method": "popup", "minutes": mins}]}
    return {"useDefault": False, "overrides": []}


def _event_body(m, tz, pending_color, reminder_min=0):
    body = {
        "summary": m["title"],
        "location": m["location"],
        "description": m["description"],
        "reminders": _reminders(reminder_min),
        "extendedProperties": {"private": {
            "fmpIdp": m["idp"],
            "fmpLiga": m["liga"],
            "fmpEquipo": m["equipo"],
        }},
    }
    if m["all_day"]:
        body["start"] = {"date": m["start_date"]}
        body["end"] = {"date": m["end_date"]}
        body["colorId"] = pending_color if pending_color else None
    else:
        body["start"] = {"dateTime": m["start_iso"], "timeZone": tz}
        body["end"] = {"dateTime": m["end_iso"], "timeZone": tz}
        body["colorId"] = None
    if body.get("colorId") is None:
        body.pop("colorId", None)
    return body


def _priv(ev):
    return ev.get("extendedProperties", {}).get("private", {}) or {}


def _ev_idp(ev):
    p = _priv(ev)
    return p.get("fmpIdp") or p.get("fmp_idp")  # nuevo esquema o el antiguo del Pi


def _ev_equipo(ev):
    p = _priv(ev)
    return p.get("fmpEquipo") or p.get("fmp_equipo") or ""


def _ev_liga(ev):
    p = _priv(ev)
    return p.get("fmpLiga") or p.get("fmp_liga") or ""


def list_managed_events(service, calendar_id):
    """
    Eventos creados por el sincronizador (clave equipo|idp -> evento). Reconoce
    tanto las marcas de Apps Script (fmpIdp…) como las del Pi (fmp_idp…). Si dos
    eventos comparten clave (un duplicado de la migración), borra el sobrante.
    """
    day = timedelta(days=400)
    now = datetime.now(ZoneInfo("UTC"))
    time_min = (now - day).isoformat()
    time_max = (now + day).isoformat()
    out = {}
    page = None
    while True:
        resp = service.events().list(
            calendarId=calendar_id,
            timeMin=time_min, timeMax=time_max,
            singleEvents=True, showDeleted=False,
            maxResults=2500, pageToken=page,
        ).execute()
        for ev in resp.get("items", []):
            idp = _ev_idp(ev)
            if not idp:
                continue  # no es un evento nuestro
            key = _ev_equipo(ev) + "|" + idp
            if key in out:  # duplicado (p. ej. uno de Apps Script y otro del Pi): dejar uno
                service.events().delete(calendarId=calendar_id, eventId=ev["id"]).execute()
                continue
            out[key] = ev
        page = resp.get("nextPageToken")
        if not page:
            break
    return out


def _instant(dtstr, tzname=None):
    """Convierte un dateTime (con o sin offset) al instante en UTC, para comparar bien.
    Google suele devolver la hora en la zona del calendario (p. ej. UTC), mientras que
    nosotros la mandamos en hora local; hay que comparar el momento, no el texto."""
    if not dtstr:
        return None
    s = dtstr.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return dtstr  # si no parsea, se compara como texto
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tzname or "UTC"))
    return dt.astimezone(ZoneInfo("UTC"))


def _diff(ev, body):
    """Lista de campos que difieren entre el evento actual y el deseado ([] = iguales)."""
    changed = []
    if ev.get("summary") != body["summary"]:
        changed.append("título")
    if (ev.get("location") or "") != (body.get("location") or ""):
        changed.append("pista")
    if (ev.get("description") or "") != (body.get("description") or ""):
        changed.append("descripción")
    if (ev.get("colorId") or "") != (body.get("colorId") or ""):
        changed.append("color")
    dt_changed = False
    for side in ("start", "end"):
        a, b = ev.get(side, {}), body[side]
        if ("date" in b) or ("date" in a):
            if a.get("date") != b.get("date"):
                dt_changed = True
        elif _instant(a.get("dateTime"), a.get("timeZone")) != _instant(b.get("dateTime"), b.get("timeZone")):
            dt_changed = True
    if dt_changed:
        changed.append("fecha/hora")
    # Avisos: solo si Google los devolvió (list() a veces los omite), para no forzar cambios.
    got = ev.get("reminders")
    if got is not None:
        want = body["reminders"]
        g = (bool(got.get("useDefault")),
             sorted((o.get("method"), o.get("minutes")) for o in got.get("overrides", [])))
        w = (bool(want.get("useDefault")),
             sorted((o.get("method"), o.get("minutes")) for o in want.get("overrides", [])))
        if g != w:
            changed.append("aviso")
    return changed


def delete_all_managed(service, calendar_id):
    """Borra todos los eventos creados por este sincronizador. Devuelve cuántos."""
    existing = list_managed_events(service, calendar_id)
    n = 0
    for ev in existing.values():
        service.events().delete(calendarId=calendar_id, eventId=ev["id"]).execute()
        n += 1
    return n


_DIAS = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


def when_text(ev_or_body, tz):
    """Fecha y hora legibles de un evento: «sáb 13/12 16:00» o «sáb 16/01 (hora por confirmar)»."""
    st = (ev_or_body or {}).get("start", {})
    if st.get("date"):
        d = datetime.fromisoformat(st["date"])
        return f"{_DIAS[d.weekday()]} {d:%d/%m} (hora por confirmar)"
    inst = _instant(st.get("dateTime"), st.get("timeZone"))
    if not isinstance(inst, datetime):
        return st.get("dateTime") or "?"
    d = inst.astimezone(ZoneInfo(tz))
    return f"{_DIAS[d.weekday()]} {d:%d/%m %H:%M}"


def _snapshot(ev_or_body, tz):
    return {"title": (ev_or_body.get("summary") or "").strip(),
            "when": when_text(ev_or_body, tz),
            "location": (ev_or_body.get("location") or "").strip()}


# Cambios que interesan a una persona (los de descripción, color o aviso no se notifican).
_NOTIFY_FIELDS = {"título", "fecha/hora", "pista"}


def sync_calendar(service, calendar_id, wanted, leagues_ok, tz, pending_color, log,
                  reminder_min=0, changes=None):
    """
    wanted:      dict clave -> match (lo que debería estar).
    leagues_ok:  set de "equipo|liga" leídas correctamente (solo de esas se borra).
    log:         función para registrar mensajes.
    changes:     lista opcional donde se anotan los cambios relevantes para avisar:
                 {"type": "nuevo"|"cambio"|"borrado", "before": {...}, "after": {...},
                  "fields": [...]}
    Devuelve (creados, actualizados, borrados).
    """
    existing = list_managed_events(service, calendar_id)
    created = updated = deleted = 0
    note = changes.append if changes is not None else (lambda c: None)

    for key, m in wanted.items():
        body = _event_body(m, tz, pending_color, reminder_min)
        ev = existing.get(key)
        # si cambia de "todo el día" a "con hora" (o al revés), se recrea
        recreated = False
        before = _snapshot(ev, tz) if ev else None
        if ev and (("date" in ev.get("start", {})) != m["all_day"]):
            service.events().delete(calendarId=calendar_id, eventId=ev["id"]).execute()
            ev = None
            recreated = True
        if not ev:
            service.events().insert(calendarId=calendar_id, body=body).execute()
            after = _snapshot(body, tz)
            if recreated:
                updated += 1
                log(f"  · recreado (cambió hora/día): «{m['title']}»")
                fields = ["fecha/hora"] + [f for f, k in (("título", "title"), ("pista", "location"))
                                          if before[k] != after[k]]
                note({"type": "cambio", "before": before, "after": after, "fields": fields})
            else:
                created += 1
                log(f"  · creado: «{m['title']}»")
                note({"type": "nuevo", "before": None, "after": after, "fields": []})
        else:
            d = _diff(ev, body)
            if d:
                service.events().patch(calendarId=calendar_id, eventId=ev["id"], body=body).execute()
                updated += 1
                log(f"  · actualizado: «{m['title']}» — cambió: {', '.join(d)}")
                rel = [f for f in d if f in _NOTIFY_FIELDS]
                if rel:
                    note({"type": "cambio", "before": before, "after": _snapshot(body, tz),
                          "fields": rel})

    for key, ev in existing.items():
        if key in wanted:
            continue
        liga_key = _ev_equipo(ev) + "|" + _ev_liga(ev)
        if liga_key not in leagues_ok:
            continue  # no se leyó esa liga en esta pasada: no tocar
        service.events().delete(calendarId=calendar_id, eventId=ev["id"]).execute()
        deleted += 1
        log(f"  · borrado: «{ev.get('summary') or key}»")
        note({"type": "borrado", "before": _snapshot(ev, tz), "after": None, "fields": []})

    log(f"Calendario: {created} nuevos, {updated} actualizados, {deleted} borrados.")
    if changes is not None and not existing:
        # Calendario vacío (primera vez o tras «Borrar eventos»): no avisar partido a partido.
        changes[:] = [{"type": "carga", "count": created}] if created else []
    return created, updated, deleted
