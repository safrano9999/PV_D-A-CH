# M2.1 Auftrag – Config-gesteuertes Vision-System

## Pflicht: Zuerst vollständig lesen
- PV_D-A-CH.py (bestehender M2 Prototyp)
- PV_D-A-CH.toml (Config mit neuen [vision.questions])
- map_sources.toml
- .PV_D-A-CHenv

---

## Aufgabe 1: Config-gesteuerter Prompt

Die `PV_D-A-CH.toml` enthält `[vision.questions]` in diesem Format:
```toml
key = { type = "float|int|bool|string", question = "Anweisung" }
```

Baue eine Funktion `build_prompt(config)` die:
1. `system_instruction` aus toml als System-Prompt verwendet
2. Alle Keys aus `[vision.questions]` liest
3. Für `building_description`: die `[vision.building_types].terms` in die Question einfügt
4. Dynamisch einen User-Prompt zusammenbaut: `"key (type): question"` pro Zeile
5. Falls `include_certainty = true`: Anweisung hinzufügen dass für jeden Key auch `key_certainty (float 0.0-1.0)` im JSON enthalten sein muss
6. Den erwarteten JSON-Output beschreibt

---

## Aufgabe 2: Auto-Migration (Config -> DB-Spalten)

Funktion `ensure_vision_columns(engine, config)`:
- Liest SHOW COLUMNS FROM pv_dach
- Für jeden Key in `[vision.questions]`:
  - Typ-Mapping: float->FLOAT, int->INT, bool->TINYINT(1), string->VARCHAR(255)
  - Wenn Spalte fehlt: ALTER TABLE pv_dach ADD COLUMN {key} {TYP} NULL
  - Wenn include_certainty=true und {key}_certainty fehlt: ALTER TABLE pv_dach ADD COLUMN {key}_certainty FLOAT NULL
- Zusätzlich: potential_kwp FLOAT NULL anlegen wenn nicht vorhanden
- Nur ADD COLUMN, NIEMALS DROP oder MODIFY

---

## Aufgabe 3: Vision-Analyse mit Config-Keys

Funktion `analyze_image_vision(image, config)`:
- Baut Prompt dynamisch via build_prompt(config)
- LiteLLM completion mit model aus config, fallback auf fallback_models
- API-Keys kommen aus den Env-Variablen (bereits geladen): GEMINI_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY
- JSON parsen: alle Keys aus [vision.questions] + optional _certainty Keys
- Berechnetes Feld: potential_kwp = potential_module_count * 430 / 1000 (vom Skript, nicht vom Modell)
- Gibt Dict zurück mit allen Feldern

---

## Aufgabe 4: DB-Writeback mit Config-Keys

Funktion `write_vision_result(engine, address_id, plz, country, result, config)`:
- Baut UPDATE-Query dynamisch aus Config-Keys
- Schreibt alle vorhandenen Keys aus result in DB
- Setzt vision_timestamp = NOW(), status = "fertig"
- Speichert sat_image_blob wenn store_image_blob=true in config ODER --yard CLI-Flag gesetzt

---

## Aufgabe 5: Erweiterte CLI-Argumente

### --plz Erweiterung
--plz "20095, 200*, 20000-20999" -> komma-getrennt:
- Einzeln: 75210
- Wildcard: 750* (LIKE in SQL, * wird zu %)
- Range: 75000-75999 (BETWEEN in SQL)

Hilfsfunktion parse_plz_filter(plz_str) -> SQL WHERE clause

### --street (NEU)
--street "berg*, hauptstraße" -> Wildcard *, case-insensitive, komma-getrennt
SQL: LOWER(street) LIKE LOWER(pattern) mit * zu %

### --housenumbers (NEU)
--housenumbers "1-3, 6" -> Ranges + Einzeln + Suffixe (a,b,c immer inkludiert)
- 1-3 -> housenumber LIKE 1% OR housenumber LIKE 2% OR housenumber LIKE 3%
- 6 -> housenumber LIKE 6%

### Filter greifen überall
Vision-Pipeline, Export, Stats: alle nutzen dieselben Filter-Funktionen.

---

## Aufgabe 6: Integration in main()

Vollständiger Flow wenn --plz + --country (ohne --osm-only, --export, --stats-only):
1. Config laden (PV_D-A-CH.toml)
2. ensure_vision_columns() ausfuehren (Auto-Migration)
3. Source ermitteln (auto-detect oder --source flag)
4. Adressen mit status="offen" laden (mit --street/--housenumbers Filter)
5. LIMIT: default 5 (fuer Tests), --full-run fuer unbegrenzt
6. Pro Adresse: Fortschritt ausgeben, Bild holen, Vision, potential_kwp berechnen, DB-Write
7. Abschluss: "5 fertig, 0 Fehler. Verbleibend: 3280 offen."

---

## Tests nach Implementierung

Fuhre diese Tests aus:

Test 1 - Stats:
  source venv/bin/activate && python PV_D-A-CH.py --stats-only

Test 2 - Street/Housenumber Filter:
  python PV_D-A-CH.py --plz 75210 --country DE --street "berg*" --housenumbers "3"

Test 3 - Mini Vision-Run (5 Adressen):
  python PV_D-A-CH.py --plz 75210 --country DE

---

## Wenn fertig
openclaw system event --text "M2.1 fertig: Config-System, Auto-Migration, dynamischer Prompt, erweitertes Filter-CLI implementiert" --mode now
