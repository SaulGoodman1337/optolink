#!/usr/bin/env python3
"""optolink-tuya-local-watch: keeps Home Assistant's Tuya Local hosts current.

Independent of the Optolink port; it only shares the splitter host and the
Home Assistant token.

* Listens for Tuya LAN broadcasts (UDP 6666 plain / 6667 AES, protocol 3.1-3.4)
  and learns device id (gwId) -> IP.
* Maps every enabled ``tuya_local`` config entry to its gwId through the HA
  device registry and reads the configured host from the entry's options flow
  (flow is aborted right away).
* If a device broadcasts from a different IP than configured (confirmed twice),
  the new IP is written through the options flow. The local key is passed
  through unchanged and never logged. One fix per entry and hour at most.
  A push goes to the configured notify service.
* Publishes ``sensor.tuya_local_watch`` (state = number of devices with a
  problem) with a per-device diagnosis that the HA automation
  ``tuya_local_watchdog`` uses for its push text:
  ok, ip_korrigiert, ip_abweichend, offline_kurz, kein_broadcast, key_verdacht.

Config: /etc/optolink/tuya-local-watch.json (service only runs if present)::

    {"autofix": true, "notify": "mobile_app_pixel_8_pro"}

Token: ``$CREDENTIALS_DIRECTORY/ha-token`` (systemd LoadCredential) or
/etc/optolink/ha-token. Stdlib only plus the ``openssl`` CLI for AES-ECB.
"""
import argparse
import base64
import hashlib
import ipaddress
import json
import os
import select
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0.0"
CONFIG_FILE = "/etc/optolink/tuya-local-watch.json"
TOKEN_FILE = "/etc/optolink/ha-token"
DEFAULT_HA = "http://192.168.150.12:8123"
UDP_KEY = hashlib.md5(b"yGAdlopoPVldABfn").hexdigest()
SENSOR = "sensor.tuya_local_watch"
BROADCAST_MAX_AGE = 180      # s: broadcast counts as "device present"
KEY_SUSPECT_MIN = 10         # min offline while present -> key suspected
FIX_INTERVAL = 3600          # s between two autofixes of the same entry
EVAL_INTERVAL = 60           # s
OK_STATES = ("ok", "ip_korrigiert")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# --------------------------------------------------------------------------
# Pure helpers (unit tested)
# --------------------------------------------------------------------------
def aes_ecb(data: bytes, decrypt: bool = True) -> bytes:
    args = ["openssl", "enc", "-aes-128-ecb", "-K", UDP_KEY] + (["-d"] if decrypt else [])
    return subprocess.run(args, input=data, capture_output=True, check=False).stdout


def parse_broadcast(data: bytes):
    """Decode a Tuya 3.1-3.4 UDP discovery frame, return dict or None."""
    if data[:4] != b"\x00\x00\x55\xaa" or len(data) < 28:
        return None  # 3.5 frames (0x6699) are GCM-encrypted with an unknown key
    payload = data[20:-8]
    txt = ""
    try:
        txt = payload.decode()
    except UnicodeDecodeError:
        pass
    if "{" not in txt:
        txt = aes_ecb(payload).decode(errors="replace")
    try:
        return json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
    except ValueError:
        return None


def build_frame(obj: dict, encrypt: bool = True) -> bytes:
    """Inverse of parse_broadcast (for tests); CRC is not checked by the parser."""
    payload = json.dumps(obj).encode()
    if encrypt:
        payload = aes_ecb(payload, decrypt=False)
    body = struct.pack(">I", 0) + payload + b"\x00" * 4 + b"\x00\x00\xaa\x55"
    return b"\x00\x00\x55\xaa" + struct.pack(">III", 0, 0x13, len(body)) + body


def resolve(host):
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        try:
            return socket.gethostbyname(host)
        except OSError:
            return None


def diagnose(host_ip, broadcast_ip, broadcast_age, ha_offline, offline_min):
    """Return the diagnosis for one device (see module docstring)."""
    present = broadcast_ip is not None and broadcast_age is not None and broadcast_age < BROADCAST_MAX_AGE
    if present and host_ip and broadcast_ip != host_ip:
        return "ip_abweichend"
    if not ha_offline:
        return "ok"
    if not present:
        return "kein_broadcast"
    if offline_min >= KEY_SUSPECT_MIN:
        return "key_verdacht"
    return "offline_kurz"


# --------------------------------------------------------------------------
# Home Assistant access
# --------------------------------------------------------------------------
class HA:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token
        u = urllib.parse.urlparse(self.url)
        self.host, self.port = u.hostname, u.port or 8123

    def rest(self, method, path, body=None):
        r = urllib.request.Request(self.url + path, method=method,
                                   data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Authorization": "Bearer " + self.token,
                                            "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=60) as f:
            t = f.read().decode()
            try:
                return json.loads(t) if t else None
            except ValueError:
                return t

    def template(self, tpl):
        return self.rest("POST", "/api/template", {"template": tpl})

    # minimal websocket client, used for the device registry only
    def ws(self, cmds):
        s = socket.create_connection((self.host, self.port), timeout=60)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\n"
                       f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                       f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
            hdr = b""
            while b"\r\n\r\n" not in hdr:
                c = s.recv(1)
                if not c:
                    raise EOFError("websocket handshake")
                hdr += c
            self._recv(s)
            self._send(s, {"type": "auth", "access_token": self.token})
            if self._recv(s).get("type") != "auth_ok":
                raise RuntimeError("websocket auth failed")
            out = []
            for i, c in enumerate(cmds, 1):
                self._send(s, dict(c, id=i))
                while True:
                    r = self._recv(s)
                    if r.get("id") == i and r.get("type") == "result":
                        out.append(r.get("result"))
                        break
            return out
        finally:
            s.close()

    @staticmethod
    def _send(s, obj):
        data = json.dumps(obj).encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    @staticmethod
    def _recvn(s, n):
        buf = b""
        while len(buf) < n:
            c = s.recv(n - len(buf))
            if not c:
                raise EOFError("websocket closed")
            buf += c
        return buf

    def _recv(self, s):
        msg = b""
        while True:
            b1, b2 = self._recvn(s, 2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recvn(s, 2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recvn(s, 8))[0]
            payload = self._recvn(s, n)
            if b1 & 0x0F == 9:      # ping
                continue
            msg += payload
            if b1 & 0x80:
                return json.loads(msg)

    # tuya_local specifics ------------------------------------------------
    def _flow_defaults(self, flow):
        out = {}
        for fld in flow.get("data_schema") or []:
            d = fld.get("default", (fld.get("description") or {}).get("suggested_value"))
            if d is not None:
                out[fld["name"]] = d
        return out

    def _abort(self, flow_id):
        try:
            self.rest("DELETE", "/api/config/config_entries/options/flow/" + flow_id)
        except (urllib.error.URLError, OSError):
            pass

    def read_host(self, entry_id):
        f = self.rest("POST", "/api/config/config_entries/options/flow", {"handler": entry_id})
        try:
            return self._flow_defaults(f).get("host")
        finally:
            if f.get("flow_id"):
                self._abort(f["flow_id"])

    def set_host(self, entry_id, new_host):
        f = self.rest("POST", "/api/config/config_entries/options/flow", {"handler": entry_id})
        fid = f.get("flow_id")
        try:
            data = self._flow_defaults(f)
            data["host"] = new_host
            r = self.rest("POST", "/api/config/config_entries/options/flow/" + fid, data)
            if r.get("type") in ("create_entry", "abort"):
                fid = None
            return r.get("type"), (r.get("errors") or r.get("reason"))
        finally:
            if fid:
                self._abort(fid)

    def tuya_local_entries(self):
        entries = self.rest("GET", "/api/config/config_entries/entry?domain=tuya_local") or []
        devices, = self.ws([{"type": "config/device_registry/list"}])
        out = {}
        for e in entries:
            if e.get("disabled_by"):
                continue
            for d in devices:
                if e["entry_id"] not in d.get("config_entries", []):
                    continue
                gw = [i[1] for i in d.get("identifiers", []) if i[0] == "tuya_local"]
                if gw:
                    out[e["entry_id"]] = {"gwId": gw[0], "device_id": d["id"],
                                          "name": d.get("name_by_user") or d.get("name") or e["title"]}
        return out

    def device_offline(self, device_id):
        t = ("{% set e = device_entities('" + device_id + "') | list %}"
             "{{ e | reject('is_state', 'unavailable') | list | count }}/{{ e | count }}")
        ok, total = str(self.template(t)).split("/")
        return int(total) > 0 and int(ok) == 0

    def notify(self, service, title, message):
        if not service:
            return
        try:
            self.rest("POST", "/api/services/notify/" + service,
                      {"title": title, "message": message, "data": {"tag": "tuya-local-watch"}})
        except (urllib.error.URLError, OSError) as ex:
            log("notify failed:", ex)


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------
def read_token():
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    path = os.path.join(cred, "ha-token") if cred else TOKEN_FILE
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def load_config(path=CONFIG_FILE):
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        cfg = {}
    cfg.setdefault("autofix", True)
    cfg.setdefault("notify", "mobile_app_pixel_8_pro")
    cfg.setdefault("ha_url", DEFAULT_HA)
    return cfg


def state_path():
    return os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/optolink-tuya-local-watch"), "state.json")


def load_state():
    try:
        with open(state_path(), encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    st.setdefault("seen", {})
    st.setdefault("last_fix", {})
    st.setdefault("fixes", [])
    return st


def save_state(st):
    p = state_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(st, fh, indent=1)
    os.replace(p + ".tmp", p)


def open_udp():
    socks = []
    for port in (6666, 6667):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", port))
        socks.append(s)
    return socks


def run(cfg, dry=False):
    ha = HA(cfg["ha_url"], read_token())
    autofix = bool(cfg["autofix"]) and not dry
    st = load_state()
    seen = st["seen"]
    socks = open_udp()
    entries, hosts = {}, {}
    t_entries = t_hosts = 0.0
    t_eval = time.time() - EVAL_INTERVAL + 30   # first evaluation after 30 s of listening
    mismatch, offline_since = {}, {}
    log("optolink-tuya-local-watch", VERSION, "autofix" if autofix else "diagnose only")
    while True:
        ready, _, _ = select.select(socks, [], [], 2)
        for s in ready:
            data, addr = s.recvfrom(4096)
            j = parse_broadcast(data)
            if j and j.get("gwId"):
                seen[j["gwId"]] = {"ip": addr[0], "version": j.get("version"),
                                   "productKey": j.get("productKey"), "t": time.time()}
        now = time.time()
        if now - t_eval < EVAL_INTERVAL:
            continue
        t_eval = now
        try:
            if now - t_entries > 300:
                entries = ha.tuya_local_entries()
                t_entries = now
            if now - t_hosts > 6 * 3600 or set(entries) - set(hosts):
                hosts = {eid: ha.read_host(eid) for eid in entries}
                t_hosts = now
            geraete, problems = [], 0
            for eid, e in entries.items():
                host = hosts.get(eid)
                b = seen.get(e["gwId"])
                bip = b["ip"] if b else None
                age = int(now - b["t"]) if b else None
                off = ha.device_offline(e["device_id"])
                if off:
                    offline_since.setdefault(eid, now)
                else:
                    offline_since.pop(eid, None)
                off_min = int((now - offline_since[eid]) / 60) if eid in offline_since else 0
                diag = diagnose(resolve(host), bip, age, off, off_min)
                if diag == "ip_abweichend":
                    mismatch[eid] = mismatch.get(eid, 0) + 1
                    if mismatch[eid] >= 2 and autofix and now - st["last_fix"].get(eid, 0) > FIX_INTERVAL:
                        typ, err = ha.set_host(eid, bip)
                        st["last_fix"][eid] = now
                        rec = {"t": time.strftime("%Y-%m-%d %H:%M"), "geraet": e["name"], "alt": host,
                               "neu": bip, "ergebnis": typ, "fehler": err}
                        st["fixes"] = st["fixes"][-19:] + [rec]
                        log("autofix", rec)
                        if typ == "create_entry":
                            hosts[eid] = bip
                            diag = "ip_korrigiert"
                            mismatch.pop(eid, None)
                            ha.notify(cfg["notify"], "Tuya Local: IP korrigiert",
                                      f"{e['name']}: {host} -> {bip} automatisch eingetragen. "
                                      "Bitte DHCP-Reservierung prüfen.")
                        else:
                            ha.notify(cfg["notify"], "Tuya Local: IP-Korrektur fehlgeschlagen",
                                      f"{e['name']}: neue IP {bip}, eingetragen {host}. Fehler: {err}")
                else:
                    mismatch.pop(eid, None)
                if diag not in OK_STATES:
                    problems += 1
                geraete.append({"name": e["name"], "gwId": e["gwId"], "host": host, "broadcast_ip": bip,
                                "broadcast_alter_s": age, "version": (b or {}).get("version"),
                                "ha_offline": off, "offline_min": off_min, "diagnose": diag})
            known = {e["gwId"] for e in entries.values()}
            andere = [{"gwId": k, "ip": v["ip"], "productKey": v.get("productKey"),
                       "version": v.get("version"), "alter_s": int(now - v["t"])}
                      for k, v in seen.items() if k not in known and now - v["t"] < 3600]
            attrs = {"friendly_name": "Tuya Local Überwachung", "icon": "mdi:lan-check",
                     "geraete": geraete, "nur_cloud_lokal_erreichbar": andere,
                     "letzte_korrekturen": st["fixes"][-5:], "autofix": autofix, "version": VERSION,
                     "aktualisiert": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            if dry:
                print(json.dumps({"state": problems, **attrs}, indent=1, ensure_ascii=False))
                return 0
            ha.rest("POST", "/api/states/" + SENSOR, {"state": str(problems), "attributes": attrs})
            save_state(st)
        except (urllib.error.URLError, OSError, EOFError, RuntimeError, ValueError, KeyError) as ex:
            log("error:", type(ex).__name__, ex)


def self_test():
    obj = {"ip": "192.168.150.243", "gwId": "bf5b46578beade89ebcmv6", "active": 2,
           "encrypt": True, "productKey": "bohw12nalv8nq1n1", "version": "3.4"}
    for enc in (True, False):
        got = parse_broadcast(build_frame(obj, encrypt=enc))
        assert got == obj, (enc, got)
    assert parse_broadcast(b"\x00\x00\x66\x99" + b"\x00" * 40) is None
    assert diagnose("1.2.3.4", "1.2.3.5", 5, False, 0) == "ip_abweichend"
    assert diagnose("1.2.3.4", "1.2.3.4", 5, True, 12) == "key_verdacht"
    assert diagnose("1.2.3.4", None, None, True, 30) == "kein_broadcast"
    assert diagnose("1.2.3.4", "1.2.3.4", 5, False, 0) == "ok"
    print("optolink-tuya-local-watch self-test OK")
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--self-test", action="store_true", help="decoder/diagnosis self-test and exit")
    p.add_argument("--dry", action="store_true", help="listen 30 s, print one evaluation, change nothing")
    p.add_argument("--config", default=CONFIG_FILE)
    a = p.parse_args()
    if a.self_test:
        return self_test()
    return run(load_config(a.config), dry=a.dry)


if __name__ == "__main__":
    sys.exit(main())
