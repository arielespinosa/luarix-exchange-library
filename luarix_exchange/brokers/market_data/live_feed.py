from __future__ import annotations

import itertools
import logging
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Callable

import pandas as pd
from binance import ThreadedWebsocketManager

from luarix_exchange.brokers.market_data.binance import WebSocketBinanceMarketDataProvider
from luarix_exchange.brokers.market_data.provider import MarketDataProvider
from luarix_exchange.models.market import Candle

logger = logging.getLogger(__name__)

OnNewCandle = Callable[[Candle], None]


class LiveMarketDataFeed(ABC):
    """
    Uniform live-candle subscription surface, independent of whether the
    underlying broker pushes candles over a websocket (real-time) or has to
    be polled for the latest closed candle (a plain REST-only broker).
    Resolved per `BrokerAccount` by `marketdata.services.get_live_feed_for`
    — a new broker without a dedicated real-time feed registered there gets
    `PollingMarketDataFeed` automatically, built from whatever
    `MarketDataProvider` it already has for historical data. Nothing that
    consumes a feed (the live-trading manager) needs to know which kind it
    got.
    """

    @abstractmethod
    def subscribe(self, symbol: str, timeframe: str, on_new_candle: OnNewCandle) -> None:
        """Registers `on_new_candle` to be called once per newly-closed
        candle observed for (symbol, timeframe). Calling again for the same
        pair replaces the callback rather than adding a second one."""

    @abstractmethod
    def unsubscribe(self, symbol: str, timeframe: str) -> None:
        """Stops watching (symbol, timeframe) — a no-op if not subscribed."""

    @abstractmethod
    def stop(self) -> None:
        """Releases every subscription and any background thread/connection
        this feed opened. Idempotent."""


def _dataframe_to_candles(symbol: str, timeframe: str, df: pd.DataFrame) -> list[Candle]:
    """`MarketDataProvider.get_last_candles` is documented to return either
    `list[Candle]` or a `pd.DataFrame` depending on the concrete provider
    (Binance defaults to a DataFrame unless `format=DataFormat.CANDLE` is
    passed explicitly, but not every provider accepts that kwarg at all —
    `BitunixMarketDataProvider.get_last_candles` has no `format` parameter).
    Normalizing the DataFrame shape here — rather than requiring every
    provider to accept the same kwarg — keeps `PollingMarketDataFeed`
    usable against any provider that satisfies the (loosely-typed) ABC as
    it exists today, present broker or future one alike."""
    return [
        Candle(
            symbol=symbol,
            timeframe=timeframe,
            open_time=row["date"],
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row["volume"]),
            close_time=row.get("close_time"),
            is_closed=True,
        )
        for _, row in df.iterrows()
    ]


class PollingMarketDataFeed(LiveMarketDataFeed):
    """
    Generic fallback feed for any broker with no native real-time push —
    just a plain `MarketDataProvider` (REST). Polls `get_last_candles` on a
    background thread and fires `on_new_candle` the first time the LATEST
    CLOSED candle's `open_time` changes. (The providers already drop the
    still-forming candle; until 2026-10-18 this took the second-to-last one
    and every candle arrived one period late -- see `_poll_one`.) The
    asyncio equivalent is `luarix_exchange.streaming.PollingCandleStream`.
    This is what any broker
    without a dedicated entry in `get_live_feed_for` gets automatically —
    the seam a new broker needs zero extra code to plug into.
    """

    def __init__(self, market_data_provider: MarketDataProvider, poll_seconds: float = 20):
        self._provider = market_data_provider
        self._poll_seconds = poll_seconds
        self._subscriptions: dict[tuple[str, str], OnNewCandle] = {}
        self._last_open_time: dict[tuple[str, str], datetime] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False

    def subscribe(self, symbol: str, timeframe: str, on_new_candle: OnNewCandle) -> None:
        with self._lock:
            self._subscriptions[(symbol, timeframe)] = on_new_candle
        self._ensure_started()

    def unsubscribe(self, symbol: str, timeframe: str) -> None:
        with self._lock:
            self._subscriptions.pop((symbol, timeframe), None)
            self._last_open_time.pop((symbol, timeframe), None)

    def stop(self) -> None:
        self._running = False
        with self._lock:
            self._subscriptions.clear()
            self._last_open_time.clear()

    def _ensure_started(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while self._running:
            with self._lock:
                pairs = list(self._subscriptions.items())
            for (symbol, timeframe), callback in pairs:
                try:
                    self._poll_one(symbol, timeframe, callback)
                except Exception:
                    logger.exception("PollingMarketDataFeed: fallo consultando %s/%s", symbol, timeframe)
            time.sleep(self._poll_seconds)

    def _poll_one(self, symbol: str, timeframe: str, callback: OnNewCandle) -> None:
        raw = self._provider.get_last_candles(symbol, interval=timeframe, limit=3)
        candles = _dataframe_to_candles(symbol, timeframe, raw) if isinstance(raw, pd.DataFrame) else list(raw)
        # La ÚLTIMA vela cerrada. Antes se tomaba `candles[-2]` dando por
        # hecho que la última seguía formándose -- pero los proveedores ya
        # descartan la vela en curso (bugs.md, "limit=N devolvía N-1 velas"),
        # así que `[-2]` era la ANTERIOR a la última cerrada: cada vela
        # llegaba con un periodo entero de retraso a toda estrategia en vivo
        # sobre polling (Bitunix). Verificado contra la API el 2026-10-18.
        closed = [c for c in candles if c.is_closed]
        if not closed:
            return
        latest_closed = closed[-1]
        key = (symbol, timeframe)
        if self._last_open_time.get(key) == latest_closed.open_time:
            return
        self._last_open_time[key] = latest_closed.open_time
        callback(latest_closed)


_shared_twm_lock = threading.Lock()
_shared_twm: ThreadedWebsocketManager | None = None
_shared_twm_testnet: bool | None = None


def _shared_socket_manager(*, testnet: bool = False) -> ThreadedWebsocketManager:
    """El ÚNICO `ThreadedWebsocketManager` del proceso, arrancado una vez.

    `python-binance` levanta un event loop propio con cada manager, y ese loop
    es global al proceso: arrancar un segundo mientras el primero corre lanza
    `RuntimeError: This event loop is already running`. Por eso el manager no
    puede colgar de la instancia del feed -- `LiveFeedManager` crea un
    `WebSocketMarketDataFeed` por `BrokerAccount`, así que con un manager por
    instancia solo se suscribía la PRIMERA cuenta y las demás se quedaban sin
    velas para siempre (visto en vivo el 2026-12-04 con 7 cuentas).

    No lleva credenciales a propósito: aquí solo se abren klines PÚBLICOS, que
    no las necesitan. Eso es justo lo que permite que un manager sirva a todas
    las cuentas, sean de quien sean.
    """
    global _shared_twm, _shared_twm_testnet
    with _shared_twm_lock:
        if _shared_twm is None:
            _shared_twm = ThreadedWebsocketManager(testnet=testnet)
            _shared_twm.start()
            _shared_twm_testnet = testnet
        elif _shared_twm_testnet != testnet:
            # Un proceso no puede tener los dos a la vez (un solo event loop).
            # No se rompe nada: las velas siguen llegando del endpoint del
            # primero, pero conviene que quede dicho.
            logger.warning(
                "Feed: se pidió testnet=%s pero el manager del proceso ya corre con testnet=%s; "
                "se reutiliza el existente.",
                testnet,
                _shared_twm_testnet,
            )
        return _shared_twm


def reset_shared_socket_manager() -> None:
    """Para y olvida el manager del proceso. Para tests y para un worker que
    quiera empezar de cero; en producción nadie lo llama."""
    global _shared_twm, _shared_twm_testnet
    with _shared_twm_lock:
        twm, _shared_twm, _shared_twm_testnet = _shared_twm, None, None
        _streams.clear()
    if twm is not None:
        try:
            twm.stop()
        except Exception:  # pragma: no cover - apagar nunca debe tumbar al que apaga
            logger.warning("Feed: fallo al parar el manager compartido.", exc_info=True)


#: (symbol, timeframe) -> (nombre del socket, {token del suscriptor: handler}).
#:
#: Un stream, VARIOS interesados. Con un manager por proceso el nombre que
#: devuelve `start_kline_socket` sale del stream (`btcusdt@kline_1m`), no de
#: quien se suscribe: dos cuentas sobre el mismo par reciben el mismo nombre.
#: Sin este registro pasaban las dos cosas que se vieron en vivo el
#: 2026-12-04: la segunda suscripción pisaba el callback de la primera, y la
#: primera desuscripción cerraba EL stream -- dejando sin velas a la otra
#: estrategia (cortacircuitos a los 5 min) y reventando el hilo del listener
#: con `KeyError` al cerrarlo por segunda vez.
_streams: dict[tuple[str, str], tuple[str, dict[int, Callable[[dict], None]]]] = {}
_next_subscriber_token = itertools.count(1)


def _fanout(key: tuple[str, str]) -> Callable[[dict], None]:
    def reparte(msg: dict) -> None:
        entrada = _streams.get(key)
        if entrada is None:
            return
        # Copia: un handler puede desuscribirse mientras se reparte.
        for handler in list(entrada[1].values()):
            try:
                handler(msg)
            except Exception:
                # El grafo roto de una cuenta no puede dejar sin velas al
                # resto de las que comparten este stream.
                logger.warning("Feed %s %s: un suscriptor falló con esta vela.", *key, exc_info=True)

    return reparte


class WebSocketMarketDataFeed(LiveMarketDataFeed):
    """
    Real-time push via Binance's kline websocket.

    Las suscripciones de TODO el proceso van a un único
    `ThreadedWebsocketManager` (`_shared_socket_manager`), con un
    `start_kline_socket` por (symbol, timeframe) y reparto a todas las cuentas
    interesadas en ese stream (`_streams`). Cada feed recuerda a cuáles se
    apuntó, y al irse solo cierra los que ya no le interesan a nadie.

    `api_key`/`api_secret` se aceptan por compatibilidad con los llamadores y
    no se usan: los klines son públicos.
    """

    def __init__(self, api_key: str, api_secret: str, testnet: bool = False):
        self._api_key = api_key
        self._api_secret = api_secret
        self._testnet = testnet
        #: Identifica a ESTE feed dentro de `_streams`. No vale `id(self)`:
        #: lo reutiliza el recolector de basura.
        self._token = next(_next_subscriber_token)
        self._subscribed: set[tuple[str, str]] = set()

    def subscribe(self, symbol: str, timeframe: str, on_new_candle: OnNewCandle) -> None:
        key = (symbol, timeframe)
        if key in self._subscribed:
            return
        twm = _shared_socket_manager(testnet=self._testnet)
        handler = _kline_handler(symbol, timeframe, on_new_candle)
        with _shared_twm_lock:
            entrada = _streams.get(key)
            if entrada is None:
                # Primer interesado: se abre el stream. El callback que se
                # registra es el repartidor, no el handler de esta cuenta --
                # si no, la cuenta siguiente lo pisaría.
                socket_name = twm.start_kline_socket(
                    callback=_fanout(key), symbol=symbol, interval=timeframe
                )
                entrada = (socket_name, {})
                _streams[key] = entrada
            entrada[1][self._token] = handler
        self._subscribed.add(key)

    def unsubscribe(self, symbol: str, timeframe: str) -> None:
        key = (symbol, timeframe)
        if key not in self._subscribed:
            return
        self._subscribed.discard(key)
        self._drop(key)

    def _drop(self, key: tuple[str, str]) -> None:
        """Saca a este feed del stream y cierra el socket SOLO si se queda sin
        interesados. Cerrarlo mientras otra cuenta lo usa la dejaba sin velas,
        y el cortacircuitos le paraba la estrategia a los 5 minutos."""
        with _shared_twm_lock:
            entrada = _streams.get(key)
            if entrada is None:
                return
            entrada[1].pop(self._token, None)
            if entrada[1]:
                return
            _streams.pop(key, None)
            socket_name = entrada[0]
        try:
            _shared_socket_manager(testnet=self._testnet).stop_socket(socket_name)
        except Exception:
            # `KeyError: 'btcusdt@kline_1m'` cuando python-binance ya lo soltó.
            # Dejarlo propagar mataba el hilo del listener y con él TODAS las
            # suscripciones del proceso.
            logger.warning("Feed: no se pudo cerrar el socket %s.", socket_name, exc_info=True)

    def stop(self) -> None:
        """Se da de baja de SUS streams.

        El manager es del proceso: pararlo aquí dejaría sin velas a todas las
        demás estrategias. Y cada stream se cierra solo si este feed era el
        último interesado.
        """
        for key in list(self._subscribed):
            self._drop(key)
        self._subscribed.clear()


def _kline_handler(symbol: str, timeframe: str, on_new_candle: OnNewCandle) -> Callable[[dict], None]:
    """Un socket de velas que NO se muere con el primer mensaje raro (B-6).

    Antes pasaba cualquier `msg` a `Candle.from_binance`, que hace `msg["k"]`
    a pelo. Cuando python-binance entrega un aviso de error (`{"e": "error",
    ...}`, visto en producción tras una conexión inestable con
    `BinanceWebsocketQueueOverflow`), saltaba `KeyError: 'k'`, la tarea del
    listener terminaba ("Task exception was never retrieved") y ese socket no
    volvía a entregar velas NUNCA. A los 5 minutos el cortacircuitos paraba la
    estrategia -- correcto -- pero el feed no se recuperaba solo: había que
    reiniciar el worker.

    Ahora se ignora y se registra lo que no sea una vela, para que
    python-binance siga vivo y reconecte por su cuenta. Perder un mensaje es
    recuperable; perder el socket, no.
    """

    def handle(msg: dict) -> None:
        if not isinstance(msg, dict):
            logger.warning("Feed %s %s: mensaje inesperado (%s), ignorado.", symbol, timeframe, type(msg).__name__)
            return
        event = msg.get("e")
        if event != "kline":
            # `error` es el caso real que mataba el socket; el resto
            # (confirmaciones de suscripción, pongs) tampoco son velas.
            log = logger.warning if event == "error" else logger.debug
            log("Feed %s %s: mensaje '%s' ignorado (%s).", symbol, timeframe, event, msg.get("m") or "sin detalle")
            return
        try:
            candle = Candle.from_binance(msg)
        except (KeyError, TypeError, ValueError):
            # Una vela mal formada cuesta ESA vela; dejarla propagar costaría
            # el feed entero. Si dejan de llegar, el cortacircuitos ya avisa.
            logger.warning("Feed %s %s: vela mal formada, ignorada.", symbol, timeframe, exc_info=True)
            return
        if candle.is_closed:  # ignore the still-forming candle each kline tick also carries
            on_new_candle(candle)

    return handle


class StreamingMarketDataFeed(LiveMarketDataFeed):
    """`LiveMarketDataFeed` sobre la infraestructura de streaming (Fases 4-5):
    WebSocket donde el broker lo tiene (Binance spot/futuros, Bitunix
    futuros) y polling donde no, con la MISMA interfaz que los feeds de
    arriba. Pensado para sustituir a `get_live_feed_for` en web-server y
    orchestator con un cambio de una línea:

        StreamingMarketDataFeed(broker, market="futures")

    Solo entrega velas CERRADAS, una vez cada una. Los callbacks corren en el
    hilo del `StreamRunner`: tienen que ser rápidos (ver
    `luarix_exchange.streaming.bridge`).
    """

    def __init__(self, broker, market: str = "spot", poll_seconds: float = 20, runner=None):
        from luarix_exchange.streaming import StreamRunner

        self._broker = broker
        self._market = market
        self._poll_seconds = poll_seconds
        self._own_runner = runner is None
        self._runner = runner or StreamRunner(name=f"luarix-feed-{getattr(broker, 'name', 'broker')}")
        self._handles: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()

    def subscribe(self, symbol: str, timeframe: str, on_new_candle: OnNewCandle) -> None:
        from luarix_exchange.streaming import CandleSubscription, candle_stream

        self.unsubscribe(symbol, timeframe)
        stream = candle_stream(self._broker, poll_s=self._poll_seconds, market=self._market)
        sub = CandleSubscription(symbol, timeframe, self._market)
        handle = self._runner.start(lambda stop: stream.stream_candles([sub], on_new_candle, stop),
                                    label=f"feed {symbol} {timeframe} {self._market}")
        with self._lock:
            self._handles[(symbol, timeframe)] = handle

    def unsubscribe(self, symbol: str, timeframe: str) -> None:
        with self._lock:
            handle = self._handles.pop((symbol, timeframe), None)
        if handle is not None:
            handle.stop()

    def stop(self) -> None:
        with self._lock:
            handles, self._handles = list(self._handles.values()), {}
        for handle in handles:
            handle.stop()
        if self._own_runner:
            self._runner.close()
