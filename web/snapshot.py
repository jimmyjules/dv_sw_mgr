#!/usr/bin/env python3
"""Build web/snapshot.json from the live d.velop repository (only the fields the page uses)."""
import json, os, datetime, urllib.request

BASE = "https://repository.d-velop.de"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshot.json")


def get(path):
    req = urllib.request.Request(f"{BASE}/{path}", headers={"User-Agent": "dvpkg/0.1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


PK_KEYS = ("id", "version", "name", "package", "packagesize", "installsize",
           "description", "description-de", "changelog", "changelog-de", "cluster", "dependencies")

feeds = get("feeds.json")
snap = {"taken": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), "feeds": [], "data": {}}
for f in feeds:
    path = f["Source"].rstrip("/").rsplit("/", 1)[-1]
    snap["feeds"].append({"Id": f["Id"], "Name": f["Name"], "Source": f["Source"], "Description": f["Description"]})
    pk = get(f"{path}/packages.json")["Packages"]
    try:
        pr = get(f"{path}/products.json")
    except Exception:
        pr = []
    snap["data"][f["Id"]] = {
        "packages": [{k: p[k] for k in PK_KEYS if k in p} for p in pk],
        "products": [{"Id": p["Id"], "Name": p["Name"], "Description": p.get("Description", ""),
                      "Packages": [{"Id": x["Id"]} for x in p.get("Packages", [])]} for p in pr],
    }

with open(OUT, "w") as fh:
    json.dump(snap, fh, ensure_ascii=False, separators=(",", ":"))
print(f"wrote {OUT} ({os.path.getsize(OUT)//1024} KB)")
