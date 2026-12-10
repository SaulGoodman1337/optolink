# Heizkurven-Assistent

`tools/optolink-heizkurve.py` lernt aus den Daten, die Home Assistant ohnehin hat,
welches Vorlaufsoll das Haus wirklich braucht, und schlägt daraus **Neigung (D3)**
und **Niveau (D4)** der Heizkennlinie vor. Mit der Wetterprognose rechnet er 48 h
voraus, was der Kessel einstellen wird und was das Haus braucht, und empfiehlt ein
Niveau für die nächste Tagphase. Schreiben ins Gerät nur mit eingeschalteter
**Automatik** (Standard aus).

Eigenständiger Dienst wie der Abgleich-Assistent: liest die HA-REST-API, veröffentlicht
per MQTT-Discovery (Gerät „Heizkurven-Assistent“, Topics `<mqtt_topic>/heizkurve/*`),
greift nicht in `pump_guard`, Raumregelung oder das HA-Profil ein.

## Kennlinie des WB2A (am Gerät geprüft)

```
DAR = AT_gedämpft − RT_soll
VL  = RT_soll + Niveau − Neigung · DAR · (1,4347 + 0,021 · DAR + 247,9·10⁻⁶ · DAR²)
```

begrenzt auf C5 (Vorlauf min) und C6 (Vorlauf max). Geprüft am 10.12.2026 gegen
1 823 Stichproben (5 min, 11 Tage): Rest −0,22 ± 0,08 K mit der **gedämpften**
Außentemperatur (mit der aktuellen Außentemperatur ± 1,05 K). Der Rest wird gelernt
(`kurve_rest`) und überall berücksichtigt. `RT_soll` ist der aktuelle Raumsollwert
einschließlich der Korrektur der Raumregelung (0x2321).

## Was gelernt wird

| Größe | Quelle | Verfahren |
|---|---|---|
| Kessel-Dämpfung | Außentemperatur, gedämpfte Außentemperatur | Tiefpass 1. Ordnung, Gitter 2…48 h (am Gerät ca. 10–16 h) |
| Energiesignatur, Heizgrenze | Gaszähler (Tagessumme) | Tagesgas = Grundlast + k · max(0, Heizgrenze − Ta) |
| Auskühlrate b | Raumtemperatur bei Pumpe aus (Nachtabschaltung) | dT/dt = −b · (Ti − Ta_haus) + c |
| Bedarfspunkte | Tagphase der Raumregelung, ≥ 3 h, Pumpe an, kein Morgenboost, kein Kamin, Vorlaufsoll nicht an C5/C6 | VL_bedarf = VL + G · (Raumziel − Raum) − Raumtrend / a |
| Bedarfskennlinie | Bedarfspunkte | VL_bedarf(Ta) = Raumziel + K · max(0, Heizgrenze − Ta_haus)^(1/n), n = 1,3 (Heizkörper) |
| Hauszeitkonstante | Bedarfspunkte | Gitter; nur wenn deutlich besser als die Kessel-Dämpfung |
| Prognosefehler | gespeicherte Prognosen vs. Kesselfühler | gleitender Mittelwert je Vorlaufzeit (0–6, 6–12, 12–24, 24–48 h) |

`G = dVL/dRaumziel` folgt aus der Bedarfskennlinie (typisch ≈ 2), `a` aus Auskühlrate
und stationärem Gleichgewicht. Die Korrektur gleicht aus, dass die Raumregelung den
Raum nicht exakt auf dem Ziel hält (Toleranzband, Morgenboost, Trägheit).

Die **optimale Kennlinie** ist die Viessmann-Kurve (Neigung 0,2…3,5 in 0,1, Niveau
−13…40 in 1 K), die die Bedarfskennlinie zwischen Norm-Außentemperatur (`norm_aussen`,
Standard −12 °C) und Heizgrenze am besten trifft; −5…10 °C zählt doppelt.

**Konfidenz**: `gut` ab 7 Bedarfsblöcken über ≥ 6 K Außentemperatur-Spanne und
Modellfehler < 1,5 K, `mittel` ab 3 Blöcken über ≥ 2,5 K, sonst `gering`. Mit wenig
Spanne ist das Niveau gut bestimmt, die Neigung hängt dann vor allem an der Physik
(Heizgrenze aus dem Gas, Heizkörperexponent).

## Prognose

Stundenprognose der HA-Wetter-Entität (`weather.get_forecasts`, `type: hourly`), um
den gelernten Prognosefehler korrigiert. Daraus werden die gedämpfte Außentemperatur
des Kessels (gelernte Dämpfung) und die Hauswirkung (Hauszeitkonstante) für 48 h
fortgeschrieben:

* `vl_kurve` = Vorlaufsoll nach eingestellter Kennlinie,
* `vl_bedarf` = Bedarf nach gelerntem Hausmodell,
* **Niveau nächste Tagphase** = eingestelltes Niveau + mittlere Differenz Bedarf −
  Kurve über die Stunden der nächsten Tagphase (Tagphase-Stunden aus den letzten 7
  Tagen), gerundet auf 1 K,
* Gasprognose 24 h aus der Energiesignatur.

Läuft die Wettervorhersage dem Kessel voraus (Kälteeinbruch, Warmfront), zeigt die
Differenz, wie stark die träge gedämpfte Außentemperatur danebenliegt.

## Automatik (gesperrt, Standard)

**Standard: gesperrt.** Ohne `"auto": {"schreiben_erlaubt": true}` in der Konfiguration
schreibt der Dienst nie D3/D4: `write_coding` verweigert, Befehle an Schalter und Taster
werden ignoriert, und beide sind in HA nicht verfügbar (eigene Availability
`openv/heizkurve/schreiben` = `offline`). Der Assistent lernt dann nur und schlägt vor.

Nur wenn das Schreiben ausdrücklich erlaubt und der Schalter eingeschaltet ist:

* **Niveau D4**: höchstens 1x täglich ab `niveau_uhrzeit` (04:30, vor der Tagphase),
  in Richtung „Niveau nächste Tagphase“, höchstens `max_niveau_schritt` (1 K) je Tag,
  nur innerhalb `niveau_min`…`niveau_max` (−5…+10 K).
* **Neigung D3**: höchstens 1x pro Woche (`neigung_wochentag`, 6 = Sonntag), ±0,1,
  nur bei Konfidenz `gut`, innerhalb `neigung_min`…`neigung_max` (0,5…1,6).
* Nur bei Konfidenz ≥ `min_konfidenz` (`mittel`), nicht bei angeheiztem Kamin, nur in
  einer Heiz-Betriebsart.
* **Taktrisiko**: Das Niveau wird nicht gesenkt, wenn der Pumpenwächter für das neue
  Vorlaufsoll mehr als `max_takt_risiko` (0,4 = 40 %) Kurzbrände < 2 min erwartet
  (siehe unten). Anheben ist nie gesperrt; ohne Takt-Daten gilt keine Sperre.
* Schreibweg: `/set`-Topic des Splitters (`heizkreis_m1_heizkennlinie_niveau_d4/set`,
  `…_neigung_d3/set`), Rücklesen über die HA-Number-Entität; ohne Bestätigung nach
  2 min wird die Automatik abgeschaltet.
* D3/D4 sind Codieradressen (EEPROM): daher die Budgets; `Schreibzugriffe D3/D4` zählt mit.
* Beim Einschalten werden die Ausgangswerte gespeichert; der Taster **Ausgangswerte
  wiederherstellen** schaltet die Automatik aus und schreibt sie zurück.

Raumregelung (0x2321, Morgenboost, Nachtabschaltung 0x2323) und Pumpensteuerung laufen
unverändert weiter. Eine bessere Kennlinie heißt: die Raumregelung muss tagsüber weniger
korrigieren, die Thermostatventile stehen weiter offen, die Vorlauftemperatur ist so
niedrig wie möglich.

## Taktrisiko (Pumpenwächter)

Ein tieferes Vorlaufsoll spart Gas, kann bei wenig Last aber Kurzbrände erhöhen (der
Brenner liefert auch auf kleinster Stufe mehr, als die Heizkörper abnehmen). Der
Pumpenwächter veröffentlicht dazu in `openv/pump_guard/takt` (in HA Attribute von
`sensor.vitodens_200_wb2a_pumpensteuerung_takt_zustand`, einstellbar als `takt_entity`)
die Liste `risiko_soll`: für Vorlaufsoll −4/−2/0/+2/+4 K die erwartete Startzahl je
Stunde und den Anteil Kurzbrände `p_kurz` im aktuellen Kontext (Außentemperatur,
Ventilöffnung, Nachlauf). Der Assistent interpoliert darin linear (außerhalb: Randwert)
und zeigt

* `takt_risiko_jetzt` / `takt_starts_jetzt`: heutiges Vorlaufsoll,
* `takt_risiko_empfehlung` / `takt_starts_empfehlung`: Vorlaufsoll mit der empfohlenen
  Neigung/Niveau bei der aktuellen gedämpften Außentemperatur,
* `takt_risiko_tag`: mit dem Niveau der nächsten Tagphase.

Die Kennlinien-Empfehlung selbst bleibt rein bedarfsgeführt; das Taktrisiko ist eine
Nebenbedingung für die Automatik und ein Hinweis für die Entscheidung von Hand.

## Einrichtung

```sh
install -m 755 tools/optolink-heizkurve.py /usr/local/bin/optolink-heizkurve
optolink-heizkurve --self-test
install -m 644 config/optolink-splitter/optolink-heizkurve.service /etc/systemd/system/
cp config/optolink-splitter/heizkurve.example.json /etc/optolink/heizkurve.json
#   "weather" auf die eigene Wetter-Entität setzen (z. B. weather.home)
systemctl daemon-reload && systemctl enable --now optolink-heizkurve
```

Optional einmalig ältere Daten aus der HA-Langzeitstatistik übernehmen (Energiesignatur
und Kessel-Dämpfung über Monate statt nur über die Recorder-Aufbewahrung): Export von
`recorder/statistics_during_period` (Stundenwerte, `mean`/`sum`) als JSON speichern und

```sh
sudo -u optolink OPTOLINK_HEIZKURVE_STATE_DIR=/var/lib/optolink-heizkurve \
  optolink-heizkurve --import-statistics stats.json
```

`optolink-heizkurve --once` gibt eine Auswertung aus, ohne MQTT und ohne zu schreiben.

Dashboard: `config/optolink-splitter/homeassistant-heizkurve-view.json` (Sections-View
„Heizkurve“: Kopf mit Empfehlung/Einstellung/Vorlauf jetzt/24 h, Kennlinien-Diagramm mit
Bedarfspunkten, 48-h-Prognose, Hausmodell, Datenlage, Automatik, Kennlinie von Hand,
Verläufe). Braucht `custom:button-card`.

## Entitäten

`sensor.heizkurve_*`: `status`, `begruendung`, `konfidenz`, `neigung_aktuell`,
`niveau_aktuell`, `neigung_empfohlen`, `niveau_empfohlen`, `niveau_tag`,
`niveau_tag_delta`, `vl_kurve_jetzt`, `vl_bedarf_jetzt`, `abweichung_jetzt`,
`vl_prognose_6h|12h|24h`, `bedarf_prognose_24h`, `ta_min_24h`, `ta_max_24h`, `ta_haus`,
`heizgrenze`, `hauszeitkonstante`, `kessel_daempfung`, `auskuehlung`, `gas_prognose_24h`,
`prognosefehler`, `punkte`, `ta_spanne`, `rmse`, `schreibzugriffe`, `letzte_aktion`,
`automatik_info`, `takt_risiko_jetzt|empfehlung|tag`, `takt_starts_jetzt|empfehlung`, `kurve` (Attribute `tabelle`, `punkte`), `prognose` (Attribut `stunden`);
`switch.heizkurve_automatik`, `button.heizkurve_wiederherstellen` (beide nur mit `schreiben_erlaubt`).

## Grenzen

* Ein Raumtemperatur-Mittelwert (Sensoren der Raumregelung). Räume, deren Thermostat
  drosselt, reagieren kaum auf das Vorlaufsoll; der Assistent sieht nur, was die
  Raumregelung sieht.
* Sonnengewinne sind noch nicht modelliert (Bewölkung wird in der Prognose mitgeführt).
* Die Neigung ist erst belastbar, wenn Daten über eine größere Außentemperatur-Spanne
  vorliegen (Konfidenz `gut`).
