# -*- coding: utf-8 -*-
"""P1-4: deslizamiento y comisión fija en el simulador.

Hasta ahora el `PaperBroker` no modelaba NINGÚN deslizamiento -- cero
ocurrencias en todo el módulo-- y la comisión era solo un porcentaje sobre el
nocional. Las dos cosas hacen que todo backtest y todo paper salgan
optimistas por construcción: en el mercado real una orden a mercado se paga
peor que el precio que viste, y casi todos los exchanges cobran además un
mínimo por operación.

Los dos parámetros tienen defecto **0**, que es exactamente el comportamiento
de siempre: las 15 plantillas y sus resultados de referencia no se mueven.

Dos decisiones que estos tests fijan:

1. **El deslizamiento se aplica en la EJECUCIÓN, no al resolver el precio.**
   `_fill` resuelve el precio de las órdenes que activa la vela, pero
   `_resolve_single_position` (la reversión) y `_apply_position_exit` llaman a
   `_execute` por su cuenta con un precio ya resuelto. Ponerlo solo en `_fill`
   dejaría las SALIDAS sin deslizamiento, que es justo donde más duele.

2. **Solo deslizan las órdenes a mercado y las de stop**, como en TradingView:
   una LIMIT se llena a su precio o mejor, nunca peor. Y se mira el tipo
   PEDIDO, no el interno: con `fill_model="signal_close"` (el defecto)
   `place_order` convierte una MARKET en LIMIT interna, así que mirar
   `order.type` dejaría sin deslizamiento el caso más común de todos.
"""

import unittest

import pandas as pd

from luarix_exchange.brokers.paper import ExecutionReportFactory, PaperBroker
from luarix_exchange.models.orders import OrderRequest, OrderType, Side

SYMBOL = "BTCUSDT"


def _candle(hour: int, o: float, h: float, l: float, c: float) -> pd.Series:
    return pd.Series({"date": pd.Timestamp("2026-01-01") + pd.Timedelta(hours=hour),
                      "open": o, "high": h, "low": l, "close": c, "volume": 1.0})


def _broker(balance: float = 100_000, **options) -> tuple[PaperBroker, list[dict]]:
    reports: list[dict] = []
    options.setdefault("commission", 0.0)
    broker = PaperBroker(initial_balance=balance, on_execution_report=reports.append, **options)
    broker.on_kline = lambda tick: None
    return broker, reports


def _order(broker: PaperBroker, side: Side, quantity: float, **extra) -> None:
    extra.setdefault("order_type", OrderType.MARKET)
    broker.place_order(OrderRequest(symbol=SYMBOL, side=side, quantity=quantity, **extra))


def _fills(reports: list[dict]):
    return [ExecutionReportFactory.parse(r) for r in reports if r["x"] == "TRADE"]


def _prices(reports: list[dict]) -> list[float]:
    return [f.fill_price for f in _fills(reports)]


class TheOptionsTests(unittest.TestCase):
    def test_the_defaults_leave_the_simulator_exactly_as_it_was(self):
        options = PaperBroker.options_from_config({})
        self.assertEqual(options["slippage"], 0.0)
        self.assertEqual(options["commission_fixed"], 0.0)
        broker = PaperBroker()
        self.assertEqual((broker.slippage, broker.commission_fixed), (0.0, 0.0))

    def test_the_slippage_is_configured_in_percent(self):
        """Mismo criterio que `commission_pct`: el usuario escribe 0,05 y
        quiere decir 0,05 %, no un 5 %."""
        self.assertAlmostEqual(PaperBroker.options_from_config({"slippage_pct": 0.05})["slippage"], 0.0005)

    def test_the_fixed_fee_is_configured_in_quote_currency(self):
        self.assertEqual(PaperBroker.options_from_config({"commission_fixed": 1.5})["commission_fixed"], 1.5)

    def test_an_empty_value_falls_back_to_the_default(self):
        options = PaperBroker.options_from_config({"slippage_pct": "", "commission_fixed": None})
        self.assertEqual((options["slippage"], options["commission_fixed"]), (0.0, 0.0))

    def test_a_negative_or_unparseable_value_is_rejected(self):
        for config in ({"slippage_pct": -1}, {"slippage_pct": "mucho"},
                       {"commission_fixed": -0.5}, {"commission_fixed": "gratis"}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                PaperBroker.options_from_config(config)


class SlippageAlwaysGoesAgainstYouTests(unittest.TestCase):
    def test_a_market_buy_pays_more_than_the_candle_open(self):
        broker, reports = _broker(fill_model="next_open", slippage=0.01)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 110, 120, 105, 115))

        self.assertEqual(_prices(reports), [111.1])

    def test_a_market_sell_gets_less_than_the_candle_open(self):
        broker, reports = _broker(fill_model="next_open", slippage=0.01)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.SELL, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 110, 120, 105, 115))

        self.assertEqual(_prices(reports), [108.9])

    def test_the_default_fill_model_slips_too(self):
        """La regresión que importa: con `signal_close` una MARKET se
        convierte en LIMIT interna dentro de `place_order`. Si el
        deslizamiento mirara `order.type` en vez del tipo pedido, el caso
        más común de todos -- una orden a mercado con el fill model por
        defecto-- no deslizaría nunca."""
        broker, reports = _broker(position_mode="hedge", slippage=0.01)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.SELL, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 110, 120, 105, 115))

        self.assertEqual(_prices(reports), [99.0])  # cierre de la señal 100, menos el 1 %

    def test_a_limit_order_fills_at_its_own_price(self):
        """Una LIMIT se llena a su precio o mejor. Deslizarla sería cobrar
        dos veces el mismo pesimismo."""
        broker, reports = _broker(position_mode="hedge", slippage=0.01)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 1, order_type=OrderType.LIMIT, price=98.0)
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 97, 100))

        self.assertEqual(_prices(reports), [98.0])

    def test_closing_a_position_slips_as_well(self):
        """`_resolve_single_position` cierra llamando a `_execute` DIRECTAMENTE,
        sin pasar por `_fill`: si el deslizamiento viviera en `_fill`, la
        salida saldría gratis."""
        broker, reports = _broker(position_mode="single", fill_model="next_open", slippage=0.01)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 2)
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))
        _order(broker, Side.SELL, 2)
        broker.on_candle(SYMBOL, "1h", _candle(2, 120, 121, 119, 120))

        entrada, *salidas = _prices(reports)
        self.assertEqual(entrada, 101.0)                      # compra a 100 + 1 %
        self.assertTrue(salidas, "la reversión no produjo ningún fill de salida")
        for precio in salidas:
            self.assertEqual(precio, 118.8)                   # vende a 120 - 1 %

    def test_without_slippage_nothing_moves(self):
        broker, reports = _broker(fill_model="next_open")
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 110, 120, 105, 115))

        self.assertEqual(_prices(reports), [110.0])


class TheFixedCommissionTests(unittest.TestCase):
    def test_it_is_charged_on_every_fill_on_top_of_the_percentage(self):
        broker, reports = _broker(fill_model="next_open", commission=0.001, commission_fixed=5.0)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))

        (fill,) = _fills(reports)
        # 1 x 100 x 0,1 % = 0,1 de porcentaje, mas 5 fijos.
        self.assertAlmostEqual(fill.commission_paid, 5.1, places=6)

    def test_it_leaves_the_balance_short_by_the_same_amount(self):
        sin_fija, _ = _broker(fill_model="next_open")
        con_fija, _ = _broker(fill_model="next_open", commission_fixed=5.0)
        for broker in (sin_fija, con_fija):
            broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
            _order(broker, Side.BUY, 1)
            broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))

        self.assertAlmostEqual(sin_fija._balance - con_fija._balance, 5.0, places=6)

    def test_zero_is_the_default_and_changes_nothing(self):
        broker, reports = _broker(fill_model="next_open", commission=0.001)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))

        (fill,) = _fills(reports)
        self.assertAlmostEqual(fill.commission_paid, 0.1, places=6)


class TheCashCheckKnowsAboutBothTests(unittest.TestCase):
    """`_spot_cash_covers` corre ANTES de `_execute` y con el precio limpio.
    Si no mirara el deslizamiento ni la comisión fija, una orden al borde del
    saldo pasaría el control y dejaría la caja en negativo."""

    def _buy_with(self, balance: float, **options):
        broker, reports = _broker(balance=balance, fill_model="next_open", **options)
        broker.on_candle(SYMBOL, "1h", _candle(0, 100, 101, 99, 100))
        _order(broker, Side.BUY, 1)
        broker.on_candle(SYMBOL, "1h", _candle(1, 100, 101, 99, 100))
        return broker, reports

    def test_a_buy_that_only_fits_without_slippage_is_rejected(self):
        justo, reports_justo = self._buy_with(100.0)
        self.assertEqual(_prices(reports_justo), [100.0])

        apretado, reports_apretado = self._buy_with(100.0, slippage=0.01)
        self.assertEqual(_fills(reports_apretado), [])
        self.assertAlmostEqual(apretado._balance, 100.0, places=6)

    def test_a_buy_that_only_fits_without_the_fixed_fee_is_rejected(self):
        apretado, reports = self._buy_with(100.0, commission_fixed=1.0)
        self.assertEqual(_fills(reports), [])
        self.assertAlmostEqual(apretado._balance, 100.0, places=6)


if __name__ == "__main__":
    unittest.main()
