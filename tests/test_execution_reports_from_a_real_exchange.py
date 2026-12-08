# -*- coding: utf-8 -*-
"""Un fill de un exchange REAL, traducido a la misma forma que ya consume
todo el sistema.

Por que hace falta: `ExecutionReportFactory` solo sabia construir informes a
partir de una `PaperOrder` -- del simulador. Con una cuenta REAL, el fill
llega como `(OrderAck, list[Fill])` devuelto por `broker.place_order()`, y
el orquestador lo DESCARTABA. La consecuencia no era cosmetica: el unico
consumidor que convierte el plan de un nodo Stop Loss / Take Profit en una
orden de verdad es `position_tracking._handle_entry_fill`, y se alimenta
EXCLUSIVAMENTE de estos informes. Con cuenta real, la estrategia entraba en
posicion y el TP/SL no se colocaba JAMAS.

La traduccion vive aqui, al lado de `build()`/`parse()`, para que un cambio
de forma rompa este test y no se note en produccion con dinero dentro.
"""

import unittest
from datetime import datetime, timezone

from luarix_exchange.brokers.paper import ExecutionReportFactory
from luarix_exchange.models.orders import (
    Fill,
    OrderAck,
    OrderRequest,
    OrderStatus,
    OrderType,
    Side,
)

MOMENTO = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def _peticion(**kwargs) -> OrderRequest:
    base = dict(symbol="BTCUSDT", side=Side.BUY, quantity=1.0, order_type=OrderType.MARKET)
    base.update(kwargs)
    return OrderRequest(**base)


def _ack(**kwargs) -> OrderAck:
    base = dict(exchange_order_id="X-1", client_order_id="lx7-e-1", symbol="BTCUSDT",
                side=Side.BUY, status=OrderStatus.FILLED)
    base.update(kwargs)
    return OrderAck(**base)


def _fill(quantity=1.0, price=100.0, fee=0.001) -> Fill:
    return Fill(symbol="BTCUSDT", side=Side.BUY, quantity=quantity, price=price,
                fee=fee, fee_asset="BTC", client_order_id="lx7-e-1",
                exchange_order_id="X-1", timestamp=MOMENTO)


class InformeDeEntradaTests(unittest.TestCase):
    def test_la_senal_de_entrada_se_reconoce_como_tal(self):
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(), _ack(status=OrderStatus.NEW), [], execution_type="NEW")

        leido = ExecutionReportFactory.parse(informe)

        self.assertTrue(leido.is_new_entry_signal)
        self.assertEqual(leido.client_order_id, "lx7-e-1")
        self.assertEqual(leido.direction, "LONG")

    def test_un_fill_se_reconoce_como_fill(self):
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(), _ack(), [_fill()], execution_type="TRADE")

        leido = ExecutionReportFactory.parse(informe)

        self.assertTrue(leido.is_trade_fill)
        self.assertFalse(leido.is_position_close, "una entrada no cierra nada")
        self.assertEqual(leido.fill_price, 100.0)
        self.assertEqual(leido.quantity, 1.0)
        self.assertEqual(leido.symbol, "BTCUSDT")

    def test_varios_fills_dan_el_precio_medio_ponderado(self):
        """Una MARKET grande se come varios niveles del libro. El precio que
        importa para colocar el TP/SL es el medio REAL, no el del primer
        nivel: con el primero, un stop al 1 % quedaria dentro del ruido."""
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(quantity=3.0), _ack(),
            [_fill(quantity=1.0, price=100.0), _fill(quantity=2.0, price=103.0)],
            execution_type="TRADE")

        leido = ExecutionReportFactory.parse(informe)

        self.assertEqual(leido.quantity, 3.0)
        self.assertAlmostEqual(leido.fill_price, 102.0)

    def test_una_venta_es_un_short(self):
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(side=Side.SELL), _ack(side=Side.SELL),
            [Fill(symbol="BTCUSDT", side=Side.SELL, quantity=1.0, price=100.0,
                  timestamp=MOMENTO)],
            execution_type="TRADE")

        leido = ExecutionReportFactory.parse(informe)

        self.assertEqual(leido.side, "SELL")
        self.assertEqual(leido.direction, "SHORT")

    def test_la_hora_es_la_del_fill_no_la_de_ahora(self):
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(), _ack(), [_fill()], execution_type="TRADE")

        self.assertEqual(ExecutionReportFactory.parse(informe).event_time, MOMENTO)

    def test_una_entrada_suelta_no_pertenece_a_ningun_oco(self):
        """`g` tiene que salir como "sin OCO", o `apply_execution_reports`
        trataria el fill de la entrada como el de una pata de salida."""
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(), _ack(), [_fill()], execution_type="TRADE")

        self.assertIsNone(ExecutionReportFactory.parse(informe).oco_list_id)

    def test_una_orden_rechazada_se_reconoce_como_rechazada(self):
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(), _ack(status=OrderStatus.REJECTED), [], execution_type="REJECTED")

        self.assertTrue(ExecutionReportFactory.parse(informe).is_rejected_entry)

    def test_sin_id_de_exchange_se_usa_el_nuestro(self):
        """Un broker que no devuelve su id no puede dejar el informe sin
        identidad: `apply_execution_reports` la usa como `entry_id`."""
        informe = ExecutionReportFactory.from_exchange_order(
            _peticion(), _ack(exchange_order_id=None), [_fill()], execution_type="TRADE")

        self.assertEqual(ExecutionReportFactory.parse(informe).order_id, "lx7-e-1")


if __name__ == "__main__":
    unittest.main()
