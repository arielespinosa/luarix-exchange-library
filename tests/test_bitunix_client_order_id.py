# -*- coding: utf-8 -*-
"""Bitunix y el id de cliente de una orden (P0-1).

Dos problemas distintos, y hay que separarlos porque la solucion no es la
misma:

1. **Futuros**: el cuerpo que armamos nosotros (`BitunixFuturesClient`) nunca
   incluia `clientId`, pese a que la API lo acepta y nuestro propio lado de
   LECTURA ya lo lee (`OrderInfo.from_bitunix` mira `clientId`). Sin el, no
   hay forma de reintentar una orden sin duplicarla ni de reconocerla en el
   exchange.
2. **Spot**: el SDK de terceros (`bitunix.BitunixClient.place_order`) **no
   tiene parametro** para un id de cliente -- su firma es
   `(side, order_type, volume, symbol, price)`. Ahi no se puede enviar. Lo
   grave no es eso: es que el `OrderAck` devolvia `order.client_order_id`
   igualmente, **fingiendo que viajo**. Construir idempotencia sobre esa
   mentira seria peor que no tenerla.

Asi que: futuros lo envia; spot admite que no puede y lo dice con un `None`.
"""

import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from luarix_exchange.brokers.bitunix import BitunixBroker
from luarix_exchange.models.orders import OrderRequest, OrderType, Side


def _broker():
    """Un broker con los candados de live abiertos y la red mockeada."""
    broker = object.__new__(BitunixBroker)
    broker.trading_mode = "live"
    broker.allow_live_trading = True
    broker.client = MagicMock()
    broker.account_data_provider = MagicMock()
    return broker


def _order(market="futures", client_order_id="lx812-e-abc123"):
    return OrderRequest(
        symbol="BTCUSDT", side=Side.BUY, quantity=1.0, order_type=OrderType.LIMIT,
        price=50_000.0, market=market, client_order_id=client_order_id,
    )


class FuturesSendsTheClientIdTests(unittest.TestCase):
    def setUp(self):
        self.broker = _broker()
        self.broker.account_data_provider.futures.place_order.return_value = {"orderId": "42"}
        # Sin reglas del simbolo: `_fit` deja los numeros tal cual.
        self.broker._futures_rules = lambda symbol: None

    def test_the_client_id_travels_in_the_request(self):
        self.broker.place_order(_order())

        kwargs = self.broker.account_data_provider.futures.place_order.call_args.kwargs
        self.assertEqual(kwargs.get("client_order_id"), "lx812-e-abc123")

    def test_the_ack_reports_the_id_that_travelled(self):
        ack, _ = self.broker.place_order(_order())

        self.assertEqual(ack.client_order_id, "lx812-e-abc123")

    def test_an_order_without_a_client_id_still_places(self):
        """No-regresion: nada obliga a traer uno."""
        self.broker.account_data_provider.futures.place_order.return_value = {"orderId": "7"}
        ack, _ = self.broker.place_order(_order(client_order_id=""))

        self.assertEqual(ack.exchange_order_id, "7")


class SpotStopsPretendingTheIdTravelledTests(unittest.TestCase):
    def setUp(self):
        self.broker = _broker()
        self.broker.client.place_order.return_value = {"code": 0, "data": {"orderId": "99"}}

    def test_the_ack_does_not_claim_an_id_that_was_never_sent(self):
        ack, _ = self.broker.place_order(_order(market="spot"))

        self.assertIsNone(
            ack.client_order_id,
            "el ack de spot devolvio un client id que el SDK no puede enviar",
        )

    def test_the_order_is_still_placed_normally(self):
        """No-regresion: dejar de mentir no puede cambiar lo que se envia."""
        ack, _ = self.broker.place_order(_order(market="spot"))

        self.assertEqual(ack.exchange_order_id, "99")
        kwargs = self.broker.client.place_order.call_args.kwargs
        self.assertEqual(kwargs["symbol"], "BTCUSDT")
        self.assertEqual(kwargs["volume"], "1.0")


class TheFuturesClientPutsItInTheBodyTests(unittest.TestCase):
    """Un nivel mas abajo: el cuerpo HTTP real."""

    def test_client_id_goes_into_the_request_body(self):
        from luarix_exchange.brokers.bitunix_futures import BitunixFuturesClient

        client = object.__new__(BitunixFuturesClient)
        client.post = MagicMock(return_value={"orderId": "5"})
        client.position_mode = lambda symbol: "ONE_WAY"

        client.place_order(
            symbol="BTCUSDT", side="BUY", order_type="LIMIT",
            quantity=Decimal("1"), price=Decimal("50000"),
            client_order_id="lx812-e-abc123",
        )

        body = client.post.call_args[0][1]
        self.assertEqual(body.get("clientId"), "lx812-e-abc123")

    def test_no_client_id_means_no_empty_field_in_the_body(self):
        """Mandar `clientId: ""` no es lo mismo que no mandarlo."""
        from luarix_exchange.brokers.bitunix_futures import BitunixFuturesClient

        client = object.__new__(BitunixFuturesClient)
        client.post = MagicMock(return_value={"orderId": "5"})
        client.position_mode = lambda symbol: "ONE_WAY"

        client.place_order(
            symbol="BTCUSDT", side="BUY", order_type="MARKET",
            quantity=Decimal("1"), price=None,
        )

        self.assertNotIn("clientId", client.post.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
