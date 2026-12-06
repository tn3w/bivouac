# bivouac

One open database of places that help when you have to sleep outside: free camping
spots, huts, shelters, drinking water, toilets, showers, free food, fruit trees, WiFi,
power, fire places and picnic sites. It is unified and deduplicated from OpenStreetMap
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

```sh
curl -LO https://github.com/tn3w/bivouac/releases/latest/download/bivouac.sqlite.gz
gunzip bivouac.sqlite.gz
sqlite3 bivouac.sqlite "
  SELECT name, lat, lon, free FROM places JOIN places_index USING (id)
  WHERE min_lat > 52.4 AND max_lat < 52.6 AND min_lon > 13.3 AND max_lon < 13.5
    AND categories LIKE '%\"water\"%'"
```

| `places` column | content                                                        |
| --------------- | -------------------------------------------------------------- |
| `id`            | row number, also the key of the R-tree `places_index`          |
| `name`          | longest name any source gives                                  |
| `lat`, `lon`    | WGS 84 position                                                |
| `categories`    | JSON list such as `["toilet","water"]`                         |
| `free`          | 1 free, 0 paid, NULL unknown                                   |
| `sources`       | JSON list of `source`, `id`, `url` and `license` per reference |
| `details`       | JSON object with the original record of every source           |

The table `sources` holds licence and attribution of every source. Each release also has
one `<category>.geojson.gz` without `details`. Places of different sources that share a
category and lie within 30 m are one place.

## Build

```sh
pip install -r requirements.txt
python fetch.py --bbox=52.3,13.0,52.7,13.8   # downloads to build/raw
python unify.py                               # build/bivouac.sqlite, build/release
python report.py                              # report and pictures
python -m pytest
```

`--published` keeps only the sources a release may contain, `--pages 2` limits paged
services, and source names after `fetch.py` select single sources.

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
| `require`  | values a field must have |
| fields     | `"{path.to.0.field}"`, a constant, or `from` with `map`, `default`, |
|            | `split`, `join`, `first`; `geometry` and `projection` instead of lat, lon |
| `drop`     | keys removed from `details`; e-mail addresses and phone numbers always go |

Sources with `"publish": false` are commercial or carry no open licence. They can be
fetched for private use but never enter a release.
