"""Identificación de mensajes de canal para eliminarlos desde administración.

Teams sólo permite que el bot borre los mensajes que él mismo envió; ni los
propietarios del equipo pueden hacerlo desde el cliente. El administrador
indica el mensaje con su vínculo («…» → «Copiar vínculo») o con el ID del
canal y del mensaje, y el adaptador lo borra con la API del bot.
"""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

CHANNEL_ID_PATTERN = re.compile(r"^19:[A-Za-z0-9_\-]+@thread\.(tacv2|skype)$")
MESSAGE_ID_PATTERN = re.compile(r"^[0-9]{10,20}$")
LINK_HOSTS = {"teams.microsoft.com", "teams.cloud.microsoft"}


class MessageRefError(ValueError):
    pass


@dataclass(frozen=True)
class MessageRef:
    channel_id: str
    message_id: str
    # ID del mensaje raíz del hilo; igual a message_id si es una publicación.
    parent_message_id: str

    @property
    def is_reply(self) -> bool:
        return self.parent_message_id != self.message_id

    @property
    def conversation_id(self) -> str:
        # Las respuestas viven en la conversación del hilo; las publicaciones,
        # en la del canal (la misma con la que el bot las envió).
        if self.is_reply:
            return f"{self.channel_id};messageid={self.parent_message_id}"
        return self.channel_id

    def to_public_dict(self) -> dict[str, str | bool]:
        return {
            "channelId": self.channel_id,
            "messageId": self.message_id,
            "parentMessageId": self.parent_message_id,
            "isReply": self.is_reply,
        }


def _validated(channel_id: str, message_id: str, parent_message_id: str) -> MessageRef:
    channel_id = channel_id.strip()
    message_id = message_id.strip()
    parent_message_id = (parent_message_id or message_id).strip()
    if not CHANNEL_ID_PATTERN.match(channel_id):
        raise MessageRefError("ID de canal inválido")
    if not MESSAGE_ID_PATTERN.match(message_id):
        raise MessageRefError("ID de mensaje inválido")
    if not MESSAGE_ID_PATTERN.match(parent_message_id):
        raise MessageRefError("ID del mensaje raíz inválido")
    return MessageRef(channel_id, message_id, parent_message_id)


def parse_message_link(link: str) -> MessageRef:
    """Interpreta https://teams.microsoft.com/l/message/{canal}/{mensaje}?…&parentMessageId=…"""
    parsed = urlparse((link or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in LINK_HOSTS:
        raise MessageRefError("El vínculo no es de Teams")
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if len(parts) != 4 or parts[:2] != ["l", "message"]:
        raise MessageRefError("El vínculo no corresponde a un mensaje de canal")
    query = parse_qs(parsed.query)
    parent = (query.get("parentMessageId") or [""])[0]
    return _validated(parts[2], parts[3], parent)


def message_ref_from_body(body: dict) -> MessageRef:
    link = str(body.get("link") or "").strip()
    if link:
        return parse_message_link(link)
    return _validated(
        str(body.get("channelId") or ""),
        str(body.get("messageId") or ""),
        str(body.get("parentMessageId") or ""),
    )
