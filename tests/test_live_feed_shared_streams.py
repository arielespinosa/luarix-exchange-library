# -*- coding: utf-8 -*-
"""Dos cuentas sobre el MISMO par comparten un socket sin pisarse.

Con un `ThreadedWebsocketManager` por proceso (ver
`test_live_feed_shared_across_accounts`), el nombre de socket que devuelve
`start_kline_socket` depende solo del stream: dos cuentas suscritas a
`BTCUSDT/1m` reciben las dos `btcusdt@kline_1m`. Eso trae dos problemas que
no existian con un manager por cuenta, y los dos se vieron en vivo el
2026-12-04:

1. **Una desuscripcion mataba el feed de la otra cuenta.** `stop_socket` con
   ese nombre cierra EL stream, no "mi parte": la otra estrategia dejaba de
   recibir velas y el cortacircuitos la detenia a los 5 minutos con
   "no new BTCUSDT 1m candle arrived from the exchange in 5 min".
2. **Y cerrarlo dos veces reventaba** el hilo del listener con
   `KeyError: 'btcusdt@kline_1m'`.

Ademas, un socket por stream con UN solo callback significaria que la
segunda cuenta en suscribirse no recibe nada (o pisa a la primera). El
stream es compartido; los interesados, varios. Hace falta reparto.

En produccion esto es el caso NORMAL, no el raro: dos usuarios con
estrategias sobre BTCUSDT 1m.
"""

import unittest
from unittest.mock import patch

from luarix_exchange.brokers.market_data import live_feed


class _FakeTWM:
    arrancados = 0

    def __init__(self, api_key=None, api_secret=None, testnet=False):
        self.sockets = []
        self.arrancados_kline = 0
        self.callbacks = {}

    def start(self):
        if _FakeTWM.arrancados > 0:
            raise RuntimeError("This event loop is already running")
        _FakeTWM.arrancados += 1

    def start_kline_socket(self, callback, symbol, interval):
        # Igual que python-binance: el nombre sale del stream, no de quien
        # se suscribe.
        nombre = f"{symbol.lower()}@kline_{interval}"
        self.arrancados_kline += 1
        self.sockets.append(nombre)
        self.callbacks[nombre] = callback
        return nombre

    def stop_socket(self, nombre):
        # Tambien como python-binance: cerrar uno que ya no esta revienta.
        if nombre not in self.sockets:
            raise KeyError(nombre)
        self.sockets.remove(nombre)

    def stop(self):
        _FakeTWM.arrancados = max(0, _FakeTWM.arrancados - 1)


def _vela(symbol="BTCUSDT", interval="1m"):
    return {
        "e": "kline", "s": symbol,
        "k": {"t": 1_700_000_000_000, "T": 1_700_000_059_999, "s": symbol, "i": interval,
              "o": "100", "h": "101", "l": "99", "c": "100.5", "v": "1", "x": True},
    }


class SharedStreamTests(unittest.TestCase):
    def setUp(self):
        _FakeTWM.arrancados = 0
        live_feed.reset_shared_socket_manager()
        self.addCleanup(live_feed.reset_shared_socket_manager)

    def _feed(self, api_key="k"):
        return live_feed.WebSocketMarketDataFeed(api_key=api_key, api_secret="s")

    def test_two_accounts_on_the_same_stream_open_only_one_socket(self):
        self._feed("A").subscribe("BTCUSDT", "1m", lambda c: None)
        self._feed("B").subscribe("BTCUSDT", "1m", lambda c: None)

        self.assertEqual(live_feed._shared_socket_manager().arrancados_kline, 1)

    def test_a_candle_reaches_every_account_subscribed_to_that_stream(self):
        """Lo que de verdad importa: si solo llega a una, la estrategia de la
        otra se queda sin velas aunque figure como suscrita."""
        recibidas_a, recibidas_b = [], []
        self._feed("A").subscribe("BTCUSDT", "1m", recibidas_a.append)
        self._feed("B").subscribe("BTCUSDT", "1m", recibidas_b.append)

        manager = live_feed._shared_socket_manager()
        manager.callbacks["btcusdt@kline_1m"](_vela())

        self.assertEqual(len(recibidas_a), 1)
        self.assertEqual(len(recibidas_b), 1)

    def test_one_account_leaving_does_not_cut_the_others_candles(self):
        recibidas_b = []
        primera = self._feed("A")
        segunda = self._feed("B")
        primera.subscribe("BTCUSDT", "1m", lambda c: None)
        segunda.subscribe("BTCUSDT", "1m", recibidas_b.append)

        primera.unsubscribe("BTCUSDT", "1m")

        manager = live_feed._shared_socket_manager()
        self.assertIn("btcusdt@kline_1m", manager.sockets, "el stream seguia interesando a la otra cuenta")
        manager.callbacks["btcusdt@kline_1m"](_vela())
        self.assertEqual(len(recibidas_b), 1)

    def test_the_socket_closes_when_the_last_account_leaves(self):
        """Lo contrario tambien importa: un stream que ya no interesa a nadie
        no puede quedarse abierto para siempre."""
        primera = self._feed("A")
        segunda = self._feed("B")
        primera.subscribe("BTCUSDT", "1m", lambda c: None)
        segunda.subscribe("BTCUSDT", "1m", lambda c: None)

        primera.unsubscribe("BTCUSDT", "1m")
        segunda.unsubscribe("BTCUSDT", "1m")

        self.assertEqual(live_feed._shared_socket_manager().sockets, [])

    def test_stop_closes_only_the_streams_nobody_else_wants(self):
        primera = self._feed("A")
        segunda = self._feed("B")
        primera.subscribe("BTCUSDT", "1m", lambda c: None)
        primera.subscribe("ETHUSDT", "1m", lambda c: None)
        segunda.subscribe("BTCUSDT", "1m", lambda c: None)

        primera.stop()

        self.assertEqual(live_feed._shared_socket_manager().sockets, ["btcusdt@kline_1m"])

    def test_closing_a_stream_the_manager_already_dropped_is_not_fatal(self):
        """`KeyError: 'btcusdt@kline_1m'` mataba el hilo del listener y con el
        TODAS las suscripciones del proceso."""
        feed = self._feed("A")
        feed.subscribe("BTCUSDT", "1m", lambda c: None)
        live_feed._shared_socket_manager().sockets.clear()  # python-binance ya lo solto

        feed.unsubscribe("BTCUSDT", "1m")  # antes: KeyError

    def test_different_streams_still_get_their_own_socket(self):
        feed = self._feed("A")
        feed.subscribe("BTCUSDT", "1m", lambda c: None)
        feed.subscribe("BTCUSDT", "5m", lambda c: None)

        self.assertEqual(live_feed._shared_socket_manager().arrancados_kline, 2)

    def test_the_same_feed_subscribing_twice_is_still_a_no_op(self):
        feed = self._feed("A")
        feed.subscribe("BTCUSDT", "1m", lambda c: None)
        feed.subscribe("BTCUSDT", "1m", lambda c: None)

        self.assertEqual(live_feed._shared_socket_manager().arrancados_kline, 1)

    def test_a_handler_that_blows_up_does_not_rob_the_others_of_the_candle(self):
        """Un grafo roto de una cuenta no puede dejar sin velas al resto."""
        recibidas = []

        def _explota(candle):
            raise RuntimeError("grafo roto")

        self._feed("A").subscribe("BTCUSDT", "1m", _explota)
        self._feed("B").subscribe("BTCUSDT", "1m", recibidas.append)

        live_feed._shared_socket_manager().callbacks["btcusdt@kline_1m"](_vela())

        self.assertEqual(len(recibidas), 1)


SharedStreamTests = patch.object(live_feed, "ThreadedWebsocketManager", _FakeTWM)(SharedStreamTests)


if __name__ == "__main__":
    unittest.main()
