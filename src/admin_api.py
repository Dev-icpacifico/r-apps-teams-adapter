"""Endpoint de administración de áreas.

Pensado para la aplicación interna que gestiona grupos de Entra ID:
lista canales donde está el bot, crea o modifica áreas y las habilita o
deshabilita. No borra áreas para conservar el historial. También elimina
mensajes que el bot publicó en un canal.
"""

import logging
import re

from azure.core.exceptions import AzureError
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from admin_auth import AdminAuthError, AdminPrincipal, EntraAdminValidator
from area_service import AreaService, RequestDenied
from areas import AGENT_ALIAS_PATTERN, ALIAS_PATTERN, AREA_ID_PATTERN, AreaValidationError
from channel_sync import ChannelSync, group_by_team
from message_links import MessageRefError, message_ref_from_body

MAX_BODY_BYTES = 64 * 1024

logger = logging.getLogger("teams-adapter.admin")


class StorageSafeRoute(APIRoute):
    """Responde 503 cuando el almacenamiento o Key Vault no están disponibles."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except AzureError as exc:
                logger.error("Almacenamiento no disponible en administración | %s", type(exc).__name__)
                return JSONResponse(
                    status_code=503,
                    content={"error": "Almacenamiento de áreas no disponible"},
                )

        return handler


_STATUS_IN_MESSAGE = re.compile(r"'([1-5][0-9]{2}) ")


def http_status(exc: Exception) -> int | None:
    """Código HTTP de un error del SDK de Teams, que usa httpx2 y puede
    envolverlo según la versión: se busca en la respuesta, en el propio
    error, en la causa y, por último, en el texto («Client error '404 …'»)."""
    for err in (exc, exc.__cause__, exc.__context__):
        if err is None:
            continue
        for obj in (getattr(err, "response", None), err):
            for attr in ("status_code", "status"):
                value = getattr(obj, attr, None)
                if isinstance(value, int) and 100 <= value <= 599:
                    return value
    match = _STATUS_IN_MESSAGE.search(str(exc))
    return int(match.group(1)) if match else None


def build_admin_router(
    service: AreaService,
    validator: EntraAdminValidator,
    channel_sync: ChannelSync | None = None,
    notify=None,
    delete_message=None,
) -> APIRouter:
    """notify: corrutina (conversation_id, texto) para avisar en Teams.
    delete_message: corrutina (conversation_id, activity_id, service_url) que
    borra un mensaje del bot."""
    router = APIRouter(prefix="/api/admin", route_class=StorageSafeRoute)

    async def principal(request: Request) -> AdminPrincipal | JSONResponse:
        try:
            return await validator.validate_async(request.headers.get("authorization"))
        except AdminAuthError as exc:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})

    def bad_area_id(area_id: str) -> JSONResponse | None:
        if not AREA_ID_PATTERN.match(area_id):
            return JSONResponse(status_code=400, content={"error": "id de área inválido"})
        return None

    @router.get("/areas")
    async def list_areas(request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        areas = await service.areas.list_areas(use_cache=False)
        resolved = [await service.resolve_area(a) for a in sorted(areas, key=lambda a: a.id)]
        return {"areas": [a.to_public_dict() for a in resolved]}

    @router.get("/areas/{area_id}")
    async def get_area(area_id: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if (error := bad_area_id(area_id)) is not None:
            return error
        area = await service.areas.get_area(area_id)
        if area is None:
            return JSONResponse(status_code=404, content={"error": "Área no encontrada"})
        return (await service.resolve_area(area)).to_public_dict()

    @router.put("/areas/{area_id}")
    async def put_area(area_id: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if (error := bad_area_id(area_id)) is not None:
            return error
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"error": "Cuerpo demasiado grande"})
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "JSON inválido"})
        try:
            area = await service.upsert_area(area_id, payload, who.actor)
        except AreaValidationError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return area.to_public_dict()

    @router.post("/areas/{area_id}/disable")
    async def disable_area(area_id: str, request: Request):
        return await _toggle(area_id, request, False)

    @router.post("/areas/{area_id}/enable")
    async def enable_area(area_id: str, request: Request):
        return await _toggle(area_id, request, True)

    async def _toggle(area_id: str, request: Request, enabled: bool):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if (error := bad_area_id(area_id)) is not None:
            return error
        try:
            area = await service.set_enabled(area_id, enabled, who.actor)
        except RequestDenied as exc:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})
        return area.to_public_dict()

    async def read_json(request: Request) -> dict | JSONResponse:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"error": "Cuerpo demasiado grande"})
        if not body:
            return {}
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "JSON inválido"})
        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"error": "Se espera un objeto JSON"})
        return payload

    async def run_edit(area_id: str, request: Request, action):
        """Ejecuta una edición parcial con autenticación y errores comunes."""
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if (error := bad_area_id(area_id)) is not None:
            return error
        try:
            area = await action(who)
        except RequestDenied as exc:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})
        except AreaValidationError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        logger.info("Área editada | area=%s | por=%s", area_id, who.actor)
        return area.to_public_dict()

    @router.put("/areas/{area_id}/channels/{alias}")
    async def put_channel(area_id: str, alias: str, request: Request):
        if not ALIAS_PATTERN.match(alias.lower()):
            return JSONResponse(status_code=400, content={"error": "alias de canal inválido"})
        body = await read_json(request)
        if isinstance(body, JSONResponse):
            return body
        return await run_edit(
            area_id, request, lambda who: service.set_channel(area_id, alias, body, who.actor)
        )

    @router.delete("/areas/{area_id}/channels/{alias}")
    async def delete_channel(area_id: str, alias: str, request: Request):
        return await run_edit(
            area_id, request, lambda who: service.remove_channel(area_id, alias, who.actor)
        )

    @router.put("/areas/{area_id}/agents/{alias}")
    async def put_agent(area_id: str, alias: str, request: Request):
        if not AGENT_ALIAS_PATTERN.match(alias.lower()):
            return JSONResponse(status_code=400, content={"error": "alias de agente inválido"})
        body = await read_json(request)
        if isinstance(body, JSONResponse):
            return body
        return await run_edit(
            area_id, request, lambda who: service.set_agent(area_id, alias, body, who.actor)
        )

    @router.delete("/areas/{area_id}/agents/{alias}")
    async def delete_agent(area_id: str, alias: str, request: Request):
        return await run_edit(
            area_id, request, lambda who: service.remove_agent(area_id, alias, who.actor)
        )

    @router.get("/agents")
    async def list_catalog(request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if service.catalog is None:
            return JSONResponse(status_code=503, content={"error": "Catálogo no disponible"})
        agents = await service.catalog.all(use_cache=False)
        areas = await service.areas.list_areas(use_cache=False)
        return {
            "agents": [
                {**agents[k].to_public_dict(), "usedBy": sorted(a.id for a in areas if k in a.agent_refs)}
                for k in sorted(agents)
            ]
        }

    @router.get("/agents/{alias}")
    async def get_catalog_agent(alias: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        agent = await service.catalog.get(alias.lower()) if service.catalog is not None else None
        if agent is None:
            return JSONResponse(status_code=404, content={"error": "Agente no encontrado en el catálogo"})
        return {**agent.to_public_dict(), "usedBy": await service.areas_using_agent(agent.alias)}

    @router.put("/agents/{alias}")
    async def put_catalog_agent(alias: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        body = await read_json(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            agent = await service.upsert_catalog_agent(alias, body, who.actor)
        except AreaValidationError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return {**agent.to_public_dict(), "usedBy": await service.areas_using_agent(agent.alias)}

    @router.delete("/agents/{alias}")
    async def delete_catalog_agent(alias: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        try:
            await service.delete_catalog_agent(alias, who.actor)
        except RequestDenied as exc:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})
        return {"deleted": alias.lower()}

    @router.get("/requests")
    async def list_requests(request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if service.requests is None:
            return JSONResponse(status_code=503, content={"error": "Solicitudes no disponibles"})
        status = request.query_params.get("status", "")
        return {"requests": [r.to_public_dict() for r in await service.requests.list(status)]}

    @router.get("/requests/{request_id}")
    async def get_request(request_id: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        req = await service.requests.get(request_id) if service.requests is not None else None
        if req is None:
            return JSONResponse(status_code=404, content={"error": "Solicitud no encontrada"})
        return req.to_public_dict()

    @router.post("/requests/{request_id}/review")
    async def review_request(request_id: str, request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        body = await read_json(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            req = await service.review_request(
                request_id, str(body.get("status", "")), str(body.get("comment", "")), who.actor
            )
        except RequestDenied as exc:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})
        notified = False
        conversation_id = req.conversation.get("conversation_id", "")
        if notify is not None and conversation_id:
            text = f"La solicitud **{req.id}** fue **{req.status}**."
            if req.review_comment:
                text += f" Comentario: {req.review_comment}"
            try:
                await notify(conversation_id, text)
                notified = True
            except Exception as exc:  # noqa: BLE001
                logger.error("No se pudo avisar la revisión | id=%s | %s", req.id, type(exc).__name__)
        return {**req.to_public_dict(), "notified": notified}

    async def channel_owners() -> dict[str, tuple[str, str]]:
        areas = await service.areas.list_areas(use_cache=False)
        return {c.conversation_id: (a.id, c.alias) for a in areas for c in a.channels}

    @router.get("/teams")
    async def list_teams(request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        include_private = request.query_params.get("includePrivate", "").lower() == "true"
        channels = await service.channels.list_channels()
        return {"teams": group_by_team(channels, await channel_owners(), include_private)}

    @router.post("/teams/sync")
    async def sync_teams(request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        if channel_sync is None:
            return JSONResponse(status_code=503, content={"error": "Sincronización no disponible"})
        body = await read_json(request)
        if isinstance(body, JSONResponse):
            return body
        team_id = str(body.get("teamId") or "").strip()
        try:
            results = await channel_sync.sync_known_teams(team_id)
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Equipo desconocido: instala la app en el equipo primero"},
            )
        except AzureError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("Error sincronizando equipos | %s", type(exc).__name__)
            return JSONResponse(
                status_code=502, content={"error": "No fue posible consultar Teams"}
            )
        logger.info("Equipos sincronizados | por=%s | equipos=%s", who.actor, len(results))
        return {
            "teams": [
                {"teamId": r.team_id, "teamName": r.team_name, "channels": r.recorded, "removed": r.removed}
                for r in results
            ]
        }

    @router.get("/channels")
    async def list_channels(request: Request):
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        include_private = request.query_params.get("includePrivate", "").lower() == "true"
        channels = [
            c for c in await service.channels.list_channels()
            if include_private or not c.is_private
        ]
        areas = await service.areas.list_areas(use_cache=False)
        owner = {
            c.conversation_id: a.id for a in areas for c in a.channels
        }
        return {
            "channels": [
                {**c.to_public_dict(), "areaId": owner.get(c.conversation_id)}
                for c in sorted(channels, key=lambda c: (c.team_name, c.channel_name))
            ]
        }

    @router.post("/messages/delete")
    async def delete_channel_message(request: Request):
        """Borra un mensaje que el bot publicó en un canal donde está instalado.

        Cuerpo: {"link": "<vínculo copiado en Teams>"} o {"channelId", "messageId",
        "parentMessageId"?}. Con "dryRun": true sólo identifica el mensaje.
        """
        who = await principal(request)
        if isinstance(who, JSONResponse):
            return who
        body = await read_json(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            ref = message_ref_from_body(body)
        except MessageRefError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        channel = next(
            (c for c in await service.channels.list_channels() if c.conversation_id == ref.channel_id),
            None,
        )
        if channel is None:
            return JSONResponse(
                status_code=404,
                content={"error": "Canal desconocido para el bot: sólo se borran mensajes de canales con la app"},
            )
        target = {
            **ref.to_public_dict(),
            "teamName": channel.team_name,
            "channelName": channel.channel_name,
        }
        if body.get("dryRun") is True:
            return {**target, "deleted": False, "dryRun": True}
        if delete_message is None:
            return JSONResponse(status_code=503, content={"error": "Eliminación de mensajes no disponible"})
        try:
            await delete_message(ref.conversation_id, ref.message_id, channel.service_url)
        except Exception as exc:  # noqa: BLE001
            status = http_status(exc)
            if status is None:
                logger.error(
                    "Error borrando un mensaje | mensaje=%s | %s.%s",
                    ref.message_id, type(exc).__module__, type(exc).__name__,
                )
                return JSONResponse(status_code=502, content={"error": "No fue posible contactar a Teams", **target})
            logger.warning(
                "Teams rechazó borrar un mensaje | canal=%s | mensaje=%s | http=%s",
                channel.channel_name, ref.message_id, status,
            )
            if status == 404:
                return JSONResponse(
                    status_code=404,
                    content={"error": "Teams no encontró el mensaje (ya borrado o ID incorrecto)", **target},
                )
            if status in (401, 403):
                return JSONResponse(
                    status_code=403,
                    content={"error": "Teams rechazó el borrado: sólo se pueden borrar mensajes enviados por este bot", **target},
                )
            return JSONResponse(status_code=502, content={"error": f"Teams respondió {status}", **target})
        logger.info(
            "Mensaje eliminado | equipo=%s | canal=%s | mensaje=%s | raiz=%s | por=%s",
            channel.team_name, channel.channel_name, ref.message_id, ref.parent_message_id, who.actor,
        )
        return {**target, "deleted": True}

    return router
