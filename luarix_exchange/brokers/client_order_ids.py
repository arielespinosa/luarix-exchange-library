# -*- coding: utf-8 -*-
"""El `client_order_id`: quién lo pone y por qué importa.

Lo pone el CLIENTE en la petición, y el exchange lo guarda y lo devuelve en
cada respuesta y en cada execution report. No lo genera el exchange -- eso es
el `orderId`. Esa diferencia es toda la razón de existir de este módulo: al
ser nuestro, es la única clave con la que el exchange puede RECHAZAR un
duplicado. Si una orden se reintenta -- timeout, corte de red, worker
reiniciado -- con un id nuevo, el exchange la acepta como una orden distinta.

En una entrada eso duplica la posición. En una pata de salida es peor: un
take-profit de sobra, al saltar, no cierra nada -- abre posición en contra.

El formato
----------
`{prefijo}{corrida}-{rol}-{resto}`, por ejemplo `lx668-e-1784808000-1`. El
código de rol va en el SEGUNDO segmento, y derivar una salida de su entrada es
cambiar SOLO ese código. Tres consecuencias, y las tres importan:

- La longitud no cambia, así que una entrada que cabía en el límite del
  exchange da salidas que también caben (Binance: 36 caracteres del juego
  `[.A-Za-z0-9:/_-]`; pasarse no es estético, la API rechaza la orden).
- El resto del id -- vela, contador, hash del nodo -- sobrevive intacto, así
  que dos entradas distintas nunca derivan la misma salida.
- El rol se puede volver a LEER de un id suelto encontrado en el exchange, que
  es lo que permite al barrido de huérfanas adoptar una entrada perdida sin
  adoptar una pata de protección como si fuera una.

Este módulo es la única implementación de esa regla. Vive en la librería, y no
en uno de los backends, porque la usan los dos: `luarix-web-server` para las
salidas que coloca él y `luarix-orchestator` para las patas del OCO que coloca
al llenar una entrada. Tenerla en dos sitios era dos sitios que podían
separarse.
"""

from __future__ import annotations

#: Lo que deja Binance en `newClientOrderId`, `limitClientOrderId` y
#: `stopClientOrderId`. Bitunix es más laxo, así que manda el más estricto.
MAX_CLIENT_ORDER_ID_LENGTH = 36

#: Una orden de una ESTRATEGIA. El número que sigue al prefijo es su corrida.
STRATEGY_PREFIX = "lx"

#: Una orden de copia nacida de un evento del líder (el número es la
#: `CopyOrder`), y una acción del propio seguidor sobre su posición (el número
#: es la `CopyPosition`).
COPY_PREFIX = "lc"
COPY_POSITION_PREFIX = "lp"

#: Las tres familias marcan "esta orden la colocamos nosotros", y las tres
#: derivan sus salidas igual. Lo que NO comparten es el número: separarlas no
#: es cosmético. Conviven en la misma cuenta del exchange, y
#: `run_id_from_client_order_id` lee ese número como el id de una corrida --
#: si leyera las tres, el barrido de huérfanas de estrategias adoptaría la
#: orden de copia `lc643-...` como entrada fantasma de la corrida 643, y la
#: "adoptaría" cerrándola: dinero de un usuario que no tiene nada que ver.
CLIENT_ORDER_ID_PREFIXES = (STRATEGY_PREFIX, COPY_PREFIX, COPY_POSITION_PREFIX)

#: Rol -> código de un carácter. Un carácter porque va en el hueco del id y
#: cambiarlo no puede alargarlo.
ROLE_CODES = {"entry": "e", "tp": "t", "sl": "s", "exit": "x"}

#: Los roles que una SALIDA puede tener. `entry` no está: una entrada no se
#: deriva de otra, y aceptarlo sería una invitación a colisionar.
EXIT_ROLES = ("tp", "sl", "exit")


def is_ours(client_order_id) -> bool:
    """¿Colocamos nosotros esta orden? Cierto solo si el id lleva uno de
    nuestros prefijos seguido del número de corrida."""
    return _run_number(client_order_id) is not None


def exit_client_order_id(entry_client_order_id, role: str) -> str | None:
    """El id determinista de una SALIDA, derivado del de su entrada.

    El take profit y el stop loss se colocan de forma REACTIVA, cuando la
    entrada llena. Ahí no hay nodo ni vela con los que sembrar un id nuevo,
    pero sí hay algo estable y único: el id de la propia entrada, que ya es
    determinista. Las patas salen de él cambiando el código de rol, así que
    `lx668-e-1784808000-1` da `lx668-t-1784808000-1` y `lx668-s-1784808000-1`.

    `None` cuando la entrada no lleva un id nuestro -- el default `tb-{uuid4}`
    de `OrderRequest`, una orden colocada a mano, una fila anterior a este
    mecanismo. Ahí se deja que el broker ponga su aleatorio: se pierde la
    idempotencia de esa salida, pero fabricar un id a partir de algo que no
    controlamos sería peor, porque dos entradas ajenas podrían derivar la
    misma salida.

    Raises:
        ValueError: si `role` no es un rol de salida.
    """
    clave = str(role).lower()
    if clave not in EXIT_ROLES:
        raise ValueError(
            f"rol de salida invalido: {role!r}. Una entrada no se deriva de otra; "
            f"los roles de salida son {EXIT_ROLES}."
        )
    if not is_ours(entry_client_order_id):
        return None
    partes = str(entry_client_order_id).split("-")
    if len(partes) < 3:
        return None
    return "-".join([partes[0], ROLE_CODES[clave], *partes[2:]])


def oco_leg_client_order_ids(entry_client_order_id) -> tuple[str | None, str | None]:
    """Los `client_order_id` de las dos patas del OCO que protege esa entrada.

    Devuelve `(take_profit, stop_loss)`, o `(None, None)` si no hay de dónde
    derivarlos -- ver `exit_client_order_id`. Determinista: la misma entrada da
    siempre las mismas patas, que es justo lo que hace que un reintento choque
    con el id ya registrado en el exchange en vez de abrir un segundo
    take-profit.
    """
    return (
        exit_client_order_id(entry_client_order_id, "tp"),
        exit_client_order_id(entry_client_order_id, "sl"),
    )


def role_code_of(client_order_id) -> str:
    """`lx668-e-1784808000-1` -> `e`. Cadena vacía si no se puede leer.

    Vive acá, con la tabla de códigos y con quien los escribe: tener la lectura
    en otro sitio eran dos sitios que podían separarse.
    """
    partes = str(client_order_id).split("-")
    return partes[1] if len(partes) > 2 else ""


def run_id_from_client_order_id(value) -> int | None:
    """La CORRIDA a la que pertenece una orden de estrategia, o `None`.

    Solo la familia `lx`, a propósito: el número de una orden de copia es una
    `CopyOrder`, no una corrida, y confundirlas le daría al barrido de
    huérfanas una entrada fantasma que "adoptar" -- cerrándola. Ver
    `CLIENT_ORDER_ID_PREFIXES`.
    """
    return _run_number(value, (STRATEGY_PREFIX,))


def _run_number(value, prefixes=CLIENT_ORDER_ID_PREFIXES) -> int | None:
    if not value:
        return None
    text = str(value)
    prefijo = next((p for p in prefixes if text.startswith(p)), None)
    if prefijo is None:
        return None
    numero = text[len(prefijo):].split("-", 1)[0]
    if not numero.isdigit():
        return None
    return int(numero)
