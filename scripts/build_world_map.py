"""Build the world map the travel views draw (static/world.svg) and the
country names they print (app/countries.py) from Natural Earth's 1:50m
admin-0 countries (public domain, naturalearthdata.com).

Run it again only to change the map's look; the app never downloads
anything. Usage:

    curl -sSfL -o /tmp/ne50.geojson \\
      https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_50m_admin_0_countries.geojson
    python3 -I scripts/build_world_map.py /tmp/ne50.geojson static/world.svg app/countries.py

The projection is Equal Earth (areas kept, so a big country does not look
more travelled than it is), Antarctica left out. Outlines are simplified to
about half a pixel at the map's own size; a country too small to see at
that size (Malta, Singapore...) also gets a dot, so a stay there still shows.
"""
import json
import math
import sys
from pathlib import Path

WIDTH = 1000.0
TOLERANCE = 0.6  # px, Douglas-Peucker
TINY = 7.0  # px: a country whose outline fits in this square also gets a dot

# Equal Earth (Šavrič, Patterson, Jenny 2018).
A1, A2, A3, A4 = 1.340264, -0.081106, 0.000893, 0.003796
M = math.sqrt(3) / 2


def equal_earth(lon: float, lat: float):
    lam, phi = math.radians(lon), math.radians(lat)
    theta = math.asin(M * math.sin(phi))
    t2 = theta * theta
    t6 = t2 * t2 * t2
    x = lam * math.cos(theta) / (M * (A1 + 3 * A2 * t2 + t6 * (7 * A3 + 9 * A4 * t2)))
    y = theta * (A1 + A2 * t2 + t6 * (A3 + A4 * t2))
    return x, y


X_MAX = equal_earth(180, 0)[0]
Y_MAX = equal_earth(0, 90)[1]
Y_MIN = equal_earth(0, -60)[1]  # Antarctica left out: the map stops at 60°S
SCALE = WIDTH / (2 * X_MAX)
HEIGHT = round((Y_MAX - Y_MIN) * SCALE, 1)


def project(lon: float, lat: float):
    x, y = equal_earth(lon, lat)
    return (x + X_MAX) * SCALE, (Y_MAX - y) * SCALE


def _perp(p, a, b):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    dx, dy = x2 - x1, y2 - y1
    if dx == dy == 0:
        return math.hypot(x - x1, y - y1)
    return abs(dy * x - dx * y + x2 * y1 - y2 * x1) / math.hypot(dx, dy)


def simplify(points, tol):
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        best, index = 0.0, None
        for i in range(first + 1, last):
            d = _perp(points[i], points[first], points[last])
            if d > best:
                best, index = d, i
        if index is not None and best > tol:
            keep[index] = True
            stack += [(first, index), (index, last)]
    return [p for p, k in zip(points, keep) if k]


def ring_path(ring):
    points = simplify([project(lon, max(lat, -60)) for lon, lat in ring], TOLERANCE)
    out, last = [], None
    for x, y in points:
        cell = (round(x, 1), round(y, 1))
        if cell != last:
            out.append(cell)
            last = cell
    if len(out) < 3:
        return None, out
    return "M" + "L".join(f"{x:g},{y:g}" for x, y in out) + "Z", out


def polygons(geometry):
    if geometry["type"] == "Polygon":
        return [geometry["coordinates"]]
    if geometry["type"] == "MultiPolygon":
        return geometry["coordinates"]
    return []


def country_code(props) -> str:
    # France and Norway are "-99" in ISO_A2 (overseas parts), right in ISO_A2_EH.
    for key in ("ISO_A2_EH", "ISO_A2"):
        code = props.get(key) or ""
        if len(code) == 2 and code.isalpha():
            return code.lower()
    return ""


def main(source: str, svg_out: str, names_out: str) -> None:
    features = json.loads(Path(source).read_text(encoding="utf-8"))["features"]
    paths, outlines, names = [], [], {}
    mains = {}  # code -> (area, box) of its largest polygon
    extents = {}  # code -> [min x, min y, max x, max y] over all its features
    for feature in sorted(features, key=lambda f: country_code(f["properties"]) or "zz"):
        props = feature["properties"]
        code = country_code(props)
        if code == "aq":
            continue
        if code:
            names.setdefault(code, (props.get("NAME_FR") or props["NAME"], props.get("NAME_EN") or props["NAME"]))
        parts, xs, ys = [], [], []
        for polygon in polygons(feature["geometry"]):
            for index, ring in enumerate(polygon):
                d, pts = ring_path(ring)
                xs += [p[0] for p in pts]
                ys += [p[1] for p in pts]
                if d:
                    parts.append(d)
                if code and index == 0 and len(pts) >= 3:
                    area = abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]))) / 2
                    if area > mains.get(code, (-1.0, None))[0]:
                        box = (min(p[0] for p in pts), min(p[1] for p in pts),
                               max(p[0] for p in pts), max(p[1] for p in pts))
                        mains[code] = (area, box)
        if not xs:
            continue
        if parts:
            outlines.append((code, "".join(parts)))
        if code:
            box = extents.setdefault(code, [math.inf, math.inf, -math.inf, -math.inf])
            box[:] = [min(box[0], min(xs)), min(box[1], min(ys)), max(box[2], max(xs)), max(box[3], max(ys))]
    # Each outline carries its country's main landmass (its largest polygon:
    # mainland France without Guiana, the US without Alaska and Hawaii) as
    # `data-main`, what the map's "your countries" zoom fits to.
    for code, d in outlines:
        if not code:
            paths.append(f'<path d="{d}"/>')
            continue
        main_box = mains.get(code, (0, extents[code]))[1]
        main = " ".join(f"{v:.1f}" for v in main_box)
        paths.append(f'<path data-cc="{code}" data-main="{main}" d="{d}"/>')
    # A country (all its features: Natural Earth gives Australia's islets the
    # code "AU" too) too small to see gets a dot at its middle.
    dots = [
        f'<circle class="tiny" data-cc="{code}" cx="{(x0 + x1) / 2:.1f}" cy="{(y0 + y1) / 2:.1f}" r="3"/>'
        for code, (x0, y0, x1, y1) in sorted(extents.items())
        if x1 - x0 < TINY and y1 - y0 < TINY
    ]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH:g} {HEIGHT:g}" class="world-map-svg">'
        "<!-- Made with Natural Earth (public domain). Built by scripts/build_world_map.py. -->"
        f'<g class="countries">{"".join(paths)}</g><g class="tiny-countries">{"".join(dots)}</g></svg>\n'
    )
    Path(svg_out).write_text(svg, encoding="utf-8")
    lines = [
        '"""Country names by ISO 3166-1 alpha-2 code (lowercase), in French and',
        "English, from Natural Earth (public domain). GENERATED by",
        'scripts/build_world_map.py with static/world.svg: edit that script, not this file."""',
        "from typing import Dict, Optional, Tuple",
        "",
        "NAMES: Dict[str, Tuple[str, str]] = {",
    ]
    lines += [f"    {code!r}: ({fr!r}, {en!r})," for code, (fr, en) in sorted(names.items())]
    lines += [
        "}",
        "",
        "",
        "def name(code: Optional[str], locale: str = \"fr\") -> Optional[str]:",
        '    """The country\'s name in `locale` ("fr" or "en"); None for a code it',
        '    does not know."""',
        "    entry = NAMES.get((code or \"\").strip().lower())",
        "    if entry is None:",
        "        return None",
        "    return entry[1] if locale == \"en\" else entry[0]",
        "",
    ]
    Path(names_out).write_text("\n".join(lines), encoding="utf-8")
    print(f"{len(paths)} outlines, {len(dots)} dots, {len(names)} names, {len(svg) // 1024} KiB")


if __name__ == "__main__":
    main(*sys.argv[1:4])
