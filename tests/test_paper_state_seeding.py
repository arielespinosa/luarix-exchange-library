# -*- coding: utf-8 -*-
"""Rehidratar un `PaperBroker` con lo que dejo una corrida anterior.

El simulador en vivo vive en la memoria del proceso que lo ejecuta. Cuando ese
proceso se reinicia -- un `deploy ... update`, un crash, un respawn de la
celda -- se reconstruye en blanco: saldo al capital inicial, cero posiciones,
cero ordenes. La corrida, en cambio, sigue viva en la base de datos. A partir
de ahi las dos mitades cuentan cosas distintas:

- una posicion abierta es INVISIBLE para el simulador, asi que un gate
  anti-reentrada no la ve y la estrategia vuelve a entrar;
- sus TP/SL dejan de existir en el libro: la posicion queda SIN PROTECCION;
- el saldo vuelve al capital inicial, y con el todo el PnL de la corrida.

Esta funcion es el unico sitio donde se reconstruye ese estado. La usan los
dos caminos de ejecucion (el motor en proceso del backend y la celda del
orquestador), que hasta ahora tenian cada uno el suyo -- o ninguno.

**Dos formas de dict, a proposito.** `WorkflowRun.open_positions` lo escriben
dos productores distintos y NO coinciden en los nombres:

- el motor en proceso (`operations_snapshot`): `direction`, `fill_price`,
  y ademas `tp_price`/`sl_price`;
- el camino gRPC (`broker_state_to_dicts`): `side`, `entry_price`,
  `mark_price`, con la proteccion aparte en `pending_orders` enlazada por
  `linked_entry_id`.

Leer solo una de las dos deja la otra en silencio con `side=""` y
`entry_price=0`. Se aceptan las dos.
"""

import unittest
from datetime import datetime
from decimal import Decimal

from luarix_exchange.brokers.paper import OrderSide, OrderStatus, OrderType, PaperBroker
from luarix_exchange.brokers.paper_state_seed import seed_paper_state


class SeedBalanceTests(unittest.TestCase):
    def test_the_balance_of_the_previous_run_comes_back(self):
        broker = PaperBroker(initial_balance=10_000.0)

        seed_paper_state(broker, balance=9_412.75)

        self.assertAlmostEqual(broker.get_balance()["USDT"], 9_412.75)

    def test_without_a_balance_the_brokers_own_is_left_alone(self):
        broker = PaperBroker(initial_balance=10_000.0)

        seed_paper_state(broker, open_positions=[], pending_orders=[])

        self.assertAlmostEqual(broker.get_balance()["USDT"], 10_000.0)

    def test_seeding_nothing_returns_an_empty_map_and_touches_nothing(self):
        broker = PaperBroker(initial_balance=10_000.0)

        self.assertEqual(seed_paper_state(broker), {})
        self.assertEqual(broker.get_positions(), [])
        self.assertEqual(broker.state.pending_orders, [])


class SeedOpenPositionsTests(unittest.TestCase):
    def setUp(self):
        self.broker = PaperBroker(initial_balance=10_000.0)

    def test_a_position_written_by_the_in_process_engine_comes_back(self):
        """Forma `operations_snapshot`: `direction` + `fill_price`."""
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 0.5, "fill_price": 51_000.0,
        }])

        posiciones = self.broker.get_positions()
        self.assertEqual(len(posiciones), 1)
        self.assertEqual(posiciones[0].symbol, "BTCUSDT")
        self.assertEqual(posiciones[0].side, "LONG")
        self.assertAlmostEqual(posiciones[0].quantity, 0.5)
        self.assertAlmostEqual(posiciones[0].entry_price, 51_000.0)

    def test_a_position_written_by_the_grpc_path_comes_back_too(self):
        """Forma `broker_state_to_dicts`: `side` + `entry_price`. Leer solo la
        otra forma la sembraba con precio de entrada 0 y lado vacio."""
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "ETHUSDT", "side": "LONG",
            "quantity": 2.0, "entry_price": 1_580.0,
        }])

        posiciones = self.broker.get_positions()
        self.assertEqual(len(posiciones), 1)
        self.assertEqual(posiciones[0].side, "LONG")
        self.assertAlmostEqual(posiciones[0].entry_price, 1_580.0)

    def test_a_short_stays_a_short(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "9", "symbol": "BTCUSDT", "direction": "SHORT",
            "quantity": 1.0, "fill_price": 50_000.0,
        }])

        self.assertEqual(self.broker.get_positions()[0].side, "SHORT")

    def test_the_entry_keeps_its_original_id_so_the_backend_can_find_its_trade(self):
        """El backend identifica la operacion por el id de la entrada. Si la
        siembra lo pierde, la salida no sabria que `Trade` cerrar."""
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "42", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0,
        }])

        sembrada = self.broker.state.filled_orders[0]
        self.assertEqual(sembrada.client_order_id, "42")

    def test_a_position_with_no_quantity_is_ignored(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "1", "symbol": "BTCUSDT", "direction": "LONG", "quantity": 0, "fill_price": 100.0,
        }])

        self.assertEqual(self.broker.get_positions(), [])


class SeedProtectionTests(unittest.TestCase):
    """Lo mas importante de todo: una posicion que vuelve SIN su TP/SL queda
    desprotegida, y eso es peor que no haberla recuperado."""

    def setUp(self):
        self.broker = PaperBroker(initial_balance=10_000.0)

    def test_the_tp_sl_of_an_in_process_position_come_back_as_a_live_oco(self):
        mapa = seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
        }])

        self.assertEqual(len(self.broker.state.oco_orders), 1)
        oco = self.broker.state.oco_orders[0]
        self.assertTrue(oco.active)
        self.assertAlmostEqual(float(oco.tp_order.price), 110.0)
        self.assertAlmostEqual(float(oco.sl_order.stop_price), 95.0)
        self.assertEqual(mapa, {str(oco.list_id): "7"}, "sin este mapeo la salida no sabe que posicion cierra")

    def test_both_legs_are_live_in_the_order_book(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
        }])

        vivas = [o for o in self.broker.state.pending_orders if o.status == OrderStatus.NEW]
        self.assertEqual(len(vivas), 2)
        self.assertTrue(all(o.is_oco_leg for o in vivas))

    def test_the_rebuilt_oco_knows_which_entry_it_protects(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
        }])

        entrada = self.broker.state.filled_orders[0]
        self.assertEqual(self.broker.state.oco_orders[0].entry_order_id, entrada.order_id)

    def test_a_position_with_only_a_stop_still_gets_its_stop_back(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "sl_price": 95.0,
        }])

        vivas = self.broker.state.pending_orders
        self.assertEqual(len(vivas), 1)
        self.assertAlmostEqual(float(vivas[0].stop_price), 95.0)
        self.assertEqual(self.broker.state.oco_orders, [], "una sola pata no es un OCO")

    def test_a_short_position_is_protected_by_buy_legs(self):
        """Proteger un SHORT con ordenes de venta lo duplicaria en vez de
        cerrarlo."""
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "SHORT",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 90.0, "sl_price": 105.0,
        }])

        self.assertTrue(all(o.side == OrderSide.BUY for o in self.broker.state.pending_orders))


class SeedPendingOrdersTests(unittest.TestCase):
    def setUp(self):
        self.broker = PaperBroker(initial_balance=10_000.0)

    def test_a_standalone_pending_order_is_live_again(self):
        seed_paper_state(self.broker, pending_orders=[{
            "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT",
            "quantity": 1.0, "price": 90.0, "status": "NEW",
        }])

        self.assertEqual(len(self.broker.state.pending_orders), 1)
        orden = self.broker.state.pending_orders[0]
        self.assertEqual(orden.status, OrderStatus.NEW)
        self.assertEqual(orden.type, OrderType.LIMIT)
        self.assertFalse(orden.is_oco_leg)

    def test_a_tp_sl_pair_linked_to_one_entry_rebuilds_an_oco(self):
        """Forma gRPC: la proteccion viaja en `pending_orders` emparejada por
        `linked_entry_id`."""
        mapa = seed_paper_state(self.broker, pending_orders=[
            {"symbol": "BTCUSDT", "side": "SELL", "type": "LIMIT", "quantity": 1.0,
             "price": 110.0, "status": "NEW", "linked_entry_id": "7"},
            {"symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS_LIMIT", "quantity": 1.0,
             "stop_price": 95.0, "status": "NEW", "linked_entry_id": "7"},
        ])

        self.assertEqual(len(self.broker.state.oco_orders), 1)
        self.assertEqual(mapa, {str(self.broker.state.oco_orders[0].list_id): "7"})

    def test_an_unpaired_linked_order_is_seeded_standalone_rather_than_dropped(self):
        """Si solo sobrevivio una pata, perderla seria dejar la posicion
        desprotegida del todo."""
        mapa = seed_paper_state(self.broker, pending_orders=[
            {"symbol": "BTCUSDT", "side": "SELL", "type": "LIMIT", "quantity": 1.0,
             "price": 110.0, "status": "NEW", "linked_entry_id": "7"},
        ])

        self.assertEqual(len(self.broker.state.pending_orders), 1)
        self.assertEqual(self.broker.state.oco_orders, [])
        self.assertEqual(mapa, {})

    def test_protection_is_not_rebuilt_twice_for_the_same_entry(self):
        """Un dict con tp/sl Y una pareja enlazada al mismo `entry_id` no
        puede acabar en dos OCO sobre la misma posicion -- se cerraria dos
        veces."""
        seed_paper_state(
            self.broker,
            open_positions=[{
                "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
                "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
            }],
            pending_orders=[
                {"symbol": "BTCUSDT", "side": "SELL", "type": "LIMIT", "quantity": 1.0,
                 "price": 110.0, "status": "NEW", "linked_entry_id": "7"},
                {"symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS_LIMIT", "quantity": 1.0,
                 "stop_price": 95.0, "status": "NEW", "linked_entry_id": "7"},
            ],
        )

        self.assertEqual(len(self.broker.state.oco_orders), 1)


class SeededOrdersKeepTheirCandleValidityTests(unittest.TestCase):
    """`candles_left` tiene que viajar en el snapshot y volver al sembrar.

    Una orden "valida para la vela siguiente" (`valid_candles`) lleva su
    cuenta atras en `metadata["candles_left"]`. En vivo cada vela es una
    corrida nueva del orquestador: la orden se guarda en el snapshot al
    acabar la pasada y se vuelve a sembrar al empezar la siguiente. Si la
    siembra no restaura esa cuenta, `_expire_orders_out_of_candles` -- que
    SALTA las ordenes sin la clave -- no la caduca jamas: la orden se vuelve
    INMORTAL, y una entrada que debia valer una vela sigue viva semanas
    despues, lista para llenar contra un precio que ya no tiene nada que ver
    con la senal que la coloco."""

    def setUp(self):
        self.broker = PaperBroker(initial_balance=10_000.0, commission=0.0)
        self.broker.on_kline = lambda tick: None

    def _vela(self, hour, close=100.0):
        import pandas as pd
        return pd.Series({"date": datetime(2026, 1, 1, hour), "open": close,
                          "high": close + 1, "low": close - 1, "close": close,
                          "volume": 1.0})

    def test_a_seeded_order_keeps_its_candles_left(self):
        seed_paper_state(self.broker, pending_orders=[{
            "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT",
            "quantity": 1.0, "price": 1.0, "status": "NEW", "candles_left": 2,
        }])

        orden = self.broker.state.pending_orders[0]
        self.assertEqual(orden.metadata.get("candles_left"), 2)

    def test_a_seeded_order_still_expires(self):
        """La consecuencia de verdad: que la cuenta atras siga corriendo."""
        seed_paper_state(self.broker, pending_orders=[{
            "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT",
            "quantity": 1.0, "price": 1.0, "status": "NEW", "candles_left": 1,
        }])

        self.broker.on_candle("BTCUSDT", "1h", self._vela(1))

        self.assertEqual(self.broker.state.pending_orders, [],
                         "la orden sembrada se volvio inmortal")

    def test_an_order_without_candle_validity_is_not_given_one(self):
        """Una orden sin `valid_candles` no caduca nunca, por diseno. Sembrarla
        no puede inventarle una caducidad."""
        seed_paper_state(self.broker, pending_orders=[{
            "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT",
            "quantity": 1.0, "price": 1.0, "status": "NEW",
        }])

        orden = self.broker.state.pending_orders[0]
        self.assertNotIn("candles_left", orden.metadata)


class SeededStateWorksWithTheSimulatorTests(unittest.TestCase):
    """La prueba que de verdad importa: lo sembrado tiene que COMPORTARSE,
    no solo estar."""

    def setUp(self):
        self.broker = PaperBroker(initial_balance=10_000.0)
        self.reports = []
        self.broker.on_execution_report = self.reports.append
        self.broker.on_kline = lambda tick: None

    @staticmethod
    def _candle(low, high):
        import pandas as pd
        return pd.Series({"date": pd.Timestamp("2026-12-04 12:00"), "open": low,
                          "high": high, "low": low, "close": high, "volume": 1.0})

    def test_a_seeded_take_profit_actually_fills_on_a_later_candle(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
        }])

        self.broker.on_candle("BTCUSDT", "1m", self._candle(low=108.0, high=112.0))

        self.assertTrue(self.reports, "el TP sembrado no llego a llenar: la posicion estaba desprotegida")
        self.assertFalse(self.broker.state.oco_orders[0].active, "la pata hermana deberia haberse cancelado")

    def test_the_seeded_datetimes_are_naive_like_the_rest_of_the_simulator(self):
        """Sembrar con datetimes aware reventaba al comparar contra un OCO
        colocado normalmente (`can't compare offset-naive and offset-aware`)."""
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
        }])

        self.assertIsNone(self.broker.state.oco_orders[0].created_at.tzinfo)
        self.assertIsNone(self.broker.state.filled_orders[0].transact_time.tzinfo)

    def test_seeded_ids_do_not_collide_with_ids_handed_out_afterwards(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "7", "symbol": "BTCUSDT", "direction": "LONG",
            "quantity": 1.0, "fill_price": 100.0, "tp_price": 110.0, "sl_price": 95.0,
        }])

        usados = {o.order_id for o in self.broker.state.filled_orders + self.broker.state.pending_orders}
        self.assertNotIn(self.broker.state.generate_order_id(), usados)


if __name__ == "__main__":
    unittest.main()


class SeededEntriesKeepTheirOwnFillTimeTests(unittest.TestCase):
    """El orden de las entradas importa: `pair_entries_with_ocos` reparte las
    OCO sin enlace entre las entradas POR ORDEN de fill. Si todo lo sembrado
    comparte la hora del reinicio, ese orden se vuelve arbitrario."""

    def setUp(self):
        self.broker = PaperBroker(initial_balance=10_000.0)

    def test_the_recorded_fill_time_is_used_when_the_snapshot_has_it(self):
        seed_paper_state(self.broker, open_positions=[{
            "entry_id": "1", "symbol": "BTCUSDT", "direction": "LONG", "quantity": 1.0,
            "fill_price": 100.0, "fill_time": "2026-12-04T10:00:00+00:00",
        }])

        entrada = self.broker.state.filled_orders[0]
        self.assertEqual(entrada.transact_time.hour, 10)

    def test_two_seeded_positions_keep_their_relative_order(self):
        from luarix_exchange.brokers.paper import pair_entries_with_ocos

        seed_paper_state(self.broker, open_positions=[
            {"entry_id": "segunda", "symbol": "BTCUSDT", "direction": "LONG", "quantity": 1.0,
             "fill_price": 100.0, "fill_time": "2026-12-04T11:00:00+00:00"},
            {"entry_id": "primera", "symbol": "BTCUSDT", "direction": "LONG", "quantity": 1.0,
             "fill_price": 100.0, "fill_time": "2026-12-04T10:00:00+00:00"},
        ])

        orden = [e.client_order_id for e, _ in pair_entries_with_ocos(self.broker.state)]
        self.assertEqual(orden, ["primera", "segunda"])

    def test_an_unparsable_or_missing_fill_time_falls_back_to_the_seeding_moment(self):
        seed_paper_state(self.broker, open_positions=[
            {"entry_id": "1", "symbol": "BTCUSDT", "direction": "LONG", "quantity": 1.0,
             "fill_price": 100.0, "fill_time": "no es una fecha"},
            {"entry_id": "2", "symbol": "BTCUSDT", "direction": "LONG", "quantity": 1.0,
             "fill_price": 100.0},
        ])

        for entrada in self.broker.state.filled_orders:
            self.assertIsNotNone(entrada.transact_time)
