"""runtime/vs12_adapter.py: P300-Antwort muss zu Adresse und Länge der Anfrage passen."""
import importlib
import sys
import types
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"


def load_adapter(response, warnings, vs1=False):
    stubs = {name: types.ModuleType(name) for name in
             ("serial", "optolinkvs2", "optolinkvs1", "viconn_util", "c_settings_adapter", "logger_util")}
    stubs["serial"].Serial = object
    stubs["c_settings_adapter"].settings = types.SimpleNamespace(vs1protocol=vs1)
    stubs["logger_util"].logger = types.SimpleNamespace(warning=warnings.append)
    stubs["optolinkvs2"].read_datapoint_ext = lambda addr, rdlen, ser: response
    stubs["optolinkvs1"].read_datapoint_ext = lambda addr, rdlen, ser: response
    saved = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    sys.path.insert(0, str(RUNTIME))
    try:
        sys.modules.pop("vs12_adapter", None)
        return importlib.import_module("vs12_adapter")
    finally:
        sys.path.remove(str(RUNTIME))
        sys.modules.pop("vs12_adapter", None)
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class ResponseMatchTest(unittest.TestCase):
    def test_matching_response_passes(self):
        w = []
        mod = load_adapter((0x01, 0x0800, bytearray(b"\x67\x00")), w)
        self.assertEqual(mod.read_datapoint_ext(0x0800, 2, None), (0x01, 0x0800, bytearray(b"\x67\x00")))
        self.assertEqual(w, [])

    def test_other_address_is_dropped(self):
        w = []
        mod = load_adapter((0x01, 0x0810, bytearray(b"\x5f\xc0")), w)
        rc, addr, data = mod.read_datapoint_ext(0x0800, 2, None)
        self.assertEqual((rc, addr, data), (mod.RETCODE_RESP_MISMATCH, 0x0800, bytearray()))
        self.assertEqual(len(w), 1)

    def test_other_length_is_dropped(self):
        w = []
        mod = load_adapter((0x01, 0x0800, bytearray(b"\x5f")), w)
        self.assertEqual(mod.read_datapoint_ext(0x0800, 2, None)[0], mod.RETCODE_RESP_MISMATCH)

    def test_error_codes_pass_through(self):
        w = []
        mod = load_adapter((0xFF, 0, bytearray()), w)
        self.assertEqual(mod.read_datapoint_ext(0x0800, 2, None)[0], 0xFF)
        self.assertEqual(w, [])

    def test_vs1_unchanged(self):
        w = []
        mod = load_adapter((0x01, 0x0800, bytearray(b"\x5f\xc0")), w, vs1=True)
        self.assertEqual(mod.read_datapoint_ext(0x0800, 2, None)[0], 0x01)


if __name__ == "__main__":
    unittest.main()
