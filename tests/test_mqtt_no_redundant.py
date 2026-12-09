"""runtime/mqtt_util.py: mqtt_no_redundant mit Auffrischung und Reset bei Verbindung,
/set-Topics der Module ohne Fehlermeldung."""
import importlib
import sys
import types
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"


def load_mqtt_util(warnings):
    stubs = {
        "paho": types.ModuleType("paho"),
        "paho.mqtt": types.ModuleType("paho.mqtt"),
        "paho.mqtt.client": types.ModuleType("paho.mqtt.client"),
        "c_settings_adapter": types.ModuleType("c_settings_adapter"),
        "logger_util": types.ModuleType("logger_util"),
        "c_polllist": types.ModuleType("c_polllist"),
    }
    stubs["c_settings_adapter"].settings = types.SimpleNamespace(
        mqtt_no_redundant=True, mqtt_topic="openv", mqtt_listen="openv/cmnd")
    noop = lambda *a, **k: None  # noqa: E731
    stubs["logger_util"].logger = types.SimpleNamespace(
        debug=noop, info=noop, error=noop, warning=lambda msg: warnings.append(msg))
    stubs["c_polllist"].poll_list = types.SimpleNamespace(find_datapoint_by_name=lambda name: None)
    saved = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    sys.path.insert(0, str(RUNTIME))
    try:
        sys.modules.pop("mqtt_util", None)
        return importlib.import_module("mqtt_util")
    finally:
        sys.path.remove(str(RUNTIME))
        sys.modules.pop("mqtt_util", None)
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class NoRedundantTest(unittest.TestCase):
    def setUp(self):
        self.warnings = []
        self.mu = load_mqtt_util(self.warnings)
        self.sent = []
        self.mu.mqtt_client = types.SimpleNamespace(
            publish=lambda t, v, qos=0, retain=False: self.sent.append((t, v)))

    def test_unchanged_values_are_suppressed(self):
        for v in ("1", "1", "2", "2"):
            self.mu.publish_smart("openv/a", v)
        self.assertEqual(self.sent, [("openv/a", "1"), ("openv/a", "2")])

    def test_refresh_after_interval(self):
        self.mu.publish_smart("openv/a", "1")
        self.mu.recent_times["openv/a"] -= self.mu.NO_REDUNDANT_REFRESH_S + 1
        self.mu.publish_smart("openv/a", "1")
        self.assertEqual(len(self.sent), 2)

    def test_reconnect_resends_everything(self):
        self.mu.publish_smart("openv/a", "1")
        client = types.SimpleNamespace(publish=lambda *a, **k: None, subscribe=lambda *a, **k: None)
        self.mu.on_connect(client, None, None, 0, None)
        self.mu.publish_smart("openv/a", "1")
        self.assertEqual(len(self.sent), 2)

    def test_module_set_topics_are_not_warnings(self):
        self.mu.handle_set_topic("openv/pump_guard/kurve_aktiv/set", b"ON")
        self.mu.handle_set_topic("openv/fan_p06/enabled/set", b"ON")
        self.assertEqual(self.warnings, [])
        self.mu.handle_set_topic("openv/gibtsnicht/set", b"1")
        self.assertEqual(len(self.warnings), 1)


if __name__ == "__main__":
    unittest.main()
