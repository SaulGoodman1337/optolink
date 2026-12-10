# Lernende Takterkennung und Pumpenstufe in der Brennerpause

Stand: pump_guard 2.0.0 / takt_model.py (Dezember 2026).

## Befund aus der Historie (30.11.–10.12.2026, 383 Heizzyklen)

Ein Zyklus = Flamme an, Flamme aus, Pause bis zum nächsten Start. Nur Zyklen
mit Umschaltventil auf Heizen und ohne Warmwasser.

| | Kurzbrand („Start-Takt“) | Normalzyklus |
|---|---|---|
| Anteil der Heizzyklen | 43 % | 57 % |
| Brenndauer (Median) | 35 s | 5–10 min |
| Pause (Median) | ~250 s (= Mindestpause 4 min) | 12–18 min |
| Starts/h | ~12 | ~2,5 |
| Modulation (Mittel über den Brand) | ~55 % | ~35 % |
| Kessel bei Start / max. | Soll −2,5 K / Soll +10 K | Soll −2,5 K / Soll +10 K |
| Außentemperatur (Median) | 6,0 °C | 3,6 °C |
| Kessel-Soll (Median) | 36,3 °C | 38,1 °C |

Beim Kurzbrand schaltet der Brenner noch in der Startphase ab: die Startleistung
(~55–65 %) heizt das kleine Kesselvolumen in rund 35 s über die
Ausschaltdifferenz (+8 K), danach läuft nur die Mindestpause (Codierstecker
GWG65 = 4 min), und der Kessel ist bis dahin schon wieder unter der
Einschaltschwelle. Das passiert vor allem bei wenig Wärmebedarf (wärmer draußen,
niedriges Soll). Im Normalzyklus übersteht der Brenner den Start, moduliert auf
~33 % und läuft bis zur Ausschalttemperatur.

Wichtig für das Modell:

* Die mittlere Pumpendrehzahl einer Pause ist als Merkmal unbrauchbar: eine
  kurze Pause besteht fast nur aus dem festen Nachlauf (100 %), ihr Mittel ist
  also hoch, weil sie kurz ist, nicht umgekehrt. Das Modell verwendet deshalb die
  *gewählte* Pausen-Stufe (die Aktion).
* Im Zeitraum stand die Pausen-Stufe fest auf 20 %. Ihr Einfluss lässt sich aus
  der Historie nicht schätzen; der Regler muss Stufen ausprobieren. Einziger
  Vorbefund: A/B-Test 25.11.2026 (Kurzbrand-Regime) 100 % über die ganze Pause
  → Pause 516 s statt 435 s.

## Modell

Merkmale φ(Kontext, Aktion), alle zentriert und skaliert:
Konstante, Kessel-Soll (außerhalb der Startsequenz), mittlere Ventilöffnung,
Außentemperatur, Nachlauf (min), Pausen-Stufe, Stufe², Vorboost, sowie die
Wechselwirkungen Stufe×Soll, Stufe×Ventile, Stufe×Außen, Vorboost×Soll,
Vorboost×Außen.

* **Zyklusdauer:** rekursive kleinste Quadrate (RLS) auf ln(Pause + nächster
  Brand), Vergessensfaktor 0,998 (≈ 500 Zyklen Gedächtnis), Kovarianz gedeckelt.
* **Taktrisiko:** Online-Logistik-Regression (Kalman-Update) für
  P(nächster Brand < 2 min).
* **Messung:** Starts der letzten Stunde, Anteil Kurzbrände der letzten
  10 Brände → Zustand Ruhig / Grenzbereich / Takten (Schwelle `takt_schwelle`,
  Standard 4 Starts/h bei ≥ 50 % Kurzbränden).

Gelernt wird bei jeder Heizungs-Flamme-aus. Verworfen werden Zyklen mit
Warmwasser, Ventil nicht auf Heizen, Pause > 3 h (Nachtabschaltung), einem
Link-Abbruch oder wenn der Wächter länger als 60 s aus/gesperrt war.

## Regler

Bei jeder Heizungs-Flamme-aus wählt der Wächter für die kommende Pause eine
Aktion (Pausen-Stufe 20/40/60/80/100 % innerhalb `takt_min`..`takt_max`,
Vorboost an/aus):

score = Prognose ln(Zyklusdauer) + α · σ · √(φᵀPφ) − 0,15 · (Stufe − 20) / 80

Der Unsicherheitsbonus (UCB, α = 1) sorgt dafür, dass wenig erprobte Stufen
ausprobiert werden. Der Energieterm verlangt, dass sich eine höhere Stufe
lohnt: 100 % muss den Zyklus um etwa 16 % verlängern, 60 % um etwa 8 %.
Standard-Obergrenze `takt_max` = 60 %. Hintergrund: Am 10.12.2026 stand die
Grenze auf 100 % mit Energieterm 0,02; der Regler wählte ab Mittag fast in
jeder Pause 100 %, die Pumpe lief dadurch praktisch dauerhaft auf 100 %. Die Aktion gilt nur im Zustand ABGESENKT (Pause nach dem
Nachlauf). Alle Sicherheitsregeln des Wächters bleiben unverändert: Boost bei
Flamme, Startsequenz, Warmwasser, Ventil, Nachlauf, Extern; Wertänderungen nur
direkt nach einem sichtbaren Firmware-Reload (1.8.0); Rückfall auf 100 % bei
jedem Fehler.

Ohne Lernregler (Standard) lernt das Modell mit der festen Normaldrehzahl mit;
die Prognose je Stufe und die Empfehlung stehen trotzdem in HA.

## MQTT / Home Assistant

Unter `openv/pump_guard/`:

* `takt_aktiv/set` ON|OFF, `takt_min/set` / `takt_max/set` 20–100,
  `takt_schwelle/set` 2–12 (jeweils retained `…/state`)
* `ventile/set` mittlere Ventilöffnung in % (HA-Automation, alle 2 min)
* `takt` Status-JSON (retained, alle 30 s), `takt_modell` gelerntes Modell
  (retained, nach dem Lernen, höchstens 1×/min)

HA: Schalter „Lernregler aktiv“, Zahlen „Lernregler min/max“, „Takt-Schwelle“,
Sensoren „Takt-Zustand“ (Attribute: Kontext, Prognose-Tabelle, Risiko je Soll),
„Starts pro Stunde“, „Prognose Starts pro Stunde“, „Kurzbrand-Anteil“,
„Taktrisiko“, „Lern-/Empfohlene Pausen-Drehzahl“, „Gelernte Zyklen“.

Ventilöffnung: `config/optolink-splitter/homeassistant-pump-guard-package.yaml`
(Label `optolink_ventil` oder alle `*_ventil_offnungsgrad`).
