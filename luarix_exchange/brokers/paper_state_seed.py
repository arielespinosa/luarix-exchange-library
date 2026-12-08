# -*- coding: utf-8 -*-
"""Rehidratar un `PaperBroker` con lo que dejó una corrida anterior.

El simulador vive en la memoria del proceso que lo ejecuta. Cuando ese
proceso se reinicia -- un despliegue, un crash, el respawn de una celda -- se
reconstruye en blanco mientras la corrida sigue viva en la base de datos. A
partir de ahí las dos mitades cuentan cosas distintas, y las tres
consecuencias son operativas, no cosméticas:

- una posición abierta es **invisible** para el simulador: un gate
  anti-reentrada no la ve y la estrategia vuelve a entrar;
- sus TP/SL dejan de existir en el libro: la posición queda **sin
  protección**;
- el saldo vuelve al capital inicial, y con él todo el PnL de la corrida.

Este módulo es el único sitio donde se reconstruye ese estado, para los dos
caminos de ejecución (el motor en proceso del backend y la celda del
orquestador).

Dos decisiones que no son obvias y que ya costaron caro una vez:

1. **Una posición se siembra como una orden de ENTRADA llenada, no en
   `state.positions`.** `PaperBroker.get_positions()` DERIVA las posiciones
   de `state.filled_orders` emparejadas contra `state.oco_orders`;
   `state.positions` se declara pero no lo lee nadie. Escribir ahí no haría
   nada visible.
2. **Los datetimes van naive** (`datetime.utcnow()`). Todo `luarix_exchange`
   los usa naive; sembrar uno aware reventaba al comparar contra un OCO
   colocado normalmente en la misma instancia (`can't compare offset-naive
   and offset-aware datetimes`) la primera vez que llegaba una vela.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Iterable, Mapping

from luarix_exchange.brokers.paper import (
    OrderSide,
    OrderStatus,
    OrderType,
    PaperOCO,
    PaperOrder,
)

logger = logging.getLogger(__name__)

#: Marca las órdenes que no vienen de una decisión de la estrategia en esta
#: corrida, sino de rehidratar la anterior.
SEEDED = {"seeded_from_backend": True}


def _number(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return None


def _is_short(record: Mapping[str, Any]) -> bool:
    """`direction` ("LONG"/"SHORT") o `side` ("BUY"/"SELL"), según quién lo
    escribiera -- ver el docstring del módulo de tests."""
    marca = str(record.get("direction") or record.get("side") or "").upper()
    return marca in ("SHORT", "SELL")


def _moment(value: Any) -> datetime | None:
    """La hora real de la entrada, si el snapshot la trae.

    Importa el ORDEN: `pair_entries_with_ocos` reparte las OCO sin enlace
    entre las entradas por orden de fill. Si todo lo sembrado compartiera la
    hora del reinicio, ese orden sería arbitrario."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _entry_price(position: Mapping[str, Any]) -> Decimal | None:
    return _number(position.get("fill_price") if position.get("fill_price") is not None
                   else position.get("entry_price"))


def _candle_validity(order: Mapping[str, Any]) -> dict[str, int]:
    """La cuenta atras de una orden con validez en velas (`valid_candles`),
    si el snapshot la trae.

    Tiene que viajar. En vivo cada vela es una corrida nueva: la orden se
    guarda al acabar la pasada y se vuelve a sembrar al empezar la
    siguiente. `PaperBroker._expire_orders_out_of_candles` SALTA las ordenes
    sin esta clave, asi que una siembra que la perdiera dejaria la orden
    INMORTAL -- lista para llenar, velas despues, contra un precio que ya no
    tiene nada que ver con la senal que la coloco."""
    remaining = order.get("candles_left")
    if remaining is None:
        return {}
    try:
        return {"candles_left": int(remaining)}
    except (TypeError, ValueError):
        logger.warning("Siembra: `candles_left` no numerico (%r) -- la orden se siembra sin caducidad.", remaining)
        return {}


def _order_type(name: Any) -> OrderType:
    """Un tipo desconocido cae a `LIMIT`: sembrar una pendiente con el tipo
    equivocado es mejor que perderla, y `LIMIT` es el único que el matching
    del simulador trata de forma conservadora (solo llena si el precio
    cruza)."""
    try:
        return OrderType(str(name).upper())
    except ValueError:
        logger.warning("Siembra: tipo de orden desconocido %r -- se usa LIMIT.", name)
        return OrderType.LIMIT


def seed_paper_state(
    broker: Any,
    *,
    open_positions: Iterable[Mapping[str, Any]] = (),
    pending_orders: Iterable[Mapping[str, Any]] = (),
    balance: float | None = None,
) -> dict[str, str]:
    """Deja el simulador como estaba al final de la corrida anterior.

    Devuelve `{oco_list_id_nuevo: entry_id_original}`. El caller tiene que
    cargarlo en su `_oco_entry_map`: los ids de OCO se regeneran al sembrar,
    y sin ese mapeo el fill de una pata reconstruida no sabría qué posición
    cierra -- la salida se perdería en silencio.

    No-op (devuelve `{}`) cuando no hay nada que recordar, que es el caso
    normal de la primera corrida.
    """
    if balance is not None:
        broker._balance = float(balance)

    posiciones = [p for p in (open_positions or ()) if p]
    pendientes = [o for o in (pending_orders or ()) if o]
    if not posiciones and not pendientes:
        return {}

    sembrado_en = datetime.utcnow()  # naive a propósito, ver el docstring
    mapa: dict[str, str] = {}

    entradas_por_id: dict[str, PaperOrder] = {}
    for posicion in posiciones:
        cantidad = _number(posicion.get("quantity"))
        if cantidad is None or cantidad <= 0:
            continue
        entry_id = str(posicion.get("entry_id") or "") or None
        llenada_en = _moment(posicion.get("fill_time")) or sembrado_en
        entrada = PaperOrder(
            symbol=posicion.get("symbol") or "",
            side=OrderSide.SELL if _is_short(posicion) else OrderSide.BUY,
            type=OrderType.MARKET,
            quantity=cantidad,
            status=OrderStatus.FILLED,
            executed_qty=cantidad,
            fill_price=_entry_price(posicion),
            transact_time=llenada_en,
            working_time=llenada_en,
            is_oco_leg=False,
            order_id=broker.state.generate_order_id(),
            client_order_id=entry_id,
            metadata=dict(SEEDED),
        )
        broker.state.filled_orders.append(entrada)
        if entry_id:
            entradas_por_id[entry_id] = entrada

    # --- Protección que viaja en `pending_orders`, emparejada por entrada
    #     (forma del camino gRPC).
    grupos: dict[str, list[Mapping[str, Any]]] = {}
    sueltas: list[Mapping[str, Any]] = []
    for orden in pendientes:
        enlace = str(orden.get("linked_entry_id") or "")
        if enlace:
            grupos.setdefault(enlace, []).append(orden)
        else:
            sueltas.append(orden)

    def _pendiente(orden: Mapping[str, Any], *, is_oco_leg: bool, order_list_id: int) -> PaperOrder:
        return PaperOrder(
            symbol=orden.get("symbol") or "",
            side=OrderSide.SELL if _is_short(orden) else OrderSide.BUY,
            type=_order_type(orden.get("type")),
            quantity=_number(orden.get("quantity")) or Decimal("0"),
            price=_number(orden.get("price")),
            stop_price=_number(orden.get("stop_price")),
            status=OrderStatus.NEW,
            working_time=sembrado_en,
            order_id=broker.state.generate_order_id(),
            order_list_id=order_list_id,
            is_oco_leg=is_oco_leg,
            metadata={**SEEDED, **_candle_validity(orden)},
        )

    for entry_id, ordenes in grupos.items():
        tp = next((o for o in ordenes if _order_type(o.get("type")) == OrderType.LIMIT), None)
        sl = next((o for o in ordenes if _order_type(o.get("type")) == OrderType.STOP_LOSS_LIMIT), None)
        if len(ordenes) != 2 or tp is None or sl is None:
            # Solo sobrevivió una pata (o no se reconoce la pareja): mejor
            # sembrarlas sueltas que perderlas, aunque el simulador ya no
            # sepa cancelar la contraria.
            logger.warning(
                "Siembra: %d orden(es) con linked_entry_id=%r no forman una pareja TP/SL reconocible; "
                "se siembran sueltas, sin reconstruir el OCO.", len(ordenes), entry_id,
            )
            sueltas.extend(ordenes)
            continue
        _rebuild_oco(
            broker, tp=_pendiente(tp, is_oco_leg=True, order_list_id=0),
            sl=_pendiente(sl, is_oco_leg=True, order_list_id=0),
            entry_id=entry_id, entrada=entradas_por_id.get(entry_id),
            sembrado_en=sembrado_en, mapa=mapa,
        )

    for orden in sueltas:
        broker.state.pending_orders.append(_pendiente(orden, is_oco_leg=False, order_list_id=-1))

    # --- Protección que viaja EN la propia posición (`tp_price`/`sl_price`,
    #     forma del motor en proceso). Después de los grupos: si esa entrada
    #     ya recuperó su OCO por el otro camino, reconstruirla otra vez
    #     cerraría la posición dos veces.
    for posicion in posiciones:
        entry_id = str(posicion.get("entry_id") or "") or None
        if not entry_id or entry_id in grupos:
            continue
        entrada = entradas_por_id.get(entry_id)
        if entrada is None:
            continue
        tp_price = _number(posicion.get("tp_price"))
        sl_price = _number(posicion.get("sl_price"))
        if tp_price is None and sl_price is None:
            continue
        # La protección CIERRA la posición: va del lado contrario a la entrada.
        lado = OrderSide.SELL if entrada.side == OrderSide.BUY else OrderSide.BUY
        comun = dict(
            symbol=entrada.symbol, side=lado, quantity=entrada.quantity,
            status=OrderStatus.NEW, working_time=sembrado_en, metadata=dict(SEEDED),
        )
        if tp_price is not None and sl_price is not None:
            _rebuild_oco(
                broker,
                tp=PaperOrder(type=OrderType.LIMIT, price=tp_price, is_oco_leg=True,
                              order_list_id=0, order_id=broker.state.generate_order_id(), **comun),
                sl=PaperOrder(type=OrderType.STOP_LOSS_LIMIT, stop_price=sl_price, price=sl_price,
                              is_oco_leg=True, order_list_id=0,
                              order_id=broker.state.generate_order_id(), **comun),
                entry_id=entry_id, entrada=entrada, sembrado_en=sembrado_en, mapa=mapa,
            )
            continue
        # Una sola pata no es un OCO: no hay hermana que cancelar.
        if tp_price is not None:
            broker.state.pending_orders.append(PaperOrder(
                type=OrderType.LIMIT, price=tp_price, order_id=broker.state.generate_order_id(), **comun))
        else:
            broker.state.pending_orders.append(PaperOrder(
                type=OrderType.STOP_LOSS_LIMIT, stop_price=sl_price, price=sl_price,
                order_id=broker.state.generate_order_id(), **comun))

    return mapa


def _rebuild_oco(broker, *, tp: PaperOrder, sl: PaperOrder, entry_id: str,
                 entrada: PaperOrder | None, sembrado_en: datetime, mapa: dict[str, str]) -> None:
    """Las dos patas, con un `order_list_id` fresco COMPARTIDO -- uno por
    pareja, no uno por orden, o el simulador no las reconocería como
    hermanas y no cancelaría la contraria al llenar una."""
    list_id = broker.state.generate_oco_id()
    tp.order_list_id = list_id
    sl.order_list_id = list_id
    broker.state.pending_orders.append(tp)
    broker.state.pending_orders.append(sl)
    broker.state.oco_orders.append(PaperOCO(
        list_id=list_id, symbol=tp.symbol, tp_order=tp, sl_order=sl, created_at=sembrado_en,
        entry_order_id=entrada.order_id if entrada is not None else None,
    ))
    mapa[str(list_id)] = entry_id
