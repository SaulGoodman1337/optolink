# Home-Assistant-Modell

## 1. Quelle der Entities

Die Datei

```text
config/optolink-splitter/vdensho1-20c2-wb2a-homeassistant.py
```

ist die produktive Discovery-/Poll-Definition. Beim Aktivieren wird sie als

```text
/opt/optolink/homeassistant_poll_list.py
```

installiert.

Der Gerätepräfix lautet:

```text
vitodens_200_wb2a_
```

Dadurch entstehen beispielsweise:

```text
sensor.vitodens_200_wb2a_kesseltemperatur
number.vitodens_200_wb2a_warmwasser_solltemperatur
sensor.vitodens_200_wb2a_systemzeit_anzeige
```

## 2. Aufbau der Profil-Datei

`poll_list["domains"]` enthält Home-Assistant-Domainblöcke.

Ein Block definiert gemeinsame Discovery-Eigenschaften wie:

- `domain`;
- Einheit und Device Class;
- Icon;
- Wertebereich;
- Templates;
- Command Topic;
- Entity Category.

Darunter gibt es zwei grundsätzliche Quellen.

### `poll`

Der Splitter liest den Datenpunkt selbst.

Typisches numerisches Beispiel:

```python
("NORMAL", "warmwasser_solltemperatur", 0x6300, 1, 1, False)
```

Bedeutung:

- Poll-Gruppe;
- interner Datenpunktname;
- Optolink-Adresse;
- Länge;
- Skalierung bzw. Format;
- je nach Datentyp weitere Decoder-Parameter.

Formatierte Datenpunkte verwenden statt einer numerischen Skalierung beispielsweise
`"raw"`, `"vdatetime"` oder `"schedvdens"`.

### `nopoll`

Die Entity bekommt ihren Zustand von einem anderen MQTT-Produzenten. Beispiele:

- Maintenance API;
- Schedule Manager;
- Party Emulator;
- Clock Sync;
- Service-Program Manager (Befüllen / Entlüften).

Damit kann Home Assistant einen einheitlichen Geräteknoten darstellen, obwohl ein Teil der Zustände nicht direkt vom Poll-Loop stammt.

### MQTT-Zustände nach einem Home-Assistant-Neustart

Der produktive Profil-Helper setzt bei Neuinstallation und `update`
`mqtt_retain = True` in `/opt/optolink/settings_ini.py`.
Damit speichert der MQTT-Broker zuletzt veröffentlichte Messwerte, auch
für `ONCE`-Parameter wie D3, D4, C5 und C6. Home Assistant erhält diese
Werte nach einem Neustart erneut, ohne zusätzliche Optolink-Lesevorgänge.
Die Discovery- und Availability-Mechanismen bleiben unverändert.

Der Helper erstellt vorher ein Backup der Einstellungen, übernimmt vorhandene
MQTT-Verbindungsdaten und validiert die Änderung. Ein fehlgeschlagener
Konfigurationsschritt aktiviert den bestehenden Profil-Rollback.

Prüfung im LXC nach dem Update:

```bash
grep '^mqtt_retain' /opt/optolink/settings_ini.py
# Erwartet: mqtt_retain = True
```

Der Splitter muss nach der Aktivierung mindestens einmal erfolgreich
einen State veröffentlichen, damit ein retained Wert im Broker liegt.

## 3. Poll-Gruppen

| Gruppe | Zweck |
| --- | --- |
| `ONCE` | einmal beim Prozessstart |
| `FAST` | jeder vollständige Poll-Zyklus |
| `NORMAL` | etwa jeder fünfte FAST-Zyklus |
| `DIAG` | interne Reglerdiagnostik |
| `SLOW` | langsam veränderliche Sensor-/Konfigurationswerte |
| `RARE` | Zähler, Fehlerhistorie, Systemzeit und ähnliche Langzeitwerte |
| `DISABLED` | nicht produktiv abfragen |

Der lokale Scheduler-Patch verteilt die langsameren Gruppen über ihre Periode, damit keine großen Request-Bursts entstehen.

## 4. Schreibbare Entities

Eine schreibbare HA-Entity ist nur dann produktiv enthalten, wenn der adressierte Vorgang begrenzt und für diese Anlage vertretbar ist.

Beispiele:

| Entity-Funktion | Adresse / Mechanismus |
| --- | --- |
| Raum Tag | `0x2306` |
| Raum reduziert | `0x2307` |
| Party-Soll | `0x2308` |
| Betriebsart | `0x2323` |
| WW Tag | `0x6300` |
| WW 2. Sollwert / Nacht | Codieradresse 58 → `0x6758` |
| Zirkulationsintervall | `0x6773` |
| Zeitprogramme | über Schedule Manager |
| Wartung | über Maintenance API |
| Party | über Party Emulator |
| Entlüftungsprogramm | Codieradresse 2F / `0x572F=1`, über Service-Program Manager |
| Befüllungsprogramm | Codieradresse 2F / `0x572F=2`, über Service-Program Manager |

Komplexe Operationen werden **nicht** direkt aus einem HA-Template auf den Bus geschrieben, sondern über einen spezialisierten Dienst mit Validierung und Readback geführt.

## 5. Warmwasser Tag / Nacht

Die produktiven Reglerwerte sind:

- `0x6300`: normaler Warmwasser-Sollwert;
- `0x6758`: Codieradresse 58, zweiter Trinkwassertemperatur-Sollwert.

Die bestehende Entity-ID des zweiten Sollwerts bleibt aus Kompatibilitätsgründen:

```text
number.vitodens_200_wb2a_warmwasser_solltemperatur_reduziert
```

Das Dashboard bezeichnet sie als **Warmwasser Nachttemperatur**. Fachlich ist es der zweite WW-Sollwert; die WB2A verwendet ihn im Original-Zeitprogramm für die dafür vorgesehene Warmwasser-Phase.

## 6. Befüllungs- und Entlüftungsprogramm

Die WB2A-Servicefunktion **Codieradresse 2F / Optolink `0x572F`** wird über einen eigenen Guarded Manager in Home Assistant abgebildet.

Entities:

```text
switch.vitodens_200_wb2a_entlueftungsprogramm
switch.vitodens_200_wb2a_befuellungsprogramm
sensor.vitodens_200_wb2a_serviceprogramm_status
```

Controllerzustände:

- `0` = aus;
- `1` = Entlüftungsprogramm;
- `2` = Befüllungsprogramm.

Obwohl Home Assistant zwei Schalter zeigt, existiert im Controller nur ein gemeinsames Drei-Zustands-Register. `optolink-service-programs` verhindert deshalb widersprüchliche Zustände und verifiziert jede Änderung über einen neuen Read von `0x572F`.

**Hardware-Verifikation 06.10.2026:** Beide produktiven Übergänge wurden auf der realen VDensHO1 / 20C2 / SW03 / WB2A erfolgreich getestet. Sowohl `0 → 1 → 0` (Entlüften) als auch `0 → 2 → 0` (Befüllen) funktionierten und wurden durch Controller-Readback bestätigt.

Das Dashboard enthält zusätzlich Sicherheits-/Ablaufinformationen aus der WB2A-Serviceanleitung. Die HA-Schalter ersetzen nicht die dort beschriebenen mechanischen und hydraulischen Arbeitsschritte.

## 7. Systemzeit-Diagnose

Der Controller liefert seine Zeit über `0x088E`.

HA-Entities:

```text
sensor.vitodens_200_wb2a_systemzeit_anzeige
sensor.vitodens_200_wb2a_systemzeit_abweichung
sensor.vitodens_200_wb2a_systemzeit_sync_status
```

- **Systemzeit Anzeige**: tatsächlicher Controller-Read;
- **Abweichung**: beim letzten Clock-Sync gemessene Differenz zur Hostzeit;
- **Sync Status**: Synchron, Korrigiert, Nur geprüft oder Fehler.

## 8. Befüllungs- und Entlüftungsschalter

Home Assistant stellt das gemeinsame Controllerregister `0x572F` als zwei
bedienbare Schalter dar:

```text
switch.vitodens_200_wb2a_entlueftungsprogramm
switch.vitodens_200_wb2a_befuellungsprogramm
sensor.vitodens_200_wb2a_serviceprogramm_status
```

Die Schalter schreiben nicht direkt auf den Splitter. Ihre Topics führen zu
`optolink-service-programs`, das den aktuellen Modus liest, den gewünschten
Zielwert 0/1/2 schreibt und den Controllerzustand erneut verifiziert.

Da beide Schalter dasselbe Drei-Zustands-Register repräsentieren, kann nur ein
Serviceprogramm aktiv sein. Der Dienst verhindert außerdem, dass ein OFF-Befehl
des bereits inaktiven Schalters das jeweils andere aktive Programm beendet.

Die Diagnose-Ansicht enthält für beide Schalter einen Bestätigungsdialog sowie
einen Info-Dialog mit Ablauf und Sicherheitshinweisen aus der WB2A-
Serviceanleitung.

## 9. Zeitprogramm-Editor

Home Assistant schreibt die 8-Byte-Blöcke nicht direkt.

UI-Ablauf:

```text
HA Editor
  -> staging topics
  -> optolink-schedule-manager
  -> Validierung des gesamten Tages
  -> 8-Byte Write
  -> bytegenauer Readback
  -> bei Fehler Restore des Originals
```

Die `select`-/`time`-/`switch`-Entities im Editor sind daher Staging-State und keine direkten Controllerregister.

## 9a. Raumregelung

Die Ansicht **Raumregelung** im Dashboard steuert `optolink-room-control`:
Ein/Aus, Phase laut Zeitprogramm mit Tages-/Nachttemperatur, Toleranz nach unten/oben um diesen Sollwert, Verstärkung, maximale Korrektur und
die Mittelung mehrerer Sensoren. Welche Sensoren einfließen, legt das
HA-Label „Optolink Raumregelung“ fest; das zugehörige Paket ist
`config/optolink-splitter/homeassistant-room-control-package.yaml`.
Vollständige Beschreibung: [raumregelung.md](raumregelung.md).

## 9a2. Therme bei CO-/Gasalarm abschalten

Blueprint `config/optolink-splitter/homeassistant-blueprints/therme_gas_co_alarm.yaml`:
Push aufs Handy, Betriebsart Abschalt, Sperre bis zum manuellen Aufheben,
Feld für ein späteres Gas-Absperrventil. Dashboard: Hinweis in der
Kopfzeile, Abschnitt „Gas-/CO-Schutz“ in der Diagnose.
Vollständige Beschreibung: [gasalarm.md](gasalarm.md).

## 9a3. Kamin

Blueprints `kamin_erkennung.yaml` (Kamin brennt?) und `kamin_raum_pause.yaml`
(je Raum: Pause, solange warm genug, sonst heizen) in
`config/optolink-splitter/homeassistant-blueprints/`. Die Raumregelung lässt
EG-Sensoren mit Label „Optolink Kamin EG“ weg, solange der Kamin brennt.
Dashboard: Abschnitt „Kamin“ in der Ansicht Raumregelung.
Vollständige Beschreibung: [kamin.md](kamin.md).

## 9b. MAG-Druck per BLE-Reifendruckkappe

Eine Bluetooth-TPMS-Ventilkappe (Spedal / Shenzhen Xlink, ITPMS-Format)
sitzt auf dem Gas-Schraderventil des Ausdehnungsgefäßes. Die Kappe misst die
Gasseite: Liegt der Wasserdruck über dem MAG-Vordruck, zeigt sie den
**Anlagendruck**, sonst den **Vordruck**. Die Drücke addieren sich nicht, die
Membran gleicht beide Seiten aus. Die WB2A selbst hat keinen
Anlagendrucksensor, die Kappe ist damit der einzige Druckwert in HA.

Empfang über die Bluetooth-Proxys von Home Assistant. Der Dienst
`optolink-mag-tpms` (Splitter-Host) abonniert per HA-Websocket
`bluetooth/subscribe_advertisements`, dekodiert die konfigurierten Kappen und
legt per MQTT-Discovery ein eigenes Gerät an:

| Entity | Inhalt |
|---|---|
| `sensor.mag_druck` | Druck in bar (Überdruck) |
| `sensor.mag_temperatur` | Temperatur an der Kappe |
| `sensor.mag_batterie`, `sensor.mag_batterie_spannung` | Knopfzelle (Diagnose) |
| `sensor.mag_rssi`, `sensor.mag_empfaenger`, `sensor.mag_zuletzt` | Empfang (Diagnose) |
| `sensor.mag_status` | Statusbyte roh (Diagnose) |

Auswertung (eigenes Topic `…/tpms/mag/auswertung`, rollendes 24-h-Fenster,
eine Probe pro Minute, gespeichert in `/var/lib/optolink-mag-tpms`):

| Entity | Inhalt |
|---|---|
| `sensor.mag_druck_min`, `sensor.mag_druck_max` | Druck-Minimum/-Maximum 24 h |
| `sensor.mag_druck_kalt`, `sensor.mag_druck_warm` | Median-Druck bei der tiefsten bzw. höchsten Kappentemperatur (±1 K) |
| `sensor.mag_druckhub` | Druck warm − Druck kalt |
| `sensor.mag_hub_pro_10k` | Druckhub je 10 K Temperaturänderung (erst ab 10 K Spanne) |
| `sensor.mag_temp_kalt`, `sensor.mag_temp_warm`, `sensor.mag_proben` | Diagnose |

Erst nach einer Stunde Daten gibt es Werte. Ein gesundes MAG hält den
Druckanstieg beim Aufheizen klein; das Dashboard wertet `hub_pro_10k` grob aus
(bis 0,15 bar/10 K unauffällig, bis 0,3 erhöht, darüber Vordruck prüfen).
Das sind Richtwerte, keine Herstellerangabe; die Kappentemperatur ist die
MAG-Temperatur, nicht der Vorlauf.

Ohne Empfang für `stale_minutes` (Standard 360) werden die Entities
`unavailable`.

Konfiguration `/etc/optolink/mag-tpms.json` (fehlt sie, bleibt der Dienst aus):

```json
{
  "sensors": [{"address": "AA:BB:CC:DD:EE:01", "id": "mag", "name": "MAG Ausdehnungsgefäß"}],
  "stale_minutes": 360
}
```

`ha_url` ist optional (Standard: Port 8123 auf dem MQTT-Broker-Host). Das
HA-Token bleibt in `/etc/optolink/ha-token` (root 600) und wird per systemd
`LoadCredential` übergeben.

Format (Herstellerkennung 0x00AC, Service-UUID 0xFBB0, 15 Byte):
Byte 0 Batterie `b0 * 0,01 + 1,22 V`, Byte 1 Druck `roh * 0,03144 bar`,
Byte 2 Temperatur `b2 − 55 °C`, Byte 3 Status, Byte 9–14 MAC rückwärts.
Live geeicht am 2026-11-26: Kappe 1,23 bar, Manometer ca. 1,3 bar. Die
HACS-Integration „TPMS_BLE“ zeigt bei diesen Kappen 0 bar, weil Byte 6
`0xFF` statt 0/1 ist und sie dann auf eine Altformel ausweicht.

Dashboard: Kachel **Druck (MAG)** in der Statuszeile der Hauptseite, Abschnitt
**Ausdehnungsgefäß (MAG)** in der Ansicht Diagnose (7-Tage-Verlauf,
Tagesminimum/-maximum über 30 Tage, Kalt/Warm-Check mit Bewertung, Warnung unter 1,0 bar, ohne Empfang oder
bei schwacher Batterie).

Vordruck prüfen: Kappenventil unter dem MAG schließen, MAG-Wasserseite
drucklos machen, dann zeigt die Kappe den echten Vordruck. Faustwert:
statische Höhe in m / 10 + 0,2 bar; Fülldruck kalt etwa 0,3 bar darüber.

## 9c. Abgleich-Assistent (hydraulischer Abgleich)

Hilft beim hydraulischen Abgleich über die Voreinstellringe der Thermostatventile.
Die Ringe dreht man von Hand; der Dienst `optolink-abgleich` sagt je Heizkörper,
ob der Ring eine Stufe höher (**+1**), kleiner (**−1**) oder so bleiben soll (**OK**).

Datenquellen (nur lesend, aus der Home-Assistant-Historie, Fenster 48 h):

- Ventilöffnung der smarten Thermostate (`sensor.<raum>_ventil_offnungsgrad`)
- Soll und Ist (Climate-Entity, optional ein Wandsensor als Ist)
- Heizkreispumpe `binary_sensor.vitodens_200_wb2a_heizkreis_m1_pumpe_ausgang`:
  nur Zeit mit laufender Pumpe zählt.

Kennzahlen je Heizkörper (Gerät „Hydraulischer Abgleich“): Ventil Mittel, Anteil
ganz offen (≥ 90 %), Ist − Soll, Zeit > 0,5 K unter Soll, Aufheizrate, ausgewertete
Heizstunden, Empfehlung + Begründung. Regeln:

| Empfehlung | Bedingung (mind. 12 Heizstunden) |
|---|---|
| +1 | Ventil ≥ 50 % der Zeit ganz offen **und** ≥ 25 % der Zeit unter Soll, oder Ventil Ø ≥ 75 % und ≥ 15 % unter Soll |
| −1 | Ventil Ø ≤ 20 % und höchstens 5 % der Zeit unter Soll |
| OK | sonst |

Thermostate mit Soll ≥ 28 °C (zwangsweise offen) werden gegen den aktuellen
Raumsoll der Therme bewertet, nur über die Temperatur. `sensor.abgleich_gesamt_status`
meldet *Heizkurve zu niedrig* (≥ 60 % der Räume +1) bzw. *Heizkurve kann runter*
(alle Ventile Ø < 50 %), dann zuerst die Heizkurve anpassen.

Je Heizkörper gibt es `number.abgleich_<id>_voreinstellung`: aktuelle Ringstufe
eintragen. Jede Änderung startet die Auswertung dieses Heizkörpers neu, damit jede
±1-Stufe für sich beurteilt wird. Dashboard-Ansicht **Abgleich** (auch einzeln als `config/optolink-splitter/homeassistant-abgleich-view.json` für eigene Dashboards).

### Offset-Regler (automatischer Abgleich über Thermostat-Offset)

Sind alle Ringe voll offen (Stufe 8), erledigt der Dienst den hydraulischen Abgleich über den
**Temperatur-Offset der Thermostate**. Bewertet wird mit dem Raumtemperatursensor des Raums
(`temperature`), ohne Sensor mit dem Thermostat-Messwert.

Voreinstellung (Ring am Ventileinsatz): Skala 1–8, **8 = voll offen**, 1 = stärkste Drosselung.
Ventile mit anderer Skala (z. B. 1–6) bekommen in der Raum-Config `"ring_max": 6`; die höchste
Stufe ist immer voll offen, das Stufenfeld im Dashboard geht dann nur bis dahin.
Ringe mit „N“ (z. B. Danfoss RA-N, 1–7 + N): N ist voll offen und wird als nächsthöhere Zahl
eingetragen (`"ring_max": 8`, N = 8).
Ventile ohne Voreinstellung (z. B. Unterteil Serie „A“, nur auf/zu über das Thermostat) bekommen
`"ring_fest": true`: keine Ring-Empfehlung, der Raum wird nur über den Offset abgeglichen.
Die Kerbe am Ventil ist die Ablesemarke: Die Zahl, die auf der Kerbe steht, ist die eingestellte Stufe.

- **Schreibweg (HM-CC-RT-DN):** `homematicip_local.put_paramset` mit `device_address` (ohne
  Kanal), `paramset_key: MASTER`, `TEMPERATURE_OFFSET` als Index 0–14 (= −3,5…+3,5 K, 7 = 0 K).
  Gelesen wird mit `get_paramset` ohne Kanal aus dem MASTER-Cache der CCU (kein Funkverkehr).
  Geschrieben gilt nur, was danach zurückgelesen wird, denn die Integration meldet Fehler nur im
  HA-Log. Geprüft und verworfen: direkter CCU-XML-RPC (Port 2001) funktioniert nur aus dem internen
  Add-on-Netz (per SSH auf die HA-VM), das ist für den Dauerbetrieb zu zerbrechlich.
- **Regel:** Raum im Mittel > 0,7 K über Soll bei Ventil ≥ 40 % offen → Offset +0,5 K. Raum ≥ 25 %
  der Zeit unter Soll → vorigen Schritt zurücknehmen bzw. −0,5 K, wenn das Ventil noch nicht offen ist.
- **Manueller Ring (Stufe 1–8):** Reicht der Offset nicht (Obergrenze erreicht bei zu warmem Raum
  bzw. Raum unterversorgt trotz offenem Ventil), steht in `offset_aktion` **Ring −/Ring +** mit der
  Zielstufe. Den Ring dreht man von Hand und trägt die Stufe in
  `number.abgleich_<raum>_voreinstellung` ein; das wird mit Datum dokumentiert
  (`sensor.abgleich_<raum>_ring_verlauf`), danach beginnt die Auswertung für den Raum neu.
- **Schalter:** `switch.abgleich_offset_regler` = **„Abgleich automatisch anwenden“** (Standard aus,
  dann nur Vorschläge). Je Raum `switch.abgleich_<raum>_offset_frei` zum Abwählen (Standard an).
  `"offset_aus": "<Grund>"` im Raum nimmt ihn ganz heraus (z. B. Thermostat nicht montiert).
- **Manuell gedreht:** Ist `input_boolean.heizplan_<rid>_manuell` an (Raum-Eintrag `manuell`), fasst
  der Abgleich den Raum nicht an, genau wie der Heizplan.
- **Funk-Schonung (Duty Cycle):** höchstens ein Schreibvorgang je 120 s und 4 pro Stunde, kein
  Schreiben über 40 % Duty Cycle (`sensor.homematic_sv_dutycycle`).
- **Begrenzungen:** je Raum ein Schritt pro 6 h, höchstens 1 K pro 24 h, Offset −3,5…+3,5 K,
  mindestens 6 Heizstunden Daten in der Komfortphase seit der letzten Änderung, höchstens 2 Räume
  je Durchgang, 3 h Pause nach manueller Sollwertänderung, nichts bei nicht erreichbarem Thermostat.
- **Heizplan (AHC-Blueprint):** je Raum `"plan": "schedule.<heizplan>"`; nur die Komfortphase zählt,
  frühestens 90 min nach dem Einschalten; Planwechsel gelten nicht als manuelle Änderung.
- **Notfall:** Ist ein Raum mit erhöhtem Offset 2 h lang > 1 K unter Soll, gehen alle Räume auf ihren
  Startoffset zurück und der automatische Abgleich schaltet sich aus.
- **Protokoll:** `sensor.abgleich_protokoll` (letzte Änderung, Attribut `eintraege` mit den letzten 20).
- **Lernphase:** Nach dem Aufdrehen aller Ringe braucht jeder Raum mindestens 6 Heizstunden in der
  Komfortphase, bevor der erste Schritt kommt (praktisch 1–2 Heiztage). Bei 1 K pro Tag dauert ein
  Raum, der weit drosseln muss, bis zu 4 Tage bis zur Offset-Grenze; erst dann kommt ein
  Ring-Hinweis. Rechnen mit etwa einer Woche Heizbetrieb bis zum stabilen Stand.

Einrichtung: `/etc/optolink/abgleich.json` (Vorlage
`config/optolink-splitter/abgleich.example.json`) anlegen, dann `update`.
Ohne Datei bleibt der Dienst aus. Prüfen ohne MQTT:
`sudo OPTOLINK_ABGLEICH_CONFIG=/etc/optolink/abgleich.json CREDENTIALS_DIRECTORY=/etc/optolink optolink-abgleich --once`.

## 10. Dashboard

Die vollständige Dashboard-Konfiguration liegt in:

```text
config/optolink-splitter/homeassistant-dashboard.yaml
```

Sie verwendet unter anderem folgende HACS-Abhängigkeiten:

- button-card;
- Mushroom Cards;
- lovelace-multiple-entity-row;
- card-mod;
- background-graph-entities;
- datetime-spinner-card.

Das Dashboard ist eine Darstellungsschicht. Die fachliche Quelle für Entitäten und Register bleibt die Python-Profil-Datei.

### Abgastemperatur und fehlender Rücklaufsensor

`sensor.vitodens_200_wb2a_abgastemperatur` (Topic `abgastemperatur`,
P300/VS2 `0x0816`, NORMAL-Poll) wird im Dashboard angezeigt:

- Diagnose: Chips „Abgas“ und „Kessel − Abgas“;
- Diagnose: Graph „Temperaturen / Hydraulik“ (Abgas mit Kessel als Zusatzwert);
- Graphen: 48-h-Temperaturverlauf.

Die Anzeige „Kessel − Abgas“ ist **nur bei Flamme** aussagekräftig. Während
der Verbrennung liegt die Abgastemperatur beim WB2A etwa 2 K unter der
Kesseltemperatur und folgt ihr. In der Brennerpause gleicht sie sich nur an
den Kessel an; der Chip zeigt dann „– (nur bei Flamme)“.

> **Hinweis: Die Anlage hat keinen echten Rücklauftemperatursensor.**
> Die alte vcontrold-Adresse `0x0808` („Rücklauftemperatur 17A“,
> Topic `legacy_ruecklauftemperatur_17a`) liefert live (26.11.2026, 89
> Messpunkte) exakt denselben Wert wie `0x0816` – es ist der Abgassensor,
> kein Rücklauf. `0x080A` ist ebenfalls kein Rücklauf. Eine echte
> Vorlauf-/Rücklaufspreizung ist deshalb aktuell nicht messbar; die
> Spreizung „Kessel − Abgas“ ist nur ein Ersatzwert während der Flamme.
> Ein echter Rücklaufsensor (z. B. Anlegefühler DS18B20 am Rücklaufrohr)
> wird später nachgerüstet. Ältere HA-Template-Sensoren wie
> `sensor.vorlaufrucklaufspreizung` / `vl_rl_spreizung` haben keine gültige
> Datenquelle.

## 10a. Produktions-Dashboard nach DEV-Promotion

Der bis 07.10.2026 getestete DEV-Dashboardstand wurde in
`config/optolink-splitter/homeassistant-dashboard.yaml` übernommen.
Damit sind das responsive Layout, die Hauptseiten-Thermostatsteuerung,
die Live-Störungsbox und die View-Sichtbarkeitsregeln nun Teil des
produktiven Dashboard-Baselines.

`homeassistant-dashboard-dev.yaml` bleibt die Staging-Datei für weitere
Änderungen. Neue DEV-Funktionen werden nicht automatisch in Produktion
gespiegelt.

## 11. DEV-Dashboard für UI-Tests

Neben dem produktiven Dashboard existiert:

```text
config/optolink-splitter/homeassistant-dashboard-dev.yaml
```

Diese Datei ist eine vollständige, getrennte Testversion. Sie kann als zweites
Home-Assistant-Dashboard geladen werden, ohne
`homeassistant-dashboard.yaml` zu verändern.

Die aktuelle DEV-Version modernisiert insbesondere:

- die Hauptseite als **Heizung DEV**;
- die Anlagenübersicht mit kompakten Statusgruppen;
- die Thermostatventile als übersichtliche Raumgruppen;
- Tag-/Nacht-Sollwerte als gemeinsame visuelle Gruppe aus Überschrift und zwei responsiven Mushroom-Sliderkarten;
- die Seite Nachtabsenkung mit derselben visuellen Gruppierung.

Die Slider bleiben technisch getrennte Entities. Die DEV-Hauptseite verwendet jetzt `custom:grid-layout` aus **Layout Card** mit expliziten Breakpoints und einer begrenzten maximalen Inhaltsbreite. Innerhalb der Bediengruppen werden die Slider über responsive `auto-fit/minmax`-Grids angeordnet. Dadurch stehen sie bei genügend Platz nebeneinander und brechen auf schmalen Displays automatisch um.

Breakpoints der DEV-Hauptseite:

- **> 1200 px:** zwei Spalten, je maximal ca. 900 px, zentriert auf sehr breiten Displays;
- **701–1200 px:** eine Spalte;
- **≤ 700 px:** Mobile-Abstände und eine Spalte. Die Raum- und Warmwasser-Sollwertkarten wechseln zusätzlich auf Mushrooms `layout: vertical`: Name und Temperatur stehen oberhalb des Sliders, der Slider nutzt darunter die volle Kartenbreite.

Das ist ausschließlich eine Darstellungsänderung. Die zugrunde liegenden
Entities und Controlleradressen bleiben getrennt und unverändert.

Zusätzliche DEV-Abhängigkeit:

```text
HACS -> Frontend -> Layout Card
thomasloven/lovelace-layout-card
```

### Aktive Störungsbox auf der DEV-Hauptseite

`Heizung DEV` zeigt oberhalb des normalen Seitenkopfs eine rote
Störungsbox, **nur wenn ein aktuelles Live-Fehlersignal aktiv ist**. Als Trigger
dienen der aktuelle System-Alarmcode, GFA-Status/Verriegelung, CFDM-Fehler bzw.
harte Sperre und die beiden KM-Pumpenfehler.

Die gespeicherte System- und GFA-Fehlerhistorie ist ausdrücklich **kein**
Trigger. Eine bereits behobene historische Störung darf die Hauptseite daher
nicht dauerhaft alarmieren.

Wenn ein regulärer WB2A-Systemcode vorhanden ist, übersetzt die Box ihn in
Klartext, zum Beispiel `F9` in einen Gebläsefehler beim Brennerstart. Beim
Antippen öffnet Browser Mod eine Störungsbehebung mit:

- aktuellem Code und Klartext;
- den relevanten Live-Diagnosesignalen;
- einer codespezifischen, sicher formulierten Handlungsempfehlung;
- Hinweis, welche Prüfungen dem Fachbetrieb vorbehalten sind;
- Sicherheitsblock für Gas-/Abgasgeruch;
- Quellennachweis auf die WB2A-Serviceanleitung 5681 573;
- den zugrunde liegenden Optolink-Datenpunkten
  (`0xA132`, `0x5738`, `0x55D3`, `0x0A33`, `0x0A35`,
  `0xA395`).

Nicht dokumentierte interne GFA/CFDM/KM-Zustände werden bewusst generisch
bezeichnet; das Dashboard erfindet dafür keine Fehlerursache.

### Sichtbarkeit der DEV-Views

Die erste Ansicht **Heizung DEV** besitzt absichtlich keinen `visible:`-Block
und ist damit für alle Home-Assistant-Benutzer sichtbar.

Alle weiteren DEV-Views sind auf den vorgesehenen Administrator-Benutzer
beschränkt. Diese Navigationseinschränkung wird in CI strukturell aus dem YAML
geprüft: Der erste View muss öffentlich bleiben und jeder nachfolgende View muss
exakt den konfigurierten Benutzer in `visible:` enthalten.

Die View-Sichtbarkeit ist eine UI-/Navigationsbeschränkung und ersetzt keine
Home-Assistant-Berechtigungen auf Entities oder Services.

### Anlagenschema / Anlagenkonfiguration im DEV-Dashboard

Der Diagnose-Tab besitzt nun eine eigene Rubrik **Anlagenschema &
Anlagenkonfiguration**. Sie trennt zwischen dokumentierten Schreibwerten und
reinen Diagnosewerten.

Schreibbar, jeweils ausschließlich über enumerierte Select-Entities:

- Codieradresse `00` / `0x7700`: Anlagenschema 1–6;
- `52` / `0x7752`: Vorlaufsensor hydraulische Weiche 0/1;
- `53` / `0x7753`: Funktion des internen Erweiterungsrelais 0–3;
- `54` / `0x7754`: keine Solarregelung / Vitosolic 100 / Vitosolic 200;
- `5B` / `0x675B`: Speicher direkt am Kessel bzw. hinter hydraulischer
  Weiche.

Read-only bleiben:

- Codieradresse `65` / `0x6765`: Bauart Umschaltventil, weil die
  Serviceanleitung ausdrücklich „nicht verstellen“ vorgibt;
- `0x7701`: interner Anlagentyp;
- `0x8851`: interne Bauart Warmwasser.

Die beiden letzten Werte besitzen im Projekt noch keine vollständig
verifizierte WB2A-Wertetabelle. Das Dashboard zeigt sie deshalb ohne
erfundene Semantik an.

Alle DEV-Schreibaktionen liegen hinter **Info / ändern** und einer zusätzlichen
Bestätigung des konkreten Zielwerts. Ein Schemawechsel ändert keine abhängigen
Codierungen automatisch.

Die vollständige Parametertabelle, Abhängigkeiten und Sicherheitsgrenzen stehen
in [anlagenschema.md](anlagenschema.md).

### Technische Infoboxen im DEV-Dashboard

Technische Einstellwerte mit eigener Infobox folgen einem einheitlichen Schema:

1. **Funktion** – was der Parameter grundsätzlich steuert;
2. **Wirkung/Ablauf** – wann und wie er in die Regelung eingreift;
3. **Bereich/Optionen** und **aktueller Wert**;
4. Abhängigkeiten und wichtige Einschränkungen;
5. **Codieradresse** der Viessmann-Regelung;
6. **Datenpunkt** des aktuellen Optolink-Profils;
7. **Quelle** bzw. Kennzeichnung, wenn die genaue Wirkung aus der
   Serviceanleitung nicht belastbar ableitbar ist.

Im Tab **Pumpen** sind die Dokumentationen nicht mehr nur über Long-Press
erreichbar. E6, E7, E8, E9, A9, 31, 60 und 62 besitzen sichtbare
Info-Schaltflächen. Zusätzlich sind die Gruppen 56/59/65 und 71/72 dokumentiert.

Für die WB2A sind dabei insbesondere zwei ähnlich klingende Zeitfunktionen zu
trennen:

- **A9 / `0x27A9`**: dimensionsloser Codierwert 0–15 für die
  Pumpenstillstandzeit nach einer Sollwertänderung. Der Wert ist **keine direkte
  Minutenangabe**. Gemessen: A9:5 hielt die Pumpe beim Wechsel in den
  reduzierten Betrieb ~25 min an (25.11.2026 20:00–20:25). Für den
  Pumpennachlauf der Nachtabschaltung steht A9 seit 27.11.2026 auf 0
  (`docs/raumregelung.md`).
- **62 / `0x6762`**: Nachlauf der Speicherladepumpe nach
  Warmwasser-Speicherbeheizung; `0` = kein Nachlauf, `1…15` = Minuten.

Das HA-Profil führt diese Werte deshalb in getrennten Number-Konfigurationen:
A9 ohne Einheit, 62 mit `min`.

### Thermostatventile im DEV-Dashboard

Jede Thermostatkarte behält die drei Betriebswerte sichtbar:

```text
Ventilöffnung | Isttemperatur | Solltemperatur
```

Darunter liegt ein echter Solltemperatur-Slider über Home Assistants native
Tile-Card-Funktion `target-temperature`. Diese verwendet den nativen
`ha-control-slider` und vermeidet damit den Mobilkonflikt, bei dem eine
horizontale Sliderbewegung gleichzeitig zum nächsten Dashboard-Tab wischt.

Die installationsspezifischen Climate-Entity-IDs werden nicht im Repository
geraten. Die Karte löst sie zur Laufzeit über die gemeinsame
`device_id` des Ventilöffnungs-Sensors und der Climate-Entity auf. Falls
diese Zuordnung nicht möglich ist, wird zusätzlich anhand des normalisierten
Raumnamens gesucht. Wenn weiterhin keine Climate-Entity gefunden wird, bleibt
die Statuskarte sichtbar, der Slider wird jedoch ausgeblendet und ein
Diagnosehinweis angezeigt.

Beim Wohnzimmer existieren zwei Ventilgeräte. Deshalb zeigt die DEV-Version
**Wohnzimmer links** und **Wohnzimmer rechts** jeweils mit eigenem Sollwert-
Slider; die gemeinsame Raum-Isttemperatur bleibt bei beiden sichtbar.

Der bestehende Boost-Button `script.climateboost` / **Alle Ventile öffnen**
bleibt unverändert erhalten.

Für Homematic/HmIP-Thermostate berücksichtigt die DEV-Karte außerdem den
Sonderwert **30,5 °C = ON**. Dieser Wert wird nicht als normale Raumtemperatur
dargestellt, sondern als eigener Button **ON · Voll auf** unter dem
Solltemperatur-Slider. Die Statuszeile zeigt bei einem Zielwert >= 30,5 °C
entsprechend **ON** statt `30,5 °C`.

Der ON-Button ruft gezielt `climate.set_temperature` mit `30.5` für genau
die zur Raumkarte aufgelöste Climate-Entity auf. Der HVAC-Modus wird dabei
nicht verändert. Ein späterer normaler Sliderwert setzt wieder einen regulären
Temperatur-Sollwert.

Die zuvor auf der Hauptseite duplizierte Sektion **Verlauf** wurde aus `Heizung DEV` entfernt. Zeitreihen und historische Diagnosewerte bleiben im separaten Diagnose-Tab gebündelt.

Für ein separates YAML-Dashboard kann die Datei beispielsweise nach
`/config/dashboards/optolink-dev.yaml` kopiert und als eigener
`lovelace.dashboards`-Eintrag registriert werden.

Änderungen werden erst nach visueller Prüfung bewusst aus DEV nach
`homeassistant-dashboard.yaml` übernommen.

## 12. Entity-ID-Stabilität

Bei Adresskorrekturen sollte der interne Datenpunktname nach Möglichkeit stabil bleiben, wenn die semantische Bedeutung der Entity identisch bleibt. So bleiben Home-Assistant-Registry, Dashboards und Automationen erhalten.

Beispiel: Die Korrektur des zweiten WW-Sollwerts von einem falschen Adresskandidaten auf `0x6758` behielt den Namen
`warmwasser_solltemperatur_reduziert` bei.

Ein Name darf dagegen nicht aus Kompatibilitätsgründen erhalten bleiben, wenn er fachlich eine andere Funktion vortäuschen würde.

## 13. Neue Entity hinzufügen

Vor einem produktiven Merge:

1. Datenpunktquelle dokumentieren;
2. Adresse/Länge/Format bestimmen;
3. Read auf der realen WB2A prüfen;
4. bei Writes: Ausgangswert sichern;
5. Write gezielt testen;
6. Readback prüfen;
7. ursprünglichen Zustand wiederherstellen;
8. Poll-Gruppe passend zur Änderungsrate wählen;
9. Discovery-Dry-Run prüfen;
10. Dashboard nur ergänzen, wenn die Entity stabil ist;
11. CI-Guard ergänzen, wenn der Datenpunkt betriebsrelevant ist.

Research-Ergebnisse vor diesem Reifegrad bleiben auf `optolink-research`.
