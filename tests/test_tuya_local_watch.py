"""Tests for tools/optolink-tuya-local-watch.py (broadcast decoder, diagnosis)."""
import importlib.util
import shutil
from pathlib import Path
import unittest

SRC = Path(__file__).resolve().parents[1] / "tools" / "optolink-tuya-local-watch.py"
SPEC = importlib.util.spec_from_file_location("optolink_tuya_local_watch", SRC)
tw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tw)

# Field set as broadcast by the garage camera on 2026-12-09 (protocol 3.4)
CAM = {"ip": "", "gwId": "bf5b46578beade89ebcmv6", "active": 2, "ablilty": 0,
       "encrypt": True, "productKey": "bohw12nalv8nq1n1", "version": "3.4"}


@unittest.skipUnless(shutil.which("openssl"), "openssl CLI required")
class BroadcastTest(unittest.TestCase):
    def test_encrypted_roundtrip(self):
        self.assertEqual(tw.parse_broadcast(tw.build_frame(CAM, encrypt=True)), CAM)

    def test_plain_v31(self):
        self.assertEqual(tw.parse_broadcast(tw.build_frame(CAM, encrypt=False)), CAM)

    def test_v35_and_garbage_ignored(self):
        self.assertIsNone(tw.parse_broadcast(b"\x00\x00\x66\x99" + b"\x00" * 60))
        self.assertIsNone(tw.parse_broadcast(b"\x00\x00\x55\xaa" + b"\x01" * 40))
        self.assertIsNone(tw.parse_broadcast(b""))


class DiagnoseTest(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(tw.diagnose("192.168.150.243", "192.168.150.243", 4, False, 0), "ok")

    def test_ip_changed_wins_even_if_online(self):
        self.assertEqual(tw.diagnose("192.168.150.243", "192.168.150.77", 4, False, 0), "ip_abweichend")
        self.assertEqual(tw.diagnose("192.168.150.243", "192.168.150.77", 4, True, 20), "ip_abweichend")

    def test_stale_broadcast_is_not_an_ip_change(self):
        self.assertEqual(tw.diagnose("192.168.150.243", "192.168.150.77", 999, True, 20), "kein_broadcast")

    def test_offline_present(self):
        self.assertEqual(tw.diagnose("10.0.0.1", "10.0.0.1", 10, True, 3), "offline_kurz")
        self.assertEqual(tw.diagnose("10.0.0.1", "10.0.0.1", 10, True, 10), "key_verdacht")

    def test_offline_absent(self):
        self.assertEqual(tw.diagnose("10.0.0.1", None, None, True, 1), "kein_broadcast")

    def test_resolve_literal(self):
        self.assertEqual(tw.resolve("192.168.150.243"), "192.168.150.243")
        self.assertIsNone(tw.resolve(None))


if __name__ == "__main__":
    unittest.main()
