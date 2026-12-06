import argparse
import gzip
import json
import math
import shutil
import sqlite3
from collections import defaultdict
from pathlib import Path

from fetch import ROOT, distance, read_sources

MERGE_METERS = 30
CELL_DEGREES = 0.0003
SCHEMA = """
CREATE TABLE places (
    id INTEGER PRIMARY KEY, name TEXT, lat REAL, lon REAL, categories TEXT,
    free INTEGER, sources TEXT, details TEXT
);
CREATE VIRTUAL TABLE places_index USING rtree(id, min_lat, max_lat, min_lon, max_lon);
CREATE TABLE sources (
    name TEXT PRIMARY KEY, license TEXT, attribution TEXT, homepage TEXT, region TEXT
);
"""


class Grid:
    def __init__(self):
        self.cells = defaultdict(list)
        self.spots = {}

    def nearest(self, record, bit):
        lat, lon = record["lat"], record["lon"]
        row, column = int(lat // CELL_DEGREES), int(lon // CELL_DEGREES)
        reach = math.ceil(1 / max(math.cos(math.radians(lat)), 0.01))
        keys = [
            (category, row + rows, column + columns)
            for category in record["categories"]
            for rows in (-1, 0, 1)
            for columns in range(-reach, reach + 1)
        ]

        candidates = {place for key in keys for place in self.cells.get(key, ())}
        distances = [
            (distance(lat, lon, *self.spots[place][:2]), place)
            for place in candidates
            if not self.spots[place][2] & bit
        ]
        meters, place = min(distances, default=(math.inf, None))
        return place if meters <= MERGE_METERS else None

    def add(self, place, record, bit, track):
        if place not in self.spots and not track:
            return
        spot = self.spots.setdefault(place, [record["lat"], record["lon"], 0])
        spot[2] |= bit
        row, column = int(spot[0] // CELL_DEGREES), int(spot[1] // CELL_DEGREES)
        for category in record["categories"]:
            cell = self.cells[category, row, column]
            if place not in cell:
                cell.append(place)


def reference(record):
    return {key: record[key] for key in ("source", "id", "url", "license")}


def insert(database, record):
    row = (
        record["name"],
        record["lat"],
        record["lon"],
        json.dumps(record["categories"]),
        record["free"],
        json.dumps([reference(record)], ensure_ascii=False),
        json.dumps({record["source"]: record["details"]}, ensure_ascii=False),
    )
    place = database.execute(
        "INSERT INTO places (name, lat, lon, categories, free, sources, details)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        row,
    ).lastrowid
    spot = (place, record["lat"], record["lat"], record["lon"], record["lon"])
    database.execute("INSERT INTO places_index VALUES (?, ?, ?, ?, ?)", spot)
    return place


def merge(database, place, record):
    name, categories, free, sources, details = database.execute(
        "SELECT name, categories, free, sources, details FROM places WHERE id = ?",
        (place,),
    ).fetchone()
    sources = json.loads(sources)
    if reference(record) not in sources:
        sources.append(reference(record))

    row = (
        max(name or "", record["name"] or "", key=len) or None,
        json.dumps(sorted({*json.loads(categories), *record["categories"]})),
        record["free"] if free is None else free,
        json.dumps(sources, ensure_ascii=False),
        json.dumps(
            {record["source"]: record["details"], **json.loads(details)},
            ensure_ascii=False,
        ),
        place,
    )
    database.execute(
        "UPDATE places SET name = ?, categories = ?, free = ?, sources = ?, details = ?"
        " WHERE id = ?",
        row,
    )


def read_records(paths):
    for path in paths:
        with gzip.open(path, "rt", encoding="utf-8") as lines:
            yield from map(json.loads, lines)


def unify(raw, database, sources):
    files = {name: sorted(raw.glob(f"{name}.*.jsonl.gz")) for name in sources}
    sizes = {name: sum(path.stat().st_size for path in files[name]) for name in sources}
    order = sorted(sources, key=sizes.get)
    grid = Grid()

    for number, name in enumerate(order):
        known, bit, track = {}, 1 << number, name != order[-1]
        for record in read_records(files[name]):
            place = known.get(record["id"]) or grid.nearest(record, bit)
            if place:
                merge(database, place, record)
            else:
                place = insert(database, record)
            known[record["id"]] = place
            grid.add(place, record, bit, track)
        database.commit()


def write_geojson(database, folder):
    files = {}
    rows = database.execute(
        "SELECT id, name, lat, lon, categories, free, sources FROM places"
    )
    for place, name, lat, lon, categories, free, sources in rows:
        properties = {
            "id": place,
            "name": name,
            "free": None if free is None else bool(free),
            "categories": json.loads(categories),
            "sources": json.loads(sources),
        }
        point = {"type": "Point", "coordinates": [lon, lat]}
        feature = {"type": "Feature", "geometry": point, "properties": properties}
        for category in properties["categories"]:
            if category not in files:
                path = folder / f"{category}.geojson.gz"
                files[category] = gzip.open(path, "wt", encoding="utf-8")
                files[category].write('{"type":"FeatureCollection","features":[\n')
            else:
                files[category].write(",\n")
            files[category].write(json.dumps(feature, ensure_ascii=False))

    for file in files.values():
        file.write("\n]}\n")
        file.close()


def main():
    parser = argparse.ArgumentParser(description="Merge downloads into one database")
    parser.add_argument(
        "--published", action="store_true", help="skip local-only sources"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "build")
    arguments = parser.parse_args()

    sources = read_sources(arguments.published)
    release = arguments.out / "release"
    shutil.rmtree(release, ignore_errors=True)
    release.mkdir(parents=True)
    path = arguments.out / "bivouac.sqlite"
    path.unlink(missing_ok=True)

    database = sqlite3.connect(path)
    database.executescript(SCHEMA)
    database.executemany(
        "INSERT INTO sources VALUES (?, ?, ?, ?, ?)",
        [
            (
                name,
                json.dumps(source["license"]),
                source["attribution"],
                source["homepage"],
                source["region"],
            )
            for name, source in sources.items()
        ],
    )
    unify(arguments.out / "raw", database, sources)
    database.commit()
    write_geojson(database, release)
    database.close()

    with (
        open(path, "rb") as plain,
        gzip.open(release / "bivouac.sqlite.gz", "wb", 6) as packed,
    ):
        shutil.copyfileobj(plain, packed, 1 << 20)


if __name__ == "__main__":
    main()
