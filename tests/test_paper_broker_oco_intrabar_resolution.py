# -*- coding: utf-8 -*-
"""Cuando una vela toca el TP Y el SL del MISMO OCO, decide el recorrido del
precio -- no el orden en que se insertaron las patas.

El sesgo que esto corrige (F1, 2026-12-04): `place_oco_order` mete la pata TP
en `pending_orders` antes que la SL (`paper.py`), y en `position_mode="hedge"`
el criterio de orden ignora el recorrido intravela. Como `sorted` es estable,
una vela que tocaba los dos niveles se resolvia SIEMPRE como Take Profit.

Y `hedge` es justo el modo que recibe una estrategia de paper normal: el
default del constructor, y lo que devuelve `simulator_config_for_graph`
(web-server) para un grafo con nodo `paperbroker` sin `position_mode`
explicito. O sea, el camino que se usa para VALIDAR una estrategia era el que
inflaba los resultados -- inaceptable para forward testing.

Por que no basta con "aplicar el recorrido tambien en hedge": en hedge dos
ordenes INDEPENDIENTES pueden llenarse las dos (puedes tener largo y corto a
la vez), y eso es correcto -- lo fija
`test_paper_broker_intrabar_order.test_hedge_keeps_insertion_order`. Pero las
dos patas de UN MISMO OCO nunca pueden llenarse las dos: es un
one-cancels-other. Ahi el orden de insercion es arbitrario y el recorrido es
la unica respuesta honesta, en los dos modos.
"""

import unittest

import pandas as pd

from luarix_exchange.brokers.paper import ExecutionReportFactory, PaperBroker
from luarix_exchange.models.orders import Side

SYMBOL = "BTCUSDT"


def _candle(hour: int, o: float, h: float, l: float, c: float) -> pd.Series:
    return pd.Series({"date": pd.Timestamp("2026-01-01") + pd.Timedelta(hours=hour),
                      "open": o, "high": h, "low": l, "close": c, "volume": 1.0})


def _broker(**options):
    reports: list[dict] = []
    broker = PaperBroker(initial_balance=100_000, commission=0.0, on_execution_report=reports.append, **options)
    broker.on_kline = lambda tick: None
    broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
    return broker, reports


def _protect_a_long(broker, take_profit: float, stop: float):
    """El OCO que protege un largo: las dos patas venden. `place_oco_order`
    inserta SIEMPRE la del TP primero -- de ahi el sesgo."""
    broker.place_oco_order(
        symbol=SYMBOL, side=Side.SELL, quantity=1,
        take_profit_price=take_profit, stop_price=stop, stop_limit_price=stop,
    )


def _exit_fill(reports):
    """(lado, precio) del unico fill de salida, o None."""
    fills = [ExecutionReportFactory.parse(r) for r in reports if r["x"] == "TRADE"]
    return (fills[0].side.upper(), fills[0].fill_price) if fills else None


class OcoBothLevelsTouchedInHedgeTests(unittest.TestCase):
    """`hedge` es el default, y es donde estaba el sesgo."""

    def test_the_stop_wins_when_the_price_reaches_it_first(self):
        # open 100, high 111, low 94: 11 hasta el maximo, 6 hasta el minimo ->
        # recorrido open->low->high->close, asi que el precio toca 95 ANTES
        # que 110. Antes de este arreglo se resolvia como Take Profit.
        broker, reports = _broker()
        _protect_a_long(broker, take_profit=110, stop=95)

        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 111, 94, 100))

        self.assertEqual(_exit_fill(reports), ("SELL", 95.0))

    def test_the_take_profit_wins_when_the_price_reaches_it_first(self):
        # open 100, high 111, low 80: 11 hasta el maximo, 20 hasta el minimo ->
        # recorrido open->high->low->close. El TP es el honesto aqui.
        broker, reports = _broker()
        _protect_a_long(broker, take_profit=110, stop=95)

        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 111, 80, 100))

        self.assertEqual(_exit_fill(reports), ("SELL", 110.0))

    def test_only_one_leg_ever_fills(self):
        """Un OCO es one-cancels-other: tocar los dos niveles no puede dar dos
        salidas (seria cerrar dos veces la misma posicion)."""
        broker, reports = _broker()
        _protect_a_long(broker, take_profit=110, stop=95)

        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 111, 94, 100))

        fills = [r for r in reports if r["x"] == "TRADE"]
        self.assertEqual(len(fills), 1)

    def test_a_candle_that_touches_only_one_level_is_unaffected(self):
        broker, reports = _broker()
        _protect_a_long(broker, take_profit=110, stop=95)

        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 111, 99, 100))  # no llega a 95

        self.assertEqual(_exit_fill(reports), ("SELL", 110.0))


class OcoBothLevelsTouchedInSingleTests(unittest.TestCase):
    """`single` ya resolvia bien por el recorrido: queda fijado para que el
    arreglo de `hedge` no lo altere."""

    def test_the_stop_still_wins_when_reached_first(self):
        broker, reports = _broker(position_mode="single")
        _protect_a_long(broker, take_profit=110, stop=95)

        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 111, 94, 100))

        self.assertEqual(_exit_fill(reports), ("SELL", 95.0))

    def test_the_take_profit_still_wins_when_reached_first(self):
        broker, reports = _broker(position_mode="single")
        _protect_a_long(broker, take_profit=110, stop=95)

        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 111, 80, 100))

        self.assertEqual(_exit_fill(reports), ("SELL", 110.0))


if __name__ == "__main__":
    unittest.main()
