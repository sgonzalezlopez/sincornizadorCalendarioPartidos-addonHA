"""
Avisos al móvil cuando la sincronización falla (y cuando se recupera).

Canales (se usan los que estén configurados, se pueden tener los dos):
  - ntfy:     app gratuita ntfy (Android/iOS), sin cuenta. Basta con una URL de
              tema, p. ej. https://ntfy.sh/ejemplo-tema-privado (usa un nombre difícil
              de adivinar: cualquiera que lo sepa puede leer los avisos).
  - Telegram: un bot creado con @BotFather (token) y tu chat id.
"""

import re
from urllib.parse import urlsplit


def _requests():
    import requests
    return requests


def channels(cfg):
    out = []
    if (cfg.get("ntfy_url") or "").strip():
        out.append("ntfy")
    if (cfg.get("telegram_token") or "").strip() and (cfg.get("telegram_chat_id") or "").strip():
        out.append("Telegram")
    return out


def _ntfy(cfg, title, body, urgent):
    u = urlsplit(cfg["ntfy_url"].strip())
    topic = u.path.strip("/")
    if not u.scheme or not u.netloc or not topic or "/" in topic:
        raise ValueError("La URL de ntfy debe ser del tipo https://ntfy.sh/mi-tema")
    # Publicación en JSON: admite tildes y emojis en el título (las cabeceras no).
    r = _requests().post(f"{u.scheme}://{u.netloc}/", timeout=15, json={
        "topic": topic, "title": title, "message": body,
        "priority": 4 if urgent else 3,
        "tags": ["warning"] if urgent else ["white_check_mark"],
    })
    if r.status_code >= 300:
        raise RuntimeError(f"ntfy respondió {r.status_code}: {r.text[:150]}")


def _telegram(cfg, title, body, urgent):
    token = cfg["telegram_token"].strip()
    r = _requests().post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=15, json={
        "chat_id": cfg["telegram_chat_id"].strip(),
        "text": f"{'⚠️' if urgent else '✅'} {title}\n\n{body}",
        "disable_web_page_preview": True,
    })
    if r.status_code >= 300:
        raise RuntimeError(f"Telegram respondió {r.status_code}: {r.text[:150]}")


def send(cfg, title, body, urgent=True):
    """Envía por todos los canales configurados. Nunca lanza excepción:
    devuelve [(canal, None | 'mensaje de error'), ...]."""
    results = []
    for name, fn in (("ntfy", _ntfy), ("Telegram", _telegram)):
        if name not in channels(cfg):
            continue
        try:
            fn(cfg, title, body, urgent)
            results.append((name, None))
        except Exception as e:  # noqa: BLE001
            results.append((name, str(e)))
    return results


_SCORE = re.compile(r"\d+\s*[–-]\s*\d+")


def _sin_pendiente(t):
    return t[3:] if t.startswith("¿? ") else t


def format_changes(changes, max_items=15):
    """Texto del aviso de cambios en los partidos (o None si no hay nada que contar)."""
    if not changes:
        return None
    if changes[0].get("type") == "carga":
        n = changes[0].get("count", 0)
        return f"Calendario cargado desde cero: {n} partido(s) añadidos." if n else None
    icon = {"nuevo": "🆕 Nuevo", "cambio": "✏️ Cambio", "borrado": "❌ Eliminado"}
    out = []
    for c in changes[:max_items]:
        b, a = c.get("before") or {}, c.get("after") or {}
        main = a or b
        lines = [f"{icon[c['type']]}: {_sin_pendiente(main['title'])}"]
        if c["type"] == "nuevo":
            lines.append(f"   {a['when']}" + (f" · {a['location']}" if a.get("location") else ""))
        elif c["type"] == "borrado":
            lines.append(f"   era el {b['when']}")
        else:
            if "fecha/hora" in c["fields"] and b.get("when") != a.get("when"):
                lines.append(f"   📅 {b['when']} → {a['when']}")
            if "pista" in c["fields"]:
                lines.append(f"   📍 {b.get('location') or '—'} → {a.get('location') or '—'}")
            if "título" in c["fields"] and _sin_pendiente(b["title"]) != _sin_pendiente(a["title"]):
                m = _SCORE.search(a["title"])
                if m and not _SCORE.search(b["title"]):
                    lines.append(f"   🏁 Resultado: {m.group(0)}")
                else:
                    lines.append(f"   «{_sin_pendiente(b['title'])}» → «{_sin_pendiente(a['title'])}»")
            if len(lines) == 1:
                lines.append(f"   {a.get('when', '')}")
        out.append("\n".join(lines))
    extra = len(changes) - max_items
    if extra > 0:
        out.append(f"…y {extra} cambio(s) más (ver el panel).")
    return "\n\n".join(out)
