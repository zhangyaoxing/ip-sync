"""Exercise reconcile() through the real pyatlassdk HTTP layer.

These tests use an httpx MockTransport, so they validate the request paths,
payload serialization (Atlas field aliases) and response models that the SDK
actually produces, without touching the network or needing Atlas credentials.
"""

from __future__ import annotations

import json

import httpx
from pyatlassdk import AtlasAdminClient

import ip_sync

PROJECT_ID = "5f1d7f5e9d9f6a1234567890"
ACCEPT = "application/vnd.atlas.2023-01-01+json"


def _client(handler) -> AtlasAdminClient:
    client = AtlasAdminClient(public_key="public", private_key="private")
    client._http.close()
    client._http = httpx.Client(
        base_url="https://atlas.test/api/atlas/v2",
        transport=httpx.MockTransport(handler),
    )
    return client


def test_reconcile_through_sdk_adds_then_removes():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"results": [{"ipAddress": "198.51.100.7", "comment": "ip-sync"}]},
            )
        if request.method == "POST":
            assert json.loads(request.content) == [
                {"ipAddress": "203.0.113.9", "comment": "ip-sync"}
            ]
            return httpx.Response(
                200,
                json={"results": [{"ipAddress": "203.0.113.9", "comment": "ip-sync"}]},
            )
        assert request.method == "DELETE"
        return httpx.Response(204)

    client = _client(handler)
    try:
        result = ip_sync.reconcile(
            client.project_ip_access_list, PROJECT_ID, "203.0.113.9", "ip-sync"
        )
    finally:
        client.close()

    assert result.added is True
    assert result.removed == ("198.51.100.7",)
    assert [request.method for request in requests] == ["GET", "POST", "DELETE"]

    list_request, create_request, delete_request = requests
    assert list_request.url.path == f"/api/atlas/v2/groups/{PROJECT_ID}/accessList"
    assert list_request.url.params["includeCount"] == "false"
    assert list_request.url.params["itemsPerPage"] == "500"
    assert list_request.headers["accept"] == ACCEPT
    assert create_request.headers["content-type"] == ACCEPT
    assert delete_request.url.path.endswith("/198.51.100.7")
    assert delete_request.headers["accept"] == ACCEPT


def test_reconcile_through_sdk_keeps_current_entry():
    created = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal created
        if request.method != "GET":
            created = True
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={
                "results": [
                    {"ipAddress": "2001:db8::1", "comment": "ip-sync"},
                    {"cidrBlock": "10.0.0.0/8", "comment": "vpc"},
                ]
            },
        )

    client = _client(handler)
    try:
        result = ip_sync.reconcile(
            client.project_ip_access_list, PROJECT_ID, "2001:0db8::0001", "ip-sync"
        )
    finally:
        client.close()

    assert result.changed is False
    assert created is False
