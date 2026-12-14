# dvpkg

Schlanke Alternative zum d.velop Software Manager, um Pakete (`.ddp`) aus dem
d.velop-Repository herunterzuladen: ein Python-CLI und eine statische Weboberfläche.

## Wie das Repository funktioniert

`https://repository.d-velop.de` ist ein statischer Apache-Server:

| Pfad | Inhalt |
|---|---|
| `/feeds.json` | Release-Kanäle (`annual_2026`, `annual_2025`, `current`, …) |
| `/<feed>/packages.json` | Paketindex: id, version, package, packagesize, dependencies, changelog |
| `/<feed>/products.json` | Produkte und die zugehörigen Paket-IDs |
| `/<feed>/<id>.ddp` | Paket (passwortgeschütztes ZIP, wird vom offiziellen Setup installiert) |
| `/<feed>/changelogs/<id>[-de].html` | Changelogs |

Index und Pakete waren beim Test ohne Login abrufbar. Der offizielle Loader
schickt zusätzlich den Header `x-dv-serial`; das CLI tut das auch, wenn
`DV_SERIAL` gesetzt ist.

Das Feld `hash` in `packages.json` ist keine Prüfsumme der `.ddp`-Datei;
das CLI prüft deshalb nur die Dateigröße.

## CLI (`dvpkg.py`)

Nur Python-Standardbibliothek.

```bash
python3 dvpkg.py feeds
python3 dvpkg.py list -f annual_2026 -g identity
python3 dvpkg.py info -f annual_2026 actions
python3 dvpkg.py download -f annual_2026 actions --deps -o ./out
python3 dvpkg.py diff -f annual_2026 -o /srv/dvelop-feed
python3 dvpkg.py mirror -f annual_2026 -o /srv/dvelop-feed
```

`mirror` baut einen lokalen Feed mit derselben Struktur wie der Server
(Pakete, `packages.json`, `products.json`, Changelogs, EULA). Ob das offizielle
Setup ihn als Offline-Quelle (`/OFFLINEINSTALLATION /SOURCE="…"`) annimmt, ist
noch nicht getestet.

## Windows

Voraussetzung: Python ab 3.8 (python.org oder Microsoft Store), keine weiteren Pakete.

1. Unter **Releases** `dvpkg-<version>-windows.zip` laden und entpacken.
2. In cmd oder PowerShell im entpackten Ordner:

```bat
dvpkg feeds
dvpkg list -f annual_2026 -g identity
dvpkg download -f annual_2026 identityprovider --deps -o C:\ddp
dvpkg mirror -f annual_2026 -o D:\dvelop-feed --only identityprovider actions
```

`dvpkg.cmd` startet `dvpkg.py` mit dem `py`-Launcher oder `python.exe`.
Für die Aufgabenplanung: Programm `C:\Pfad\dvpkg.cmd`, Argumente z. B.
`mirror -f annual_2026 -o D:\dvelop-feed --only identityprovider actions`.

**Proxy:** Python übernimmt den in Windows eingetragenen Proxy automatisch.
Verlangt der Proxy eine Anmeldung (Fehler 407), die Zugangsdaten einmalig in der
Windows-Anmeldeinformationsverwaltung hinterlegen. Das Passwort wird verdeckt
abgefragt und verschlüsselt an dein Windows-Konto gebunden gespeichert:

```bat
cmdkey /generic:dvpkg-proxy /user:DOMAIN\benutzername /pass
```

dvpkg liest den Eintrag `dvpkg-proxy` bei jedem Lauf selbst aus. Prüfen mit
`cmdkey /list:dvpkg-proxy`, entfernen mit `cmdkey /delete:dvpkg-proxy`.
Anderer Eintragsname: Umgebungsvariable `DVPKG_PROXY_CRED`.

Das funktioniert für Proxys mit Basic-Anmeldung. Meldet der Proxy nur per
NTLM/Kerberos an, hilft ein lokaler Vermittler wie `px`.

Ist der Proxy nur über ein PAC-Skript konfiguriert, findet Python ihn nicht.
Dann Proxy-Adresse ohne Passwort setzen: `set HTTPS_PROXY=http://proxy.firma.local:8080`.

## Release erstellen

Versionsnummer in `VERSION` erhöhen und auf `main` pushen (oder einen Tag
`vX.Y.Z` pushen). Die GitHub Action baut Tag und Release.

## Weboberfläche (`web/`)

`web/index.html` ist eine einzelne statische Seite: Kanal wählen, Produkte oder
Pakete anklicken, Abhängigkeiten werden aufgelöst, Gesamtgröße, Download-Links
und ein fertiger `dvpkg`-/curl-Befehl werden angezeigt.

- Auf einem eigenen Webserver lädt die Seite die Indizes live vom Repository
  (der Server erlaubt CORS).
- Ist das nicht möglich, nutzt sie `web/snapshot.json`.
  Aktualisieren mit `python3 web/snapshot.py`.

```bash
python3 -m http.server 8080 -d web
```
