"""Download and query GTFS static schedule data via SQLite cache."""

import csv
import io
import os
import sqlite3
import time
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path

import requests

from .config import GTFS_STATIC_URL, GTFS_STATIC_URL_LD, NUCLEUS_NAMES


class AmbiguousStopError(Exception):
    """Raised when a stop name matches multiple distinct stops."""
    def __init__(self, query: str, matches: list[str]):
        self.query = query
        self.matches = matches
        super().__init__(f"Multiple stops match '{query}': {', '.join(matches)}")


def extract_train_number(trip_id: str) -> str:
    """Extract train number from any trip_id format.

    Cercanías: '5175V15720R11' -> '15720'
    LD: '0810912026-03-19' -> '08109'
    """
    import re
    # LD format: 5 digits + variant + date
    m = re.match(r'^(\d{5})\d\d{4}-\d{2}-\d{2}$', trip_id)
    if m:
        return m.group(1)
    # Cercanías format: prefix + train_number + line_name
    m = re.search(r'(\d{5})[A-Z]', trip_id)
    if m:
        return m.group(1)
    return trip_id


# Map LD line names to short type labels matching our classifier output
_LD_TYPE_MAP = {
    "REGIONAL": "R",
    "REG.EXP.": "RE",
}


def _merge_and_deduplicate(results: list[dict]) -> list[dict]:
    """Merge, deduplicate, classify, and clean results from both feeds.

    Handles:
    1. Cross-feed merge: same train in both cercanías and LD feeds. Merges the cercanías
       line code (R11, R15) with the LD type (MD, REG.EXP.) so e.g. LD "MD" + cercanías
       "R11" becomes line=R11, train_type=MD.
    2. LD variants dedup: same train number with different commercial IDs (e.g. 00626-1 vs 00626-2),
       identical at origin/destination but diverging later. Keep first seen.
    3. Train type classification: for cercanías lines with intermediate_stops, classify as MD/R.
    4. Strip internal fields (source) before returning.

    Returns clean results ready to use.
    """
    if not results:
        return results

    def _result_times(r: dict) -> tuple[str, str]:
        dep = _pad_time(r.get("departure_time") or r.get("time", ""))[:5]
        arr = _pad_time(r.get("arrival_time") or r.get("time", ""))[:5]
        return dep, arr

    # Pass 1: Cross-feed merge (cercanías line code + LD type)
    has_sources = any(r.get("source") for r in results)
    if has_sources:
        ld_by_key: dict[tuple, dict] = {}  # (train_num, dep, arr) -> LD result
        ld_results = []
        cer_results = []

        for r in results:
            if r.get("source") == "ld":
                ld_results.append(r)
                num = extract_train_number(r["trip_id"])
                key = (num, *_result_times(r))
                ld_by_key.setdefault(key, r)
            else:
                cer_results.append(r)

        if ld_results:
            # Enrich LD results with cercanías line codes
            for r in cer_results:
                num = extract_train_number(r["trip_id"])
                key = (num, *_result_times(r))
                ld_match = ld_by_key.get(key)
                if ld_match:
                    # Merge: cercanías has line code, LD has type (in its "line" field)
                    ld_type = ld_match["line"]
                    ld_match["train_type"] = _LD_TYPE_MAP.get(ld_type, ld_type)
                    ld_match["line"] = r["line"]

            # Keep cercanías results that don't overlap with LD
            seen_ld_nums = {extract_train_number(r["trip_id"]) for r in ld_results}
            seen_ld_times = {_result_times(r) for r in ld_results}
            results = list(ld_results)
            for r in cer_results:
                num = extract_train_number(r["trip_id"])
                if num not in seen_ld_nums and _result_times(r) not in seen_ld_times:
                    results.append(r)

    # Pass 2: Variant dedup (same train number + same dep/arr times)
    seen: set[tuple] = set()
    deduped = []
    for r in results:
        num = extract_train_number(r["trip_id"])
        dep, arr = _result_times(r)
        key = (num, dep, arr)
        if key not in seen:
            seen.add(key)
            deduped.append(r)

    # Pass 3: Classify train types (only for results with intermediate_stops)
    has_intermediate_stops = deduped and "intermediate_stops" in deduped[0]
    if has_intermediate_stops:
        from .train_type import classify

        by_line: dict[str, list[dict]] = {}
        for r in deduped:
            by_line.setdefault(r["line"], []).append(r)

        for line_name, line_results in by_line.items():
            has_cercanias = any(r.get("source") == "cercanias" for r in line_results)
            untyped = [r for r in line_results if not r.get("train_type")]
            if has_cercanias and len(line_results) > 1 and untyped:
                max_stops = max(r["intermediate_stops"] for r in line_results)
                for r in untyped:
                    r["train_type"] = classify(r["intermediate_stops"], max_stops).value
            else:
                for r in untyped:
                    r["train_type"] = ""
    else:
        # Ensure all results have train_type field (even if empty)
        for r in deduped:
            if not r.get("train_type"):
                r["train_type"] = ""

    # Pass 4: Strip internal fields
    for r in deduped:
        r.pop("source", None)

    return deduped


def _pad_time(t: str) -> str:
    """Pad GTFS time to HH:MM:SS for consistent comparison."""
    t = t.strip()
    if len(t) >= 7 and t[1] == ":":
        t = "0" + t
    return t


def _normalize(text: str) -> str:
    """Normalize text for accent-insensitive, case-insensitive matching."""
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return text.upper()


CACHE_DIR = Path(os.environ.get("RENFE_CACHE_DIR", Path.home() / ".cache" / "renfe-skill"))
CACHE_MAX_AGE = 3600 * 24 * 7  # 1 week


def _zip_path() -> Path:
    return CACHE_DIR / "gtfs_cer.zip"


def _zip_path_ld() -> Path:
    return CACHE_DIR / "gtfs_ld.zip"


def _db_path() -> Path:
    return CACHE_DIR / "gtfs.db"


def _needs_download(zip_path: Path) -> bool:
    if not zip_path.exists():
        return True
    return (time.time() - zip_path.stat().st_mtime) > CACHE_MAX_AGE


def _needs_rebuild() -> bool:
    db = _db_path()
    if not db.exists():
        return True
    db_mtime = db.stat().st_mtime
    for zp in [_zip_path(), _zip_path_ld()]:
        if zp.exists() and db_mtime < zp.stat().st_mtime:
            return True
    return False


def _stripped_reader(zf, filename):
    """CSV reader that strips both keys and values."""
    with zf.open(filename) as f:
        reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
        for row in reader:
            yield {k.strip(): v.strip() for k, v in row.items()}


def _load_zip_into_db(conn: sqlite3.Connection, zip_path: Path, source: str) -> None:
    """Load a GTFS zip into the database."""
    with zipfile.ZipFile(zip_path) as zf:
        # stops — upsert (shared between feeds)
        conn.executemany(
            "INSERT OR REPLACE INTO stops VALUES (?,?,?,?,?)",
            ((r["stop_id"], r["stop_name"], _normalize(r["stop_name"]),
              float(r["stop_lat"]), float(r["stop_lon"]))
             for r in _stripped_reader(zf, "stops.txt"))
        )

        # routes
        conn.executemany(
            "INSERT OR IGNORE INTO routes VALUES (?,?,?,?,?)",
            ((r["route_id"], r["route_short_name"], r["route_long_name"],
              NUCLEUS_NAMES.get(r["route_id"][:2], r["route_id"][:2]),
              source)
             for r in _stripped_reader(zf, "routes.txt"))
        )

        # calendar
        conn.executemany(
            "INSERT OR IGNORE INTO calendar VALUES (?,?,?,?,?,?,?,?,?,?)",
            ((r["service_id"],
              int(r["monday"]), int(r["tuesday"]), int(r["wednesday"]),
              int(r["thursday"]), int(r["friday"]), int(r["saturday"]),
              int(r["sunday"]), r["start_date"], r["end_date"])
             for r in _stripped_reader(zf, "calendar.txt"))
        )

        # calendar_dates (exceptions)
        filenames = zf.namelist()
        if "calendar_dates.txt" in filenames:
            conn.executemany(
                "INSERT OR IGNORE INTO calendar_dates VALUES (?,?,?)",
                ((r["service_id"], r["date"], int(r["exception_type"]))
                 for r in _stripped_reader(zf, "calendar_dates.txt"))
            )

        # trips
        conn.executemany(
            "INSERT OR IGNORE INTO trips VALUES (?,?,?)",
            ((r["trip_id"], r["route_id"], r["service_id"])
             for r in _stripped_reader(zf, "trips.txt"))
        )

        # stop_times
        conn.executemany(
            "INSERT INTO stop_times VALUES (?,?,?,?,?)",
            ((r["trip_id"], r["stop_id"], r["arrival_time"],
              r["departure_time"], int(r["stop_sequence"]))
             for r in _stripped_reader(zf, "stop_times.txt"))
        )


def _build_db(zip_paths: list[tuple[Path, str]], db_path: Path) -> None:
    """Build SQLite database from GTFS zips. ~10s one-time cost."""
    import sys
    print("Building schedule database...", end=" ", flush=True, file=sys.stderr)
    start = time.time()

    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=OFF")

    conn.executescript("""
        CREATE TABLE stops (
            stop_id TEXT PRIMARY KEY,
            stop_name TEXT,
            stop_name_norm TEXT,
            stop_lat REAL,
            stop_lon REAL
        );
        CREATE TABLE routes (
            route_id TEXT PRIMARY KEY,
            route_short_name TEXT,
            route_long_name TEXT,
            nucleus TEXT,
            source TEXT
        );
        CREATE TABLE calendar (
            service_id TEXT PRIMARY KEY,
            monday INTEGER, tuesday INTEGER, wednesday INTEGER,
            thursday INTEGER, friday INTEGER, saturday INTEGER, sunday INTEGER,
            start_date TEXT,
            end_date TEXT
        );
        CREATE TABLE calendar_dates (
            service_id TEXT,
            date TEXT,
            exception_type INTEGER
        );
        CREATE TABLE trips (
            trip_id TEXT PRIMARY KEY,
            route_id TEXT,
            service_id TEXT
        );
        CREATE TABLE stop_times (
            trip_id TEXT,
            stop_id TEXT,
            arrival_time TEXT,
            departure_time TEXT,
            stop_sequence INTEGER
        );
    """)

    for zip_path, source in zip_paths:
        if zip_path.exists():
            _load_zip_into_db(conn, zip_path, source)

    # Indexes — built after bulk insert for speed
    conn.executescript("""
        CREATE INDEX idx_stop_times_stop_id ON stop_times(stop_id);
        CREATE INDEX idx_stop_times_trip_id ON stop_times(trip_id);
        CREATE INDEX idx_trips_route_id ON trips(route_id);
        CREATE INDEX idx_trips_service_id ON trips(service_id);
        CREATE INDEX idx_routes_short_name ON routes(route_short_name);
        CREATE INDEX idx_calendar_dates_service ON calendar_dates(service_id, date);
    """)

    conn.commit()
    conn.close()

    # Set db mtime to latest zip mtime
    latest_mtime = max(zp.stat().st_mtime for zp, _ in zip_paths if zp.exists())
    os.utime(db_path, (latest_mtime, latest_mtime))

    elapsed = time.time() - start
    print(f"done ({elapsed:.1f}s)", file=sys.stderr)


def download_gtfs(force: bool = False) -> Path:
    """Download GTFS zips if stale, build SQLite DB if needed. Returns path to DB."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    zips = [
        (_zip_path(), GTFS_STATIC_URL, "cercanias"),
        (_zip_path_ld(), GTFS_STATIC_URL_LD, "ld"),
    ]

    for zp, url, _ in zips:
        if force or _needs_download(zp):
            resp = requests.get(url, timeout=120)
            resp.raise_for_status()
            zp.write_bytes(resp.content)

    db = _db_path()
    if force or _needs_rebuild():
        _build_db([(zp, source) for zp, _, source in zips], db)

    return db


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def load_routes(db_path: Path) -> list[dict]:
    conn = _connect(db_path)
    rows = conn.execute("SELECT * FROM routes").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def load_stops(db_path: Path) -> dict[str, dict]:
    conn = _connect(db_path)
    rows = conn.execute("SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops").fetchall()
    conn.close()
    return {r["stop_id"]: dict(r) for r in rows}


def find_routes(db_path: Path, line: str | None = None, nucleus: str | None = None) -> list[dict]:
    """Find routes matching a line name and/or nucleus."""
    conn = _connect(db_path)
    query = "SELECT * FROM routes WHERE 1=1"
    params: list = []
    if line:
        query += " AND UPPER(route_short_name) = ?"
        params.append(line.upper())
    if nucleus:
        nuc_upper = nucleus.upper()
        query += " AND (route_id LIKE ? OR UPPER(nucleus) LIKE ?)"
        params.extend([f"{nuc_upper}%", f"%{nuc_upper}%"])
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _get_active_services(conn: sqlite3.Connection, date_str: str) -> set[str]:
    """Get service_ids active on a given date using an existing connection.

    Uses calendar.txt for regular schedules, then applies calendar_dates.txt
    exceptions (type 1 = added, type 2 = removed).
    """
    dt = datetime.strptime(date_str, "%Y%m%d")
    day_col = dt.strftime("%A").lower()

    rows = conn.execute(
        f"SELECT service_id FROM calendar WHERE start_date <= ? AND end_date >= ? AND {day_col} = 1",
        (date_str, date_str)
    ).fetchall()
    services = {r["service_id"] for r in rows}

    exceptions = conn.execute(
        "SELECT service_id, exception_type FROM calendar_dates WHERE date = ?",
        (date_str,)
    ).fetchall()
    for e in exceptions:
        if e["exception_type"] == 1:
            services.add(e["service_id"])
        elif e["exception_type"] == 2:
            services.discard(e["service_id"])

    return services


def get_active_services(db_path: Path, date_str: str) -> set[str]:
    """Get service_ids active on a given date (YYYYMMDD)."""
    conn = _connect(db_path)
    services = _get_active_services(conn, date_str)
    conn.close()
    return services


def find_trips(db_path: Path, route_ids: set[str], service_ids: set[str] | None = None) -> list[dict]:
    """Find trips for given route_ids, optionally filtered by service_ids."""
    conn = _connect(db_path)
    placeholders = ",".join("?" for _ in route_ids)
    query = f"SELECT * FROM trips WHERE route_id IN ({placeholders})"
    params = list(route_ids)
    if service_ids:
        svc_ph = ",".join("?" for _ in service_ids)
        query += f" AND service_id IN ({svc_ph})"
        params.extend(service_ids)
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def find_stop_times(db_path: Path, trip_ids: set[str]) -> dict[str, list[dict]]:
    """Load stop_times grouped by trip_id."""
    conn = _connect(db_path)
    # Process in chunks to avoid SQLite variable limit
    by_trip: dict[str, list[dict]] = {}
    trip_list = list(trip_ids)
    chunk_size = 900  # SQLite limit is 999 variables
    for i in range(0, len(trip_list), chunk_size):
        chunk = trip_list[i:i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT * FROM stop_times WHERE trip_id IN ({placeholders}) ORDER BY trip_id, stop_sequence",
            chunk
        ).fetchall()
        for r in rows:
            by_trip.setdefault(r["trip_id"], []).append(dict(r))
    conn.close()
    return by_trip


def _resolve_trips(
    db_path: Path,
    date_str: str | None,
    line: str | None,
) -> tuple[sqlite3.Connection, set[str], dict[str, str], dict[str, str]]:
    """Resolve active trips for a given date and optional line filter.

    Returns:
        conn: Database connection (caller must close)
        service_ids: Set of active service IDs
        trip_to_line: Map of trip_id to line name
        trip_to_source: Map of trip_id to source feed (cercanias/ld)
    """
    if date_str is None:
        date_str = datetime.now().strftime("%Y%m%d")

    conn = _connect(db_path)

    # Get active services
    service_ids = _get_active_services(conn, date_str)
    if not service_ids:
        return conn, service_ids, {}, {}

    # Build trip query with optional line filter
    svc_ph = ",".join("?" for _ in service_ids)
    if line:
        trip_query = f"""
            SELECT t.trip_id, r.route_short_name as line, r.source
            FROM trips t
            JOIN routes r ON t.route_id = r.route_id
            WHERE t.service_id IN ({svc_ph})
            AND UPPER(r.route_short_name) = ?
        """
        trip_params = list(service_ids) + [line.upper()]
    else:
        trip_query = f"""
            SELECT t.trip_id, r.route_short_name as line, r.source
            FROM trips t
            JOIN routes r ON t.route_id = r.route_id
            WHERE t.service_id IN ({svc_ph})
        """
        trip_params = list(service_ids)

    trip_rows = conn.execute(trip_query, trip_params).fetchall()
    trip_to_line = {r["trip_id"]: r["line"] for r in trip_rows}
    trip_to_source = {r["trip_id"]: r["source"] for r in trip_rows}

    return conn, service_ids, trip_to_line, trip_to_source


def search_schedule(
    db_path: Path,
    line: str | None,
    origin: str,
    destination: str,
    date_str: str | None = None,
    after_time: str | None = None,
    before_time: str | None = None,
) -> list[dict]:
    """Search for trips from origin to destination, optionally on a specific line.

    Returns list of dicts with departure_time, arrival_time, origin_stop, dest_stop,
    trip_id, line, intermediate_stops, train_type.
    """
    conn, service_ids, trip_to_line, trip_to_source = _resolve_trips(db_path, date_str, line)

    if not trip_to_line:
        conn.close()
        return []

    origin_norm = _normalize(origin)
    dest_norm = _normalize(destination)

    # Find matching stop_ids
    origin_stops = conn.execute(
        "SELECT stop_id, stop_name FROM stops WHERE stop_name_norm LIKE ?",
        (f"%{origin_norm}%",)
    ).fetchall()
    dest_stops = conn.execute(
        "SELECT stop_id, stop_name FROM stops WHERE stop_name_norm LIKE ?",
        (f"%{dest_norm}%",)
    ).fetchall()

    if not origin_stops or not dest_stops:
        conn.close()
        return []

    origin_ids = {r["stop_id"] for r in origin_stops}
    dest_ids = {r["stop_id"] for r in dest_stops}
    origin_names = {r["stop_id"]: r["stop_name"] for r in origin_stops}
    dest_names = {r["stop_id"]: r["stop_name"] for r in dest_stops}

    # Find trips that pass through both origin and destination stops
    # Use SQL to find matching pairs efficiently
    origin_ph = ",".join("?" for _ in origin_ids)
    dest_ph = ",".join("?" for _ in dest_ids)
    trip_list = list(trip_to_line.keys())

    results = []
    chunk_size = 500
    for i in range(0, len(trip_list), chunk_size):
        chunk = trip_list[i:i + chunk_size]
        trip_ph = ",".join("?" for _ in chunk)

        # Get origin stop_times
        origin_rows = conn.execute(
            f"""SELECT trip_id, stop_id, departure_time, stop_sequence
                FROM stop_times
                WHERE trip_id IN ({trip_ph}) AND stop_id IN ({origin_ph})""",
            chunk + list(origin_ids)
        ).fetchall()

        # Get destination stop_times
        dest_rows = conn.execute(
            f"""SELECT trip_id, stop_id, arrival_time, stop_sequence
                FROM stop_times
                WHERE trip_id IN ({trip_ph}) AND stop_id IN ({dest_ph})""",
            chunk + list(dest_ids)
        ).fetchall()

        # Build lookup: trip_id -> (earliest origin, latest dest)
        trip_origin: dict[str, dict] = {}
        for r in origin_rows:
            tid = r["trip_id"]
            if tid not in trip_origin or r["stop_sequence"] < trip_origin[tid]["stop_sequence"]:
                trip_origin[tid] = dict(r)

        trip_dest: dict[str, dict] = {}
        for r in dest_rows:
            tid = r["trip_id"]
            if tid not in trip_dest or r["stop_sequence"] > trip_dest[tid]["stop_sequence"]:
                trip_dest[tid] = dict(r)

        # Match trips where origin comes before destination
        for tid in trip_origin:
            if tid not in trip_dest:
                continue
            o = trip_origin[tid]
            d = trip_dest[tid]
            if o["stop_sequence"] >= d["stop_sequence"]:
                continue

            dep = o["departure_time"]
            if after_time and _pad_time(dep)[:5] < after_time:
                continue
            if before_time and _pad_time(dep)[:5] > before_time:
                continue

            intermediate_stops = d["stop_sequence"] - o["stop_sequence"] - 1

            results.append({
                "trip_id": tid,
                "line": trip_to_line[tid],
                "source": trip_to_source.get(tid, ""),
                "departure_time": dep,
                "arrival_time": d["arrival_time"],
                "origin_stop": origin_names.get(o["stop_id"], o["stop_id"]),
                "destination_stop": dest_names.get(d["stop_id"], d["stop_id"]),
                "origin_stop_id": o["stop_id"],
                "destination_stop_id": d["stop_id"],
                "intermediate_stops": intermediate_stops,
            })

    conn.close()

    results = _merge_and_deduplicate(results)

    # Check for ambiguous stops in actual results
    if results:
        result_origins = sorted({r["origin_stop"] for r in results})
        if len(result_origins) > 1:
            raise AmbiguousStopError(origin, result_origins)
        result_dests = sorted({r["destination_stop"] for r in results})
        if len(result_dests) > 1:
            raise AmbiguousStopError(destination, result_dests)

    results.sort(key=lambda r: _pad_time(r["departure_time"]))
    return results


def _search_stop_board(
    db_path: Path,
    stop: str,
    mode: str,  # "departures" or "arrivals"
    line: str | None = None,
    date_str: str | None = None,
    after_time: str | None = None,
    before_time: str | None = None,
) -> list[dict]:
    """Shared logic for departures/arrivals board.

    mode="departures": exclude trips ending at this stop, show final stop as destination.
    mode="arrivals": exclude trips starting at this stop, show first stop as origin.
    """
    conn, service_ids, trip_to_line, trip_to_source = _resolve_trips(db_path, date_str, line)

    if not trip_to_line:
        conn.close()
        return []

    stop_norm = _normalize(stop)

    stop_rows = conn.execute(
        "SELECT stop_id, stop_name FROM stops WHERE stop_name_norm LIKE ?",
        (f"%{stop_norm}%",)
    ).fetchall()
    if not stop_rows:
        conn.close()
        return []

    stop_ids = {r["stop_id"] for r in stop_rows}
    stop_name = stop_rows[0]["stop_name"]

    stop_ph = ",".join("?" for _ in stop_ids)
    trip_list = list(trip_to_line.keys())

    if mode == "departures":
        seq_filter = "<"
        seq_func = "MAX"
        time_col = "departure_time"
    else:  # arrivals
        seq_filter = ">"
        seq_func = "MIN"
        time_col = "arrival_time"

    results = []
    chunk_size = 500
    for i in range(0, len(trip_list), chunk_size):
        chunk = trip_list[i:i + chunk_size]
        trip_ph = ",".join("?" for _ in chunk)

        # Get time at this stop, excluding terminal stops
        rows = conn.execute(
            f"""SELECT st.trip_id, st.{time_col}, st.stop_sequence, st.stop_id
                FROM stop_times st
                WHERE st.trip_id IN ({trip_ph}) AND st.stop_id IN ({stop_ph})
                AND st.stop_sequence {seq_filter} (
                    SELECT {seq_func}(stop_sequence) FROM stop_times WHERE trip_id = st.trip_id
                )""",
            chunk + list(stop_ids)
        ).fetchall()

        if not rows:
            continue

        # Get the other end: final stop for departures, first stop for arrivals
        matching_tids = list({r["trip_id"] for r in rows})
        mtid_ph = ",".join("?" for _ in matching_tids)
        if mode == "departures":
            end_func, end_col = "MAX", "stop_name"
        else:
            end_func, end_col = "MIN", "stop_name"

        end_rows = conn.execute(
            f"""SELECT st.trip_id, s.stop_name
                FROM stop_times st
                JOIN stops s ON st.stop_id = s.stop_id
                WHERE st.trip_id IN ({mtid_ph})
                AND st.stop_sequence = (
                    SELECT {end_func}(stop_sequence) FROM stop_times WHERE trip_id = st.trip_id
                )""",
            matching_tids
        ).fetchall()

        end_by_trip = {r["trip_id"]: r["stop_name"] for r in end_rows}

        for r in rows:
            tid = r["trip_id"]
            t = r[time_col]

            if after_time and _pad_time(t)[:5] < after_time:
                continue
            if before_time and _pad_time(t)[:5] > before_time:
                continue

            stop_names = {sr["stop_id"]: sr["stop_name"] for sr in stop_rows}
            entry = {
                "trip_id": tid,
                "line": trip_to_line[tid],
                "source": trip_to_source.get(tid, ""),
                "time": t,
                "stop_name": stop_names.get(r["stop_id"], stop_name),
            }
            if mode == "departures":
                entry["destination"] = end_by_trip.get(tid, "?")
            else:
                entry["origin"] = end_by_trip.get(tid, "?")

            results.append(entry)

    conn.close()

    results = _merge_and_deduplicate(results)

    # Check for ambiguous stops in actual results
    if results:
        result_stops = sorted({r["stop_name"] for r in results})
        if len(result_stops) > 1:
            raise AmbiguousStopError(stop, result_stops)

    results.sort(key=lambda r: _pad_time(r["time"]))
    return results


def search_departures(
    db_path: Path,
    stop: str,
    line: str | None = None,
    date_str: str | None = None,
    after_time: str | None = None,
    before_time: str | None = None,
) -> list[dict]:
    """List all departures from a stop."""
    return _search_stop_board(db_path, stop, "departures", line, date_str, after_time, before_time)


def search_arrivals(
    db_path: Path,
    stop: str,
    line: str | None = None,
    date_str: str | None = None,
    after_time: str | None = None,
    before_time: str | None = None,
) -> list[dict]:
    """List all arrivals at a stop."""
    return _search_stop_board(db_path, stop, "arrivals", line, date_str, after_time, before_time)
