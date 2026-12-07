# -*- coding: utf-8 -*-
"""El OCO de Binance manda NUESTROS client ids, no un uuid aleatorio.

`_build_oco_payload` generaba `limitClientOrderId`/`stopClientOrderId` con
`uuid4()`. Eso vale para reconocer la orden en el historial, pero NO sirve
como clave de idempotencia: reintentar un OCO cuya respuesta se perdio manda
ids nuevos, Binance los acepta como ordenes distintas, y la posicion acaba
con DOS take-profits. Un take-profit de sobra, al saltar, no cierra nada:
abre posicion en contra.

Con un id derivado de la entrada, Binance rechaza el duplicado, que es
exactamente lo que se busca.
"""

import unittest
from unittest.mock import patch

from luarix_exchange.brokers.binance import BinanceBroker, SymbolFilters
from luarix_exchange.models.orders import Side


def _broker() -> BinanceBroker:
    with patch("binance.client.Client.ping", return_value={}), \
         patch.object(BinanceBroker, "sync_clock", return_value=None):
        return BinanceBroker(api_key="k", api_secret="s", testnet=True, test_order=False)


def _filters() -> SymbolFilters:
    return SymbolFilters(step_size="0.001", tick_size="0.01", min_notional=10.0)


class OcoPayloadCarriesOurClientIdsTests(unittest.TestCase):
    def _payload(self, **kwargs) -> dict:
        return _broker()._build_oco_payload(
            symbol="BTCUSDT", side=Side.SELL, quantity=1.0,
            take_profit_price=101.0, stop_price=99.0, stop_limit_price=98.9,
            filters=_filters(), **kwargs,
        )

    def test_our_ids_reach_binance(self):
        payload = self._payload(
            take_profit_client_order_id="lx668-1784808000-1-t",
            stop_loss_client_order_id="lx668-1784808000-1-s",
        )

        self.assertEqual(payload["limitClientOrderId"], "lx668-1784808000-1-t")
        self.assertEqual(payload["stopClientOrderId"], "lx668-1784808000-1-s")

    def test_the_same_retry_sends_the_same_ids(self):
        """EL punto: con los mismos ids, Binance rechaza el duplicado en vez
        de abrir un segundo take-profit."""
        uno = self._payload(
            take_profit_client_order_id="lx668-1784808000-1-t",
            stop_loss_client_order_id="lx668-1784808000-1-s",
        )
        dos = self._payload(
            take_profit_client_order_id="lx668-1784808000-1-t",
            stop_loss_client_order_id="lx668-1784808000-1-s",
        )

        self.assertEqual(uno["limitClientOrderId"], dos["limitClientOrderId"])
        self.assertEqual(uno["stopClientOrderId"], dos["stopClientOrderId"])

    def test_without_ids_it_keeps_generating_its_own(self):
        """Backtest y cualquier caller que no los pase: comportamiento de
        siempre, y dos ids distintos."""
        payload = self._payload()

        self.assertTrue(payload["limitClientOrderId"].startswith("tb-tp-"))
        self.assertTrue(payload["stopClientOrderId"].startswith("tb-sl-"))
        self.assertNotEqual(payload["limitClientOrderId"], payload["stopClientOrderId"])

    def test_the_ids_fit_what_binance_accepts(self):
        """36 caracteres y el juego `[.A-Za-z0-9:/_-]`. Un id mas largo lo
        rechaza la propia API, asi que pasarlo tal cual seria cambiar un
        duplicado silencioso por un rechazo en cada orden."""
        payload = self._payload(
            take_profit_client_order_id="lx668-1784808000-1-t",
            stop_loss_client_order_id="lx668-1784808000-1-s",
        )

        for key in ("limitClientOrderId", "stopClientOrderId"):
            with self.subTest(key=key):
                self.assertLessEqual(len(payload[key]), 36)
                self.assertRegex(payload[key], r"^[.A-Za-z0-9:/_-]+$")


if __name__ == "__main__":
    unittest.main()
