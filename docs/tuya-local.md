# Tuya Local zuverlässig betreiben

Stand 09.12.2026. Gilt für die HACS-Integration [Tuya Local](https://github.com/make-all/tuya-local)
(make-all) in Home Assistant. Hat mit dem Optolink-Port nichts zu tun, nutzt nur den
Splitter-Host und dessen HA-Token.

## Bausteine

| Baustein | Wo | Aufgabe |
|---|---|---|
| `optolink-tuya-local-watch` | Splitter-Host, `tools/optolink-tuya-local-watch.py`, Unit `optolink-tuya-local-watch.service` | lernt Geräte-ID → IP aus den Tuya-LAN-Broadcasts, korrigiert nach IP-Wechsel den Host im `tuya_local`-Eintrag, veröffentlicht `sensor.tuya_local_watch` |
| Automation `tuya_local_watchdog` | HA, `config/optolink-splitter/homeassistant-tuya-local-watchdog.yaml` | Reload des Eintrags nach 3 min `unavailable`, Push nach weiteren 5 min, Push bei Wiederkehr |
| Helfer `input_text.tuya_local_gemeldet` | HA | merkt sich, welche Geräte schon gemeldet sind (keine Push-Wiederholung) |
| Statuskarte | Dashboard Heizung-DEV → Diagnose, Übersicht → Garage | Tabelle je Gerät, Offline-Hinweis |

## Watch-Dienst

* Hört UDP 6666 (Protokoll 3.1, Klartext) und 6667 (3.2–3.4, AES-ECB mit dem
  öffentlichen Schlüssel `md5("yGAdlopoPVldABfn")`, entschlüsselt über die `openssl`-CLI).
  Protokoll 3.5 sendet auf 7000 mit GCM und wird nicht ausgewertet.
* Ordnet jeden aktiven `tuya_local`-Eintrag über die Device-Registry (`identifiers`
  `["tuya_local", gwId]`) einer Geräte-ID zu. Den eingetragenen Host liest er aus dem
  Options-Flow (Formular-Default), der Flow wird sofort abgebrochen.
* Sendet ein Gerät zweimal hintereinander von einer anderen IP als eingetragen, schreibt
  der Dienst die neue IP über denselben Options-Flow. Alle übrigen Felder (Local Key,
  Protokoll, poll_only) werden unverändert aus den Defaults übernommen und nie geloggt.
  Höchstens eine Korrektur pro Eintrag und Stunde, danach Push.
* `sensor.tuya_local_watch`: Zustand = Anzahl Geräte mit Problem. Attribute
  `geraete` (je Gerät `diagnose`), `nur_cloud_lokal_erreichbar` (Tuya-Geräte im LAN, die
  noch nicht in Tuya Local sind), `letzte_korrekturen`, `autofix`, `aktualisiert`.
  Per REST gesetzt, nach einem HA-Neustart spätestens nach 60 s wieder da.

| Diagnose | Bedeutung |
|---|---|
| `ok` | HA hat Verbindung |
| `ip_abweichend` | Broadcast von anderer IP als eingetragen, Korrektur läuft |
| `ip_korrigiert` | gerade automatisch korrigiert |
| `offline_kurz` | HA offline, Gerät sendet Broadcasts, unter 10 min |
| `key_verdacht` | HA seit ≥ 10 min offline, Gerät sendet von der eingetragenen IP → Local Key vermutlich geändert (Gerät neu gekoppelt) |
| `kein_broadcast` | HA offline und seit > 3 min kein Broadcast → Strom/WLAN |

Konfiguration `/etc/optolink/tuya-local-watch.json` (ohne Datei startet der Dienst nicht):

```json
{"autofix": true, "notify": "mobile_app_pixel_8_pro"}
```

Prüfen: `systemctl status optolink-tuya-local-watch`, `journalctl -u optolink-tuya-local-watch`,
`sudo optolink-tuya-local-watch --dry` (30 s lauschen, eine Auswertung ausgeben, nichts ändern).

## Was der Dienst nicht kann

* **Neuer Local Key:** Tuya Local holt ihn nicht selbst nach. Bei `key_verdacht` in HA
  unter Tuya Local das Gerät per „Cloud-Login“ neu einlesen (Smart-Life-Benutzercode + QR).
  Automatisches Nachladen ginge nur über ein iot.tuya.com-Entwicklerkonto.
* **Batteriegeräte ohne Hub** schlafen und sind lokal nicht erreichbar.
* **DHCP-Reservierung** bleibt die erste Verteidigungslinie; der Dienst ist das Netz darunter.
