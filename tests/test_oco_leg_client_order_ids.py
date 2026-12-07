# -*- coding: utf-8 -*-
"""Las patas de una OCO derivan su `client_order_id` del de la entrada.

Un OCO protege UNA entrada, y la entrada ya trae un id determinista. Derivar
las patas de ese id es lo que hace que un reintento mande los MISMOS ids y el
exchange rechace el duplicado, en vez de dejar dos take-profits sobre la misma
posicion -- el de sobra, al saltar, no cierra nada: abre posicion en contra.

El formato es `{prefijo}{corrida}-{rol}-{resto}`: el codigo de rol va en el
SEGUNDO segmento, y derivar una pata es cambiar SOLO ese codigo. No es una
eleccion nueva: es la que ya usaban las salidas del camino de broker real
(`trading/workflows/execution/order_ids.py` en luarix-web-server), y de la que
dependen tanto el barrido de huerfanas --que lee el rol para no adoptar una
pata como si fuera una entrada-- como la propia longitud del id: cambiar un
caracter por otro no puede pasarse de los 36 que acepta Binance.

La regla vive en la libreria, y no en uno de los dos backends, porque la usan
los dos: web-server para las salidas que coloca el, el orquestador para las
patas del OCO que coloca al llenar una entrada. Tenerla en dos sitios era dos
sitios que podian separarse.
"""

import unittest

from luarix_exchange.brokers.client_order_ids import (
    MAX_CLIENT_ORDER_ID_LENGTH,
    exit_client_order_id,
    oco_leg_client_order_ids,
)

CHARSET = r"^[.A-Za-z0-9:/_-]+$"
#: Una entrada en vivo: `lx{corrida}-e-{vela}-{n}` (el orquestador numera
#: dentro de la pasada).
ENTRY = "lx668-e-1784808000-1"


class OcoLegIdsDeriveFromTheEntryTests(unittest.TestCase):
    def test_each_leg_only_changes_the_role_code(self):
        take_profit, stop_loss = oco_leg_client_order_ids(ENTRY)

        self.assertEqual(take_profit, "lx668-t-1784808000-1")
        self.assertEqual(stop_loss, "lx668-s-1784808000-1")

    def test_the_same_entry_always_gives_the_same_legs(self):
        """EL punto. Sin esto el reintento manda ids nuevos y el exchange los
        acepta como ordenes distintas."""
        self.assertEqual(oco_leg_client_order_ids(ENTRY), oco_leg_client_order_ids(ENTRY))

    def test_the_two_legs_never_share_an_id(self):
        """Nacen de la misma entrada y la misma vela: con el mismo id el
        exchange rechazaria la segunda pata y la posicion quedaria a medio
        proteger."""
        take_profit, stop_loss = oco_leg_client_order_ids(ENTRY)

        self.assertNotEqual(take_profit, stop_loss)

    def test_two_entries_of_different_candles_give_different_legs(self):
        """El rol sustituye un segmento, no se come el resto: si la vela o el
        contador se perdieran, dos entradas distintas pedirian el MISMO
        take-profit, el exchange rechazaria la segunda salida, y esa posicion
        se quedaria sin proteger. Justo el fallo que esto evita, al reves."""
        otras = oco_leg_client_order_ids("lx668-e-1784894400-1")
        tambien = oco_leg_client_order_ids("lx668-e-1784808000-2")

        self.assertNotEqual(oco_leg_client_order_ids(ENTRY), otras)
        self.assertNotEqual(oco_leg_client_order_ids(ENTRY), tambien)

    def test_the_legs_are_never_longer_than_the_entry(self):
        """Cambiar un caracter de rol por otro deja el id igual de largo, asi
        que una entrada que cabia en el limite del exchange da patas que
        tambien caben. Pasarse no es estetico: la API rechaza la orden, o sea
        cambiariamos un duplicado silencioso por un fallo en cada salida."""
        for leg in oco_leg_client_order_ids(ENTRY):
            self.assertEqual(len(leg), len(ENTRY))
            self.assertLessEqual(len(leg), MAX_CLIENT_ORDER_ID_LENGTH)
            self.assertRegex(leg, CHARSET)

    def test_an_id_that_is_not_ours_derives_nothing(self):
        """El default de `OrderRequest` (`tb-<uuid4>`), una orden colocada a
        mano en el exchange, una fila anterior a este mecanismo. Se deja que el
        broker ponga su aleatorio: se pierde la idempotencia de esa salida,
        pero fabricar un id a partir de algo que no controlamos es peor --
        dos entradas ajenas podrian derivar la misma salida."""
        for ajeno in ("tb-" + "a" * 32, "miorden", "lx-e-abc", "", None):
            with self.subTest(ajeno=ajeno):
                self.assertEqual(oco_leg_client_order_ids(ajeno), (None, None))

    def test_an_entry_without_enough_segments_derives_nothing(self):
        """`lx668` o `lx668-e` no tienen donde llevar el rol sin pisar algo."""
        self.assertEqual(oco_leg_client_order_ids("lx668"), (None, None))
        self.assertEqual(oco_leg_client_order_ids("lx668-e"), (None, None))


class ExitRolesTests(unittest.TestCase):
    def test_a_signal_exit_has_its_own_role(self):
        """Cerrar por señal no es un take-profit ni un stop: etiquetarlo de
        uno de los dos seria mentir sobre por que se cerro la posicion."""
        self.assertEqual(exit_client_order_id(ENTRY, "exit"), "lx668-x-1784808000-1")

    def test_an_entry_cannot_be_derived_from_another_entry(self):
        """Aceptarlo seria una invitacion a colisionar: la entrada derivada
        tendria el id de la original."""
        with self.assertRaises(ValueError):
            exit_client_order_id(ENTRY, "entry")

    def test_an_unknown_role_is_a_mistake_not_a_default(self):
        with self.assertRaises(ValueError):
            exit_client_order_id(ENTRY, "lo-que-sea")


if __name__ == "__main__":
    unittest.main()


class LasFamiliasNoSeConfundenTests(unittest.TestCase):
    """`lx` estrategias, `lc` ordenes de copia, `lp` acciones del seguidor.

    Conviven en la misma cuenta del exchange, y el numero que sigue al prefijo
    se lee como el id de una corrida. Si `run_id_from_client_order_id` leyera
    las tres familias, el barrido de huerfanas de estrategias adoptaria la
    orden de copia `lc643-...` como entrada fantasma de la corrida 643 -- y la
    "adoptaria" cerrandola. Dinero de un usuario que no tiene nada que ver.
    """

    def test_only_the_strategy_family_is_read_as_a_run(self):
        from luarix_exchange.brokers.client_order_ids import run_id_from_client_order_id

        self.assertEqual(run_id_from_client_order_id("lx643-e-1784808000-1"), 643)
        self.assertIsNone(run_id_from_client_order_id("lc643-e-abc123def456"))
        self.assertIsNone(run_id_from_client_order_id("lp643-x-abc123def456"))

    def test_a_copy_order_still_derives_its_own_legs(self):
        """Leer la familia es una cosa; derivar una salida de SU entrada es
        otra. Una orden de copia tambien necesita patas deterministas."""
        self.assertEqual(
            oco_leg_client_order_ids("lc643-e-abc123def456"),
            ("lc643-t-abc123def456", "lc643-s-abc123def456"),
        )
