# -*- coding: utf-8 -*-
"""Emparejar entradas y OCO no puede reventar por mezclar naive y aware.

`pair_entries_with_ocos` ordena por fecha. En el backtest y en la celda del
orquestador todas las fechas son naive (`datetime.utcnow()`); en el camino en
vivo del backend salen de la VELA, que llega con zona horaria. Basta que un
estado mezcle las dos -- por ejemplo una posicion rehidratada de la corrida
anterior junto a otra abierta con una vela de ahora -- para que el orden
lance

    TypeError: can't compare offset-naive and offset-aware datetimes

y, al correr dentro de `sync_operations_snapshot`, el cortacircuitos detenga
la estrategia. Visto en vivo el 2026-12-04, justo despues de rehidratar.

Que la fecha venga con zona o sin ella es un detalle de quien la escribio, no
una diferencia real de instante: una naive se trata como UTC.
"""

import unittest
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from luarix_exchange.brokers.paper import (
    EngineState,
    OrderSide,
    OrderStatus,
    OrderType,
    PaperOCO,
    PaperOrder,
    pair_entries_with_ocos,
)

NAIVE = datetime(2026, 12, 4, 16, 0)
AWARE = datetime(2026, 12, 4, 16, 5, tzinfo=dt_timezone.utc)


def _entrada(order_id: int, cuando: datetime, symbol="BTCUSDT") -> PaperOrder:
    return PaperOrder(
        symbol=symbol, side=OrderSide.BUY, type=OrderType.MARKET, quantity=Decimal("1"),
        status=OrderStatus.FILLED, executed_qty=Decimal("1"), fill_price=Decimal("100"),
        order_id=order_id, transact_time=cuando,
    )


def _oco(list_id: int, cuando: datetime, entry_order_id=None, symbol="BTCUSDT") -> PaperOCO:
    pata = PaperOrder(symbol=symbol, side=OrderSide.SELL, type=OrderType.LIMIT,
                      quantity=Decimal("1"), price=Decimal("110"), is_oco_leg=True)
    return PaperOCO(list_id=list_id, symbol=symbol, tp_order=pata, sl_order=pata,
                    created_at=cuando, entry_order_id=entry_order_id)


class MixedDatetimesTests(unittest.TestCase):
    def test_entries_with_and_without_a_timezone_can_be_ordered_together(self):
        state = EngineState()
        state.filled_orders = [_entrada(2, AWARE), _entrada(1, NAIVE)]

        parejas = pair_entries_with_ocos(state)  # antes: TypeError

        self.assertEqual([entrada.order_id for entrada, _ in parejas], [1, 2],
                         "una naive se compara como UTC, asi que la de las 16:00 va primero")

    def test_ocos_with_and_without_a_timezone_can_be_ordered_together(self):
        state = EngineState()
        state.filled_orders = [_entrada(1, NAIVE), _entrada(2, AWARE)]
        state.oco_orders = [_oco(20, AWARE), _oco(10, NAIVE)]

        parejas = pair_entries_with_ocos(state)

        self.assertEqual([oco.list_id for _, oco in parejas], [10, 20])

    def test_an_entry_with_no_time_at_all_still_sorts_first(self):
        """No-regresion del fallback `datetime.min`, que tambien era naive."""
        state = EngineState()
        sin_fecha = _entrada(1, None)
        sin_fecha.working_time = None
        state.filled_orders = [_entrada(2, AWARE), sin_fecha]

        parejas = pair_entries_with_ocos(state)

        self.assertEqual([entrada.order_id for entrada, _ in parejas], [1, 2])

    def test_a_rehydrated_position_pairs_with_an_oco_created_by_a_live_candle(self):
        """El caso real: posicion sembrada (naive) + su OCO colocada despues
        con una vela en vivo (aware)."""
        state = EngineState()
        state.filled_orders = [_entrada(1, NAIVE)]
        state.oco_orders = [_oco(10, AWARE, entry_order_id=1)]

        parejas = pair_entries_with_ocos(state)

        self.assertEqual(len(parejas), 1)
        self.assertIsNotNone(parejas[0][1], "la posicion rehidratada se quedo sin su proteccion")

    def test_ordering_is_by_instant_not_by_whether_it_carries_a_timezone(self):
        """Una naive posterior a una aware tiene que ir despues, no antes."""
        state = EngineState()
        state.filled_orders = [
            _entrada(2, AWARE.replace(tzinfo=None) + timedelta(minutes=10)),
            _entrada(1, AWARE),
        ]

        parejas = pair_entries_with_ocos(state)

        self.assertEqual([entrada.order_id for entrada, _ in parejas], [1, 2])


if __name__ == "__main__":
    unittest.main()
