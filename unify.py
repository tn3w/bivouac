import argparse
import gzip
import json
import math
import sqlite3
import struct
from collections import defaultdict
from pathlib import Path

import numpy
from matplotlib.path import Path as Outline

from fetch import (
    EVERY_PAGE,
    ROOT,
    WORLD,
    bounds,
    crawl,
    distance,
    fill,
    read_sources,
    rings,
)

MERGE_METERS = 30
CELL_DEGREES = 0.0003
OTHER = "other"
NO_CODE = "-99"
WATER_BY_CAUTION = ["undrinkable", "treat", "drinkable", None]
NEARBY = [(0, 0), (0.1, 0), (-0.1, 0), (0, 0.1), (0, -0.1)]
WGS84 = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],'
    'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433],AUTHORITY["EPSG","4326"]]'
)
SCHEMA = f"""
PRAGMA application_id = 1196444487;
PRAGMA user_version = 10300;
CREATE TABLE gpkg_spatial_ref_sys (
    srs_name TEXT NOT NULL, srs_id INTEGER PRIMARY KEY, organization TEXT NOT NULL,
    organization_coordsys_id INTEGER NOT NULL, definition TEXT NOT NULL, description TEXT
);
INSERT INTO gpkg_spatial_ref_sys VALUES
    ('Undefined Cartesian SRS', -1, 'NONE', -1, 'undefined', NULL),
    ('Undefined geographic SRS', 0, 'NONE', 0, 'undefined', NULL),
    ('WGS 84 geodetic', 4326, 'EPSG', 4326, '{WGS84}', NULL);
CREATE TABLE gpkg_contents (
    table_name TEXT PRIMARY KEY, data_type TEXT NOT NULL, identifier TEXT UNIQUE,
    description TEXT DEFAULT '',
    last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE,
    srs_id INTEGER REFERENCES gpkg_spatial_ref_sys(srs_id)
);
INSERT INTO gpkg_contents (table_name, data_type, identifier, min_x, min_y, max_x, max_y,
    srs_id) VALUES ('places', 'features', 'places', -180, -90, 180, 90, 4326);
INSERT INTO gpkg_contents (table_name, data_type, identifier)
    VALUES ('sources', 'attributes', 'sources');
CREATE TABLE gpkg_geometry_columns (
    table_name TEXT NOT NULL, column_name TEXT NOT NULL, geometry_type_name TEXT NOT NULL,
    srs_id INTEGER NOT NULL, z TINYINT NOT NULL, m TINYINT NOT NULL,
    PRIMARY KEY (table_name, column_name)
);
INSERT INTO gpkg_geometry_columns VALUES ('places', 'geom', 'POINT', 4326, 0, 0);
CREATE TABLE gpkg_extensions (
    table_name TEXT, column_name TEXT, extension_name TEXT NOT NULL,
    definition TEXT NOT NULL, scope TEXT NOT NULL,
    UNIQUE (table_name, column_name, extension_name)
);
INSERT INTO gpkg_extensions VALUES ('places', 'geom', 'gpkg_rtree_index',
    'http://www.geopackage.org/spec120/#extension_rtree', 'write-only');
CREATE TABLE places (
    id INTEGER PRIMARY KEY AUTOINCREMENT, geom POINT, name TEXT, lat DOUBLE, lon DOUBLE,
    country TEXT, categories TEXT, free BOOLEAN, water TEXT, shelter TEXT,
    sources TEXT, details TEXT
);
CREATE VIRTUAL TABLE rtree_places_geom USING rtree(id, minx, maxx, miny, maxy);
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
    lat, lon = record["lat"], record["lon"]
    header = struct.pack("<2sBBi", b"GP", 0, 1, 4326)
    row = (
        header + struct.pack("<BIdd", 1, 1, lon, lat),
        record["name"],
        lat,
        lon,
        json.dumps(record["categories"]),
        record["free"],
        record["water"],
        record["shelter"],
        json.dumps([reference(record)], ensure_ascii=False),
        json.dumps({record["source"]: record["details"]}, ensure_ascii=False),
    )
    place = database.execute(
        "INSERT INTO places (geom, name, lat, lon, categories, free, water, shelter,"
        " sources, details) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        row,
    ).lastrowid
    database.execute(
        "INSERT INTO rtree_places_geom VALUES (?, ?, ?, ?, ?)",
        (place, lon, lon, lat, lat),
    )
    return place


def merge(database, place, record):
    name, categories, free, water, shelter, sources, details = database.execute(
        "SELECT name, categories, free, water, shelter, sources, details"
        " FROM places WHERE id = ?",
        (place,),
    ).fetchone()
    sources = json.loads(sources)
    if reference(record) not in sources:
        sources.append(reference(record))

    row = (
        max(name or "", record["name"] or "", key=len) or None,
        json.dumps(sorted({*json.loads(categories), *record["categories"]})),
        record["free"] if free is None else free,
        min(water, record["water"], key=WATER_BY_CAUTION.index),
        shelter or record["shelter"],
        json.dumps(sources, ensure_ascii=False),
        json.dumps(
            {record["source"]: record["details"], **json.loads(details)},
            ensure_ascii=False,
        ),
        place,
    )
    database.execute(
        "UPDATE places SET name = ?, categories = ?, free = ?, water = ?, shelter = ?,"
        " sources = ?, details = ? WHERE id = ?",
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


def read_borders(definition):
    borders = [
        (fill(definition["code"], record), ring)
        for record, _ in crawl(definition, WORLD, EVERY_PAGE, [])
        for ring in rings(fill(definition["geometry"], record))
    ]
    return sorted(
        borders, key=lambda border: Outline(border[1]).get_extents().size.prod()
    )


def claim(spots, borders):
    owners = numpy.full(len(spots), -1)
    lon, lat = spots[:, 0], spots[:, 1]
    for number, (_, ring) in enumerate(borders):
        south, west, north, east = bounds(ring)
        near = (
            (owners < 0) & (lon >= west) & (lon <= east) & (lat >= south) & (lat <= north)
        )
        near = numpy.flatnonzero(near)
        inside = Outline(ring).contains_points(spots[near])
        owners[near[inside]] = number
    return owners


def locate(spots, borders):
    owners = numpy.full(len(spots), -1)
    for shift in NEARBY:
        pending = numpy.flatnonzero(owners < 0)
        owners[pending] = claim(spots[pending] + shift, borders)
    names = [OTHER if code == NO_CODE else code for code, _ in borders]
    codes = numpy.array([*names, OTHER], dtype=object)
    return codes[owners]


def assign_countries(database, borders):
    rows = database.execute("SELECT id, lon, lat FROM places").fetchall()
    spots = numpy.array([row[1:] for row in rows]).reshape(-1, 2)
    codes = locate(spots, borders)
    updates = zip(codes, (row[0] for row in rows))
    database.executemany("UPDATE places SET country = ? WHERE id = ?", updates)
    database.execute("CREATE INDEX places_country ON places (country)")


def main():
    parser = argparse.ArgumentParser(description="Merge downloads into one GeoPackage")
    parser.add_argument(
        "--published", action="store_true", help="skip local-only sources"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "build")
    arguments = parser.parse_args()

    sources = read_sources(arguments.published)
    path = arguments.out / "bivouac.gpkg"
    path.unlink(missing_ok=True)
    database = sqlite3.connect(path)
    database.executescript(SCHEMA)
    database.executemany(
        "INSERT INTO sources VALUES (?, ?, ?, ?, ?)",
        [
            (
                name,
                source["license"],
                source["attribution"],
                source["homepage"],
                source["region"],
            )
            for name, source in sources.items()
        ],
    )

    unify(arguments.out / "raw", database, sources)
    exports = json.loads((ROOT / "export.json").read_text())
    assign_countries(database, read_borders(exports["borders"]))
    database.commit()
    database.close()


if __name__ == "__main__":
    main()
