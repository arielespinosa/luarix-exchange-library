# -*- coding: utf-8 -*-
"""Cierre PARCIAL: una orden `reduce_only` por menos de lo abierto.

Hasta ahora el simulador sobrescribia la cantidad pedida con la de la
posicion entera: pedir "vende 1 de las 4" llenaba 4 y dejaba la posicion a
cero, sin avisar. Eso hacia imposible un nodo de "reduce la mitad", y --
peor -- convertia un take-profit parcial en un cierre total.

Lo que se fija aqui:

1. **Reduce, no cierra.** Quedan 3 de 4, y la posicion sigue abierta.
2. **Lo que queda sigue protegido.** El OCO no se cancela en un cierre
   parcial: se le baja la cantidad a las dos patas. Cancelarlo dejaria el
   resto de la posicion a pelo, que es justo lo que nadie quiere al recoger
   beneficios a mitad de camino.
3. **El stop que queda cierra lo que queda, no lo que habia.** Si la pata
   mantuviera su cantidad original, al dispararse venderia mas de lo abierto
   y abriria una posicion EN CONTRA.
4. **Nunca se cierra mas de lo que hay.** Pedir 10 sobre 4 cierra 4.
5. **El capital valora lo que queda**, no lo que habia.
6. **Un cierre total sigue comportandose igual que antes** -- la red de
   seguridad de que esto no cambia el camino normal.
"""

import unittest

import pandas as pd

from luarix_exchange.brokers.paper import PaperBroker
from luarix_exchange.models.orders import OrderRequest, OrderType, Side

SYMBOL = "BTCUSDT"


def _candle(hour: int, o: float, h: float, l: float, c: float) -> pd.Series:
    return pd.Series({"date": pd.Timestamp("2026-01-01") + pd.Timedelta(hours=hour),
                      "open": o, "high": h, "low": l, "close": c, "volume": 1.0})


class PartialCloseTests(unittest.TestCase):
    def _broker(self, position_mode: str = "single", **options) -> PaperBroker:
        broker = PaperBroker(initial_balance=100_000, commission=0.0, fill_model="next_open",
                             market="futures", position_mode=position_mode, **options)
        broker.on_kline = lambda tick: None
        return broker

    def _open_long(self, broker: PaperBroker, quantity: float = 4.0, price: float = 100.0) -> None:
        broker.on_candle(SYMBOL, "1h", _candle(0, price, price + 1, price - 1, price))
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.BUY, quantity=quantity,
                                        order_type=OrderType.MARKET))
        broker.on_candle(SYMBOL, "1h", _candle(1, price, price + 1, price - 1, price))

    def _reduce(self, broker: PaperBroker, quantity: float, hour: int = 2, price: float = 100.0) -> None:
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.SELL, quantity=quantity,
                                        order_type=OrderType.MARKET, reduce_only=True))
        broker.on_candle(SYMBOL, "1h", _candle(hour, price, price + 1, price - 1, price))

    def _sizes(self, broker: PaperBroker) -> list[tuple[str, float]]:
        return [(p.side, p.quantity) for p in broker.get_positions(market="futures")]

    # --- 1 y 2: reduce, y no deja el resto sin proteccion --------------------

    def test_a_partial_reduce_only_leaves_the_rest_open(self):
        broker = self._broker()
        self._open_long(broker, 4.0)

        self._reduce(broker, 1.0)

        self.assertEqual(self._sizes(broker), [("LONG", 3.0)])

    def test_a_partial_reduce_only_in_hedge_mode_also_reduces(self):
        broker = self._broker("hedge", pyramiding=2)
        self._open_long(broker, 4.0)

        self._reduce(broker, 1.0)

        self.assertEqual(self._sizes(broker), [("LONG", 3.0)])

    def test_the_rest_keeps_its_protection_resized(self):
        """El OCO NO se cancela: se le baja la cantidad. Cancelarlo dejaria
        sin stop la parte que sigue abierta."""
        broker = self._broker()
        self._open_long(broker, 4.0)
        broker.place_oco_order(SYMBOL, Side.SELL, 4, take_profit_price=120,
                               stop_price=90, stop_limit_price=90)

        self._reduce(broker, 1.0)

        activos = [oco for oco in broker.state.oco_orders if oco.active]
        self.assertEqual(len(activos), 1, "el OCO que protege lo que queda se cancelo")
        self.assertEqual(float(activos[0].tp_order.quantity), 3.0)
        self.assertEqual(float(activos[0].sl_order.quantity), 3.0)

    # --- 3: el stop que queda cierra lo que queda ----------------------------

    def test_the_remaining_stop_sells_three_not_four(self):
        """La afirmacion es la CANTIDAD vendida, no "no queda nada": si la
        pata conservara su cantidad original venderia 4 sobre una posicion de
        3, y "no queda nada" seguiria siendo cierto -- con un CORTO de 1 que
        nadie pidio y la caja descuadrada."""
        llenados: list[dict] = []
        broker = self._broker(on_execution_report=llenados.append)
        self._open_long(broker, 4.0)
        broker.place_oco_order(SYMBOL, Side.SELL, 4, take_profit_price=120,
                               stop_price=90, stop_limit_price=90)
        self._reduce(broker, 1.0)
        llenados.clear()

        broker.on_candle(SYMBOL, "1h", _candle(3, 95, 96, 85, 88))   # toca el stop

        vendido = [float(r["l"]) for r in llenados if r["x"] == "TRADE" and r["S"] == "SELL"]
        self.assertEqual(vendido, [3.0])
        self.assertEqual(self._sizes(broker), [])

    # --- 4: nunca mas de lo que hay ------------------------------------------

    def test_reducing_more_than_is_open_closes_everything_and_nothing_more(self):
        broker = self._broker()
        self._open_long(broker, 4.0)

        self._reduce(broker, 10.0)

        self.assertEqual(self._sizes(broker), [])

    # --- 5: el capital ------------------------------------------------------

    def test_equity_values_only_what_is_left(self):
        """Se valora a un precio DISTINTO del de la venta a proposito: a 110
        el cierre total y el parcial dan el mismo numero, asi que medir ahi no
        probaria nada. A 120 se separan -- parcial 100.070, total 100.040."""
        broker = self._broker()
        self._open_long(broker, 4.0)
        self.assertAlmostEqual(broker.mark_to_market_equity(SYMBOL, 100.0), 100_000.0, places=6)

        self._reduce(broker, 1.0, hour=2, price=110.0)

        # Caja 99.600 + 110 de la unidad vendida = 99.710; mas 3 unidades a 120.
        self.assertAlmostEqual(broker.mark_to_market_equity(SYMBOL, 120.0), 100_070.0, places=6)

    # --- 6: el camino de siempre, intacto ------------------------------------

    def test_a_full_reduce_only_still_closes_the_whole_position(self):
        broker = self._broker()
        self._open_long(broker, 4.0)

        self._reduce(broker, 4.0)

        self.assertEqual(self._sizes(broker), [])

    def test_a_full_close_still_cancels_the_protection(self):
        broker = self._broker()
        self._open_long(broker, 4.0)
        broker.place_oco_order(SYMBOL, Side.SELL, 4, take_profit_price=120,
                               stop_price=90, stop_limit_price=90)

        self._reduce(broker, 4.0)

        self.assertEqual([oco for oco in broker.state.oco_orders if oco.active], [])


if __name__ == "__main__":
    unittest.main()


class PartialCloseReportTests(unittest.TestCase):
    """El consumidor tiene que poder DISTINGUIR un cierre parcial de uno total.

    Sin eso, el backtest del orquestador da la operacion por terminada en la
    primera salida parcial y descuenta una posicion abierta que sigue abierta
    -- y ese contador es el que miran `max-trades` y `max-open-positions`.
    """

    def test_a_partial_close_says_so_and_a_full_one_does_not(self):
        from luarix_exchange.brokers.paper import ExecutionReportFactory

        reports: list[dict] = []
        broker = PaperBroker(initial_balance=100_000, commission=0.0, fill_model="next_open",
                             market="futures", position_mode="single",
                             on_execution_report=reports.append)
        broker.on_kline = lambda tick: None
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.BUY, quantity=4,
                                        order_type=OrderType.MARKET))
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))

        reports.clear()
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.SELL, quantity=1,
                                        order_type=OrderType.MARKET, reduce_only=True))
        broker.on_candle(SYMBOL, "1h", _candle(2, 110, 111, 109, 110))
        parcial = [ExecutionReportFactory.parse(r) for r in reports if r["x"] == "TRADE"]
        self.assertEqual([(p.quantity, p.partial_close) for p in parcial], [(1.0, True)])

        reports.clear()
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.SELL, quantity=3,
                                        order_type=OrderType.MARKET, reduce_only=True))
        broker.on_candle(SYMBOL, "1h", _candle(3, 110, 111, 109, 110))
        total = [ExecutionReportFactory.parse(r) for r in reports if r["x"] == "TRADE"]
        self.assertEqual([(p.quantity, p.partial_close) for p in total], [(3.0, False)])


class CloseOppositeTests(unittest.TestCase):
    """`close_opposite` cierra la posicion ENTERA, no "su cantidad".

    Es el `strategy.entry` de TradingView contra una posicion contraria: la
    cierra y no abre la opuesta. Su cantidad describe la ENTRADA que no se
    llega a tomar -- se dimensiono con el capital y el precio de ESTA vela,
    que no es el precio al que se abrio lo que hay. Usarla para medir el
    cierre dejaria un resto abierto del que nadie sabe nada.

    Solo una orden que pide `reduce_only` de verdad puede cerrar una parte, y
    para eso esta `scale-out`.
    """

    def test_a_close_opposite_order_closes_the_whole_position(self):
        broker = PaperBroker(initial_balance=100_000, commission=0.0, fill_model="next_open",
                             market="futures", position_mode="single")
        broker.on_kline = lambda tick: None
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.BUY, quantity=4,
                                        order_type=OrderType.MARKET))
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))

        # La contraria pide 3 de las 4 abiertas, con `close_opposite`.
        broker.place_order(OrderRequest(symbol=SYMBOL, side=Side.SELL, quantity=3,
                                        order_type=OrderType.MARKET,
                                        metadata={"close_opposite": True}))
        broker.on_candle(SYMBOL, "1h", _candle(2, 110, 111, 109, 110))

        self.assertEqual([(p.side, p.quantity) for p in broker.get_positions(market="futures")], [])
