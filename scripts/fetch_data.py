"""Snapshot the Blue River WRAP ArcGIS web map into static files for the website.

Reads the web map's JSON definition from ArcGIS Online and writes:

* ``data/layers/<id>.json`` - one GeoJSON FeatureCollection per vector layer, reprojected to
  WGS84, generalized and rounded to ~1 m, and trimmed to the attributes the site actually uses
  (popup fields, popup title field, symbology field).
* ``data/layers.json`` - the layer tree the site renders: groups, default visibility, draw
  order, symbology (ArcGIS renderers converted to a small Leaflet-friendly style spec), popup
  field lists/labels/formats, and tile URLs + legends for the raster layers.

Raster layers (wildfire model, hydrology, ownership, wilderness) are tile caches; they aren't
copied, the site loads their tiles straight from ArcGIS. Everything else is self-contained.

When BRWG's own data files arrive, replace the GeoJSON in ``data/layers/`` (same file names and
attribute names) and the site picks them up with no code change.

Usage: python3 scripts/fetch_data.py [--webmap ITEM_ID] [--out DATA_DIR]
"""

import argparse
import json
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PORTAL = "https://jwa.maps.arcgis.com/sharing/rest/content/items"
DEFAULT_WEBMAP = "16438b1f41f140f3b297ff7776a3472a"
PAGE_SIZE = 1000
COORD_DECIMALS = 5  # ~1.1 m at this latitude; plenty for a planning-scale map
# Server-side generalization tolerance, in output degrees (~1 m). The flood inundation
# polygons were traced from rasters with a vertex every few cm; this cuts them ~10x with no
# visible change at map scales.
SIMPLIFY_DEG = 0.00001
PT_TO_PX = 4 / 3  # ArcGIS symbol sizes are in points

HATCH_STYLES = {
    "esriSFSBackwardDiagonal": [135],
    "esriSFSForwardDiagonal": [45],
    "esriSFSHorizontal": [0],
    "esriSFSVertical": [90],
    "esriSFSCross": [0, 90],
    "esriSFSDiagonalCross": [45, 135],
}
DASHES = {
    "esriSLSDash": "6 4",
    "esriSLSDot": "1 3",
    "esriSLSDashDot": "6 3 1 3",
    "esriSLSDashDotDot": "6 3 1 3 1 3",
    "esriSLSShortDash": "4 3",
    "esriSLSShortDot": "1 2",
    "esriSLSLongDash": "10 4",
}


def get_json(url, params=None):
    """Fetch a URL and parse the JSON response, raising on ArcGIS-style error bodies.

    :param url: Endpoint URL.
    :param params: Optional query parameters; ``f=json`` is added if absent.
    :return: Parsed JSON.
    """
    params = dict(params or {})
    params.setdefault("f", "json")
    full = url + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(full, timeout=120) as r:
        body = json.load(r)
    if isinstance(body, dict) and "error" in body:
        raise RuntimeError(f"{url}: {body['error']}")
    return body


def slugify(text):
    """Turn a layer title into a stable file-name-safe id.

    :param text: Layer title.
    :return: Lowercase dash-separated slug.
    """
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def color(c):
    """Convert an ArcGIS ``[r, g, b, a]`` color to a CSS hex color plus 0-1 opacity.

    :param c: ArcGIS color array, or None.
    :return: ``(hex, opacity)``, or ``(None, 0)`` for a missing color.
    """
    if not c:
        return None, 0
    r, g, b = c[:3]
    a = c[3] if len(c) > 3 else 255
    return f"#{r:02x}{g:02x}{b:02x}", round(a / 255, 3)


def line_style(s):
    """Convert an esriSLS or CIMSolidStroke to the site's stroke spec.

    :param s: ArcGIS line symbol / stroke layer, or None.
    :return: Dict with ``color``, ``opacity``, ``weight`` (px) and optional ``dash``, or None.
    """
    if not s or s.get("style") == "esriSLSNull" or s.get("enable") is False:
        return None
    hex_, op = color(s.get("color"))
    if hex_ is None:
        return None
    out = {"color": hex_, "opacity": op, "weight": round((s.get("width") or 0.75) * PT_TO_PX, 2)}
    if s.get("style") in DASHES:
        out["dash"] = DASHES[s["style"]]
    return out


def convert_cim_point(cim):
    """Convert a CIMPointSymbol to a picture or simple marker spec.

    Picture markers keep their image. Vector markers are approximated as a circle using the
    marker's first fill/stroke colors, since arbitrary CIM vector graphics aren't reproduced.

    :param cim: The ``CIMPointSymbol`` dict.
    :return: Site symbol spec of kind ``image`` or ``marker``.
    """
    for layer in cim.get("symbolLayers", []):
        if layer.get("enable") is False:
            continue
        size_px = round((layer.get("size") or 8) * PT_TO_PX, 2)
        if layer["type"] == "CIMPictureMarker" and str(layer.get("url", "")).startswith("data:"):
            return {"kind": "image", "src": layer["url"], "width": size_px, "height": size_px}
        if layer["type"] == "CIMVectorMarker":
            fill, fill_op, stroke = None, 0, None
            for g in layer.get("markerGraphics", []):
                for gl in (g.get("symbol") or {}).get("symbolLayers", []):
                    if gl.get("type") == "CIMSolidFill" and fill is None:
                        fill, fill_op = color(gl.get("color"))
                    elif gl.get("type") == "CIMSolidStroke" and stroke is None:
                        stroke = line_style(gl)
            return {"kind": "marker", "shape": "circle", "size": size_px,
                    "fill": fill, "fillOpacity": fill_op, "stroke": stroke}
    print("    warning: CIM point symbol without a supported marker layer; using default dot", file=sys.stderr)
    return {"kind": "marker", "shape": "circle", "size": 8, "fill": "#333333", "fillOpacity": 1,
            "stroke": {"color": "#ffffff", "opacity": 1, "weight": 1}}


def convert_cim(sym):
    """Convert a CIMSymbolReference (only the layer types this map uses) to the site spec.

    :param sym: The ``CIMSymbolReference`` dict.
    :return: Site symbol spec (see ``convert_symbol``).
    """
    cim = sym["symbol"]
    if cim["type"] == "CIMPointSymbol":
        return convert_cim_point(cim)
    out = {}
    for layer in cim.get("symbolLayers", []):
        if layer.get("enable") is False:
            continue
        t = layer["type"]
        # Only the first stroke and first fill are used; ArcGIS lists layers top-down, so
        # the first one is what's actually visible.
        if t == "CIMSolidStroke" and "stroke" not in out:
            out["stroke"] = line_style(layer)
        elif t == "CIMSolidFill" and "fill" not in out:
            out["fill"], out["fillOpacity"] = color(layer.get("color"))
        elif t == "CIMHatchFill":
            stroke = line_style((layer.get("lineSymbol") or {}).get("symbolLayers", [{}])[0])
            if stroke:
                out.setdefault("hatch", []).append({
                    **stroke,
                    "rotation": layer.get("rotation", 0),
                    "separation": round(layer.get("separation", 4) * PT_TO_PX, 2),
                })
        else:
            print(f"    warning: unsupported CIM layer {t}, ignored", file=sys.stderr)
    out["kind"] = "line" if cim["type"] == "CIMLineSymbol" else "fill"
    if out["kind"] == "line":
        return {"kind": "line", "stroke": out.get("stroke")}
    return out


def convert_symbol(s):
    """Convert one ArcGIS symbol (classic or CIM) to the site's symbol spec.

    The spec is a dict with ``kind`` of ``fill`` (``fill``, ``fillOpacity``, ``stroke``,
    ``hatch``), ``line`` (``stroke``), ``marker`` (``shape``, ``size``, ``fill``,
    ``fillOpacity``, ``stroke``) or ``image`` (``src`` data URI, ``width``, ``height``).

    :param s: ArcGIS symbol dict, or None.
    :return: Site symbol spec, or None.
    """
    if not s:
        return None
    t = s["type"]
    if t == "CIMSymbolReference":
        return convert_cim(s)
    if t == "esriSFS":
        out = {"kind": "fill", "stroke": line_style(s.get("outline"))}
        style = s.get("style", "esriSFSSolid")
        if style == "esriSFSSolid":
            out["fill"], out["fillOpacity"] = color(s.get("color"))
        elif style in HATCH_STYLES:
            hex_, op = color(s.get("color"))
            out["hatch"] = [
                {"color": hex_, "opacity": op, "weight": 1, "rotation": r, "separation": 6}
                for r in HATCH_STYLES[style]
            ]
        return out
    if t == "esriSLS":
        return {"kind": "line", "stroke": line_style(s)}
    if t == "esriSMS":
        fill, fill_op = color(s.get("color"))
        return {
            "kind": "marker",
            "shape": s.get("style", "esriSMSCircle").replace("esriSMS", "").lower(),
            "size": round((s.get("size") or 8) * PT_TO_PX, 2),
            "fill": fill,
            "fillOpacity": fill_op,
            "stroke": line_style({"style": "esriSLSSolid", **(s.get("outline") or {})}),
        }
    if t == "esriPMS":
        return {
            "kind": "image",
            "src": f"data:{s.get('contentType', 'image/png')};base64,{s['imageData']}",
            "width": round(s.get("width", 16) * PT_TO_PX, 2),
            "height": round(s.get("height", 16) * PT_TO_PX, 2),
        }
    print(f"    warning: unsupported symbol type {t}", file=sys.stderr)
    return None


def convert_renderer(r):
    """Convert an ArcGIS simple / uniqueValue / classBreaks renderer to the site's style spec.

    :param r: ArcGIS renderer dict.
    :return: Style spec dict with ``type`` of ``simple``, ``unique`` or ``class``.
    """
    out = {}
    t = r["type"]
    if t == "simple":
        out = {"type": "simple", "symbol": convert_symbol(r["symbol"]), "label": r.get("label", "")}
    elif t == "uniqueValue":
        if r.get("field2"):
            print("    warning: multi-field unique values not supported; using field1", file=sys.stderr)
        out = {
            "type": "unique",
            "field": r["field1"],
            "items": [
                {"value": str(i["value"]), "label": i.get("label") or str(i["value"]),
                 "symbol": convert_symbol(i["symbol"])}
                for i in r.get("uniqueValueInfos", [])
            ],
        }
    elif t == "classBreaks":
        out = {
            "type": "class",
            "field": r["field"],
            "min": r.get("minValue"),
            "items": [
                {"max": i["classMaxValue"], "label": i.get("label", ""), "symbol": convert_symbol(i["symbol"])}
                for i in r.get("classBreakInfos", [])
            ],
        }
    else:
        raise RuntimeError(f"unsupported renderer type {t}")
    if t != "simple" and r.get("defaultSymbol"):
        out["default"] = {"label": r.get("defaultLabel") or "Other", "symbol": convert_symbol(r["defaultSymbol"])}
    for vv in r.get("visualVariables") or []:
        # The project-list icons grow as you zoom in; keep the scale -> size stops so the site
        # can do the same.
        if vv["type"] == "sizeInfo" and vv.get("valueExpression") == "$view.scale":
            out["sizeByScale"] = [{"scale": s["value"], "size": round(s["size"] * PT_TO_PX, 2)} for s in vv["stops"]]
    return out


def convert_popup(popup, service_fields):
    """Extract the popup title template and the ordered list of visible fields.

    :param popup: The layer's ``popupInfo``.
    :param service_fields: ``{name: field}`` from the feature service metadata (for types/aliases).
    :return: ``{"title": str, "fields": [...]}`` with each field's name, label and format.
    """
    exprs = {}
    for e in popup.get("expressionInfos") or []:
        m = re.fullmatch(r"\s*\$feature\.(\w+)\s*", e["expression"])
        if not m:
            print(f"    warning: Arcade expression not inlinable: {e['expression']!r}", file=sys.stderr)
            continue
        exprs[e["name"]] = m.group(1)
    title = re.sub(r"\{expression/(\w+)\}", lambda m: "{" + exprs.get(m.group(1), "") + "}", popup.get("title") or "")

    # Newer web maps keep the field list (with the author's ordering/labels) in a "fields"
    # popup element; older ones only have the top-level fieldInfos.
    infos = None
    for el in popup.get("popupElements") or []:
        if el["type"] == "fields" and el.get("fieldInfos"):
            infos = el["fieldInfos"]
            break
    if infos is None:
        infos = popup.get("fieldInfos") or []

    fields = []
    for fi in infos:
        name = fi["fieldName"]
        if not fi.get("visible", True):
            continue
        if name.startswith("expression/"):
            name = exprs.get(name.split("/", 1)[1])
            if not name:
                continue
        sf = service_fields.get(name)
        if sf is None:
            print(f"    warning: popup field {name} not in service, skipped", file=sys.stderr)
            continue
        f = {"name": name, "label": fi.get("label") or sf.get("alias") or name}
        fmt = fi.get("format") or {}
        if sf["type"] == "esriFieldTypeDate":
            f["date"] = True
        elif sf["type"] in ("esriFieldTypeDouble", "esriFieldTypeSingle", "esriFieldTypeInteger",
                            "esriFieldTypeSmallInteger", "esriFieldTypeBigInteger"):
            if "places" in fmt:
                f["places"] = fmt["places"]
            f["sep"] = bool(fmt.get("digitSeparator"))
        fields.append(f)
    return {"title": title, "fields": fields}


def round_coords(coords):
    """Recursively round a GeoJSON coordinate array.

    :param coords: Nested GeoJSON coordinates.
    :return: Same structure with numbers rounded to ``COORD_DECIMALS``.
    """
    if coords and isinstance(coords[0], (int, float)):
        return [round(c, COORD_DECIMALS) for c in coords[:2]]
    return [round_coords(c) for c in coords]


def fetch_features(url, fields, oid_field, where="1=1"):
    """Page through a feature layer's query endpoint and collect all features as GeoJSON.

    :param url: Feature layer URL (``.../FeatureServer/N``).
    :param fields: Attribute names to keep in the output.
    :param oid_field: The layer's object-id field, used to order pages.
    :param where: SQL filter (the web map's definition expression, if any).
    :return: GeoJSON FeatureCollection dict.
    """
    feats = []
    offset = 0
    # Offset paging is only stable with an explicit order; without one, hosted services can
    # return overlapping/missing rows across pages. Always order by the real OID field (it is
    # FID on some of these services, not OBJECTID) and drop it afterwards if unused.
    out_fields = sorted(set(fields) | {oid_field})
    while True:
        page = get_json(url + "/query", {
            "where": where,
            "outFields": ",".join(out_fields),
            "outSR": 4326,
            "maxAllowableOffset": SIMPLIFY_DEG,
            "geometryPrecision": COORD_DECIMALS,
            "returnGeometry": "true",
            "resultOffset": offset,
            "resultRecordCount": PAGE_SIZE,
            "orderByFields": oid_field,
            "f": "geojson",
        })
        batch = page.get("features", [])
        for f in batch:
            if f.get("geometry"):
                f["geometry"]["coordinates"] = round_coords(f["geometry"]["coordinates"])
            f["properties"] = {k: v for k, v in (f.get("properties") or {}).items() if k in fields}
            f.pop("id", None)
        feats.extend(batch)
        more = page.get("exceededTransferLimit") or page.get("properties", {}).get("exceededTransferLimit")
        if not batch or not more:
            break
        offset += len(batch)
    return {"type": "FeatureCollection", "features": feats}


def probe_tile_zooms(url, lon, lat):
    """Find which zoom levels a tile cache actually has tiles for, near a point.

    The service metadata advertises levels 0-23, but these caches were only built for a
    narrow range; Leaflet needs the real range to upscale past the last level instead of
    showing blanks.

    :param url: MapServer URL of the tile cache.
    :param lon: Probe longitude.
    :param lat: Probe latitude.
    :return: ``(min_zoom, max_zoom)`` with tiles present.
    """
    found = []
    for z in range(4, 18):
        n = 2 ** z
        x = int((lon + 180) / 360 * n)
        y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
        try:
            with urllib.request.urlopen(f"{url}/tile/{z}/{y}/{x}", timeout=30) as r:
                if r.status == 200:
                    found.append(z)
        except urllib.error.HTTPError:
            pass
    if not found:
        raise RuntimeError(f"no tiles found for {url}")
    return min(found), max(found)


def tile_legend(url):
    """Fetch a tile service's legend as label + image swatches.

    :param url: MapServer URL.
    :return: List of ``{"label", "src"}`` swatches (empty if the service has no legend).
    """
    try:
        lg = get_json(url + "/legend")
    except Exception as e:  # legend is cosmetic; don't fail the whole snapshot over it
        print(f"    warning: no legend for {url}: {e}", file=sys.stderr)
        return []
    out = []
    for lyr in lg.get("layers", []):
        for item in lyr.get("legend", []):
            out.append({
                "label": item.get("label") or lyr.get("layerName", ""),
                "src": f"data:{item.get('contentType', 'image/png')};base64,{item['imageData']}",
            })
    return out


def visible(layer):
    """ArcGIS treats a missing ``visibility`` as visible.

    :param layer: Web map operational layer dict.
    :return: Default visibility.
    """
    return layer.get("visibility", True) is not False


def build_node(layer, out_dir, center, used_ids):
    """Convert one web map operational layer (recursively for groups) into a site tree node.

    :param layer: Web map operational layer dict.
    :param out_dir: The ``data/`` directory to write layer files into.
    :param center: ``(lon, lat)`` used to probe tile caches.
    :param used_ids: Set of ids already assigned, to keep ids unique.
    :return: Tree node dict, or None for an unsupported layer type.
    """
    title = layer.get("title", "Untitled")
    node_id = slugify(title)
    while node_id in used_ids:
        node_id += "-x"
    used_ids.add(node_id)
    lt = layer.get("layerType")
    base = {"id": node_id, "title": title, "visible": visible(layer)}
    if layer.get("opacity") is not None:
        base["opacity"] = layer["opacity"]

    if lt == "GroupLayer":
        # Web maps list layers bottom-to-top; the site's tree is top-to-bottom like a TOC.
        children = [build_node(c, out_dir, center, used_ids) for c in reversed(layer.get("layers", []))]
        children = [c for c in children if c]  # unsupported layer types come back as None
        return {**base, "type": "group", "children": children}

    if lt == "ArcGISTiledMapServiceLayer":
        print(f"  tiles   {title}")
        zmin, zmax = probe_tile_zooms(layer["url"], *center)
        return {**base, "type": "tile", "url": layer["url"] + "/tile/{z}/{y}/{x}",
                "minNativeZoom": zmin, "maxNativeZoom": zmax, "legend": tile_legend(layer["url"])}

    if lt == "ArcGISFeatureLayer":
        url = layer["url"]
        meta = get_json(url)
        service_fields = {f["name"]: f for f in meta.get("fields", [])}
        ld = layer.get("layerDefinition") or {}
        renderer = (ld.get("drawingInfo") or {}).get("renderer") or meta["drawingInfo"]["renderer"]
        style = convert_renderer(renderer)
        popup = convert_popup(layer.get("popupInfo") or {}, service_fields) if layer.get("popupInfo") else None

        needed = {f["name"] for f in (popup or {}).get("fields", [])}
        needed |= set(re.findall(r"\{(\w+)\}", (popup or {}).get("title", "")))
        if style.get("field"):
            needed.add(style["field"])
        needed &= set(service_fields)

        print(f"  vector  {title} ...", end="", flush=True)
        where = ld.get("definitionExpression") or "1=1"
        fc = fetch_features(url, sorted(needed), meta.get("objectIdField") or "OBJECTID", where)
        path = out_dir / "layers" / f"{node_id}.json"
        path.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        size = path.stat().st_size
        print(f" {len(fc['features'])} features, {size / 1024:.0f} KB")

        geom = {"esriGeometryPolygon": "polygon", "esriGeometryPolyline": "line",
                "esriGeometryPoint": "point", "esriGeometryMultipoint": "point"}[meta["geometryType"]]
        node = {**base, "type": "vector", "geometry": geom, "file": f"data/layers/{node_id}.json",
                "count": len(fc["features"]), "bytes": size, "style": style, "source": url}
        if popup:
            node["popup"] = popup
        return node

    print(f"  warning: skipping unsupported layer type {lt} ({title})", file=sys.stderr)
    return None


def merc_to_lonlat(x, y):
    """Convert Web Mercator meters to lon/lat degrees.

    :param x: Easting (m).
    :param y: Northing (m).
    :return: ``(lon, lat)``.
    """
    lon = x / 6378137 * 180 / math.pi
    lat = math.degrees(2 * math.atan(math.exp(y / 6378137)) - math.pi / 2)
    return lon, lat


def main():
    """Download the web map and write ``data/layers.json`` plus per-layer GeoJSON."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--webmap", default=DEFAULT_WEBMAP, help="ArcGIS Online web map item id")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data"),
                    help="output data directory")
    args = ap.parse_args()

    out_dir = Path(args.out)
    (out_dir / "layers").mkdir(parents=True, exist_ok=True)

    item = get_json(f"{PORTAL}/{args.webmap}")
    wm = get_json(f"{PORTAL}/{args.webmap}/data")
    print(f"Web map: {item['title']}")

    geom = (wm.get("initialState") or {}).get("viewpoint", {}).get("targetGeometry")
    if geom:
        w, s = merc_to_lonlat(geom["xmin"], geom["ymin"])
        e, n = merc_to_lonlat(geom["xmax"], geom["ymax"])
    else:
        w, s, e, n = item["extent"][0] + item["extent"][1]
    center = ((w + e) / 2, (s + n) / 2)

    used = set()
    tree = [build_node(l, out_dir, center, used) for l in reversed(wm.get("operationalLayers", []))]
    tree = [t for t in tree if t]

    config = {
        "title": item["title"],
        "source": f"https://jwa.maps.arcgis.com/apps/mapviewer/index.html?webmap={args.webmap}",
        "snapshot": item.get("modified"),
        "extent": [[round(s, 5), round(w, 5)], [round(n, 5), round(e, 5)]],
        "tree": tree,
    }
    (out_dir / "layers.json").write_text(json.dumps(config, ensure_ascii=False, indent=1), encoding="utf-8")

    # Drop GeoJSON left over from layers that were renamed or removed from the web map.
    keep = {f"{i}.json" for i in used}
    for p in (out_dir / "layers").glob("*.json"):
        if p.name not in keep:
            print(f"  removing stale {p.name}")
            p.unlink()
    print(f"Wrote {out_dir / 'layers.json'}")


if __name__ == "__main__":
    main()
