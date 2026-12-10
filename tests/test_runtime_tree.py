"""runtime/ = Upstream c1ee204 plus alle Produktions-Patches als Commits.

Prüft, dass jeder bisherige Laufzeit-Patcher auf runtime/ nichts mehr ändert
(der Baum ist vollständig gepatcht) und dass Pumpenwächter und Lüftermodul
mit den Quellen in config/optolink-splitter/ übereinstimmen. Damit können
runtime/ und Patcher nicht unbemerkt auseinanderlaufen.
"""
import filecmp
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RUNTIME = REPO / "runtime"
TOOLS = REPO / "tools"
PROFILE = TOOLS / "optolink-apply-vdensho1-ha-profile.sh"


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), TOOLS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _profile_snippet(var):
    """Eingebetteten Python-Patch aus dem Profil-Skript lesen."""
    text = PROFILE.read_text(encoding="utf-8")
    m = re.search(r'^python3 - "\$%s" <<\'PY\'\n(.*?)\nPY$' % var, text, re.S | re.M)
    if not m:
        raise AssertionError(f"Patch für ${var} nicht im Profil-Skript gefunden")
    return m.group(1)


def _snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*.py") if "__pycache__" not in p.parts}


class RuntimeTreeTest(unittest.TestCase):
    def test_all_patchers_are_noops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "rt"
            shutil.copytree(RUNTIME, root)
            before = _snapshot(root)
            _load("optolink-apply-vs1-gfa-readonly-patch").apply(root)
            _load("optolink-apply-phased-poll-scheduler-patch").apply(root)
            for name in ("optolink-apply-link-recovery-patch", "optolink-apply-p300-runtime-patch",
                         "optolink-apply-pump-guard-patch", "optolink-apply-fan-p06-patch"):
                r = subprocess.run([sys.executable, str(TOOLS / f"{name}.py"), "--root", str(root), "--apply"],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{name}: {r.stdout}{r.stderr}")
            for var, rel in (("publisher", "homeassistant_publish.py"), ("mqtt_module", "mqtt_util.py")):
                r = subprocess.run([sys.executable, "-c", _profile_snippet(var), str(root / rel)],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{rel}: {r.stderr}")
            after = {k: v for k, v in _snapshot(root).items() if not str(k).startswith(".")}
            changed = sorted(str(k) for k in before if before[k] != after.get(k))
            self.assertEqual(changed, [], "runtime/ ist nicht vollständig gepatcht")

    def test_modules_match_config_sources(self):
        for name in ("pump_guard.py", "fan_p06.py", "takt_model.py"):
            self.assertTrue(filecmp.cmp(RUNTIME / name, REPO / "config" / "optolink-splitter" / name, shallow=False),
                            f"runtime/{name} weicht von config/optolink-splitter/{name} ab")


if __name__ == "__main__":
    unittest.main()
