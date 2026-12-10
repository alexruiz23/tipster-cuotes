"""Notificaciones salientes por Telegram. Solo envía; no hay bot interactivo ni webhooks."""

import logging

import httpx

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/sendMessage"
MAX_LEN = 4096  # límite de Telegram por mensaje
TIMEOUT_S = 10.0


def split_message(text: str, limit: int = MAX_LEN) -> list[str]:
    """Trocea por líneas en mensajes de como mucho `limit` caracteres (una línea más larga que el
    límite se corta). Telegram rechaza los mensajes de más de 4096."""
    chunks: list[str] = []
    current = ""
    for raw in text.split("\n"):
        line = raw
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else f"{current}\n{line}"
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current or not chunks:
        chunks.append(current)
    return chunks


def send_message(text: str, *, token: str, chat_id: str) -> bool:
    """Envía `text` al chat, en varios mensajes si pasa del límite. Devuelve False (y avisa en el
    log) si falla alguno; nunca lanza.

    Los errores de httpx incluyen la URL, que lleva el token: solo se registra su tipo.
    """
    return all([_send_one(chunk, token=token, chat_id=chat_id) for chunk in split_message(text)])


def _send_one(text: str, *, token: str, chat_id: str) -> bool:
    try:
        response = httpx.post(
            API.format(token=token), json={"chat_id": chat_id, "text": text}, timeout=TIMEOUT_S
        )
    except httpx.HTTPError as exc:
        log.warning("Telegram: no se pudo enviar el mensaje (%s)", type(exc).__name__)
        return False
    if response.status_code != 200:
        log.warning(
            "Telegram: respuesta HTTP %s; revisa el token y el chat id", response.status_code
        )
        return False
    return True
