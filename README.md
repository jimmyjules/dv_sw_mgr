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

## Download

Fertige Dateien gibt es unter **Releases**. Für Windows `dvpkg-<version>-windows.zip`
entpacken und `dvpkg feeds` aufrufen (cmd oder PowerShell).

Neues Release: Versionsnummer in `VERSION` erhöhen und auf `main` pushen
(oder einen Tag `vX.Y.Z` pushen). Die GitHub Action baut Tag und Release.

## PowerShell-Variante (`dvpkg.ps1`)

Gleiche Befehle, ohne Python. Läuft mit Windows PowerShell 5.1 (Windows 10/11,
Server 2016+) und PowerShell 7. Nutzt den Windows-Proxy mit der Anmeldung des
angemeldeten Benutzers.

```powershell
Unblock-File .\dvpkg.ps1   # einmalig, falls die Datei aus dem Internet geladen wurde
.\dvpkg.ps1 feeds
.\dvpkg.ps1 list -Feed annual_2026 -Grep identity
.\dvpkg.ps1 download -Feed annual_2026 actions -Deps -Out C:\ddp
.\dvpkg.ps1 diff -Feed annual_2026 -Out D:\dvelop-feed
.\dvpkg.ps1 mirror -Feed annual_2026 -Out D:\dvelop-feed -Only identityprovider,actions
```

Blockiert die Ausführungsrichtlinie Skripte, nimm `dvpkg.cmd` (gleiche Parameter) oder:

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\dvpkg.ps1 feeds
```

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
