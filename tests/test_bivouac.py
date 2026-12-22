import base64
import bz2
import gzip
import io
import json
import random
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import osmium
import pyogrio
import pytest

import export
import fetch
import unify

BERLIN = (52.3, 13.0, 52.7, 13.8)
ROOT = Path(__file__).parent.parent


def serve(monkeypatch, answer):
    def download(layer, scope, folder):
        return json.dumps(answer(fetch.fill(layer["url"], scope), scope)).encode()

    monkeypatch.setattr(fetch, "download", download)


def crawl(layer, box=fetch.WORLD, limit=fetch.EVERY_PAGE, shard=(0, 1)):
    errors = []
    records = [record for record, _ in fetch.crawl(layer, box, limit, errors, shard)]
    return records, errors


def test_dig_follows_keys_indexes_and_embedded_json():
    record = {"a": {"b-c?": [10, {"d": 1}]}, "text": '{"x": [1, 2]}'}

    assert fetch.dig(record, "a.b-c?.1.d") == 1
    assert fetch.dig(record, "text.x.1") == 2
    assert fetch.dig(record, "a.missing.deeper") is None
    assert fetch.dig(record, "a.b-c?.7") is None


def test_fill_keeps_raw_values_formats_text_and_ignores_other_braces():
    scope = {"page": 3, "lat": 52.0, "west": 13.5, "tags": {"a:b": "yes"}}

    assert fetch.fill("{page}", scope) == 3
    assert (
        fetch.fill("p={page}&lat={lat}&w={west}&x={missing}", scope)
        == "p=3&lat=52&w=13.5&x="
    )
    assert fetch.fill("({lat|.6f})", scope) == "(52.000000)"
    assert fetch.fill("({missing|.6f})", scope) == "()"
    assert fetch.fill("{tags.a:b}", scope) == "yes"
    assert fetch.fill("query { loos(filters: { active: true }) }", scope).count("{") == 2
    assert fetch.fill("constant", scope) == "constant"


def test_evaluate_maps_splits_joins_and_flattens():
    record = {
        "kind": "PN",
        "services": ["wifi", "pool", "douche"],
        "ids": "{1,3}",
        "price": 0.0,
    }
    tables = {"names": {"1": "Plum", "3": ["Dumpster"]}}
    kinds = {"from": "{kind}", "map": {"PN": "camping"}, "default": "other"}
    services = {"from": "{services}", "map": {"wifi": "wifi", "douche": "shower"}}
    names = {"from": "{ids}", "split": r"\D+", "map": "names", "join": ", "}

    assert fetch.evaluate([kinds, services, "fixed"], record, {}) == [
        "camping",
        "wifi",
        "shower",
        "fixed",
    ]
    assert fetch.evaluate(kinds, {"kind": "??"}, {}) == ["other"]
    assert fetch.evaluate(kinds, {}, {}) == []
    assert fetch.evaluate(names, record, tables) == "Plum, Dumpster"
    assert fetch.evaluate(
        {"from": "{price}", "map": {"0": True}, "default": False}, record, {}
    ) == [True]
    assert fetch.evaluate(
        {"from": ["{nothing}", "{kind}", "{ids}"], "first": True}, record, {}
    ) == ["PN"]
    assert fetch.evaluate(True, record, {}) is True
    assert fetch.evaluate({**kinds, "require": {"{price}": [1]}}, record, {}) == []
    assert fetch.evaluate({**kinds, "exclude": {"{price}": [0]}}, record, {}) == []
    assert fetch.evaluate({**kinds, "exclude": {"{price}": [1]}}, record, {}) == [
        "camping"
    ]


def test_geometry_helpers():
    polygon = {
        "type": "MultiPolygon",
        "coordinates": [[[[1, 2], [3, 6], [1, 2]]], [[[9, 9]]]],
    }

    assert fetch.points([13.0, 52.3, 13.8, 52.7]) == [(13.0, 52.3), (13.8, 52.7)]
    assert fetch.points('{"type": "Point", "coordinates": [7, 8, 1200]}') == [(7.0, 8.0)]
    assert len(fetch.rings(polygon)) == 2
    assert fetch.bounds(fetch.points(polygon)) == (2, 1, 9, 9)
    assert fetch.center((2, 1, 6, 3)) == (4, 2)
    assert fetch.clip((0, 0, 2, 2), (1, 1, 3, 3)) == (1, 1, 2, 2)
    assert fetch.clip((0, 0, 1, 1), (2, 2, 3, 3)) is None

    longitude, latitude = fetch.from_mercator(1065153.867349, 5972508.974039)
    assert (round(longitude, 4), round(latitude, 4)) == (9.5684, 47.1861)
    assert round(fetch.distance(52.5, 13.4, 52.5, 13.4 + 0.000443)) == 30


def test_cells_and_quarters_cover_the_box():
    aligned = fetch.cells((52.3, 13.1, 52.7, 13.8), step=0.5, align=True)
    clipped = fetch.cells((0, 0, 7, 12), step=5)

    assert aligned == [
        (52.0, 13.0, 52.5, 13.5),
        (52.0, 13.5, 52.5, 14.0),
        (52.5, 13.0, 53.0, 13.5),
        (52.5, 13.5, 53.0, 14.0),
    ]
    assert len(clipped) == 6 and clipped[-1] == (5, 10, 7, 12)
    assert fetch.cells(BERLIN) == [BERLIN]
    assert fetch.quarters((0, 0, 2, 4))[3] == (1, 2, 2, 4)


def test_place_maps_fields_and_removes_personal_data():
    layer = {
        "id": "{type}/{id}",
        "name": "{tags.name}",
        "lat": "{lat}",
        "lon": "{lon}",
        "categories": [{"from": "{tags.amenity}", "map": {"toilets": "toilet"}}],
        "free": {"from": "{tags.fee}", "map": {"no": True, "yes": False}},
        "link": "https://example.org/{type}/{id}",
        "license": "ODbL-1.0",
        "details": "{tags}",
        "drop": ["phone", "contact:*", "author"],
    }
    tags = {
        "amenity": "toilets",
        "name": " Hut ",
        "fee": "no",
        "phone": "+49 30 1234567",
        "contact:email": "a@b.org",
        "empty": "",
        "note": "call 0152 03207485 or mail jane.doe@example.org, open 08:00-18:00",
        "comments": [{"author": "Jane", "text": "nice"}],
    }
    record = {"type": "node", "id": 7, "lat": "52.5", "lon": 13.4, "tags": tags}

    place = fetch.place(layer, record, {}, {}, BERLIN)

    assert place == {
        "id": "node/7",
        "name": "Hut",
        "lat": 52.5,
        "lon": 13.4,
        "categories": ["toilet"],
        "free": True,
        "water": None,
        "shelter": None,
        "url": "https://example.org/node/7",
        "license": "ODbL-1.0",
        "details": {
            "amenity": "toilets",
            "name": " Hut ",
            "fee": "no",
            "note": "call  or mail , open 08:00-18:00",
            "comments": [{"text": "nice"}],
        },
    }
    assert fetch.place(layer, {**record, "lat": 48.1}, {}, {}, BERLIN) is None
    assert (
        fetch.place(layer, {**record, "tags": {"amenity": "bank"}}, {}, {}, BERLIN)
        is None
    )
    assert fetch.place({**layer, "license": "{none}"}, record, {}, {}, BERLIN) is None
    assert fetch.place(layer, {**record, "lat": None}, {}, {}, BERLIN) is None


def test_place_projects_geometry_and_reads_parent_context():
    layer = {
        "id": "{id}",
        "geometry": "{geom}",
        "projection": "mercator",
        "categories": ["{parent.category}"],
        "license": "x",
    }
    record = {"id": 1, "geom": '{"type": "Point", "coordinates": [1065153.8, 5972508.9]}'}

    place = fetch.place(layer, record, {"category": "hut"}, {}, fetch.WORLD)

    assert (place["lat"], place["lon"], place["categories"]) == (
        47.186134,
        9.568439,
        ["hut"],
    )
    assert place["details"] == record


def test_numbered_pages_stop_at_the_first_empty_page(monkeypatch):
    seen = []

    def answer(url, scope):
        seen.append(url)
        return {"items": [{"id": scope["page"]}] if scope["page"] < 300 else []}

    serve(monkeypatch, answer)
    layer = {"url": "p?offset={page}", "paging": {"step": 100}, "records": "items"}

    assert crawl(layer)[0] == [{"id": 0}, {"id": 100}, {"id": 200}]
    assert seen == ["p?offset=0", "p?offset=100", "p?offset=200", "p?offset=300"]
    assert len(crawl(layer, limit=2)[0]) == 2
    assert len(crawl({**layer, "paging": {"step": 100, "limit": 1}})[0]) == 1


def test_cursor_pages_follow_the_cursor(monkeypatch):
    pages = {None: ("a", "next"), "next": ("b", "last"), "last": ("c", None)}

    def answer(url, scope):
        name, cursor = pages[scope["cursor"]]
        return {"data": [{"id": name}], "meta": {"nextCursor": cursor}}

    serve(monkeypatch, answer)
    layer = {"url": "p", "records": "data", "paging": {"cursor": "meta.nextCursor"}}

    assert crawl(layer)[0] == [{"id": "a"}, {"id": "b"}, {"id": "c"}]


def scattered(count, box, seed=1):
    random.seed(seed)
    return [
        {
            "id": number,
            "lat": random.uniform(box[0], box[2]),
            "lon": random.uniform(box[1], box[3]),
        }
        for number in range(count)
    ]


def test_grid_splits_cells_that_hit_the_result_cap(monkeypatch):
    spots = scattered(300, (0, 0, 8, 8))

    def answer(url, scope):
        box = (scope["south"], scope["west"], scope["north"], scope["east"])
        inside = [spot for spot in spots if fetch.contains(box, spot["lat"], spot["lon"])]
        return {"visible": inside[:20]}

    serve(monkeypatch, answer)
    layer = {
        "url": "search",
        "records": "visible",
        "grid": {"step": 4},
        "split": {"count": 20, "span": 0.01},
    }

    found, errors = crawl(layer, (0, 0, 8, 8))

    assert {spot["id"] for spot in found} == set(range(300)) and not errors


def test_nearest_sweep_splits_until_the_answers_reach_the_cell_border(monkeypatch):
    spots = scattered(200, (40, -106, 41, -105))
    requests = []

    def answer(url, scope):
        requests.append(url)
        ranked = sorted(
            (
                {
                    **spot,
                    "miles": fetch.distance(
                        scope["lat"], scope["lon"], spot["lat"], spot["lon"]
                    )
                    / 1609,
                }
                for spot in spots
            ),
            key=lambda spot: spot["miles"],
        )
        return ranked[:10]

    serve(monkeypatch, answer)
    layer = {
        "url": "around?{lat|.6f},{lon|.6f}",
        "split": {"count": 10, "reach": "miles", "reach_meters": 1609, "span": 0.001},
    }

    found, _ = crawl(layer, (40, -106, 41, -105))

    assert {spot["id"] for spot in found} == set(range(200))
    assert 5 < len(requests) < 1000


def test_split_on_reported_total(monkeypatch):
    def answer(url, scope):
        wide = scope["north"] - scope["south"] > 1
        return {"page": {"total": 5000 if wide else 1}, "items": [{"id": scope["south"]}]}

    serve(monkeypatch, answer)
    layer = {
        "url": "x?r={radius}",
        "records": "items",
        "split": {"total": "page.total", "count": 1601},
    }

    assert len(crawl(layer, (0, 0, 2, 2))[0]) == 4


def test_parent_records_drive_child_requests(monkeypatch):
    regions = [
        {"id": "near", "format": "CSV", "bbox": [13, 52, 14, 53]},
        {"id": "far", "format": "CSV", "bbox": [100, 0, 101, 1]},
        {"id": "skipped", "format": "PDF", "bbox": [13, 52, 14, 53]},
        {
            "id": "parts",
            "format": "CSV",
            "bbox": [[[0, 0], [1, 1]], [[20, 60], [21, 61]]],
        },
    ]

    def answer(url, scope):
        return {"regions": regions} if url == "catalog" else [{"id": url}]

    serve(monkeypatch, answer)
    catalog = {"url": "catalog", "records": "regions", "require": {"{format}": ["CSV"]}}
    layer = {"parent": catalog, "coverage": "{parent.bbox}", "url": "tiles/{parent.id}"}

    records, errors = crawl(layer, BERLIN)

    assert [record["id"] for record in records] == ["tiles/near"] and not errors


def test_nested_parents_and_inline_values(monkeypatch):
    serve(monkeypatch, lambda url, scope: [{"id": url}])
    layer = {
        "parent": {
            "url": "cities/{parent.build}",
            "parent": {"values": [{"build": "b7"}]},
        },
        "url": "{parent.parent.build}/{parent.id}",
    }

    assert crawl(layer)[0] == [{"id": "b7/cities/b7"}]


def test_shards_partition_the_work(monkeypatch):
    serve(monkeypatch, lambda url, scope: [{"id": url}])
    tags = [{"tag": name} for name in "abcdefg"]
    layers = [{"parent": {"values": tags}, "url": "search/{parent.tag}"}]
    layers += [{"url": f"file/{number}"} for number in range(12)]

    shards = [
        sorted(
            record["id"]
            for layer in layers
            for record in crawl(layer, shard=(index, 3))[0]
        )
        for index in range(3)
    ]

    assert sorted(sum(shards, [])) == sorted(
        [f"search/{name}" for name in "abcdefg"]
        + [f"file/{number}" for number in range(12)]
    )
    assert all(shards)


def test_cells_after_the_time_limit_are_skipped_and_reported(monkeypatch):
    serve(monkeypatch, lambda url, scope: [{"id": url}])
    layer = {"url": "{south}/{west}", "grid": {"step": 1}, "deadline": time.time() - 1}

    records, errors = crawl(layer, (0, 0, 2, 2))

    assert not records and len(errors) == 4 and "time limit" in errors[0]
    assert len(crawl({**layer, "deadline": time.time() + 60}, (0, 0, 2, 2))[0]) == 4


def test_a_failing_cell_is_reported_and_the_rest_continues(monkeypatch):
    def answer(url, scope):
        if scope["south"] == 0 and scope["west"] == 0:
            raise OSError("boom")
        return [{"id": url}]

    serve(monkeypatch, answer)
    records, errors = crawl({"url": "{south}/{west}", "grid": {"step": 1}}, (0, 0, 2, 2))

    assert len(records) == 3 and len(errors) == 1 and "boom" in errors[0]


def packed_database():
    database = sqlite3.connect(":memory:")
    database.execute("CREATE TABLE markers (uid, title)")
    database.execute("INSERT INTO markers VALUES ('m1', 'Camp')")
    database.commit()

    inner, outer = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("res/raw/markers.db", database.serialize())
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr("config.apk", b"")
        archive.writestr("app.apk", inner.getvalue())
    return outer.getvalue()


@pytest.mark.parametrize(
    ("body", "decode", "expected"),
    [
        (base64.b64encode(b'[{"id": 1}]'), ["base64", "json"], [{"id": 1}]),
        (
            bz2.compress("id,name\n1,Plüm\n".encode()),
            ["bz2", "csv"],
            [{"id": "1", "name": "Plüm"}],
        ),
        (
            b'<script>{"buildId":"abc"}</script>',
            ['regex:"buildId":"(?P<build>[^"]+)"'],
            [{"build": "abc"}],
        ),
        (
            packed_database(),
            ["zip:app.apk", "zip:res/raw/*.db", "sqlite:SELECT * FROM markers"],
            [{"uid": "m1", "title": "Camp"}],
        ),
        (b'\n\n {"7": {"name": "a"}}', ["json"], [{"key": "7", "name": "a"}]),
        (b"", ["json"], []),
    ],
)
def test_decoders(monkeypatch, body, decode, expected):
    monkeypatch.setattr(fetch, "download", lambda *_: body)

    assert list(crawl({"url": "file", "decode": decode})[0]) == expected


class Response:
    def __init__(self, status, content=b"ok"):
        self.status_code, self.content = status, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise fetch.requests.HTTPError(response=self)


def test_download_retries_server_errors_and_gives_up_on_client_errors(monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda seconds: None)
    answers = [Response(503), Response(429), Response(200, b"data")]
    calls = []

    def request(method, url, **options):
        calls.append((method, url, options["json"]))
        return answers.pop(0)

    monkeypatch.setattr(fetch.session, "request", request)
    layer = {"url": "api?x=1&cursor={cursor}", "body": {"variables": {"page": "{page}"}}}

    assert fetch.download(layer, {"page": 2, "cursor": None}, None) == b"data"
    assert calls[-1] == ("POST", "api?x=1", {"variables": {"page": 2}})

    answers[:] = [Response(404)]
    assert fetch.download({"url": "tile"}, {}, None) == b""
    answers[:] = [Response(403), Response(200)]
    with pytest.raises(fetch.requests.HTTPError):
        fetch.download({"url": "blocked"}, {}, None)
    assert "bivouac/1.0" in fetch.session.headers["User-Agent"]


def test_osm_extract_yields_tagged_nodes_ways_and_relations(tmp_path, monkeypatch):
    path = tmp_path / "region.osm.pbf"
    with osmium.SimpleWriter(str(path)) as writer:
        mutable = osmium.osm.mutable
        writer.add_node(
            mutable.Node(id=1, location=(13.40, 52.50), tags={"amenity": "toilets"})
        )
        writer.add_node(mutable.Node(id=2, location=(13.41, 52.50)))
        writer.add_node(mutable.Node(id=3, location=(13.41, 52.52)))
        writer.add_node(
            mutable.Node(id=4, location=(13.39, 52.52), tags={"amenity": "bank"})
        )
        writer.add_way(
            mutable.Way(id=10, nodes=[2, 3, 4, 2], tags={"tourism": "camp_site"})
        )
        writer.add_way(mutable.Way(id=11, nodes=[1, 2]))
        writer.add_relation(
            mutable.Relation(
                id=20,
                members=[("w", 11, "outer")],
                tags={"tourism": "alpine_hut", "name": "Hut"},
            )
        )
    layer = {
        "categories": [
            {
                "from": "{tags.tourism}",
                "map": {"camp_site": "camping", "alpine_hut": "hut"},
            },
            {"from": "{tags.amenity}", "map": {"toilets": "toilet"}},
        ]
    }

    records = {
        f"{record['type']}/{record['id']}": record
        for record in fetch.read_osm(path, "", layer)
    }

    assert set(records) == {"node/1", "way/10", "relation/20"}

    source = {**layer, "stream": True, "decode": ["osm"]}
    local = fetch.crawl(fetch.from_extract(source, path), fetch.WORLD, 1, [])
    assert len(list(local)) == 3 and path.exists()
    assert (records["way/10"]["lat"], records["way/10"]["lon"]) == pytest.approx(
        (52.51, 13.40)
    )
    assert records["relation/20"]["lon"] == pytest.approx(13.405)
    assert records["relation/20"]["tags"]["name"] == "Hut"


def test_export_survives_a_broken_source(tmp_path, monkeypatch):
    def download(layer, scope, folder):
        raise OSError("down")

    monkeypatch.setattr(fetch, "download", download)
    source = {"url": "x", "id": "{id}", "categories": ["water"], "license": "x"}

    fetch.export("broken", source, fetch.WORLD, 1, (0, 1), tmp_path)

    status = json.loads((tmp_path / "broken.0.status.json").read_text())
    assert status["places"] == 0 and "down" in status["errors"][0]


def test_whole_world_export_applies_the_world_override(tmp_path, monkeypatch):
    serve(monkeypatch, lambda url, scope: [{"id": url, "lat": 1, "lon": 1}])
    source = {"url": "regional", "id": "{id}", "lat": "{lat}", "lon": "{lon}"}
    source = {**source, "categories": ["water"], "license": "x", "world": {"url": "bulk"}}

    fetch.export("near", source, (0, 0, 2, 2), 1, (0, 1), tmp_path)
    fetch.export("far", source, fetch.WORLD, 1, (0, 1), tmp_path)

    near = gzip.open(tmp_path / "near.0.jsonl.gz", "rt").read()
    far = gzip.open(tmp_path / "far.0.jsonl.gz", "rt").read()
    assert '"id": "regional"' in near and '"id": "bulk"' in far


def test_source_definitions_are_complete():
    known = {
        "homepage",
        "minutes",
        "region",
        "license",
        "attribution",
        "publish",
        "url",
        "body",
        "headers",
        "stream",
        "world",
        "decode",
        "records",
        "values",
        "parent",
        "require",
        "exclude",
        "coverage",
        "grid",
        "workers",
        "paging",
        "split",
        "tables",
        "layers",
        "id",
        "name",
        "lat",
        "lon",
        "geometry",
        "projection",
        "categories",
        "free",
        "water",
        "shelter",
        "link",
        "details",
        "drop",
        "key",
        "value",
    }

    def check(layer):
        assert set(layer) <= known, set(layer) - known
        for step in layer.get("decode", []):
            assert step.partition(":")[0] in fetch.DECODERS
        parents = [layer["parent"]] if "parent" in layer else []
        for nested in [
            *parents,
            *layer.get("layers", []),
            *layer.get("tables", {}).values(),
            *([layer["world"]] if "world" in layer else []),
        ]:
            check(nested)

    sources = fetch.read_sources()
    assert (
        len(sources) >= 20 and fetch.read_sources(published=True).keys() <= sources.keys()
    )
    for name, source in sources.items():
        check(source)
        assert isinstance(source["publish"], bool), name
        assert all(
            source[field] for field in ("homepage", "region", "license", "attribution")
        )
        closed = source["license"] == "proprietary" or "-NC-" in source["license"]
        assert source["publish"] != closed, name


def classify(name, record, field):
    layer = {**fetch.read_sources()[name], "lat": "50", "lon": "10", "id": "1"}
    layer.pop("geometry", None)
    found = fetch.place(layer, record, {}, {}, fetch.WORLD)
    return found and found[field]


@pytest.mark.parametrize(
    "tags, expected",
    [
        ({"highway": "rest_area"}, ["parking"]),
        ({"amenity": "parking", "motorhome": "designated"}, ["parking"]),
        ({"amenity": "parking", "motorhome": "yes", "access": "private"}, None),
        ({"amenity": "parking"}, None),
        ({"amenity": "fuel", "caravan": "yes"}, None),
        ({"amenity": "cafe", "internet_access": "wlan"}, ["wifi"]),
        (
            {
                "amenity": "cafe",
                "internet_access": "wlan",
                "internet_access:fee": "yes",
            },
            None,
        ),
        ({"natural": "tree", "species": "Malus domestica"}, ["fruit"]),
        ({"natural": "tree", "genus": "Juglans", "access": "private"}, None),
        ({"natural": "tree", "species": "Prunus serrulata"}, None),
        ({"landuse": "orchard", "produce": "apple"}, None),
    ],
)
def test_osm_parking_wifi_and_fruit_are_usable(tags, expected):
    assert classify("osm", {"tags": tags}, "categories") == expected


@pytest.mark.parametrize(
    "tags, expected",
    [
        ({"amenity": "drinking_water"}, "drinkable"),
        ({"amenity": "drinking_water", "drinking_water": "no"}, "undrinkable"),
        ({"man_made": "water_well"}, "treat"),
        ({"man_made": "water_well", "drinking_water": "no"}, "undrinkable"),
        ({"man_made": "water_tap", "drinking_water": "yes"}, "drinkable"),
        ({"natural": "spring", "drinking_water": "unknown"}, "treat"),
        (
            {"natural": "spring", "drinking_water": "yes", "drinking_water:legal": "no"},
            "treat",
        ),
        ({"amenity": "toilets", "drinking_water": "no"}, None),
    ],
)
def test_osm_water_is_classified_by_safety(tags, expected):
    assert classify("osm", {"tags": tags}, "water") == expected


@pytest.mark.parametrize(
    "tags, expected",
    [
        ({"tourism": "wilderness_hut"}, "hut"),
        ({"tourism": "alpine_hut"}, "staffed"),
        ({"amenity": "hunting_stand"}, "hide"),
        ({"amenity": "shelter", "shelter_type": "public_transport"}, "stop"),
        ({"amenity": "shelter", "shelter_type": "lean_to"}, "lean-to"),
        ({"amenity": "shelter"}, None),
    ],
)
def test_osm_shelters_are_told_apart(tags, expected):
    assert classify("osm", {"tags": tags}, "shelter") == expected


def test_refuges_drops_destroyed_huts_and_marks_missing_walls():
    def hut(state, wall):
        return {
            "properties": {
                "type": {"valeur": "cabane non gardée"},
                "etat": {"id": state},
                "info_comp": {"manque_un_mur": {"valeur": wall}},
            }
        }

    source = fetch.read_sources()["refuges"]
    assert fetch.allowed(source, hut("ouverture", "Non"))
    assert fetch.allowed(source, hut(None, "Non"))
    assert not fetch.allowed(source, hut("detruit", "Non"))
    assert not fetch.allowed(source, hut("fermeture", "Non"))
    assert classify("refuges", hut("ouverture", "Oui"), "shelter") == "lean-to"
    assert classify("refuges", hut("ouverture", "Non"), "shelter") == "hut"


def write_raw(folder, records):
    folder.mkdir(exist_ok=True)
    by_source = {}
    for record in records:
        by_source.setdefault(record["source"], []).append(record)
    for name, rows in by_source.items():
        with gzip.open(folder / f"{name}.0.jsonl.gz", "wt") as file:
            file.writelines(json.dumps(row) + "\n" for row in rows)
    return {name: {} for name in by_source}


def spot(source, identifier, lat, lon, categories=("water",), name=None, free=None):
    return {
        "source": source,
        "id": identifier,
        "name": name,
        "lat": lat,
        "lon": lon,
        "categories": list(categories),
        "free": free,
        "water": None,
        "shelter": None,
        "url": f"https://{source}/{identifier}",
        "license": f"{source}-license",
        "details": {"from": source},
    }


def unified(tmp_path, records):
    sources = write_raw(tmp_path / "raw", records)
    database = sqlite3.connect(":memory:")
    database.executescript(unify.SCHEMA)
    unify.unify(tmp_path / "raw", database, sources)
    rows = database.execute(
        "SELECT name, lat, lon, categories, free, sources, details"
        " FROM places ORDER BY id"
    ).fetchall()
    places = [
        {
            "name": name,
            "lat": lat,
            "lon": lon,
            "categories": json.loads(categories),
            "free": free,
            "sources": json.loads(sources),
            "details": json.loads(details),
        }
        for name, lat, lon, categories, free, sources, details in rows
    ]
    return places, database


METER = 1 / 111_320


def test_places_of_different_sources_within_30_meters_merge(tmp_path):
    places, _ = unified(
        tmp_path,
        [
            spot("small", "1", 52.5, 13.4, name="Tap", free=None),
            spot(
                "large",
                "a",
                52.5 + 20 * METER,
                13.4,
                ("water", "toilet"),
                "Old town tap",
                True,
            ),
            spot("large", "b", 48.0, 11.0),
        ],
    )

    assert len(places) == 2
    merged = places[0]
    assert merged["name"] == "Old town tap" and merged["free"] == 1
    assert merged["categories"] == ["toilet", "water"]
    assert [(ref["source"], ref["id"]) for ref in merged["sources"]] == [
        ("small", "1"),
        ("large", "a"),
    ]
    assert merged["sources"][1] == {
        "source": "large",
        "id": "a",
        "url": "https://large/a",
        "license": "large-license",
    }
    assert merged["details"] == {"small": {"from": "small"}, "large": {"from": "large"}}
    assert (merged["lat"], merged["lon"]) == (52.5, 13.4)


@pytest.mark.parametrize(
    "first, second, expected",
    [
        ("drinkable", "undrinkable", "undrinkable"),
        ("treat", "drinkable", "treat"),
        (None, "drinkable", "drinkable"),
        (None, None, None),
    ],
)
def test_merging_keeps_the_more_cautious_water(tmp_path, first, second, expected):
    one = {**spot("one", "1", 52.5, 13.4), "water": first}
    two = {**spot("two", "2", 52.5, 13.4), "water": second, "shelter": "hut"}
    _, database = unified(tmp_path, [one, two])

    rows = database.execute("SELECT water, shelter FROM places").fetchall()
    assert rows == [(expected, "hut")]


def test_places_stay_apart_when_far_different_or_from_one_source(tmp_path):
    places, _ = unified(
        tmp_path,
        [
            spot("one", "far", 52.5, 13.4),
            spot("two", "far", 52.5 + 40 * METER, 13.4),
            spot("one", "kind", 10.0, 10.0, ("water",)),
            spot("two", "kind", 10.0, 10.0, ("toilet",)),
            spot("one", "same-1", 20.0, 20.0),
            spot("one", "same-2", 20.0, 20.0 + 5 * METER),
        ],
    )

    assert len(places) == 6 and all(len(place["sources"]) == 1 for place in places)


def test_merge_works_across_cell_borders_and_at_high_latitude(tmp_path):
    border = round(52.5 / unify.CELL_DEGREES) * unify.CELL_DEGREES
    places, _ = unified(
        tmp_path,
        [
            spot("one", "border", border - 5 * METER, 13.4),
            spot("two", "border", border + 5 * METER, 13.4),
            spot("one", "north", 78.2, 15.6),
            spot("two", "north", 78.2, 15.6 + 25 * METER / 0.2045),
            spot("one", "west", 0.0, -179.99999),
            spot("two", "west", -0.0001, -179.99990),
        ],
    )

    assert [len(place["sources"]) for place in places] == [2, 2, 2]


def test_three_sources_merge_once_each_and_pick_the_nearest(tmp_path):
    places, _ = unified(
        tmp_path,
        [
            spot("a", "1", 52.5, 13.4),
            spot("b", "1", 52.5 + 10 * METER, 13.4),
            spot("b", "2", 52.5 + 25 * METER, 13.4),
            spot("c", "1", 52.5 + 24 * METER, 13.4),
            spot("c", "2", 52.5 + 1 * METER, 13.4),
            spot("c", "3", 52.5 + 2 * METER, 13.4),
            spot("c", "4", 0, 0),
            spot("c", "5", 1, 1),
        ],
    )

    groups = sorted(
        sorted(ref["source"] + ref["id"] for ref in place["sources"]) for place in places
    )
    assert groups == [["a1", "b1", "c2"], ["b2", "c1"], ["c3"], ["c4"], ["c5"]]


def test_repeated_identifiers_of_one_source_become_one_place(tmp_path):
    places, _ = unified(
        tmp_path,
        [
            spot("one", "x", 52.5, 13.4, ("water",)),
            spot("one", "x", 52.5, 13.4, ("food",)),
            spot("two", "y", 0, 0),
            spot("two", "z", 1, 1),
        ],
    )

    assert len(places) == 3
    assert places[0]["categories"] == ["food", "water"] and len(places[0]["sources"]) == 1


def test_deduplication_uses_the_grid_and_the_index_answers_box_queries(tmp_path):
    base = scattered(20000, BERLIN, seed=2)
    records = [spot("base", str(row["id"]), row["lat"], row["lon"]) for row in base]
    records += [
        spot("copy", str(row["id"]), row["lat"] + 3 * METER, row["lon"])
        for row in base[:5000]
    ]
    records += [
        spot("bulk", str(row["id"]), row["lat"], row["lon"], ("fire",))
        for row in scattered(30000, BERLIN, seed=3)
    ]

    started = time.time()
    places, database = unified(tmp_path, records)

    assert time.time() - started < 30
    assert sum(len(place["sources"]) == 2 for place in places) >= 4990
    assert 50000 <= len(places) <= 50010
    inside = database.execute(
        "SELECT count(*) FROM rtree_places_geom WHERE miny >= 52.4 AND maxy <= 52.5"
        " AND minx >= 13.2 AND maxx <= 13.4"
    ).fetchone()[0]
    expected = sum(
        52.4 <= place["lat"] <= 52.5 and 13.2 <= place["lon"] <= 13.4 for place in places
    )
    assert abs(inside - expected) <= 2 and inside > 100


def test_countries_come_from_border_rings_with_enclaves_and_coast_tolerance():
    square = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
    enclave = [(4, 4), (6, 4), (6, 6), (4, 6), (4, 4)]
    borders = [("BB", enclave), ("AA", square)]
    spots = unify.numpy.array([(1.0, 1.0), (5.0, 5.0), (10.05, 5.0), (50.0, 50.0)])

    assert list(unify.locate(spots, borders)) == ["AA", "BB", "AA", "other"]
    assert list(unify.locate(spots[:0], borders)) == []
    assert list(unify.locate(spots[:1], [("-99", square)])) == ["other"]


def read_gpx(archive, name, folder):
    zipfile.ZipFile(archive).extract(name, folder)
    wanted = ("name", "desc", "link1_href", "sym", "type")
    meta, _, _, fields = pyogrio.raw.read(
        folder / name, layer="waypoints", columns=wanted
    )
    columns = [fields[list(meta["fields"]).index(field)] for field in wanted]
    return [dict(zip(wanted, row)) for row in zip(*columns)]


def test_exports_open_in_gdal(tmp_path):
    records = [
        {**spot("one", "1", 52.5, 13.4, name='Tap <"&> \x07'), "water": "treat"},
        spot("two", "2", 52.5, 13.4, ("water", "toilet"), free=True),
        spot("two", "3", -33.9, 151.2, ("camping",)),
    ]
    sources = write_raw(tmp_path / "raw", records)
    package = tmp_path / "bivouac.gpkg"
    database = sqlite3.connect(package)
    database.executescript(unify.SCHEMA)
    unify.unify(tmp_path / "raw", database, sources)
    berlin = [(13, 52), (14, 52), (14, 53), (13, 53), (13, 52)]
    unify.assign_countries(database, [("DE", berlin)])
    database.commit()

    export.write_gpx(database, {"water": "Drinking Water", "other": "Flag"}, tmp_path)
    export.write_geojson(database, tmp_path)
    database.close()

    information = pyogrio.read_info(package, layer="places")
    assert (information["driver"], information["crs"]) == ("GPKG", "EPSG:4326")
    assert information["features"] == 2 and information["geometry_type"] == "Point"
    assert information["capabilities"]["fast_spatial_filter"]
    assert len(pyogrio.raw.read(package, layer="places", bbox=(13, 52, 14, 53))[2]) == 1

    archives = sorted(path.name for path in tmp_path.glob("*.zip"))
    assert archives == ["DE.gpx.zip", "other.gpx.zip"]
    waypoints = read_gpx(tmp_path / "DE.gpx.zip", "water.gpx", tmp_path)
    assert waypoints == [
        {
            "name": 'Tap <"&>  (treat)',
            "desc": "free: yes; toilet, water; one, two",
            "link1_href": "https://one/1",
            "sym": "Drinking Water",
            "type": "water",
        }
    ]
    assert read_gpx(tmp_path / "DE.gpx.zip", "toilet.gpx", tmp_path)[0]["sym"] == "Flag"
    features = json.loads(gzip.decompress((tmp_path / "water.geojson.gz").read_bytes()))
    assert features["features"][0]["geometry"]["coordinates"] == [13.4, 52.5]
    assert features["features"][0]["properties"]["water"] == "treat"


def run(script, *arguments):
    subprocess.run([sys.executable, ROOT / script, *map(str, arguments)], check=True)


def test_end_to_end_berlin(tmp_path):
    box = ",".join(map(str, BERLIN))
    run("fetch.py", "--published", "--bbox", box, "--pages", 2, "--out", tmp_path / "raw")
    run("unify.py", "--published", "--out", tmp_path)
    run("export.py", "--out", tmp_path)
    run("report.py", "--published", "--out", tmp_path)

    release = tmp_path / "release"
    zipfile.ZipFile(release / "bivouac.gpkg.zip").extractall(tmp_path / "unpacked")
    package = tmp_path / "unpacked" / "bivouac.gpkg"
    summary = json.loads((release / "report.json").read_text())
    assert pyogrio.read_info(package, layer="places")["features"] == summary["places"]
    for name in ("map.png", "categories.png", "counts.png"):
        assert (release / name).read_bytes().startswith(b"\x89PNG")
    assert "| category | places |" in (release / "report.md").read_text()

    published = set(fetch.read_sources(published=True))
    assert set(summary["sources"]) <= published and summary["places"] > 5000
    assert {"water", "toilet", "shelter", "picnic"} <= set(summary["categories"])
    assert summary["merged"] > 0
    for category, count in summary["categories"].items():
        packed = (release / f"{category}.geojson.gz").read_bytes()
        assert len(json.loads(gzip.decompress(packed))["features"]) == count
    water = read_gpx(release / "DE.gpx.zip", "water.gpx", tmp_path)
    assert len(water) == summary["categories"]["water"]

    database = sqlite3.connect(package)
    south, west, north, east = BERLIN
    outside = database.execute(
        "SELECT count(*) FROM places"
        " WHERE lat NOT BETWEEN ? AND ? OR lon NOT BETWEEN ? AND ? OR country != 'DE'",
        (south, north, west, east),
    ).fetchone()[0]
    private = [
        text
        for (details,) in database.execute("SELECT details FROM places")
        for text in strings(json.loads(details))
        if fetch.PRIVATE.search(text)
    ]
    assert outside == 0 and not private


def strings(value):
    if isinstance(value, dict):
        return [text for item in value.values() for text in strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in strings(item)]
    return [value] if isinstance(value, str) else []
