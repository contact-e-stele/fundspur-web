#!/usr/bin/env python3
"""
FUNDSPUR LiDAR-Relief: DGM1 Hessen (HVBG, dl-de/zero-2.0) eines Kreises laden und daraus
ein schwarz-weißes Relief (Schräglicht aus mehreren Richtungen + Hangneigung) als
MBTiles-Paket für die App rechnen. Läuft in GitHub Actions, kein eigener Server.

Aufruf: relief.py "<Kreisname wie im Downloadcenter>" <maxzoom> <ausgabeordner>
"""
import glob
import html
import json
import math
import os
import re
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request
import zipfile

KREIS, MAXZOOM, OUT = sys.argv[1], int(sys.argv[2]), sys.argv[3]
MINZOOM = 12
BASE = "https://gds.hessen.de/INTERSHOP/web/WFS/HLBG-Geodaten-Site/de_DE/-/EUR/ViewDownloadcenter-Start?path="
os.makedirs(OUT, exist_ok=True)
WORK = os.path.abspath("work")
os.makedirs(WORK, exist_ok=True)


def run(*cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def slugify(s):
    s = s.replace("Kreisfreie Stadt ", "").replace("Landkreis ", "")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


SLUG = slugify(KREIS)

# 1) Download-Link aus dem Downloadcenter holen (Datumsordner wechselt)
page_url = BASE + urllib.parse.quote("3D-Daten/Digitales Geländemodell (DGM1)/" + KREIS)
page = urllib.request.urlopen(urllib.request.Request(page_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=120).read().decode("utf-8", "replace")
links = [html.unescape(h) for h in re.findall(r'href="([^"]+?\.zip)"', page, re.I)]
dgm = [l for l in links if "DGM1" in l and "PKT_" not in l] or links
if not dgm:
    print("Seite:", len(page), "Zeichen", flush=True)
    for m in re.finditer(r'(?i)(zip|dgm1|download)', page):
        print("  ..", re.sub(r"\s+", " ", page[max(0, m.start()-160):m.end()+160]), flush=True)
        if m.start() > 200000: break
    sys.exit("Kein DGM1-Download für " + KREIS + " gefunden")
u = urllib.parse.urlsplit(urllib.parse.urljoin(page_url, dgm[0]))
zip_url = urllib.parse.urlunsplit((u.scheme, u.netloc, urllib.parse.quote(urllib.parse.unquote(u.path), safe="/()"), "", ""))
print("DGM1:", zip_url, flush=True)
zpath = os.path.join(WORK, "dgm1.zip")
run("curl", "-fL", "--retry", "5", "--retry-delay", "10", "-A", "Mozilla/5.0", "-o", zpath, zip_url)

# 2) Entpacken (auch verschachtelte ZIPs)
def unzip_all(path, dest):
    with zipfile.ZipFile(path) as z:
        z.extractall(dest)
    for inner in glob.glob(os.path.join(dest, "**", "*.zip"), recursive=True):
        d = inner[:-4]
        os.makedirs(d, exist_ok=True)
        unzip_all(inner, d)
        os.remove(inner)

raw = os.path.join(WORK, "raw")
unzip_all(zpath, raw)
os.remove(zpath)
files = [f for f in glob.glob(os.path.join(raw, "**", "*"), recursive=True) if os.path.isfile(f)]
exts = {}
for f in files:
    exts[os.path.splitext(f)[1].lower()] = exts.get(os.path.splitext(f)[1].lower(), 0) + 1
print("Dateien im ZIP:", exts, flush=True)

tifs = [f for f in files if f.lower().endswith((".tif", ".tiff"))]
grids = [f for f in files if f.lower().endswith((".xyz", ".asc", ".txt"))]
if not tifs and grids:
    # ASCII-Raster in GeoTIFF wandeln (parallel)
    conv = os.path.join(WORK, "tif")
    os.makedirs(conv, exist_ok=True)
    listfile = os.path.join(WORK, "grids.txt")
    with open(listfile, "w") as fh:
        fh.write("\n".join(grids))
    run("bash", "-c", f"cat {listfile} | xargs -P 4 -I{{}} sh -c 'gdal_translate -q -of GTiff -a_srs EPSG:25832 \"{{}}\" \"{conv}/$(basename \"{{}}\").tif\" || echo FEHLER {{}}'")
    tifs = glob.glob(os.path.join(conv, "*.tif"))
if not tifs:
    sys.exit("Keine Rasterdateien gefunden")
print("Raster-Kacheln:", len(tifs), flush=True)

lst = os.path.join(WORK, "tifs.txt")
with open(lst, "w") as fh:
    fh.write("\n".join(tifs))
vrt = os.path.join(WORK, "dgm.vrt")
run("gdalbuildvrt", "-q", "-a_srs", "EPSG:25832", "-input_file_list", lst, vrt)

# 3) Relief rechnen: Schräglicht aus mehreren Richtungen, steile Stellen dunkler
co = ["-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES"]
hs = os.path.join(WORK, "hs.tif")
sl = os.path.join(WORK, "slope.tif")
rel = os.path.join(WORK, "relief.tif")
run("gdaldem", "hillshade", vrt, hs, "-multidirectional", "-z", "2.5", "-compute_edges", "-q", *co)
run("gdaldem", "slope", vrt, sl, "-compute_edges", "-q", *co)
calc = "gdal_calc.py" if subprocess.run(["which", "gdal_calc.py"], capture_output=True).returncode == 0 else "gdal_calc"
run(calc, "-A", hs, "-B", sl, "--outfile", rel, "--type", "Byte", "--NoDataValue", "0", "--quiet",
    "--calc", "numpy.clip(A*(1.0-numpy.clip(B,0,40)/80.0)*1.05,1,255)", "--co", "TILED=YES", "--co", "COMPRESS=DEFLATE", "--co", "BIGTIFF=YES")
os.remove(hs)
os.remove(sl)

# 4) In Web-Mercator auf die Pixelgröße der höchsten Zoomstufe bringen
res = 2 * math.pi * 6378137 / 256 / (2 ** MAXZOOM)
merc = os.path.join(WORK, "relief3857.tif")
run("gdalwarp", "-q", "-t_srs", "EPSG:3857", "-tr", str(res), str(res), "-r", "bilinear", "-dstnodata", "0", "-multi", "-wo", "NUM_THREADS=ALL_CPUS", *co, rel, merc)
os.remove(rel)

# 5) MBTiles (graue JPEG-Kacheln) + Übersichten bis Zoom 12
mb = os.path.join(OUT, f"{SLUG}.mbtiles")
if os.path.exists(mb):
    os.remove(mb)
run("gdal_translate", "-q", "-of", "MBTILES", "-co", "TILE_FORMAT=JPEG", "-co", "QUALITY=78", "-co", f"NAME=FUNDSPUR Relief {KREIS}",
    "-co", "ZOOM_LEVEL_STRATEGY=AUTO", merc, mb)
factors = [str(2 ** i) for i in range(1, MAXZOOM - MINZOOM + 1)]
run("gdaladdo", "-q", "-r", "average", mb, *factors)

# Vorschaubild zum Prüfen
run("gdal_translate", "-q", "-of", "JPEG", "-outsize", "1600", "0", merc, os.path.join(OUT, f"{SLUG}-vorschau.jpg"))
# Ausschnitt in voller Auflösung (Mitte, 1000 x 1000 px)
info = json.loads(subprocess.run(["gdalinfo", "-json", merc], capture_output=True, text=True, check=True).stdout)
w, h = info["size"]
run("gdal_translate", "-q", "-of", "JPEG", "-srcwin", str(w // 2 - 500), str(h // 2 - 500), "1000", "1000", merc, os.path.join(OUT, f"{SLUG}-detail.jpg"))

ext = info["wgs84Extent"]["coordinates"][0]
lons = [p[0] for p in ext]
lats = [p[1] for p in ext]
meta = {
    "id": SLUG,
    "name": KREIS.replace("Kreisfreie Stadt ", ""),
    "bounds": [round(min(lons), 5), round(min(lats), 5), round(max(lons), 5), round(max(lats), 5)],
    "minzoom": MINZOOM,
    "maxzoom": MAXZOOM,
    "bytes": os.path.getsize(mb),
    "source": "DGM1 Hessen, HVBG, dl-de/zero-2.0",
    "zip": zip_url,
}
with open(os.path.join(OUT, "meta.json"), "w") as fh:
    json.dump(meta, fh, ensure_ascii=False, indent=1)
print(json.dumps(meta, ensure_ascii=False), flush=True)
