# Paket `optolink-splitter-ha` und apt-Repo

## Ablauf

| Schritt | Was passiert |
|---|---|
| Pull Request | CI (`ci.yml`): alle Tests, ruff, shellcheck. `package.yml` baut das .deb als Artefakt |
| Push auf einen anderen Branch | .deb wird im eigenen Kanal **testing-&lt;Branch&gt;** veröffentlicht (z. B. `testing-qi2fab`, Version mit `~test`). Parallele Branches überholen sich nicht; der Host folgt dem Kanal, der in `Suites:` steht |
| Merge auf `main` | .deb wird unter **stable** veröffentlicht |
| `update` am LXC | `apt-get install --only-upgrade optolink-splitter-ha`. Der postinst ruft `optolink-deploy` auf |

`optolink-deploy` macht: Abweichungen anzeigen → Backup nach
`/opt/optolink-backups/<ts>-pre-deb-<version>` → Einspielen mit den
bewährten Skripten (`tools/optolink-splitter-update.sh` und das Profil-Skript,
Quelle ist der Paketinhalt `/usr/share/optolink-splitter-ha`) →
Gesundheitsprüfung (alle aktivierten optolink-Dienste laufen, Splitter liefert
frische MQTT-Werte) → bei Fehler automatischer Rollback auf das Backup.

Konfiguration bleibt unberührt: `/etc/optolink/*`, `/opt/optolink/settings_ini.py`.

## Einrichtung am LXC (einmalig)

Das Repo ist der Branch `gh-pages`, ausgeliefert über raw.githubusercontent.com
(GitHub Pages muss dafür nicht aktiviert sein).

```bash
# Schlüssel (sobald das Repo signiert ist)
curl -fsSL https://raw.githubusercontent.com/SaulGoodman1337/optolink/gh-pages/optolink-archive-keyring.asc \
  | gpg --dearmor -o /usr/share/keyrings/optolink-archive-keyring.gpg

cat > /etc/apt/sources.list.d/optolink.sources <<'SRC'
Types: deb
URIs: https://raw.githubusercontent.com/SaulGoodman1337/optolink/gh-pages
Suites: stable
Components: main
Signed-By: /usr/share/keyrings/optolink-archive-keyring.gpg
SRC
# Solange das Repo noch unsigniert ist, statt Signed-By:  Trusted: yes

apt-get update
touch /etc/optolink/deb-deploy-off        # erster Install nur auspacken
apt-get install optolink-splitter-ha
optolink-deploy --diff                    # Vergleich Paket <-> Host
rm /etc/optolink/deb-deploy-off && optolink-deploy
```

## Bedienung

| Befehl | Wirkung |
|---|---|
| `update` | neueste stable-Version einspielen |
| `update --list` | verfügbare Versionen |
| `update --version <v>` | bestimmte Version (Rollback) |
| `update --system` | Debian-Pakete aktualisieren (getrennt vom Splitter) |
| `update-legacy` | alter Download-Weg direkt von GitHub (Notfall) |
| `optolink-deploy --diff` | was würde sich ändern |
| `optolink-deploy --check` | nur Gesundheitsprüfung |

Automatische Updates gibt es bewusst nicht (Heizung).

## Signatur

`package.yml` signiert mit dem Actions-Secret `APT_GPG_PRIVATE_KEY`
(armored, ohne Passphrase) und legt den passenden öffentlichen Schlüssel als
`optolink-archive-keyring.asc` ins apt-Repo. Schlüssel einmalig erzeugen
(auf einem eigenen Rechner):

```bash
export GNUPGHOME="$(mktemp -d)"
gpg --batch --passphrase '' --quick-gen-key "Optolink apt repository" ed25519 sign never
gpg --armor --export-secret-keys > apt-private.asc   # Inhalt -> Secret APT_GPG_PRIVATE_KEY
```

Danach am LXC `Trusted: yes` durch `Signed-By:` ersetzen (siehe oben).

## Laufzeit `runtime/`

Upstream philippoo66/optolink-splitter `c1ee204` per `git subtree`, darauf die
früheren Laufzeit-Patcher als einzelne Commits. Die Patcher in `tools/`
bleiben als Prüfung erhalten; `tests/test_runtime_tree.py` stellt sicher, dass
sie auf `runtime/` nichts mehr ändern. Neue Upstream-Stände: Workflow
„Laufzeit aus Upstream übernehmen“ manuell mit Ziel-Ref starten.
