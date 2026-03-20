# renfe-skill

<img width="49%" alt="image" src="https://github.com/user-attachments/assets/751f4631-33e8-4f84-bf79-eceaaac36e03" />
<img width="49%" alt="image" src="https://github.com/user-attachments/assets/42943380-5541-4be0-bdba-bce9493ae629" />

Query RENFE train schedules and realtime alerts via GTFS — cercanías, rodalies, and long-distance (AVE, AVANT, ALVIA, Intercity, Regional, Media Distancia, Euromed).

Trains are automatically classified by type: express (MD) or all-stops (R) for cercanías lines, and by commercial product (AVE, AVANT, etc.) for long-distance.

## Install

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv venv && uv pip install -e .
```

## Usage

### Schedule

Search by origin and destination. Line is auto-detected when omitted. Works across all train types — cercanías, regional, and long-distance.

```
$ renfe schedule --from Sants --to Girona --after 17:00 --before 21:00

Schedule for AVANT, AVE, MD, R11: Barcelona-Sants → Girona on 20260320
(after 17:00, before 21:00)

  Train   Line   Departure   Arrival  Type
───────  ─────  ──────────  ────────  ────
  08377  AVANT       17:05     17:47
  15816    R11       17:16     18:47     R
  15818    R11       17:46     19:05    MD
  03143    AVE       17:59     18:45
  34143  AVANT       17:59     18:45
  15728    R11       18:16     19:35    MD
  15732     MD       18:46     20:07
  15820    R11       19:16     20:47     R
  15734    R11       19:46     21:05    MD
  03163    AVE       19:54     20:39
  34163  AVANT       19:54     20:39
  15738     MD       20:46     22:15

12 trips found.
```

```bash
renfe schedule --from "Sants" --to "Sitges"            # auto-detect line
renfe schedule --line R11 --from "Sants" --to "Figueres"
renfe schedule --from "Sants" --to "Girona" --after now --before +2h
renfe schedule --from "Sants" --to "Camp Tarragona"    # long-distance (AVE/AVANT)
```

### Departures

All trains from a stop — like a station screen. Shows cercanías, regional, and long-distance.

```
$ renfe dep --stop Sants --after 17:00 --before 17:30

Departures from Barcelona-Sants on 20260320
(after 17:00, before 17:30)

  Train      Line   Departure  Type  Destination
───────  ────────  ──────────  ────  ──────────────────────────────
  25444       R2N       17:01        Sant Celoni
  15015  REG.EXP.       17:03        Reus
  25767        R1       17:04        Arenys De Mar
  08377     AVANT       17:05        Figueres Vilafant
  25540       R2S       17:06        Barcelona-Estació De França
  77746        R4       17:07        Martorell-Central
  25833        R1       17:10        Mataró
  77644        R4       17:13        Terrassa Estacio Nord
  28371       R2S       17:15        Vilanova I La Geltrú
  15816       R11       17:16     R  Portbou
  77548        R4       17:22        Martorell-Central
  03170       AVE       17:25        Madrid Pta.Atocha - Almudena Grandes
  77444        R4       17:28        Terrassa Estacio Nord

13 departures.
```

### Arrivals

All trains arriving at a stop.

```
$ renfe arr --stop Girona --after 18:00 --before 20:00

Arrivals at Girona on 20260320
(after 18:00, before 20:00)

  Train     Line     Arrival  Type  Origin
───────  ───────  ──────────  ────  ──────────────────────────────
  34665      RG1       18:05        Maçanet-Massanes
  15876      R11       18:38     R  Portbou
  09742  AVE INT       18:38        Lyon Part Dieu
  03143      AVE       18:45        Madrid Pta.Atocha - Almudena Grandes
  34143    AVANT       18:45        Barcelona-Sants
  15816      R11       18:47     R  Barcelona-Sants
  15818      R11       19:05    MD  Barcelona-Sants
  15786      R11       19:17    MD  Figueres
  08396    AVANT       19:22        Figueres Vilafant
  15728      R11       19:35    MD  Barcelona-Sants
  34292    AVANT       19:49        Figueres Vilafant

11 arrivals.
```

### Live positions

```
$ renfe positions --line R11

Active trains on line R11:

   Train  Status          Stop                                  Lat        Lon
────────  ──────────────  ──────────────────────────────  ─────────  ─────────
   15728  STOPPED_AT      Barcelona-El Clot                41.40904    2.18739
   15700  IN_TRANSIT_TO   Girona                           41.75203    2.65400
   15786  IN_TRANSIT_TO   Flaçà                            42.14654    2.98188
   15816  IN_TRANSIT_TO   Girona                           41.98044    2.81710
   15818  IN_TRANSIT_TO   Maçanet-Massanes                 41.77885    2.67715
   15870  STOPPED_AT      Barcelona-Sants                  41.39203    2.16466
```

### Other commands

```bash
renfe alerts --line R11                     # service alerts
renfe delays --line R11                     # current delays
renfe stops --line R11                      # list stops on a line
renfe routes                                # list all lines
renfe routes --nucleus Barcelona            # filter by network
```

## Global flags

```bash
renfe schedule --from Sants --to Girona --no-rt        # skip RT (faster, no Delay column)
renfe dep --stop Sants --refresh                       # force re-download GTFS data
```

## Train types

When a train appears in both the cercanías and long-distance GTFS feeds, the tool merges the best info from each: the line code from cercanías (R11, R15) and the type label from long-distance (MD, REGIONAL). So an R11 train shows `line=R11, type=MD` rather than losing the line code.

For cercanías-only trains, type is classified by comparing stop counts: trips with fewer than 60% of the max stops are express (MD), rest are all-stops (R).

For pure long-distance trains (AVE, AVANT, ALVIA, etc.), the line name is the type — no separate Type column needed.

## Time arguments

`--after` and `--before` accept: `HH:MM`, `now`, `+1h`, `-30m`, `+1h30m`

All commands show the full day unless filtered.

## Stop name matching

Stop names are partial and accent-insensitive: "Gracia" matches "Gràcia", "Macanet" matches "Maçanet".

If a query matches multiple distinct stops (e.g. "Caldes" matches both Caldes D'estrac and Caldes De Malavella), you'll be asked to be more specific.

## Data sources

Cercanías:
- [GTFS static](https://ssl.renfe.com/ftransit/Fichero_CER_FOMENTO/fomento_transit.zip) — cached as SQLite, refreshed weekly
- [GTFS-RT](https://gtfsrt.renfe.com/) — vehicle positions, trip updates, service alerts

Long-distance (AV/LD):
- [GTFS static](https://ssl.renfe.com/gtransit/Fichero_AV_LD/google_transit.zip) — cached as SQLite, refreshed weekly
- [GTFS-RT](https://gtfsrt.renfe.com/) — vehicle positions, trip updates

## Supported networks

Madrid, Barcelona, Rodalies Catalunya, Málaga, Sevilla, Valencia, Bilbao, Santander, Asturias, Cádiz, Murcia/Alicante, Castellón, Zaragoza.

Long-distance: AVE, AVANT, ALVIA, AVLO, Intercity, Regional, Media Distancia, Euromed.

## Agent skill

This can be used as an agent skill. It works with [pi](https://pi.dev) and should also work with [Claude Code](https://docs.anthropic.com/en/docs/claude-code).

```bash
# pi
ln -s /path/to/renfe-skill ~/.pi/agent/skills/renfe-skill

# Claude Code
ln -s /path/to/renfe-skill ~/.claude/skills/renfe-skill
```

## License

MIT

---

Skill generated by Claude via [pi](https://pi.dev). Code their own, as-is, no guarantees.
