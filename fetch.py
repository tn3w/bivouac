import argparse
import base64
import bz2
import csv
import fnmatch
import gzip
import io
import json
import logging
import math
import re
import sqlite3
import tempfile
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import osmium
import requests

ROOT = Path(__file__).parent
WORLD = (-90.0, -180.0, 90.0, 180.0)
EVERY_PAGE = 10**9
PLACEHOLDER = re.compile(r"\{([^{}\s\"]+)\}")
PRIVATE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|(?<![\w.])(?:\+|0)\d[\d /()-]{7,}\d")
EARTH_RADIUS = 6378137
OSM_KINDS = {"n": "node", "w": "way", "r": "relation"}

session = requests.Session()
session.headers["User-Agent"] = "bivouac/1.0 (+https://github.com/tn3w/bivouac)"
csv.field_size_limit(2**31 - 1)


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return math.nan


def text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def listed(value):
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def parsed(value):
    if not isinstance(value, str) or not value.startswith(("{", "[")):
        return value
    return json.loads(value)


def dig(value, path):
    for key in path.split("."):
        value = parsed(value)
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return None
    return value


def lookup(scope, expression):
    path, _, layout = expression.partition("|")
    value = dig(scope, path)
    return format(value, layout) if layout and value is not None else value


def fill(template, scope):
    whole = PLACEHOLDER.fullmatch(template)
    if whole:
        return lookup(scope, whole[1])
    return PLACEHOLDER.sub(lambda match: text(lookup(scope, match[1])), template)


def filled(template, scope):
    if isinstance(template, dict):
        return {key: filled(value, scope) for key, value in template.items()}
    if isinstance(template, str):
        return fill(template, scope)
    return template


def convert(rule, value, tables):
    if "map" not in rule:
        return value
    table = rule["map"] if isinstance(rule["map"], dict) else tables[rule["map"]]
    return table.get(text(value), rule.get("default"))


def allowed(rule, record):
    required = rule.get("require", {}).items()
    excluded = rule.get("exclude", {}).items()
    return all(fill(field, record) in values for field, values in required) and not any(
        fill(field, record) in values for field, values in excluded
    )


def evaluate(rule, record, tables):
    if isinstance(rule, str):
        return fill(rule, record)
    if isinstance(rule, list):
        parts = [evaluate(part, record, tables) for part in rule]
        return [value for part in parts for value in listed(part)]
    if not isinstance(rule, dict):
        return rule
    if not allowed(rule, record):
        return []

    values = listed(evaluate(rule["from"], record, tables))
    if "split" in rule:
        pieces = [re.split(rule["split"], text(value)) for value in values]
        values = [piece for group in pieces for piece in group if piece]

    converted = [convert(rule, value, tables) for value in values]
    values = [value for group in converted for value in listed(group)]
    values = values[:1] if rule.get("first") else values
    return rule["join"].join(map(text, values)) if "join" in rule else values


def rings(shape):
    shape = parsed(shape)
    if isinstance(shape, dict):
        shape = [part for part in shape.values() if isinstance(part, (dict, list))]
    if not isinstance(shape, list):
        return []
    if any(isinstance(part, (dict, list)) for part in shape):
        nested = [ring for part in shape for ring in rings(part)]
        single = all(len(ring) == 1 for ring in nested)
        return [[ring[0] for ring in nested]] if single else nested
    numbers = [number(value) for value in shape]
    return [list(zip(numbers[::2], numbers[1::2]))]


def points(shape):
    return [point for ring in rings(shape) for point in ring]


def from_mercator(x, y):
    longitude = math.degrees(x / EARTH_RADIUS)
    latitude = math.degrees(2 * math.atan(math.exp(y / EARTH_RADIUS)) - math.pi / 2)
    return longitude, latitude


PROJECTIONS = {"wgs84": lambda x, y: (x, y), "mercator": from_mercator}


def bounds(spots):
    spots = [spot for spot in spots if not math.isnan(spot[0] + spot[1])]
    if not spots:
        return None
    longitudes, latitudes = zip(*spots)
    return min(latitudes), min(longitudes), max(latitudes), max(longitudes)


def center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def clip(box, other):
    south, west = max(box[0], other[0]), max(box[1], other[1])
    north, east = min(box[2], other[2]), min(box[3], other[3])
    return (south, west, north, east) if south <= north and west <= east else None


def contains(box, lat, lon):
    return box[0] <= lat <= box[2] and box[1] <= lon <= box[3]


def cells(box, step=0, align=False):
    if not step:
        return [box]
    south, west, north, east = box
    if align:
        south, west = math.floor(south / step) * step, math.floor(west / step) * step
        north, east = math.ceil(north / step) * step, math.ceil(east / step) * step

    rows = math.ceil((north - south) / step) or 1
    columns = math.ceil((east - west) / step) or 1
    return [
        (
            south + row * step,
            west + column * step,
            min(south + (row + 1) * step, north),
            min(west + (column + 1) * step, east),
        )
        for row in range(rows)
        for column in range(columns)
    ]


def quarters(box):
    south, west, north, east = box
    lat, lon = center(box)
    return [
        (south, west, lat, lon),
        (south, lon, lat, east),
        (lat, west, north, lon),
        (lat, lon, north, east),
    ]


def distance(lat, lon, other_lat, other_lon):
    lat, lon, other_lat, other_lon = map(math.radians, (lat, lon, other_lat, other_lon))
    haversine = (
        math.sin((other_lat - lat) / 2) ** 2
        + math.cos(lat) * math.cos(other_lat) * math.sin((other_lon - lon) / 2) ** 2
    )
    return 2 * EARTH_RADIUS * math.asin(math.sqrt(haversine))


def save(response, target):
    with open(target, "wb") as file:
        for chunk in response.iter_content(1 << 20):
            file.write(chunk)
    return target


def download(layer, scope, folder):
    url = re.sub(r"&\w+=(?=&|$)", "", fill(layer["url"], scope))
    body = filled(layer.get("body"), scope)
    stream = layer.get("stream", False)
    if stream and Path(url).is_file():
        return Path(url)

    pause = 0
    for attempt in range(6):
        time.sleep(max(pause, attempt**2 * 2))
        try:
            response = session.request(
                "POST" if body else "GET",
                url,
                json=body,
                headers=layer.get("headers"),
                timeout=180,
                stream=stream,
            )
            if response.status_code in (204, 404):
                return b""
            response.raise_for_status()
            if stream:
                return save(response, Path(folder, url.rsplit("/", 1)[-1]))
            return response.content
        except requests.RequestException as error:
            failure = error
            status = getattr(error.response, "status_code", 500)
            wait = number(getattr(error.response, "headers", {}).get("Retry-After"))
            pause = 0 if math.isnan(wait) else min(wait, 120)
            if status < 500 and status != 429:
                break
    raise failure


def unzip(data, pattern, _):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(fnmatch.filter(archive.namelist(), pattern)[0])


def query_sqlite(data, query, _):
    with tempfile.NamedTemporaryFile() as file:
        file.write(data)
        file.flush()
        database = sqlite3.connect(file.name)
        database.row_factory = sqlite3.Row
        return [dict(row) for row in database.execute(query)]


def read_csv(data, *_):
    return csv.DictReader(io.TextIOWrapper(io.BytesIO(data), "utf-8-sig", newline=""))


def find_all(data, pattern, _):
    return [match.groupdict() for match in re.finditer(pattern, data.decode())]


def wanted_tags(layer):
    return [
        (rule["from"].strip("{}").removeprefix("tags."), value)
        for rule in layer["categories"]
        for value in rule["map"]
    ]


def outline(entity, centers):
    if entity.is_node():
        return [(entity.lon, entity.lat)]
    if entity.is_way():
        return [(node.lon, node.lat) for node in entity.nodes if node.location.valid()]
    ways = [member.ref for member in entity.members if member.type == "w"]
    return [centers[way] for way in ways if way in centers]


def read_osm(path, _, layer):
    tags = wanted_tags(layer)
    filtered = f"{path}.filtered.osm.pbf"
    with osmium.BackReferenceWriter(filtered, str(path), overwrite=True) as writer:
        matching = osmium.filter.TagFilter(*tags)
        for entity in osmium.FileProcessor(str(path)).with_filter(matching):
            writer.add(entity)

    centers, records = {}, []
    for entity in osmium.FileProcessor(filtered).with_locations():
        box = bounds(outline(entity, centers))
        if not box:
            continue
        lat, lon = center(box)
        if entity.is_way():
            centers[entity.id] = (lon, lat)
        if not any(entity.tags.get(key) == value for key, value in tags):
            continue
        kind = OSM_KINDS[entity.type_str()]
        tagged = dict(entity.tags)
        records.append(
            {"type": kind, "id": entity.id, "lat": lat, "lon": lon, "tags": tagged}
        )
    return records


DECODERS = {
    "json": lambda data, *_: json.loads(data),
    "base64": lambda data, *_: base64.b64decode(data),
    "bz2": lambda data, *_: bz2.decompress(data),
    "zip": unzip,
    "sqlite": query_sqlite,
    "csv": read_csv,
    "regex": find_all,
    "osm": read_osm,
}


def load(layer, scope):
    if "values" in layer:
        return layer["values"], None

    with tempfile.TemporaryDirectory() as folder:
        data = download(layer, scope, folder)
        if not data:
            return [], None
        for step in layer.get("decode", ["json"]):
            name, _, argument = step.partition(":")
            data = DECODERS[name](data, argument, layer)

    records = dig(data, layer["records"]) if "records" in layer else data
    if isinstance(records, dict):
        records = [{"key": key, **value} for key, value in records.items()]
    return records or [], data


def paginate(layer, scope, limit):
    paging = layer.get("paging")
    if paging is None:
        yield load(layer, scope)
        return

    cursor = None
    for index in range(min(limit, paging.get("limit", limit))):
        page = paging.get("start", 0) + index * paging.get("step", 1)
        records, response = load(layer, {**scope, "page": page, "cursor": cursor})
        records = list(records)
        yield records, response

        cursor = dig(response, paging.get("cursor", ""))
        if not records or ("cursor" in paging and not cursor):
            return


def crowded(split, records, response, radius):
    size = len(records)
    if "total" in split:
        size = number(dig(response, split["total"]))

    reach = 0
    if "reach" in split:
        farthest = max(
            (number(dig(record, split["reach"])) for record in records), default=0
        )
        reach = farthest * split.get("reach_meters", 1)
    return size >= split["count"] and reach < radius


def sweep(layer, context, limit, cell):
    lat, lon = center(cell)
    radius = distance(lat, lon, cell[2], cell[3])
    scope = dict(zip(("south", "west", "north", "east"), cell), lat=lat, lon=lon)
    scope = {**scope, "radius": int(radius) + 1, "parent": context}

    pages = paginate(layer, scope, limit)
    records, response = next(pages)
    split = layer.get("split")
    if split:
        records = list(records)
    if (
        split
        and cell[2] - cell[0] > split.get("span", 0.01)
        and crowded(split, records, response, radius)
    ):
        for quarter in quarters(cell):
            yield from sweep(layer, context, limit, quarter)
        return

    yield from records
    for records, _ in pages:
        yield from records


def survey(layer, context, limit, errors, cell):
    if time.time() > layer.get("deadline", math.inf):
        errors.append(f"time limit reached before {cell}")
        return
    try:
        yield from sweep(layer, context, limit, cell)
    except Exception as error:
        logging.warning(
            "%s %s: %r", fill(layer.get("url", ""), {"parent": context}), cell, error
        )
        errors.append(repr(error))


def gather(layer, context, limit, errors, areas):
    if len(areas) == 1:
        yield from survey(layer, context, limit, errors, areas[0])
        return

    work = partial(survey, layer, context, limit, errors)
    with ThreadPoolExecutor(layer.get("workers", 4)) as pool:
        for batch in pool.map(lambda area: list(work(area)), areas):
            yield from batch


def stable_hash(value):
    return zlib.crc32(json.dumps(value, sort_keys=True).encode())


def crawl(layer, box, limit, errors, shard=(0, 1)):
    contexts = [{}]
    if "parent" in layer:
        parents = crawl(layer["parent"], box, limit, errors)
        contexts = [{**record, "parent": inherited} for record, inherited in parents]
        contexts = contexts[shard[0] :: shard[1]]
    elif stable_hash({**layer, "deadline": None}) % shard[1] != shard[0]:
        return

    for context in contexts:
        covered = rings(evaluate(layer.get("coverage"), {"parent": context}, {}))
        coverage = bounds([point for ring in covered for point in ring]) or WORLD
        area = clip(box, coverage)
        if covered and not any(clip(box, bounds(ring) or WORLD) for ring in covered):
            continue
        if not area:
            continue
        areas = cells(area, **layer.get("grid", {}))
        for record in gather(layer, context, limit, errors, areas):
            if allowed(layer, record):
                yield record, context


def scrub(value, patterns):
    if isinstance(value, str):
        return PRIVATE.sub("", value)
    if isinstance(value, list):
        return [scrub(item, patterns) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: scrub(item, patterns)
        for key, item in value.items()
        if item not in (None, "", [], {})
        and not any(fnmatch.fnmatch(key, pattern) for pattern in patterns)
    }


def place(layer, record, context, tables, box):
    scope = {**record, "parent": context}

    def first(field):
        return next(iter(listed(evaluate(layer.get(field), scope, tables))), None)

    spots = [(number(first("lon")), number(first("lat")))]
    if "geometry" in layer:
        spots = points(first("geometry"))
    project = PROJECTIONS[layer.get("projection", "wgs84")]
    area = bounds([project(*spot) for spot in spots])

    identifier, free = text(first("id")), first("free")
    categories = sorted(set(evaluate(listed(layer["categories"]), scope, tables)))
    if not area or not identifier or not categories or first("license") is None:
        return None
    lat, lon = center(area)
    if (
        not contains(box, lat, lon)
        or not contains(WORLD, lat, lon)
        or (lat, lon) == (0, 0)
    ):
        return None

    return {
        "id": identifier,
        "name": text(first("name")).strip() or None,
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "categories": categories,
        "free": free if isinstance(free, bool) else None,
        "water": first("water") if "water" in categories else None,
        "shelter": first("shelter") if "shelter" in categories else None,
        "url": first("link"),
        "license": first("license"),
        "details": scrub(
            first("details") if "details" in layer else record, layer.get("drop", [])
        ),
    }


def build_table(table, limit, errors):
    rows = crawl(table, WORLD, limit, errors)
    return {
        text(evaluate(table["key"], record, {})): evaluate(table["value"], record, {})
        for record, _ in rows
    }


def export(name, source, box, limit, shard, folder):
    started, count, errors = time.time(), 0, []
    if box == WORLD:
        source = {**source, **source.get("world", {})}
    deadline = started + source.get("minutes", math.inf) * 60
    with gzip.open(
        folder / f"{name}.{shard[0]}.jsonl.gz", "wt", encoding="utf-8"
    ) as output:
        try:
            tables = {
                key: build_table(table, limit, errors)
                for key, table in source.get("tables", {}).items()
            }
            for layer in source.get("layers", [{}]):
                layer = {**source, **layer, "deadline": deadline}
                for record, context in crawl(layer, box, limit, errors, shard):
                    found = place(layer, record, context, tables, box)
                    if found:
                        line = json.dumps({"source": name, **found}, ensure_ascii=False)
                        output.write(line + "\n")
                        count += 1
        except Exception as error:
            logging.exception(name)
            errors.append(repr(error))

    seconds = round(time.time() - started)
    status = {"source": name, "places": count, "seconds": seconds, "errors": errors[:20]}
    (folder / f"{name}.{shard[0]}.status.json").write_text(json.dumps(status))
    logging.info("%s: %d places in %d s, %d errors", name, count, seconds, len(errors))


def read_sources(published=False, names=()):
    paths = sorted((ROOT / "sources").glob("*.json"))
    sources = {path.stem: json.loads(path.read_text()) for path in paths}
    return {
        name: source
        for name, source in sources.items()
        if (not names or name in names) and (source["publish"] or not published)
    }


def from_extract(source, path):
    return {**source, "parent": {"values": [{}]}, "coverage": None, "url": str(path)}


def main():
    parser = argparse.ArgumentParser(description="Download places from sources/*.json")
    parser.add_argument("sources", nargs="*", help="source names, default all")
    parser.add_argument("--bbox", default=",".join(map(str, WORLD)))
    parser.add_argument(
        "--published", action="store_true", help="skip local-only sources"
    )
    parser.add_argument("--pages", type=int, default=EVERY_PAGE, help="page limit")
    parser.add_argument("--shard", default="0/1", help="index/count of parallel jobs")
    parser.add_argument("--extract", type=Path, help="local OSM file for this area")
    parser.add_argument("--out", type=Path, default=ROOT / "build" / "raw")
    arguments = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    arguments.out.mkdir(parents=True, exist_ok=True)
    box = tuple(map(float, arguments.bbox.split(",")))
    shard = tuple(map(int, arguments.shard.split("/")))
    for name, source in read_sources(arguments.published, arguments.sources).items():
        if name == "osm" and arguments.extract:
            source = from_extract(source, arguments.extract)
        export(name, source, box, arguments.pages, shard, arguments.out)


if __name__ == "__main__":
    main()
