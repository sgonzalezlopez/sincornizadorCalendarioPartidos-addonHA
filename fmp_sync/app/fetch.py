"""
Descarga de datos de la FMP (plataforma SIDGAD).

Reproduce lo que hace el navegador:
  1. Lee el portal para sacar la config pública de la API (url, cliente, token jwt).
  2. Pide un permiso temporal a sg_token.php?jwt=<token> -> {t, t2, e}, válido ~30 min.
     Desde el 9/12/2026 la API solo acepta el permiso v2 (t2, ligado al token).
  3. Llama a /calendar/?id=<liga>&jwt=..&st=<t2>&se=..&sv=2

Clave: hay que enviar un User-Agent de navegador y la cabecera Origin de la web
de la FMP. El servidor del permiso rechaza (403 de nginx) los User-Agent de bots,
y la API rechaza (INVALID DOMAIN / 403) las peticiones sin ese Origin.
"""

import json
import re

DEFAULT_UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _requests():
    import requests
    return requests

_CFG_RE = re.compile(r"SIDGAD_API_CONFIG\s*=\s*(\{[^;]*?\})\s*;")


class FmpError(RuntimeError):
    pass


def _headers(cfg):
    # El servidor del permiso (nginx) rechaza las peticiones que no parecen de un
    # navegador. No basta el User-Agent: hace falta el juego de cabeceras que manda
    # Chrome (Sec-Fetch-*, client-hints, Accept-Language). Sin ellas -> 403.
    origin = cfg["origin"]
    ua = cfg.get("user_agent") or DEFAULT_UA
    # Las client-hints tienen que cuadrar con el User-Agent (versión y sistema),
    # o el filtro anti-bots ve la incoherencia.
    m = re.search(r"Chrome/(\d+)", ua)
    major = m.group(1) if m else "131"
    platform = ("Windows" if "Windows" in ua else "macOS" if "Mac OS" in ua
                else "Android" if "Android" in ua else "Linux")
    return {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-ES,es;q=0.9",
        "Origin": origin,
        "Referer": origin + "/",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "sec-ch-ua": (f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
                      f'"Not_A Brand";v="24"'),
        "sec-ch-ua-mobile": "?1" if "Mobile" in ua else "?0",
        "sec-ch-ua-platform": f'"{platform}"',
    }


def _body(r, n=300):
    """Trozo del cuerpo de una respuesta, en una línea, para el log."""
    t = " ".join((r.text or "").split())
    return (t[:n] + "…") if len(t) > n else (t or "(vacía)")


def get_api_config(cfg, session=None):
    """Lee del portal la config pública de la API: {url, token, cliente, version, idm}."""
    import json
    s = session or _requests()
    first_league = cfg["teams"][0]["leagues"][0] if cfg.get("teams") and cfg["teams"][0]["leagues"] else ""
    url = f'{cfg["portal_url"]}?liga={first_league}&vista=calendar'
    r = s.get(url, headers=_headers(cfg), timeout=30)
    if r.status_code != 200:
        raise FmpError(f"El portal respondió {r.status_code} al leer la config de la API.")
    m = _CFG_RE.search(r.text)
    if not m:
        raise FmpError("No encuentro SIDGAD_API_CONFIG en el portal (¿ha cambiado la web?).")
    api = json.loads(m.group(1))
    for k in ("url", "token", "cliente", "version", "idm"):
        if not api.get(k):
            raise FmpError(f"SIDGAD_API_CONFIG incompleto, falta '{k}'.")
    return api


def describe_error(e):
    """Explicación corta de errores de red/TLS habituales, para el log y los avisos."""
    t = str(e)
    if "certificate has expired" in t:
        return ("el certificado HTTPS del servidor ha caducado (problema del servidor, "
                "no del sincronizador)")
    if "CERTIFICATE_VERIFY_FAILED" in t:
        return "el certificado HTTPS del servidor no es válido"
    if "Name or service not known" in t or "Failed to resolve" in t:
        return "no se resuelve el nombre del servidor (DNS)"
    if "timed out" in t.lower():
        return "el servidor no responde (tiempo de espera agotado)"
    return ""


def _cached_api_config(store):
    """Última configuración buena: la guardada por la app o, si aún no hay, la de la
    referencia de SIDGAD que guarda el vigilante (sidgad_watch)."""
    cached = store.get_value("api_config_cache")
    if cached:
        return cached
    ref = store.get_value("sidgad_ref") or {}
    try:
        api = json.loads(ref.get("api_config") or "")
        if all(k in api for k in ("url", "cliente", "version", "idm", "token")):
            return dict(api, _saved=(ref.get("captured") or "?")[:10])
    except (ValueError, TypeError):
        pass
    return None


def get_api_config_cached(cfg, session, store, log=lambda m: None):
    """get_api_config con red de seguridad: si el portal falla (caído, certificado
    caducado…), usa la última configuración buena, que casi nunca cambia. Solo hace
    falta el portal para leer ese JSON; la API y el permiso van a otros servidores."""
    try:
        api = get_api_config(cfg, session)
    except Exception as e:  # noqa: BLE001
        cached = _cached_api_config(store)
        if not cached:
            raise
        why = describe_error(e) or str(e)[:150]
        log(f"AVISO: el portal no responde bien ({why}). Uso la configuración de la API "
            f"guardada el {cached.get('_saved', '?')}.")
        return {k: v for k, v in cached.items() if not k.startswith("_")}
    from datetime import datetime
    store.set_value("api_config_cache",
                    dict(api, _saved=datetime.now().strftime("%d/%m/%Y %H:%M")))
    return api


def get_permiso(cfg, session=None, jwt=None):
    """Pide a sg_token.php el permiso temporal. Devuelve (st, se, version).
    Con jwt (el token de la API) el servidor da el permiso v2 (campo t2), que es
    el único que la API acepta desde el 9/12/2026; sin jwt da el antiguo."""
    from urllib.parse import quote
    s = session or _requests()
    url = cfg["token_url"] + (f"?jwt={quote(jwt, safe='')}" if jwt else "")
    r = s.get(url, headers=_headers(cfg), timeout=30)
    if r.status_code != 200:
        raise FmpError(
            f"sg_token.php respondió {r.status_code} al pedir permiso. "
            f"Si es 403, el servidor está rechazando el User-Agent o la IP. "
            f"Respuesta: {_body(r)}"
        )
    try:
        o = r.json()
    except ValueError:
        raise FmpError("sg_token.php no devolvió JSON: " + r.text[:120])
    t = o.get("t2") or o.get("t")
    if not t or not o.get("e"):
        raise FmpError("sg_token.php no devolvió un permiso válido: " + r.text[:120])
    return t, o["e"], 2 if o.get("t2") else 1


def _permiso_qs(permiso):
    """Parámetros del permiso para la URL de la API, como hace la web."""
    st, se, *rest = permiso
    v = rest[0] if rest else 1
    return f"&st={st}&se={se}" + ("&sv=2" if v == 2 else "")


def fetch_games(cfg, api, liga_id, permiso, session=None):
    """Descarga los partidos de una competición. permiso = get_permiso(...)."""
    s = session or _requests()
    url = (f'{api["url"]}/{api["cliente"]}/{api["version"]}/{api["idm"]}/calendar/'
           f'?id={liga_id}&jwt={api["token"]}' + _permiso_qs(permiso))
    r = s.get(url, headers=_headers(cfg), timeout=30)
    if r.status_code != 200:
        raise FmpError(f"La API respondió {r.status_code} para la liga {liga_id} "
                       f"(403 = permiso caducado/rechazado). Respuesta: {_body(r)}")
    try:
        data = r.json()
    except ValueError:
        raise FmpError(f"Respuesta no JSON para la liga {liga_id}: " + r.text[:120])
    if not isinstance(data, dict) or not isinstance(data.get("games"), list):
        raise FmpError(f"Respuesta inesperada para la liga {liga_id}: " + r.text[:120])
    return data["games"]


def get_catalog(cfg, session=None, store=None):
    """
    Catálogo completo de competiciones con sus equipos (endpoint /leagues/).
    Devuelve una lista de competiciones:
      {idc, name, season_id, season_name, teams:[{name, teamId, short, club_id}]}
    """
    s = session or new_session()
    api = (get_api_config_cached(cfg, s, store) if store else get_api_config(cfg, s))
    permiso = get_permiso(cfg, s, jwt=api["token"])
    url = (f'{api["url"]}/{api["cliente"]}/{api["version"]}/{api["idm"]}/leagues/'
           f'?jwt={api["token"]}' + _permiso_qs(permiso))
    r = s.get(url, headers=_headers(cfg), timeout=30)
    if r.status_code != 200:
        raise FmpError(f"La API respondió {r.status_code} al pedir el catálogo de competiciones. "
                       f"Respuesta: {_body(r)}")
    try:
        data = r.json()
    except ValueError:
        raise FmpError("Respuesta no JSON del catálogo: " + r.text[:120])
    comps = []
    for c in data.get("idcs", []):
        comps.append({
            "idc": str(c.get("idc")),
            "name": (c.get("nombre_idc") or "").strip(),
            "season_id": str(c.get("id_temp")),
            "season_name": (c.get("nombre_temp") or "").strip(),
            "teams": [
                {
                    "name": (t.get("name") or "").strip(),
                    "teamId": str(t.get("teamId")),
                    "short": (t.get("name_short") or "").strip(),
                    "club_id": str(t.get("clubId")),
                }
                for t in (c.get("teams") or [])
            ],
        })
    return comps


def new_session():
    """Una sesión HTTP reutilizable para toda una pasada."""
    return _requests().Session()
