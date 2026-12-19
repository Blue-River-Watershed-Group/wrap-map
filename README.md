# Blue River WRAP Map

A static website that mirrors the [Blue River WRAP Map](https://jwa.maps.arcgis.com/apps/mapviewer/index.html?webmap=16438b1f41f140f3b297ff7776a3472a) from ArcGIS Online: same layers, groups, draw order, symbology, legends and popups, built with [Leaflet](https://leafletjs.com) and no build step.

- `index.html` - landing page with the map, an embed snippet and data notes.
- `iframe.html` - the full-window map, meant to be embedded on the BRWG website.

## Layout

```
index.html, iframe.html
assets/wrap-map.js        map viewer (layer panel, legends, lazy loading, click-to-identify popups)
assets/wrap-map.css       styles; colors/fonts are CSS variables at the top
assets/vendor/leaflet/    Leaflet 1.9.4, vendored so the site has no CDN dependency
data/layers.json          layer tree: groups, visibility, order, symbology, popup fields, tile URLs
data/layers/*.json        one GeoJSON file per vector layer, fetched the first time it's turned on
scripts/fetch_data.py     regenerates everything in data/ from the ArcGIS web map
```

The raster layers (wildfire model, CO hydrology, ownership, wilderness/roadless) are ArcGIS tile caches and still load from `tiles.arcgis.com`; everything else is served from this repo.

## Hosting on GitHub Pages

1. Push this folder to a repository (e.g. `wrap-map` under the BRWG GitHub account).
2. In the repo, go to Settings → Pages → "Deploy from a branch", choose `main` and `/ (root)`.
3. The site will be at `https://<account>.github.io/wrap-map/`.

Embed it on the BRWG site with:

```html
<iframe src="https://<account>.github.io/wrap-map/iframe.html" width="100%" height="650" style="border:0" title="Blue River WRAP Map" allowfullscreen></iframe>
```

URL options for `iframe.html`:

- `?panel=open` / `?panel=closed` - force the layer panel open or collapsed (default: open when the map is at least 720 px wide).
- `?center=-105.99,39.60&level=14` - open at a specific view (same parameters as ArcGIS Map Viewer links).

## Testing locally

The pages fetch JSON, so open them through a local server rather than as files:

```
python3 -m http.server 8000
# then visit http://localhost:8000/
```

## Updating the data

Re-snapshot from ArcGIS Online (Python 3.9+, standard library only):

```
python3 scripts/fetch_data.py
```

This rewrites `data/layers.json` and `data/layers/*.json` from the current web map, including any layer, symbology or popup changes made there. Geometry is generalized to ~1 m and only the attributes used by popups and symbology are kept, which keeps the largest file under 3 MB.

To swap in BRWG's own data files instead, convert each to GeoJSON in WGS84 (EPSG:4326), e.g. `ogr2ogr -f GeoJSON -t_srs EPSG:4326 -lco COORDINATE_PRECISION=5 out.json in.shp`, and replace the matching file in `data/layers/`. Keep the attribute names the same as the current file (they drive the symbology and popups); the `file`, `style.field` and `popup.fields` entries in `data/layers.json` show which ones each layer needs.
