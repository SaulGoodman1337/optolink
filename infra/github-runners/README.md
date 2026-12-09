# Selbst gehostete GitHub-Actions-Runner auf Proxmox

`proxmox-gh-runners.sh` legt auf einem Proxmox-VE-Knoten mehrere Debian-13-LXC an
(Standard: 4 Stück, über das Debian-Skript von community-scripts), installiert darin
den GitHub-Actions-Runner, registriert ihn bei den gewünschten Repos und richtet ihn
als systemd-Dienst ein.

## Warum

Private Repos verbrauchen auf GitHub-gehosteten Runnern das Freikontingent des
Free-Plans (seit 2026 als Geldbetrag, 12 USD/Monat, entspricht etwa 2.000 Linux-Minuten).
Ist das aufgebraucht oder eine Zahlung fehlgeschlagen, startet GitHub keine Jobs mehr
("recent account payments have failed or your spending limit needs to be increased").
Selbst gehostete Runner zählen laut GitHub nicht gegen dieses Kontingent.

Öffentliche Repos (z. B. `optolink`) haben unbegrenzt kostenlose GitHub-Runner und
sollen **keine** selbst gehosteten Runner bekommen: Bei öffentlichen Repos kann jeder
per Fork-PR einen Workflow mit `runs-on: self-hosted` einreichen, der dann im Heimnetz
läuft. Das Skript bricht deshalb bei öffentlichen Repos ab (`ALLOW_PUBLIC=1` erzwingt es).

## 1. Token anlegen (einmalig, nur für die Registrierung)

Ein Personal-Account kann Runner nur pro Repo registrieren (account-weite Runner gibt
es nur für Organisationen). Das Skript holt sich die Registrierungs-Tokens selbst per API.

1. https://github.com/settings/personal-access-tokens/new (Fine-grained token)
2. Resource owner: `SaulGoodman1337`, Expiration: 7 Tage reicht
3. Repository access: *Only select repositories* → `ha-config` (und weitere private Repos)
4. Permissions → Repository → **Administration: Read and write** (Metadata: Read kommt automatisch)

Der Token bleibt auf dem Proxmox-Host (Header-Datei in `/run`, 0600, wird am Ende
gelöscht). In die Container gelangen nur die Registrierungs-Tokens (1 h gültig), die nach
der Registrierung gelöscht werden. Danach braucht kein Runner mehr den PAT; er kann
ablaufen oder gelöscht werden.

## 2. Ausführen (auf dem Proxmox-Host als root)

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/SaulGoodman1337/optolink/main/infra/github-runners/proxmox-gh-runners.sh)"
```

Der Token wird verdeckt abgefragt. Ohne Rückfrage geht es mit `GH_PAT=… bash -c "…"`
(Achtung: steht dann in der Shell-History, besser ein Leerzeichen voranstellen).

Erst schauen, was passieren würde:

```bash
DRY_RUN=1 bash -c "$(curl -fsSL …/proxmox-gh-runners.sh)"
```

### Variablen (alle optional)

| Variable | Standard | Bedeutung |
|---|---|---|
| `REPOS` | `SaulGoodman1337/ha-config` | Leerzeichen-getrennt; jeder Container bekommt je Repo einen Runner |
| `RUNNER_COUNT` | `4` | Anzahl Container |
| `CTID_START` | `950` | CTIDs `950 … 953` |
| `HOSTNAME_PREFIX` | `gh-runner` | `gh-runner-1 … 4` (zugleich Runner-Name auf GitHub) |
| `BASE` | `community` | `community` = community-scripts Debian-Skript, `pct` = direkt mit `debian-13-standard` |
| `CPU` / `RAM` / `DISK` | `2` / `2048` MiB / `24` GiB | je Container |
| `SWAP` | `1024` | nur `BASE=pct` |
| `STORAGE` / `TEMPLATE_STORAGE` | `local-zfs` / `local` | Rootfs bzw. Template |
| `BRIDGE` / `VLAN` | `vmbr0` / leer | Netz |
| `NET` / `GATEWAY` / `DNS` | `dhcp` / leer / leer | feste IP nur bei `RUNNER_COUNT=1` |
| `DOCKER` | `1` | Docker im LXC (nesting=1, keyctl=1) |
| `EXTRA_LABELS` | `proxmox` | zusätzlich zu `self-hosted,linux,x64`; mit Docker kommt `docker` dazu |
| `RUNNER_VERSION` | `latest` | z. B. `2.338.2` |
| `ALLOW_PUBLIC` | `0` | öffentliche Repos zulassen (nicht empfohlen) |
| `DRY_RUN` | `0` | nur anzeigen |

## Was das Skript tut

1. **Plan prüfen**: Für jede CTID wird cluster-weit (`/etc/pve/nodes/*`) geschaut.
   Frei → anlegen. Eigener Runner-Container (Tag `gh-runner` und passender Hostname) →
   nur ergänzen. Fremder Container oder VM → Abbruch, bevor irgendetwas passiert.
   Es wird nie etwas gelöscht oder überschrieben.
2. **Token**: PAT abfragen, je Repo prüfen ob privat, Registrierungs-Token holen.
3. **Container**: community-scripts `ct/debian.sh` unbeaufsichtigt (`mode=default`,
   `PHS_SILENT=1`, alle Werte als `var_*`), unprivilegiert, Debian 13, `onboot=1`.
   Die Diagnose-Abfrage von community-scripts wird, falls noch nie beantwortet, mit
   `DIAGNOSTICS=no` vorbelegt. Fallback `BASE=pct`, falls sich community-scripts ändert.
4. **Im Container**: Pakete (git, jq, python3, python3-venv, pipx, shellcheck,
   dpkg-dev, apt-utils, fakeroot, optional docker.io), Benutzer `runner` (in Gruppe
   `docker`), Runner-Paket mit SHA-256-Prüfung, je Repo ein Runner unter
   `/opt/actions-runner/<owner>-<repo>`, registriert mit `--labels`, Dienst
   `actions.runner.<owner>-<repo>.<name>.service`.
5. **Kontrolle**: Liste der Runner laut GitHub.

Erneuter Aufruf ist gefahrlos: bereits registrierte Runner bleiben unverändert, fehlende
(z. B. nach Erweiterung von `REPOS`) werden ergänzt.

## Entscheidungen

- **Persistent statt ephemeral.** Ephemere Runner melden sich nach jedem Job ab und
  müssten sich neu registrieren; dafür müsste der PAT dauerhaft im Container liegen.
  Persistente Runner halten nur ihre eigene Runner-Credential. Außerdem bleibt der
  Docker-Cache erhalten, das HA-Image (2–3 GB) wird nicht bei jedem Lauf neu geladen.
  Das Risiko ephemerer Runner (fremder Code verändert den Runner dauerhaft) ist bei
  privaten Repos mit nur eigenem Code klein.
- **Aufräumen**: Job-Hooks (`ACTIONS_RUNNER_HOOK_JOB_STARTED/COMPLETED`) setzen die
  Rechte im Arbeitsverzeichnis zurück, weil Docker-Container (HA-Config-Check) dort als
  root schreiben und `actions/checkout` sonst beim nächsten Job scheitert. Dafür gibt es
  genau eine sudo-Regel für `/usr/local/sbin/gh-runner-fix-perms`. Ein Timer räumt
  sonntags Docker-Images älter als 14 Tage weg.
- **Docker**: nötig für `frenck/action-home-assistant` (ha-config). Debian-Paket
  `docker.io`, kein Fremd-Repo. Unprivilegierter LXC mit `nesting=1,keyctl=1`.
  Schlägt `docker run` fehl, warnt das Skript: dann Proxmox-Host aktualisieren
  (bekanntes runc/AppArmor-Problem bei älteren `pve-container`/`lxc-pve`).
- **Auto-Update des Runners** bleibt an; GitHub nimmt Runner, die älter als 30 Tage
  hinter dem aktuellen Release sind, nicht mehr an.

## Workflows umstellen

```yaml
runs-on: [self-hosted, linux, proxmox]
```

`actions/setup-python` funktioniert auf Debian nicht (es lädt nur Ubuntu-Builds).
Stattdessen `astral-sh/setup-uv@v7` mit `python-version:` und `activate-environment: true`
nehmen und Pakete mit `uv pip install` installieren, oder die System-Python 3.13 mit
`python3 -m venv`. `pipx`, `git`, `curl`, `docker` sind vorhanden. `sudo` hat der
Runner-Benutzer nicht; zusätzliche Pakete gehören ins Skript.

## Runner entfernen

Nichts wird automatisch gelöscht. Von Hand: im Container
`cd /opt/actions-runner/<owner>-<repo> && ./svc.sh stop && ./svc.sh uninstall && sudo -u runner ./config.sh remove --token <Removal-Token>`
(Token unter Repo → Settings → Actions → Runners), danach Container sichern und ggf.
in Proxmox entfernen.
