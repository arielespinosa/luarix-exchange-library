# -*- coding: utf-8 -*-
"""Una vela, un cobro: `metadata["candles_left"]` se descuenta UNA vez por
vela, aunque la misma vela se alimente varias veces.

Por qué importa: en vivo, `rpc/broker_state_snapshot.py::advance_broker_clock`
(luarix-orchestator) llama a `on_candle()` DOS veces en la misma pasada --
antes de correr el grafo, para sembrar el precio, y después, para que una
orden de mercado recién colocada efectivamente llene. Una orden que el grafo
coloca existe solo para la segunda llamada, así que `candles_left=1` pasaba a
0 y la orden EXPIRABA dentro de su propia pasada: una orden "válida para la
vela siguiente" no llegaba viva a ninguna vela siguiente.

En backtest no se notaba, porque ahí el reloj avanza una vez por vela.
"""

import unittest

import pandas as pd

from luarix_exchange.brokers.paper import PaperBroker
from luarix_exchange.models.orders import OrderRequest, OrderType, Side

SYMBOL = "BTCUSDT"
OTRO = "ETHUSDT"


def _candle(hour: int, *, close: float = 100.0) -> pd.Series:
    """Una vela que no toca ninguna de las órdenes de este módulo."""
    return pd.Series({"date": pd.Timestamp("2026-01-01") + pd.Timedelta(hours=hour),
                      "open": close, "high": close + 1, "low": close - 1,
                      "close": close, "volume": 1.0})


def _broker() -> PaperBroker:
    broker = PaperBroker(initial_balance=100_000, commission=0.0)
    broker.on_kline = lambda tick: None
    return broker


def _limite_que_no_llena(broker: PaperBroker, symbol: str = SYMBOL) -> None:
    """Una compra limitada MUY por debajo de la vela: nunca llena, así que lo
    único que puede sacarla de `pending_orders` es la caducidad."""
    broker.place_order(OrderRequest(symbol=symbol, side=Side.BUY, quantity=1,
                                    order_type=OrderType.LIMIT, price=1.0,
                                    metadata={"valid_candles": 1}))


def _pendientes(broker: PaperBroker, symbol: str = SYMBOL) -> list:
    return [order for order in broker.state.pending_orders if order.symbol == symbol]


class UnaVelaUnCobroTests(unittest.TestCase):
    def test_la_misma_vela_dos_veces_cobra_una_sola(self) -> None:
        """El caso del vivo, exactamente: la orden nace entre las dos llamadas."""
        broker = _broker()
        broker.on_candle(SYMBOL, "1h", _candle(1))      # 1a llamada: siembra el precio
        _limite_que_no_llena(broker)                     # el grafo coloca la orden
        broker.on_candle(SYMBOL, "1h", _candle(1))      # 2a llamada: la MISMA vela

        pendientes = _pendientes(broker)
        self.assertEqual(len(pendientes), 1, "la orden caducó dentro de su propia pasada")
        self.assertEqual(pendientes[0].metadata["candles_left"], 1,
                         "la misma vela cobró dos veces")

    def test_la_vela_siguiente_si_la_expira(self) -> None:
        """La red de seguridad del test de arriba: que no se haya pasado de
        frenado y ahora la orden sea inmortal."""
        broker = _broker()
        broker.on_candle(SYMBOL, "1h", _candle(1))
        _limite_que_no_llena(broker)
        broker.on_candle(SYMBOL, "1h", _candle(1))

        broker.on_candle(SYMBOL, "1h", _candle(2))      # otra vela: esta SÍ cobra

        self.assertEqual(_pendientes(broker), [], "la orden no expiró nunca")

    def test_dos_simbolos_no_se_roban_la_vela(self) -> None:
        """La identidad es por PAR: dos símbolos con la misma hora de apertura
        tienen que cobrar cada uno la suya."""
        broker = _broker()
        broker.on_candle(SYMBOL, "1h", _candle(1))
        broker.on_candle(OTRO, "1h", _candle(1))
        _limite_que_no_llena(broker, SYMBOL)
        _limite_que_no_llena(broker, OTRO)

        broker.on_candle(SYMBOL, "1h", _candle(2))
        broker.on_candle(OTRO, "1h", _candle(2))

        self.assertEqual(_pendientes(broker, SYMBOL), [], f"{SYMBOL} no expiró")
        self.assertEqual(_pendientes(broker, OTRO), [], f"{OTRO} no expiró")


if __name__ == "__main__":
    unittest.main()
