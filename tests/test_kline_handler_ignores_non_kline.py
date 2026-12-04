# -*- coding: utf-8 -*-
"""B-6: un mensaje que NO es de vela mataba el feed de Binance para siempre.

`_kline_handler.handle` le pasaba CUALQUIER mensaje a `Candle.from_binance`,
que hace `msg["k"]` a pelo. Cuando python-binance entrega un aviso de error
(`{"e": "error", "m": ...}` -- visto en producción tras una conexión
inestable, con `BinanceWebsocketQueueOverflow`), salta `KeyError: 'k'`, la
tarea del listener termina ("Task exception was never retrieved") y ese
socket **no vuelve a entregar velas nunca más**.

A los 5 minutos el cortacircuitos para la estrategia ("no new BTCUSDT 1m
candle arrived from the exchange in 5 min"), que es lo correcto, pero el feed
no se recupera solo: hay que reiniciar el worker. Con dinero real eso es una
estrategia que se apaga sola a mitad de una operación.

Arreglo (propuesto en `docs/plans/bugs.md` y aplicado aquí): ignorar y
registrar lo que no sea una vela, para que python-binance siga vivo y
reconecte por su cuenta.
"""

import unittest

from luarix_exchange.brokers.market_data.live_feed import _kline_handler


def _kline_msg(closed: bool = True) -> dict:
    return {
        "e": "kline", "E": 1700000000000, "s": "BTCUSDT",
        "k": {
            "s": "BTCUSDT", "i": "1m", "t": 1700000000000, "T": 1700000059999,
            "o": "100.0", "h": "101.0", "l": "99.0", "c": "100.5", "v": "12.0",
            "x": closed,
        },
    }


class KlineHandlerIgnoresNonKlineTests(unittest.TestCase):
    def setUp(self):
        self.recibidas = []
        self.handle = _kline_handler("BTCUSDT", "1m", self.recibidas.append)

    def test_a_closed_candle_still_gets_through(self):
        self.handle(_kline_msg(closed=True))

        self.assertEqual(len(self.recibidas), 1)
        self.assertEqual(self.recibidas[0].symbol, "BTCUSDT")

    def test_the_still_forming_candle_is_still_ignored(self):
        self.handle(_kline_msg(closed=False))

        self.assertEqual(self.recibidas, [])

    def test_an_error_message_does_not_raise(self):
        """El caso real: esto levantaba `KeyError: 'k'` y mataba el socket."""
        self.handle({"e": "error", "m": "Queue overflow. Message not filled"})

        self.assertEqual(self.recibidas, [])

    def test_a_message_without_the_event_key_does_not_raise(self):
        self.handle({"foo": "bar"})

        self.assertEqual(self.recibidas, [])

    def test_a_non_dict_payload_does_not_raise(self):
        self.handle(None)

        self.assertEqual(self.recibidas, [])

    def test_a_malformed_kline_does_not_kill_the_socket(self):
        """Aunque diga `e: kline`, si viene incompleto es preferible perder
        ESA vela a perder el feed entero: el cortacircuitos ya avisa si dejan
        de llegar velas, pero de un socket muerto no se vuelve."""
        self.handle({"e": "kline", "k": {"s": "BTCUSDT"}})

        self.assertEqual(self.recibidas, [])


if __name__ == "__main__":
    unittest.main()
