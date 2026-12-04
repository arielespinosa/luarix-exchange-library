# -*- coding: utf-8 -*-
"""Varias cuentas de broker en el mismo proceso comparten UN solo
`ThreadedWebsocketManager`.

El bug (visto en vivo el 2026-12-04, con 7 cuentas Binance y estrategias
desplegadas): `LiveFeedManager._feed_for_account` crea un
`WebSocketMarketDataFeed` POR CUENTA, y cada uno arrancaba su propio
`ThreadedWebsocketManager`. Solo la PRIMERA cuenta se suscribia; todas las
demas morian con

    RuntimeError: This event loop is already running

El propio docstring de la clase ya avisaba de esto -- *"crear un segundo
manager mientras el primero corre lanza `RuntimeError: This event loop is
already running`"* -- pero el "manager compartido" estaba compartido por
INSTANCIA (por cuenta), y el event loop de `python-binance` es global al
PROCESO. El alcance del compartir estaba un nivel por debajo de donde hacia
falta.

Impacto real: en cuanto dos usuarios distintos tienen estrategias en vivo con
su propia cuenta de Binance, el segundo no recibe NINGUNA vela y el
cortacircuitos le detiene la estrategia a los 5 minutos con un mensaje que no
apunta a la causa. Es invisible probando con un solo usuario.

Las credenciales no entran en juego: estas suscripciones son de klines
PUBLICOS (`start_kline_socket`), que no necesitan clave. Por eso un unico
manager puede servir a todas las cuentas.
"""

import unittest
from unittest.mock import patch

from luarix_exchange.brokers.market_data import live_feed


class _FakeTWM:
    """Reproduce el comportamiento real de `python-binance`: un segundo
    manager que arranca mientras otro corre revienta."""

    arrancados = 0

    def __init__(self, api_key=None, api_secret=None, testnet=False):
        self.api_key = api_key
        self.testnet = testnet
        self.sockets = []

    def start(self):
        if _FakeTWM.arrancados > 0:
            raise RuntimeError("This event loop is already running")
        _FakeTWM.arrancados += 1

    def start_kline_socket(self, callback, symbol, interval):
        nombre = f"{symbol}@{interval}"
        self.sockets.append(nombre)
        return nombre

    def stop_socket(self, nombre):
        if nombre in self.sockets:
            self.sockets.remove(nombre)

    def stop(self):
        _FakeTWM.arrancados = max(0, _FakeTWM.arrancados - 1)


class SharedManagerAcrossAccountsTests(unittest.TestCase):
    def setUp(self):
        _FakeTWM.arrancados = 0
        live_feed.reset_shared_socket_manager()
        self.addCleanup(live_feed.reset_shared_socket_manager)

    def _feed(self, api_key: str):
        return live_feed.WebSocketMarketDataFeed(api_key=api_key, api_secret="s")

    def test_two_accounts_can_both_subscribe(self):
        """El caso que fallaba: la segunda cuenta reventaba al suscribirse."""
        primera = self._feed("clave-usuario-A")
        segunda = self._feed("clave-usuario-B")

        primera.subscribe("BTCUSDT", "1m", lambda c: None)
        segunda.subscribe("ETHUSDT", "1m", lambda c: None)  # antes: RuntimeError

        self.assertEqual(_FakeTWM.arrancados, 1, "un solo manager para todo el proceso")

    def test_every_subscription_lands_on_the_same_manager(self):
        feeds = [self._feed(f"clave-{i}") for i in range(3)]
        for i, feed in enumerate(feeds):
            feed.subscribe(f"SYM{i}USDT", "1m", lambda c: None)

        manager = live_feed._shared_socket_manager()
        self.assertCountEqual(manager.sockets, ["SYM0USDT@1m", "SYM1USDT@1m", "SYM2USDT@1m"])

    def test_stopping_one_feed_does_not_kill_the_others(self):
        """Antes `stop()` paraba el manager entero. Con uno compartido, eso
        dejaria sin velas a TODAS las demas estrategias del proceso."""
        primera = self._feed("A")
        segunda = self._feed("B")
        primera.subscribe("BTCUSDT", "1m", lambda c: None)
        segunda.subscribe("ETHUSDT", "1m", lambda c: None)

        primera.stop()

        manager = live_feed._shared_socket_manager()
        self.assertEqual(manager.sockets, ["ETHUSDT@1m"], "la suscripcion de la otra cuenta sobrevive")

    def test_subscribing_twice_to_the_same_stream_is_a_no_op(self):
        feed = self._feed("A")
        feed.subscribe("BTCUSDT", "1m", lambda c: None)
        feed.subscribe("BTCUSDT", "1m", lambda c: None)

        self.assertEqual(live_feed._shared_socket_manager().sockets, ["BTCUSDT@1m"])

    def test_unsubscribe_removes_only_that_stream(self):
        feed = self._feed("A")
        feed.subscribe("BTCUSDT", "1m", lambda c: None)
        feed.subscribe("ETHUSDT", "1m", lambda c: None)

        feed.unsubscribe("BTCUSDT", "1m")

        self.assertEqual(live_feed._shared_socket_manager().sockets, ["ETHUSDT@1m"])


SharedManagerAcrossAccountsTests = patch.object(
    live_feed, "ThreadedWebsocketManager", _FakeTWM
)(SharedManagerAcrossAccountsTests)


if __name__ == "__main__":
    unittest.main()
