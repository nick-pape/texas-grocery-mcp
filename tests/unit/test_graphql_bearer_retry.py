"""Bearer (mobile) path: PersistedQueryNotFound retry + web fallback.

H-E-B's mobile Apollo edge sometimes answers ``PersistedQueryNotFound`` for a
known-good hash (a cold instance behind the load balancer); the same request
then succeeds on a retry. The bearer path retries a few times, then raises
``PersistedQueryNotFoundError`` so callers with a web equivalent can fall back.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from httpx import Response

from texas_grocery_mcp.clients import graphql as gql_module
from texas_grocery_mcp.clients.graphql import HEBGraphQLClient

# NOTE: read exception classes as gql_module.<Name> — another test reloads the
# module, which creates fresh class identities.

WEB_URL = "https://www.heb.com/graphql"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> HEBGraphQLClient:
    c = HEBGraphQLClient()
    monkeypatch.setattr(c, "_bearer_available", lambda: True)
    monkeypatch.setattr(
        "texas_grocery_mcp.auth.oauth.ensure_access_token", lambda _dir: "TOKEN"
    )
    return c


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Record backoff sleeps instead of waiting."""
    fake = AsyncMock(return_value=None)
    monkeypatch.setattr(gql_module.asyncio, "sleep", fake)
    return fake


def _pqnf() -> Response:
    return Response(
        200,
        json={
            "errors": [
                {
                    "message": "PersistedQueryNotFound",
                    "extensions": {"code": "PERSISTED_QUERY_NOT_FOUND"},
                }
            ]
        },
    )


def _ok(data: dict[str, Any]) -> Response:
    return Response(200, json={"data": data})


# --- _execute_bearer_query ----------------------------------------------------


@respx.mock
async def test_bearer_pqnf_once_then_success_retries(client, sleeps):
    route = respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(
        side_effect=[_pqnf(), _ok({"cartV2": {"id": "c1"}})]
    )

    result = await client._execute_bearer_query(
        "cartEstimated", {"includeTax": False, "isAuthenticated": True}
    )

    assert result == {"cartV2": {"id": "c1"}}
    assert route.call_count == 2
    assert [c.args[0] for c in sleeps.await_args_list] == [0.3]
    assert client.circuit_breaker.failure_count == 0


@respx.mock
async def test_bearer_pqnf_three_times_raises_pqnf_error(client, sleeps):
    route = respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(
        side_effect=[_pqnf(), _pqnf(), _pqnf()]
    )

    with pytest.raises(gql_module.PersistedQueryNotFoundError):
        await client._execute_bearer_query("cartEstimated", {"isAuthenticated": True})

    assert route.call_count == 3
    assert [c.args[0] for c in sleeps.await_args_list] == [0.3, 1.0]
    # Only the final failure counts against the breaker.
    assert client.circuit_breaker.failure_count == 1


@respx.mock
async def test_bearer_other_graphql_error_not_retried(client, sleeps):
    route = respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(
        return_value=Response(200, json={"errors": [{"message": "Cart is locked"}]})
    )

    with pytest.raises(gql_module.GraphQLError):
        await client._execute_bearer_query("cartEstimated", {"isAuthenticated": True})

    assert route.call_count == 1
    sleeps.assert_not_awaited()
    assert client.circuit_breaker.failure_count == 1


# --- get_cart fallback --------------------------------------------------------


@respx.mock
async def test_get_cart_falls_back_to_web_after_bearer_pqnf(client, sleeps, monkeypatch):
    mobile = respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(
        side_effect=[_pqnf(), _pqnf(), _pqnf()]
    )
    web = respx.post(WEB_URL).mock(return_value=_ok({"cartV2": {"id": "web"}}))
    web_client = httpx.AsyncClient()
    monkeypatch.setattr(client, "_get_authenticated_client", AsyncMock(return_value=web_client))

    try:
        result = await client.get_cart()
    finally:
        await web_client.aclose()

    assert result == {"cartV2": {"id": "web"}}
    assert mobile.call_count == 3
    assert web.call_count == 1
    body = web.calls[0].request.read()
    assert b'"operationName":"cartEstimated"' in body
    assert b'"userIsLoggedIn":true' in body


@respx.mock
async def test_get_cart_without_web_session_reraises_pqnf(client, sleeps, monkeypatch):
    respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(side_effect=[_pqnf()] * 3)
    monkeypatch.setattr(client, "_get_authenticated_client", AsyncMock(return_value=None))

    with pytest.raises(gql_module.PersistedQueryNotFoundError):
        await client.get_cart()


@respx.mock
async def test_get_cart_other_bearer_error_does_not_fall_back(client, sleeps, monkeypatch):
    respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(
        return_value=Response(200, json={"errors": [{"message": "boom"}]})
    )
    web = respx.post(WEB_URL).mock(return_value=_ok({"cartV2": {}}))
    auth = AsyncMock(return_value=None)
    monkeypatch.setattr(client, "_get_authenticated_client", auth)

    with pytest.raises(gql_module.GraphQLError):
        await client.get_cart()

    assert web.call_count == 0
    auth.assert_not_awaited()


# --- other callers ------------------------------------------------------------


@respx.mock
async def test_add_to_cart_falls_back_to_web_after_bearer_pqnf(client, sleeps, monkeypatch):
    respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(side_effect=[_pqnf()] * 3)
    web = respx.post(WEB_URL).mock(return_value=_ok({"addItemToCartV2": {"id": "c"}}))
    web_client = httpx.AsyncClient()
    monkeypatch.setattr(client, "_get_authenticated_client", AsyncMock(return_value=web_client))

    try:
        result = await client.add_to_cart("123", "456", quantity=2)
    finally:
        await web_client.aclose()

    assert result == {"addItemToCartV2": {"id": "c"}}
    body = web.calls[0].request.read()
    assert b'"operationName":"cartItemV2"' in body
    assert b'"userIsLoggedIn":true' in body
    assert b'"quantity":2' in body


async def test_search_products_falls_back_to_web_path_after_bearer_pqnf(client, monkeypatch):
    monkeypatch.setattr(
        client,
        "_execute_bearer_query",
        AsyncMock(side_effect=gql_module.PersistedQueryNotFoundError("stale")),
    )
    # No cookie session: the web path ends at typeahead suggestions.
    auth = AsyncMock(return_value=None)
    monkeypatch.setattr(client, "_get_authenticated_client", auth)
    monkeypatch.setattr(client, "get_typeahead", AsyncMock(return_value=["milk"]))

    result = await client.search_products("milk", "590", limit=5)

    auth.assert_awaited_once()
    assert result.data_source != "bearer"


async def test_product_details_falls_back_to_web_path_after_bearer_pqnf(client, monkeypatch):
    monkeypatch.setattr(
        client,
        "_execute_bearer_query",
        AsyncMock(side_effect=gql_module.PersistedQueryNotFoundError("stale")),
    )
    monkeypatch.setattr(client, "_get_build_id", AsyncMock(return_value="build"))
    monkeypatch.setattr(client, "_get_authenticated_client", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_get_client", AsyncMock(return_value=object()))
    ssr = AsyncMock(return_value=None)
    monkeypatch.setattr(client, "_get_product_details_ssr", ssr)

    result = await client.get_product_details("127074", "590")

    assert result is None
    ssr.assert_awaited_once()


@respx.mock
async def test_curbside_slots_has_no_web_fallback(client, sleeps):
    """Bearer-only ops still get the retry, then surface the PQNF error."""
    route = respx.post(gql_module.MOBILE_GRAPHQL_ENDPOINT).mock(
        side_effect=[_pqnf(), _ok({"listPickupTimeslotsV2": {"slotsByDay": []}})]
    )

    result = await client.get_curbside_slots("590")

    assert result["count"] == 0
    assert route.call_count == 2
