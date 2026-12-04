# -*- coding: utf-8 -*-
"""P0-3: un tope de piramide explicito, y un defecto seguro.

Hoy hay dos modos y ninguno deja elegir:

- `hedge` (el DEFECTO de `options_from_config`): cada fill que no es pata de
  OCO abre una entrada independiente, **sin tope**. Una estrategia que entra
  en cada vela abre una posicion por vela hasta quedarse sin caja -- y en
  `market="futures"` no hay ni control de caja.
- `single`: piramide 1 **cableada** (`position.side == order.side` -> rechazo).
  No hay forma de pedir 2 ni 3.

TradingView lo resuelve con un `pyramiding = N` explicito. Esto hace lo mismo:
un entero, defecto 1, que vale en los dos modos.
"""

import unittest
from datetime import datetime

import pandas as pd

from luarix_exchange.brokers.paper import OrderSide, OrderType, PaperBroker

SYMBOL = "BTCUSDT"


def _vela(hour, o, h, l, c):
    return pd.Series({"date": pd.Timestamp("2026-01-01") + pd.Timedelta(hours=hour),
                      "open": o, "high": h, "low": l, "close": c, "volume": 1.0})


def _broker(**options):
    broker = PaperBroker(initial_balance=1_000_000, commission=0.0,
                         fill_model="next_open", **options)
    broker.on_kline = lambda tick: None
    broker.on_candle(SYMBOL, "1h", _vela(0, 100, 101, 99, 100))
    return broker


def _entrar(broker, hora, side=OrderSide.BUY):
    """Una orden a mercado que llena en la vela siguiente."""
    from luarix_exchange.models.orders import OrderRequest, OrderType as CoreType, Side

    broker.place_order(OrderRequest(
        symbol=SYMBOL, side=Side.BUY if side == OrderSide.BUY else Side.SELL,
        quantity=1.0, order_type=CoreType.MARKET, price=100.0,
    ))
    broker.on_candle(SYMBOL, "1h", _vela(hora, 100, 101, 99, 100))


def _abiertas(broker):
    return len(broker.get_positions())


class TheDefaultIsOneEntryTests(unittest.TestCase):
    def test_a_fresh_broker_allows_a_single_entry(self):
        broker = _broker()
        _entrar(broker, 1)
        _entrar(broker, 2)

        self.assertEqual(_abiertas(broker), 1, "el defecto dejo piramidar")

    def test_the_default_position_mode_is_no_longer_hedge(self):
        """`hedge` sin tope era el defecto; un grafo nuevo nacia inseguro."""
        self.assertEqual(PaperBroker.options_from_config({})["position_mode"], "single")

    def test_the_default_pyramiding_is_one(self):
        self.assertEqual(PaperBroker.options_from_config({})["pyramiding"], 1)


class PyramidingNLetsYouAskForMoreTests(unittest.TestCase):
    def test_two_entries_fit_under_a_limit_of_two(self):
        broker = _broker(position_mode="single", pyramiding=2)
        _entrar(broker, 1)
        _entrar(broker, 2)

        self.assertEqual(_abiertas(broker), 2)

    def test_the_third_one_is_rejected(self):
        broker = _broker(position_mode="single", pyramiding=2)
        for hora in (1, 2, 3):
            _entrar(broker, hora)

        self.assertEqual(_abiertas(broker), 2, "se paso del tope")

    def test_hedge_is_capped_too(self):
        """Era el modo sin ningun tope: una posicion nueva por vela."""
        broker = _broker(position_mode="hedge", pyramiding=2)
        for hora in (1, 2, 3, 4):
            _entrar(broker, hora)

        self.assertEqual(_abiertas(broker), 2)

    def test_an_opposite_entry_still_reverses_in_single(self):
        """No-regresion: el tope no puede romper la reversa."""
        broker = _broker(position_mode="single", pyramiding=2)
        _entrar(broker, 1, side=OrderSide.BUY)
        _entrar(broker, 2, side=OrderSide.SELL)

        posiciones = broker.get_positions()
        self.assertEqual(len(posiciones), 1)
        self.assertEqual(posiciones[0].side, "SHORT")


class TheConfigIsValidatedTests(unittest.TestCase):
    def test_a_pyramiding_below_one_is_refused(self):
        with self.assertRaises(ValueError):
            PaperBroker.options_from_config({"pyramiding": 0})

    def test_a_non_numeric_pyramiding_is_refused(self):
        with self.assertRaises(ValueError):
            PaperBroker.options_from_config({"pyramiding": "muchas"})

    def test_an_empty_value_keeps_the_default(self):
        """Un campo que el usuario no toco llega vacio, no ausente."""
        self.assertEqual(PaperBroker.options_from_config({"pyramiding": ""})["pyramiding"], 1)


class FuturesNoLongerSpendsMoneyItDoesNotHaveTests(unittest.TestCase):
    """`_spot_cash_covers` se saltaba futuros en su PRIMERA condicion, asi que
    una estrategia en futuros podia abrir sin limite y con la caja en
    negativo."""

    def test_a_futures_entry_beyond_the_balance_is_rejected(self):
        broker = PaperBroker(initial_balance=100.0, commission=0.0,
                             fill_model="next_open", market="futures",
                             position_mode="single", pyramiding=10)
        broker.on_kline = lambda tick: None
        broker.on_candle(SYMBOL, "1h", _vela(0, 100, 101, 99, 100))

        from luarix_exchange.models.orders import OrderRequest, OrderType as CoreType, Side
        broker.place_order(OrderRequest(
            symbol=SYMBOL, side=Side.BUY, quantity=1_000.0,
            order_type=CoreType.MARKET, price=100.0,
        ))
        broker.on_candle(SYMBOL, "1h", _vela(1, 100, 101, 99, 100))

        self.assertEqual(broker.get_positions(), [], "abrio una posicion que no puede pagar")
        self.assertGreaterEqual(broker.get_balance()["USDT"], 0.0)

    def test_a_futures_entry_it_can_afford_still_goes_through(self):
        broker = PaperBroker(initial_balance=10_000.0, commission=0.0,
                             fill_model="next_open", market="futures",
                             position_mode="single")
        broker.on_kline = lambda tick: None
        broker.on_candle(SYMBOL, "1h", _vela(0, 100, 101, 99, 100))
        _entrar(broker, 1)

        self.assertEqual(_abiertas(broker), 1)


if __name__ == "__main__":
    unittest.main()
