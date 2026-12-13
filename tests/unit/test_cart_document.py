"""Tests for the heb://cart document resource and cart_set_quantity."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from texas_grocery_mcp.tools.cart import CART_DOCUMENT_MIME_TYPE, cart_document


@pytest.fixture(autouse=True)
def reset_auth_state():
    from texas_grocery_mcp.auth.session import _reset_auth_state

    _reset_auth_state()
    yield
    _reset_auth_state()


def _item(pid, sku, name, qty, price):
    return {
        "product_id": pid,
        "sku_id": sku,
        "name": name,
        "quantity": qty,
        "price": price,
        "total": round(price * qty, 2),
    }


def _cart(*items):
    subtotal = round(sum(i["total"] for i in items), 2)
    return {
        "items": list(items),
        "item_count": len(items),
        "subtotal": subtotal,
        "message": f"Cart has {len(items)} item(s)",
    }


def _actions(row):
    return {a["id"]: a for a in row["actions"]}


class TestCartDocument:
    def test_items_table(self):
        doc = cart_document(
            _cart(
                _item("127074", "4122071073", "Mott's Apple Juice 64 oz", 2, 3.49),
                _item("555", "999", "Bananas", 1, 0.25),
            )
        )

        assert doc["summary"] == "2 items · $7.23"
        assert doc["tone"] == "ok"
        assert len(doc["blocks"]) == 1
        table = doc["blocks"][0]
        assert table["type"] == "table"
        assert table["columns"] == ["Item", "Qty", "Price"]
        assert len(table["rows"]) == 2

        row = table["rows"][0]
        assert row["id"] == "127074:4122071073"
        assert row["cells"] == ["Mott's Apple Juice 64 oz", "2", "$6.98"]

    def test_remove_action(self):
        doc = cart_document(_cart(_item("127074", "4122071073", "Mott's Apple Juice", 2, 3.49)))
        remove = _actions(doc["blocks"][0]["rows"][0])["remove"]

        assert remove == {
            "id": "remove",
            "label": "Remove",
            "style": "danger",
            "confirm": "Remove Mott's Apple Juice?",
            "tool": "cart_remove",
            "args": {"product_id": "127074", "sku_id": "4122071073", "confirm": True},
        }

    def test_plus_one_sets_absolute_quantity(self):
        """HEB's cartItemV2 sets the quantity, so +1 sends quantity + 1."""
        doc = cart_document(_cart(_item("127074", "4122071073", "Juice", 2, 3.49)))
        more = _actions(doc["blocks"][0]["rows"][0])["more"]

        assert more == {
            "id": "more",
            "label": "+1",
            "tool": "cart_set_quantity",
            "args": {
                "product_id": "127074",
                "sku_id": "4122071073",
                "quantity": 3,
                "confirm": True,
            },
        }

    def test_minus_one_sets_quantity_minus_one(self):
        doc = cart_document(_cart(_item("127074", "4122071073", "Juice", 2, 3.49)))
        less = _actions(doc["blocks"][0]["rows"][0])["less"]

        assert less == {
            "id": "less",
            "label": "−1",
            "tool": "cart_set_quantity",
            "args": {
                "product_id": "127074",
                "sku_id": "4122071073",
                "quantity": 1,
                "confirm": True,
            },
        }

    def test_minus_one_at_one_removes(self):
        doc = cart_document(_cart(_item("127074", "4122071073", "Juice", 1, 3.49)))
        less = _actions(doc["blocks"][0]["rows"][0])["less"]

        assert less["tool"] == "cart_remove"
        assert less["label"] == "−1"
        assert less["confirm"] == "Remove Juice?"
        assert less["args"] == {
            "product_id": "127074",
            "sku_id": "4122071073",
            "confirm": True,
        }

    def test_no_plus_one_at_max_quantity(self):
        doc = cart_document(_cart(_item("1", "2", "Water", 99, 1.0)))
        assert "more" not in _actions(doc["blocks"][0]["rows"][0])

    def test_singular_summary(self):
        doc = cart_document(_cart(_item("1", "2", "Milk", 1, 4.31)))
        assert doc["summary"] == "1 item · $4.31"

    def test_missing_sku_falls_back_in_row_id(self):
        doc = cart_document(_cart(_item("1", None, "Milk", 1, 4.31)))
        row = doc["blocks"][0]["rows"][0]
        assert row["id"] == "1:"
        assert _actions(row)["remove"]["args"]["sku_id"] is None

    def test_empty_cart(self):
        doc = cart_document(
            {"items": [], "item_count": 0, "subtotal": 0.0, "message": "Cart is empty"}
        )
        assert doc == {"summary": "The cart is empty", "tone": "muted", "blocks": []}

    def test_auth_required(self):
        doc = cart_document(
            {
                "auth_required": True,
                "message": "Login required to view cart",
                "instructions": ["..."],
            }
        )
        assert doc == {
            "summary": "H-E-B needs a login",
            "tone": "warn",
            "blocks": [{"type": "text", "markdown": "Login required to view cart"}],
        }

    def test_error(self):
        doc = cart_document(
            {"error": True, "code": "CART_GET_FAILED", "message": "Failed to get cart: boom"}
        )
        assert doc["tone"] == "error"
        assert doc["summary"] == "Failed to get cart: boom"
        assert doc["blocks"] == []

    def test_error_without_message_uses_code(self):
        doc = cart_document({"error": True, "code": "NOT_AUTHENTICATED"})
        assert doc["tone"] == "error"
        assert doc["summary"] == "NOT_AUTHENTICATED"

    def test_is_json_serializable(self):
        doc = cart_document(_cart(_item("1", "2", "Milk", 1, 4.31)))
        assert json.loads(json.dumps(doc)) == doc


def _no_lifespan_settings():
    """Settings that keep the server lifespan from touching H-E-B."""
    return SimpleNamespace(
        heb_default_store=None,
        auto_refresh_on_startup=False,
        reese84_keepwarm_interval_s=0,
    )


class TestCartResource:
    @pytest.mark.asyncio
    async def test_resource_listed_with_mime_type(self):
        from fastmcp import Client

        from texas_grocery_mcp.server import mcp

        with patch("texas_grocery_mcp.server.get_settings", _no_lifespan_settings):
            async with Client(mcp) as client:
                resources = await client.list_resources()

        cart = [r for r in resources if str(r.uri) == "heb://cart"]
        assert len(cart) == 1
        assert cart[0].mimeType == CART_DOCUMENT_MIME_TYPE
        assert CART_DOCUMENT_MIME_TYPE == "application/vnd.boerne.document+json"

    @pytest.mark.asyncio
    async def test_resource_reads_cart_document(self):
        from fastmcp import Client

        from texas_grocery_mcp.server import mcp

        cart = _cart(_item("1", "2", "Milk", 1, 4.31))
        with (
            patch("texas_grocery_mcp.server.get_settings", _no_lifespan_settings),
            patch(
                "texas_grocery_mcp.tools.cart.cart_get", AsyncMock(return_value=cart)
            ),
        ):
            async with Client(mcp) as client:
                contents = await client.read_resource("heb://cart")

        assert contents[0].mimeType == CART_DOCUMENT_MIME_TYPE
        assert json.loads(contents[0].text) == cart_document(cart)

    @pytest.mark.asyncio
    async def test_action_tools_are_registered(self):
        """Every tool a document action names is one of the server's own tools."""
        from fastmcp import Client

        from texas_grocery_mcp.server import mcp

        with patch("texas_grocery_mcp.server.get_settings", _no_lifespan_settings):
            async with Client(mcp) as client:
                tools = {t.name for t in await client.list_tools()}
        doc = cart_document(
            _cart(_item("1", "2", "Milk", 1, 4.31), _item("3", "4", "Eggs", 2, 3.0))
        )
        names = {a["tool"] for row in doc["blocks"][0]["rows"] for a in row["actions"]}
        assert names <= tools


class TestCartSetQuantity:
    @pytest.mark.asyncio
    async def test_requires_auth(self):
        from texas_grocery_mcp.tools.cart import cart_set_quantity

        with patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=False):
            result = await cart_set_quantity(product_id="1", sku_id="2", quantity=3)

        assert result["auth_required"] is True

    @pytest.mark.asyncio
    async def test_preview_without_confirm(self):
        from texas_grocery_mcp.tools.cart import cart_set_quantity

        mock_client = MagicMock()
        mock_client.add_to_cart = AsyncMock()
        with (
            patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
            patch("texas_grocery_mcp.tools.cart._get_client", return_value=mock_client),
        ):
            result = await cart_set_quantity(product_id="1", sku_id="2", quantity=3)

        assert result["preview"] is True
        assert result["quantity"] == 3
        mock_client.add_to_cart.assert_not_called()

    @pytest.mark.asyncio
    async def test_confirm_sets_absolute_quantity(self):
        from texas_grocery_mcp.tools.cart import cart_set_quantity

        mock_client = MagicMock()
        mock_client.add_to_cart = AsyncMock(return_value={"addItemToCartV2": {}})
        with (
            patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
            patch("texas_grocery_mcp.tools.cart._get_client", return_value=mock_client),
        ):
            result = await cart_set_quantity(
                product_id="1", sku_id="2", quantity=3, confirm=True
            )

        mock_client.add_to_cart.assert_awaited_once_with(
            product_id="1", sku_id="2", quantity=3
        )
        assert result["success"] is True
        assert result["quantity"] == 3

    @pytest.mark.asyncio
    async def test_sku_defaults_to_product_id(self):
        from texas_grocery_mcp.tools.cart import cart_set_quantity

        mock_client = MagicMock()
        mock_client.add_to_cart = AsyncMock(return_value={})
        with (
            patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
            patch("texas_grocery_mcp.tools.cart._get_client", return_value=mock_client),
        ):
            await cart_set_quantity(product_id="1", quantity=2, confirm=True)

        mock_client.add_to_cart.assert_awaited_once_with(
            product_id="1", sku_id="1", quantity=2
        )

    @pytest.mark.asyncio
    async def test_passes_through_api_error(self):
        from texas_grocery_mcp.tools.cart import cart_set_quantity

        error = {"error": True, "code": "NOT_AUTHENTICATED", "message": "Login required"}
        mock_client = MagicMock()
        mock_client.add_to_cart = AsyncMock(return_value=error)
        with (
            patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
            patch("texas_grocery_mcp.tools.cart._get_client", return_value=mock_client),
        ):
            result = await cart_set_quantity(
                product_id="1", sku_id="2", quantity=2, confirm=True
            )

        assert result == error
