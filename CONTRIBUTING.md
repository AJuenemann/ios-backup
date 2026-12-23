# Entwicklung

## Einrichten und starten

Die Systemvoraussetzungen für GTK 4, libadwaita, PyGObject und den iPhone-Zugriff
stehen in der Installationssektion der [README](./README.md#installation).
Für eine isolierte Entwicklungsumgebung die System-GTK-Bindings verfügbar
halten und die venv außerhalb des Projektordners erstellen (das Projekt kann
auf FAT/vfat liegen):

```bash
python3 -m venv "$HOME/.local/share/ios-photos-dev/venv" --system-site-packages
source "$HOME/.local/share/ios-photos-dev/venv/bin/activate"
python -m pip install -e '.[test]'
bash run-dev.sh
```

Zum Entwickeln ohne angeschlossenes iPhone lässt sich ein Ordner mit
`DCIM/100APPLE` als Testgerät anzeigen:

```bash
bash run-dev.sh --fake-device /pfad/zum/foto-ordner
```

Tests ausführen:

```bash
python -m pytest -q
```

## Aufbau

- `ios_photos/device/`: Geräteerkennung und iPhone-Verbindung
- `ios_photos/media/`: Scannen, Metadaten und Vorschaubilder
- `ios_photos/library/`: Import, Datenbank und Mediathek-Wartung
- `ios_photos/ui/`: Fenster, Ansichten, Dialoge und Einstellungen
- `ios_photos/config.py`: Benutzerkonfiguration und XDG-Pfade
- `ios_photos/app.py`: GTK-Anwendung, Gerätemonitor und Startoptionen

Der Import läuft von den DCIM-Dateien über Geräteerkennung und Medien-Scanner
zum `library/importer.py`; dieser legt Originale ab und aktualisiert den Index
über `library/db.py`. Die Ansichten in `ui/` lesen aus dem Mediathek-Index.

## Änderungen erweitern

- Neue Medienverarbeitung gehört in `media/`; neue persistente Mediathek-Aktionen
  in `library/`.
- Neue Ansichten und Dialoge gehören in `ui/`; bestehende Ansichten und
  `tests/` zeigen, wie Datenfluss und Aktionen angebunden sind.
- Gerätezugriff bleibt in `device/`. Die Fake-Geräteoption ermöglicht Tests
  und manuelle UI-Prüfung ohne iPhone.
- Für Verhalten, das Daten verändert, ergänze Tests mit temporärer Mediathek
  und simulierter Gerätedatei, statt echte Nutzerdaten zu verwenden.
