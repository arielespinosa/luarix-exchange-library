# -*- coding: utf-8 -*-
"""Las patas de una OCO pueden llevar NUESTRO `client_order_id`.

El `client_order_id` lo pone el cliente en la peticion y el exchange lo
guarda y lo devuelve: es lo unico que le permite RECHAZAR un duplicado. Si una
orden se reintenta --timeout, corte de red, worker reiniciado-- con un id nuevo
el exchange la acepta como orden distinta.

Las ENTRADAS ya podian llevarlo (`OrderRequest.client_order_id`). Las patas de
proteccion no: `place_oco_order` no aceptaba ids en ninguna capa, asi que un
TP cuya respuesta se perdiera podia colocarse DOS VECES sobre la misma
posicion. Y un take-profit de sobra, al saltar, no cierra nada: abre posicion
en contra.

Opcionales a proposito: un backtest no reintenta nada y sus ids aleatorios
estan bien.
"""

import unittest

import pandas as pd

from luarix_exchange.brokers.paper import PaperBroker
from luarix_exchange.models.orders import OrderRequest, OrderType, Side

SYMBOL = "BTCUSDT"


def _candle(close: float) -> pd.Series:
    return pd.Series({
        "date": pd.Timestamp("2026-01-01"), "open": close, "high": close + 1,
        "low": close - 1, "close": close, "volume": 1.0,
    })


class OcoLegsCarryOurClientIdsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.broker = PaperBroker(initial_balance=10_000.0, position_mode="single")
        self.broker.on_kline = lambda tick=None: None
        self.broker.on_candle(SYMBOL, "4h", _candle(100.0))
        self.broker.place_order(OrderRequest(
            symbol=SYMBOL, side=Side.BUY, quantity=1.0, order_type=OrderType.MARKET,
            client_order_id="E-1",
        ))
        self.broker.on_candle(SYMBOL, "4h", _candle(100.0))

    def _legs(self) -> dict:
        return {str(o.type): o.client_order_id for o in self.broker.state.pending_orders if o.is_open}

    def test_each_leg_keeps_the_id_it_was_given(self):
        self.broker.place_oco_order(
            symbol=SYMBOL, side=Side.SELL, quantity=1.0,
            take_profit_price=101.0, stop_price=99.0, stop_limit_price=99.0,
            take_profit_client_order_id="E-1-t",
            stop_loss_client_order_id="E-1-s",
        )

        legs = self._legs()
        self.assertEqual(legs.get("OrderType.LIMIT"), "E-1-t")
        self.assertEqual(legs.get("OrderType.STOP_LOSS_LIMIT"), "E-1-s")

    def test_the_two_legs_never_share_an_id(self):
        """Comparten la entrada y la vela: sin distinguirlas, un exchange
        rechazaria la segunda por duplicada y la posicion quedaria a medio
        proteger."""
        self.broker.place_oco_order(
            symbol=SYMBOL, side=Side.SELL, quantity=1.0,
            take_profit_price=101.0, stop_price=99.0, stop_limit_price=99.0,
            take_profit_client_order_id="E-1-t",
            stop_loss_client_order_id="E-1-s",
        )

        ids = [v for v in self._legs().values() if v]
        self.assertEqual(len(ids), len(set(ids)))

    def test_without_ids_nothing_changes(self):
        """Backtest y Execute del builder no los pasan: comportamiento de
        siempre, sin un id inventado."""
        self.broker.place_oco_order(
            symbol=SYMBOL, side=Side.SELL, quantity=1.0,
            take_profit_price=101.0, stop_price=99.0, stop_limit_price=99.0,
        )

        self.assertEqual(set(self._legs().values()), {None})

    def test_the_oco_still_works_as_an_oco(self):
        """El id es metadato: no puede cambiar el comportamiento. La pata que
        toca llena y la hermana se cancela."""
        self.broker.place_oco_order(
            symbol=SYMBOL, side=Side.SELL, quantity=1.0,
            take_profit_price=101.0, stop_price=99.0, stop_limit_price=99.0,
            take_profit_client_order_id="E-1-t",
            stop_loss_client_order_id="E-1-s",
        )

        self.broker.on_candle(SYMBOL, "4h", _candle(101.5))

        self.assertFalse(self.broker.get_positions(), "el take profit no cerro la posicion")
        self.assertFalse([o for o in self.broker.state.pending_orders if o.is_open],
                         "la pata hermana no se cancelo")


if __name__ == "__main__":
    unittest.main()
