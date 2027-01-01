"""Replacing modules for a test leaves every other loaded module alone."""

import sys
import types
import unittest

from tests.module_patch import NOT_LOADED, replaced_modules

_LOADED = "uvr_test_loaded"
_ABSENT = "uvr_test_absent"
_MEANWHILE = "uvr_test_meanwhile"


class ReplacedModulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original = types.ModuleType(_LOADED)
        sys.modules[_LOADED] = self.original
        for name in (_LOADED, _ABSENT, _MEANWHILE):
            self.addCleanup(sys.modules.pop, name, None)

    def test_named_modules_are_swapped_and_restored(self) -> None:
        stand_in = types.ModuleType(_ABSENT)
        with replaced_modules({_LOADED: NOT_LOADED, _ABSENT: stand_in}):
            self.assertNotIn(_LOADED, sys.modules)
            self.assertIs(sys.modules[_ABSENT], stand_in)
        self.assertIs(sys.modules[_LOADED], self.original)
        self.assertNotIn(_ABSENT, sys.modules)

    def test_modules_loaded_meanwhile_survive_an_error(self) -> None:
        meanwhile = types.ModuleType(_MEANWHILE)
        with self.assertRaises(RuntimeError), replaced_modules({_LOADED: None}):
            sys.modules[_MEANWHILE] = meanwhile
            raise RuntimeError("boom")
        self.assertIs(sys.modules[_LOADED], self.original)
        self.assertIs(sys.modules[_MEANWHILE], meanwhile)


if __name__ == "__main__":
    unittest.main()
