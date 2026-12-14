#!/usr/bin/env python3
"""dvpkg - minimal CLI for the d.velop software repository.

Reads the same JSON indexes the d.velop software manager uses
(feeds.json, <feed>/packages.json, <feed>/products.json) and downloads
.ddp packages. No dependencies beyond the Python standard library.

Usage examples:
  dvpkg.py feeds
  dvpkg.py list -f annual_2026 [-g search]
  dvpkg.py info -f annual_2026 actions
  dvpkg.py download -f annual_2026 actions --deps -o ./out
  dvpkg.py mirror -f annual_2026 -o /srv/dvelop-feed      # full local feed
  dvpkg.py diff -f annual_2026 -o /srv/dvelop-feed         # what changed upstream
"""
import argparse, json, os, sys, urllib.parse, urllib.request, urllib.error

BASE = os.environ.get("DVPKG_BASE", "https://repository.d-velop.de")
UA = "dvpkg/0.2"
# Name of the Windows Credential Manager entry holding the proxy login.
# Create it once with:  cmdkey /generic:dvpkg-proxy /user:DOMAIN\name /pass
CRED_TARGET = os.environ.get("DVPKG_PROXY_CRED", "dvpkg-proxy")


def win_credential(target):
    """Return (user, password) of a generic Windows credential, or None.

    Reads the Windows Credential Manager (DPAPI-encrypted, per user) via
    CredReadW, so the password is never stored in a file or variable.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    pcred = ctypes.POINTER(CREDENTIAL)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(pcred)):  # 1 = CRED_TYPE_GENERIC
        return None
    try:
        c = pcred.contents
        pw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        return c.UserName or "", pw
    finally:
        advapi.CredFree(pcred)


def with_login(proxy_url, cred):
    """Insert user:password into a proxy URL that has no login yet."""
    if "://" not in proxy_url:
        proxy_url = "http://" + proxy_url
    u = urllib.parse.urlsplit(proxy_url)
    if u.username or not cred:
        return proxy_url
    user, pw = (urllib.parse.quote(x, safe="") for x in cred)
    return urllib.parse.urlunsplit((u.scheme, f"{user}:{pw}@{u.netloc}", u.path, u.query, u.fragment))


def build_opener(cred_reader=win_credential):
    """Opener using the system proxy (env vars or Windows settings) plus stored login."""
    proxies = urllib.request.getproxies()
    cred = cred_reader(CRED_TARGET) if proxies else None
    if cred:
        proxies = {k: (v if k == "no" else with_login(v, cred)) for k, v in proxies.items()}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies)), bool(cred)


_OPENER = None


def opener():
    global _OPENER
    if _OPENER is None:
        _OPENER = build_opener()
    return _OPENER[0]


def fetch(url, dest=None, extra_headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(extra_headers or {})})
    serial = os.environ.get("DV_SERIAL")  # the official loader sends this header
    if serial:
        req.add_header("x-dv-serial", serial)
    with opener().open(req, timeout=60) as r:
        if dest is None:
            return r.read()
        tmp = dest + ".part"
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        with open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
                done += len(chunk)
                if total and sys.stderr.isatty():
                    print(f"\r  {done*100//total:3d}% {done/1e6:8.1f} MB", end="", file=sys.stderr)
        if sys.stderr.isatty():
            print(file=sys.stderr)
        if total and done != total:
            raise IOError(f"size mismatch for {url}: {done} != {total}")
        os.replace(tmp, dest)


def jget(path):
    return json.loads(fetch(f"{BASE}/{path.lstrip('/')}"))


def feed_path(feed):
    """Accept 'annual_2026', 'ANNUAL2026' or 'current'."""
    if "/" in feed or feed.islower():
        return feed.strip("/")
    for f in jget("feeds.json"):
        if f["Id"].lower() == feed.lower():
            return f["Source"].rstrip("/").rsplit("/", 1)[-1]
    sys.exit(f"unknown feed {feed!r}")


def index(feed):
    return {p["id"]: p for p in jget(f"{feed}/packages.json")["Packages"]}


def resolve(pkgs, ids):
    """Package ids plus all transitive dependencies, dependencies first."""
    out, seen = [], set()
    def walk(i):
        if i in seen:
            return
        seen.add(i)
        if i not in pkgs:
            print(f"warning: dependency {i!r} not in feed", file=sys.stderr)
            return
        for d in pkgs[i].get("dependencies", []):
            walk(d["id"])
        out.append(i)
    for i in ids:
        walk(i)
    return out


def is_current(p, path):
    return os.path.exists(path) and os.path.getsize(path) == p.get("packagesize", -1)


def download(feed, p, outdir):
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, p["package"])
    if is_current(p, path):
        print(f"= {p['id']} {p['version']} (up to date)")
        return False
    print(f"v {p['id']} {p['version']} ({p.get('packagesize', 0)/1e6:.1f} MB)")
    fetch(f"{BASE}/{feed}/{p['package']}", path)
    return True


def cmd_feeds(a):
    for f in jget("feeds.json"):
        print(f"{f['Id']:<12} {f['Source']:<45} {f['Description']}")


def cmd_list(a):
    feed = feed_path(a.feed)
    for p in sorted(index(feed).values(), key=lambda p: p["id"]):
        if a.grep and a.grep.lower() not in (p["id"] + p.get("name", "")).lower():
            continue
        print(f"{p['id']:<32} {p['version']:<14} {p.get('packagesize', 0)/1e6:8.1f} MB  {p.get('name', '')}")


def cmd_info(a):
    pkgs = index(feed_path(a.feed))
    for i in a.ids:
        print(json.dumps(pkgs.get(i, {"error": f"{i} not found"}), indent=2, ensure_ascii=False))


def cmd_download(a):
    feed = feed_path(a.feed)
    pkgs = index(feed)
    ids = resolve(pkgs, a.ids) if a.deps else a.ids
    for i in ids:
        if i not in pkgs:
            print(f"! {i} not found", file=sys.stderr)
            continue
        download(feed, pkgs[i], a.out)


def cmd_mirror(a):
    """Mirror a whole feed (indexes, changelogs, EULA, packages) into a directory."""
    feed = feed_path(a.feed)
    os.makedirs(a.out, exist_ok=True)
    raw = fetch(f"{BASE}/{feed}/packages.json")
    pkgs = {p["id"]: p for p in json.loads(raw)["Packages"]}
    ids = resolve(pkgs, a.only) if a.only else sorted(pkgs)
    changed = 0
    for i in ids:
        p = pkgs[i]
        changed += download(feed, p, a.out)
        for key in ("changelog", "changelog-de"):
            if p.get(key):
                dst = os.path.join(a.out, p[key])
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    fetch(f"{BASE}/{feed}/{p[key]}", dst)
                except urllib.error.HTTPError:
                    pass
    for extra in ("products.json", "EULA.html", "EULA_en.html"):
        try:
            fetch(f"{BASE}/{feed}/{extra}", os.path.join(a.out, extra))
        except urllib.error.HTTPError:
            pass
    with open(os.path.join(a.out, "packages.json"), "wb") as f:  # write index last
        f.write(raw)
    print(f"{changed} package(s) updated in {a.out}")


def cmd_diff(a):
    """Compare upstream feed against a local mirror's packages.json."""
    feed = feed_path(a.feed)
    up = index(feed)
    local_idx = os.path.join(a.out, "packages.json")
    loc = {}
    if os.path.exists(local_idx):
        loc = {p["id"]: p for p in json.load(open(local_idx))["Packages"]}
    for i in sorted(set(up) | set(loc)):
        u, l = up.get(i), loc.get(i)
        if not l:
            print(f"+ {i:<32} {u['version']}")
        elif not u:
            print(f"- {i:<32} {l['version']}")
        elif u["version"] != l["version"]:
            print(f"~ {i:<32} {l['version']} -> {u['version']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("feeds").set_defaults(fn=cmd_feeds)
    s = sp.add_parser("list"); s.add_argument("-f", "--feed", default="current"); s.add_argument("-g", "--grep"); s.set_defaults(fn=cmd_list)
    s = sp.add_parser("info"); s.add_argument("-f", "--feed", default="current"); s.add_argument("ids", nargs="+"); s.set_defaults(fn=cmd_info)
    s = sp.add_parser("download"); s.add_argument("-f", "--feed", default="current"); s.add_argument("ids", nargs="+")
    s.add_argument("--deps", action="store_true", help="include transitive dependencies"); s.add_argument("-o", "--out", default="."); s.set_defaults(fn=cmd_download)
    s = sp.add_parser("mirror"); s.add_argument("-f", "--feed", default="current"); s.add_argument("-o", "--out", required=True)
    s.add_argument("--only", nargs="*", help="mirror only these ids (+deps)"); s.set_defaults(fn=cmd_mirror)
    s = sp.add_parser("diff"); s.add_argument("-f", "--feed", default="current"); s.add_argument("-o", "--out", required=True); s.set_defaults(fn=cmd_diff)
    a = ap.parse_args()
    try:
        a.fn(a)
    except urllib.error.HTTPError as e:
        if e.code == 407:
            sys.exit(PROXY_HINT)
        sys.exit(f"HTTP {e.code} for {e.url}")
    except urllib.error.URLError as e:
        if "407" in str(e.reason):
            sys.exit(PROXY_HINT)
        sys.exit(f"connection failed: {e.reason}")


PROXY_HINT = (
    "Der Proxy verlangt eine Anmeldung (HTTP 407).\n"
    "Einmalig im Windows-Anmeldespeicher hinterlegen (Passwort wird verdeckt abgefragt):\n"
    f"  cmdkey /generic:{CRED_TARGET} /user:DOMAIN\\benutzername /pass\n"
    "Danach den Befehl erneut ausfuehren. Pruefen mit: cmdkey /list:" + CRED_TARGET)


if __name__ == "__main__":
    main()
