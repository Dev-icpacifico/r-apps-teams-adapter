import asyncio

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_api import build_admin_router
from message_links import MessageRefError, parse_message_link
from stores import KnownChannel
from test_admin import token, validator
from test_area_service import build_service

CHANNEL = "19:Pwjpyf4Vyy_mGDTQjlUGJtfKfhKZsQdqNtQOSrq5cCU1@thread.tacv2"
SERVICE_URL = "https://smba.trafficmanager.net/amer/tenant/"
ROOT_LINK = (
    "https://teams.microsoft.com/l/message/19%3APwjpyf4Vyy_mGDTQjlUGJtfKfhKZsQdqNtQOSrq5cCU1%40thread.tacv2/"
    "1764590000000?tenantId=t&groupId=g&parentMessageId=1764590000000&teamName=Equipo%20Vambe&channelName=General"
)
REPLY_LINK = ROOT_LINK.replace("/1764590000000?", "/1764590099999?")


def run(coro):
    return asyncio.run(coro)


class Deleter:
    def __init__(self, status=None):
        self.calls = []
        self.status = status

    async def __call__(self, conversation_id, activity_id, service_url):
        self.calls.append((conversation_id, activity_id, service_url))
        if self.status:
            request = httpx.Request("DELETE", "https://smba/x")
            raise httpx.HTTPStatusError("x", request=request, response=httpx.Response(self.status, request=request))


def client(deleter, known=True):
    service = build_service()
    if known:
        run(service.channels.record(
            KnownChannel(CHANNEL, "General", CHANNEL, "Equipo Vambe", "", SERVICE_URL, "x", "standard")
        ))
    app = FastAPI()
    app.include_router(build_admin_router(service, validator(), delete_message=deleter))
    return TestClient(app)


def post(c, body, auth=None):
    return c.post("/api/admin/messages/delete", json=body, headers={"Authorization": auth or token()})


# ---------------- Vínculos ----------------

def test_root_link_targets_the_channel_conversation():
    ref = parse_message_link(ROOT_LINK)
    assert ref.channel_id == CHANNEL and ref.message_id == "1764590000000"
    assert not ref.is_reply and ref.conversation_id == CHANNEL


def test_reply_link_targets_the_thread_conversation():
    ref = parse_message_link(REPLY_LINK)
    assert ref.is_reply
    assert ref.conversation_id == f"{CHANNEL};messageid=1764590000000"


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.com/l/message/19%3Aabc%40thread.tacv2/1764590000000",
        "http://teams.microsoft.com/l/message/19%3Aabc%40thread.tacv2/1764590000000",
        "https://teams.microsoft.com/l/channel/19%3Aabc%40thread.tacv2/General",
        "https://teams.microsoft.com/l/message/19%3Aabc%40thread.tacv2/../1764590000000",
        "https://teams.microsoft.com/l/message/no-es-canal/1764590000000",
    ],
)
def test_invalid_links_are_rejected(link):
    with pytest.raises(MessageRefError):
        parse_message_link(link)


# ---------------- Endpoint ----------------

def test_delete_requires_admin_role():
    deleter = Deleter()
    c = client(deleter)
    assert post(c, {"link": ROOT_LINK}, auth=token(roles=())).status_code == 403
    assert deleter.calls == []


def test_delete_root_post_uses_channel_and_service_url():
    deleter = Deleter()
    response = post(client(deleter), {"link": ROOT_LINK})
    assert response.status_code == 200
    assert response.json()["deleted"] is True and response.json()["teamName"] == "Equipo Vambe"
    assert deleter.calls == [(CHANNEL, "1764590000000", SERVICE_URL)]


def test_delete_by_ids_and_reply():
    deleter = Deleter()
    body = {"channelId": CHANNEL, "messageId": "1764590099999", "parentMessageId": "1764590000000"}
    assert post(client(deleter), body).status_code == 200
    assert deleter.calls == [(f"{CHANNEL};messageid=1764590000000", "1764590099999", SERVICE_URL)]


def test_dry_run_does_not_delete():
    deleter = Deleter()
    response = post(client(deleter), {"link": ROOT_LINK, "dryRun": True})
    assert response.status_code == 200 and response.json()["dryRun"] is True
    assert deleter.calls == []


def test_unknown_channel_is_not_deleted():
    deleter = Deleter()
    assert post(client(deleter, known=False), {"link": ROOT_LINK}).status_code == 404
    assert deleter.calls == []


class SdkStatusError(Exception):
    """Como httpx2.HTTPStatusError, que usa el SDK de Teams."""

    def __init__(self, status):
        super().__init__(status)
        self.response = type("R", (), {"status_code": status})()


class SdkDeleter(Deleter):
    async def __call__(self, conversation_id, activity_id, service_url):
        raise SdkStatusError(404)


class BrokenDeleter(Deleter):
    async def __call__(self, conversation_id, activity_id, service_url):
        raise ConnectionError("sin red")


def test_sdk_http_errors_are_read_by_status():
    assert post(client(SdkDeleter()), {"link": ROOT_LINK}).status_code == 404


def test_network_errors_are_502():
    response = post(client(BrokenDeleter()), {"link": ROOT_LINK})
    assert response.status_code == 502 and "contactar" in response.json()["error"]


@pytest.mark.parametrize(
    "exc, status",
    [
        (SdkStatusError(404), 404),
        (RuntimeError("Client error '403 Forbidden' for url 'https://smba/x'"), 403),
        (ConnectionError("sin red"), None),
    ],
)
def test_http_status_extraction(exc, status):
    from admin_api import http_status
    assert http_status(exc) == status


def test_wrapped_error_uses_its_cause():
    from admin_api import http_status
    try:
        try:
            raise SdkStatusError(404)
        except SdkStatusError as inner:
            raise RuntimeError("envuelto") from inner
    except RuntimeError as outer:
        assert http_status(outer) == 404


def test_bad_link_is_400():
    assert post(client(Deleter()), {"link": "https://teams.microsoft.com/l/x"}).status_code == 400


@pytest.mark.parametrize("teams_status, expected", [(403, 403), (404, 404), (500, 502)])
def test_teams_errors_are_explained(teams_status, expected):
    response = post(client(Deleter(status=teams_status)), {"link": ROOT_LINK})
    assert response.status_code == expected
    assert response.json()["messageId"] == "1764590000000"
