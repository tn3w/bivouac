# bivouac

One open database of places that help when you have to sleep outside: camping spots,
overnight parking, shelters and huts, drinking water, toilets, showers, free food, fruit
trees, WiFi, power and picnic sites with fire places. Every place has one or more of the
categories `camping` `parking` `shelter` `water` `toilet` `shower` `food` `fruit` `wifi`
`power` `picnic`. It is unified and deduplicated from OpenStreetMap
and a dozen open data services, and rebuilt every week on GitHub Actions.

![All places][map]
![Places per category][categories]
![Places per category and source][counts]

[map]: https://github.com/tn3w/bivouac/releases/latest/download/map.png
[categories]: https://github.com/tn3w/bivouac/releases/latest/download/categories.png
[counts]: https://github.com/tn3w/bivouac/releases/latest/download/counts.png

The pictures, counts, licences and attribution in the
[release notes](https://github.com/tn3w/bivouac/releases/latest) come from the last build.

## Use

Every [release](https://github.com/tn3w/bivouac/releases/latest) holds three formats:

| file                    | for                                                        |
| ----------------------- | ---------------------------------------------------------- |
| `<COUNTRY>.gpx.zip`     | OsmAnd, Organic Maps, Locus, Garmin and other map apps:    |
|                         | one `<category>.gpx` of waypoints per ISO country code,    |
|                         | `other.gpx.zip` for places outside every border            |
| `<category>.geojson.gz` | web maps and scripts, the whole world per category         |
| `bivouac.gpkg.zip`      | QGIS and GDAL: GeoPackage with every place and all details |

```sh
curl -LO https://github.com/tn3w/bivouac/releases/latest/download/DE.gpx.zip
unzip DE.gpx.zip water.gpx
```

The GeoPackage is also a SQLite database:

```sh
sqlite3 bivouac.gpkg "
  SELECT name, lat, lon, free FROM places JOIN rtree_places_geom USING (id)
  WHERE miny > 52.4 AND maxy < 52.6 AND minx > 13.3 AND maxx < 13.5
    AND categories LIKE '%\"water\"%'"
```

| `places` column | content                                                        |
| --------------- | -------------------------------------------------------------- |
| `name`          | longest name any source gives                                  |
| `geom`          | point, also as `lat`, `lon` in WGS 84                          |
| `country`       | ISO code from Natural Earth borders, or `other`                |
| `categories`    | JSON list such as `["toilet","water"]`                         |
| `free`          | 1 free, 0 paid, NULL unknown                                   |
| `water`         | `drinkable`, `treat` (filter or boil), `undrinkable`, NULL     |
|                 | unknown: treat it. Filters do not remove chemicals             |
| `shelter`       | `hut`, `staffed`, `lean-to`, `roof`, `natural`, `hide` (hunting |
|                 | stand), `stop` (public transport) or NULL unknown              |
| `sources`       | JSON list of `source`, `id`, `url` and `license` per reference |
| `details`       | JSON object with the original record of every source           |

The table `sources` holds licence and attribution of every source. Places of different
sources that share a category and lie within 30 m are one place; if they disagree about
water, the more cautious value wins.

## Build

```sh
pip install -r requirements.txt
python fetch.py --bbox=52.3,13.0,52.7,13.8   # downloads to build/raw
python unify.py                               # build/bivouac.gpkg
python export.py                              # GPX, GeoJSON in build/release
python report.py                              # report and pictures
python -m pytest
```

`--published` keeps only the sources a release may contain, `--pages 2` limits paged
services, and source names after `fetch.py` select single sources. `--extract area.osm.pbf`
reads OSM from a local file instead of downloading every extract the area touches.

## Sources

Every service is one file in [`sources/`](sources): where to ask, how to page or split
the area, and which fields become `id`, `name`, position, `categories`, `free` and
`link`. The Python code knows no service. A new source is a new JSON file:

```json
{
  "homepage": "https://example.org", "region": "Europe",
  "license": "CC-BY-4.0", "attribution": "Example", "publish": true,
  "url": "https://example.org/api?bbox={west},{south},{east},{north}&page={page}",
  "paging": {"start": 1}, "records": "items",
  "split": {"count": 500},
  "id": "{id}", "name": "{title}", "lat": "{position.lat}", "lon": "{position.lon}",
  "categories": [{"from": "{kind}", "map": {"tap": "water", "hut": "shelter"}}],
  "free": {"from": "{fee}", "map": {"no": true, "yes": false}},
  "link": "https://example.org/places/{id}", "drop": ["author", "email"]
}
```

| key        | meaning |
| --------- | ------------------------------------------------------------------------- |
| `url`      | request with `{south}` `{west}` `{north}` `{east}` `{lat}` `{lon}` |
|            | `{radius}` `{page}` `{cursor}` and `{parent.…}`; `body` makes it a POST |
| `decode`   | steps from `json` `csv` `bz2` `base64` `zip:<file>` `sqlite:<query>` |
|            | `regex:<pattern>` `osm`; `records` is the path to the list |
| `paging`   | `start`, `step`, `limit`, or `cursor` path; ends at an empty page |
| `grid`     | cells of `step` degrees, `align` to multiples for tile files |
| `split`    | quarter a cell when `count` records, a `total` path or a nearest-N answer |
|            | whose farthest `reach` stays inside the cell says there is more |
| `parent`   | a request or inline `values` whose records each start one child request |
| `coverage` | box or geometry outside of which nothing is asked |
| `tables`   | lookups built from other requests, usable as `map` |
| `minutes`  | time limit of a slow crawl; cells left over are listed as errors        |
| `world`    | keys that replace the others when the whole world is asked for          |
| `require`  | values a field must have; `exclude` the ones it must not have |
| fields     | `"{path.to.0.field}"`, a constant, or `from` with `map`, `default`, |
|            | `split`, `join`, `first`, `require`, `exclude`; |
|            | `geometry` and `projection` instead of lat, lon |
| `water`    | rule for `drinkable`, `treat` or `undrinkable`, for water places only |
| `shelter`  | rule for the kind of shelter, for shelter places only |
| `drop`     | keys removed from `details`; e-mail addresses and phone numbers always go |

Releases hold only sources that may be reused freely. Proprietary and non-commercial
sources have `"publish": false`; mind their terms before using them locally.
