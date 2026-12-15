#!/usr/bin/env python3
"""dvpkg - minimal CLI for the d.velop software repository.

Reads the same JSON indexes the d.velop software manager uses
(feeds.json, <feed>/packages.json, <feed>/products.json) and downloads
.ddp packages. No dependencies beyond the Python standard library.

Usage examples:
  dvpkg.py feeds
  dvpkg.py netcheck                                         # proxy/connection diagnostics
  dvpkg.py list -f annual_2026 [-g search]
  dvpkg.py info -f annual_2026 actions
  dvpkg.py download -f annual_2026 actions --deps -o ./out
  dvpkg.py mirror -f annual_2026 -o /srv/dvelop-feed      # full local feed
  dvpkg.py diff -f annual_2026 -o /srv/dvelop-feed         # what changed upstream
"""
import argparse, json, os, sys, urllib.parse, urllib.request, urllib.error

BASE = os.environ.get("DVPKG_BASE", "https://repository.d-velop.de")
UA = "dvpkg/0.4"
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


# --------------------------------------------------------------------------
# Windows: WinHTTP backend (same API the official d.velop loader uses).
# Finds the proxy like the browser does (system settings, WPAD, PAC script)
# and logs on to the proxy with the Windows account (Negotiate/NTLM). A proxy
# that only accepts Basic logon uses the Credential Manager entry instead.
# --------------------------------------------------------------------------

WINHTTP_ERRORS = {
    12002: "Zeitüberschreitung",
    12007: "Servername konnte nicht aufgelöst werden",
    12029: "Verbindung zum Server oder Proxy fehlgeschlagen",
    12030: "Verbindung wurde abgebrochen",
    12175: "TLS/Zertifikatsfehler",
    12180: "Automatische Proxy-Erkennung fehlgeschlagen",
    12166: "Fehler im Proxy-Konfigurationsskript (PAC)",
    12167: "Proxy-Konfigurationsskript (PAC) nicht ladbar",
}


def use_winhttp():
    if os.name != "nt":
        return False
    choice = os.environ.get("DVPKG_BACKEND", "").lower()
    if choice:
        return choice == "winhttp"
    # an explicitly set proxy variable wins over automatic detection
    return not (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"))


class _WinHttp:
    """Minimal synchronous WinHTTP binding via ctypes."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.c, self.w = ctypes, w
        dll = ctypes.WinDLL("winhttp", use_last_error=True)
        H, BOOL, DWORD, LPCWSTR, PV = w.HANDLE, w.BOOL, w.DWORD, w.LPCWSTR, ctypes.c_void_p
        P = ctypes.POINTER

        def fn(name, res, *args):
            f = getattr(dll, name)
            f.restype, f.argtypes = res, list(args)
            return f

        self.Open = fn("WinHttpOpen", H, LPCWSTR, DWORD, LPCWSTR, LPCWSTR, DWORD)
        self.Connect = fn("WinHttpConnect", H, H, LPCWSTR, w.WORD, DWORD)
        self.OpenRequest = fn("WinHttpOpenRequest", H, H, LPCWSTR, LPCWSTR, LPCWSTR, LPCWSTR, PV, DWORD)
        self.SetOption = fn("WinHttpSetOption", BOOL, H, DWORD, PV, DWORD)
        self.SetTimeouts = fn("WinHttpSetTimeouts", BOOL, H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)
        self.AddHeaders = fn("WinHttpAddRequestHeaders", BOOL, H, LPCWSTR, DWORD, DWORD)
        self.Send = fn("WinHttpSendRequest", BOOL, H, LPCWSTR, DWORD, PV, DWORD, DWORD, ctypes.c_size_t)
        self.Receive = fn("WinHttpReceiveResponse", BOOL, H, PV)
        self.QueryHeaders = fn("WinHttpQueryHeaders", BOOL, H, DWORD, LPCWSTR, PV, P(DWORD), P(DWORD))
        self.QueryAuth = fn("WinHttpQueryAuthSchemes", BOOL, H, P(DWORD), P(DWORD), P(DWORD))
        self.SetCreds = fn("WinHttpSetCredentials", BOOL, H, DWORD, DWORD, LPCWSTR, LPCWSTR, PV)
        self.Read = fn("WinHttpReadData", BOOL, H, PV, DWORD, P(DWORD))
        self.Close = fn("WinHttpCloseHandle", BOOL, H)
        self.session = self.Open(UA, 4, None, None, 0)  # 4 = WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY (Win 8.1+)
        if not self.session:
            self.session = self.Open(UA, 0, None, None, 0)  # 0 = DEFAULT_PROXY (older Windows)
        if not self.session:
            self.fail("WinHttpOpen")
        self.SetTimeouts(self.session, 30000, 30000, 60000, 120000)

    def fail(self, what, url=""):
        code = self.c.get_last_error()
        text = WINHTTP_ERRORS.get(code, "")
        raise urllib.error.URLError(f"{what} fehlgeschlagen: WinHTTP-Fehler {code}"
                                    + (f" ({text})" if text else "") + (f" bei {url}" if url else ""))

    def status(self, h):
        v = self.w.DWORD(0)
        n = self.w.DWORD(4)
        # 19 = WINHTTP_QUERY_STATUS_CODE, 0x20000000 = WINHTTP_QUERY_FLAG_NUMBER
        if not self.QueryHeaders(h, 19 | 0x20000000, None, self.c.byref(v), self.c.byref(n), None):
            self.fail("Statuscode lesen")
        return v.value

    def header(self, h, level):
        n = self.w.DWORD(0)
        self.QueryHeaders(h, level, None, None, self.c.byref(n), None)  # get size
        if not n.value:
            return ""
        buf = self.c.create_unicode_buffer(n.value // 2 + 1)
        if not self.QueryHeaders(h, level, None, buf, self.c.byref(n), None):
            return ""
        return buf.value

    def open(self, url, headers):
        u = urllib.parse.urlsplit(url)
        secure = u.scheme == "https"
        port = u.port or (443 if secure else 80)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        conn = self.Connect(self.session, u.hostname, port, 0)
        if not conn:
            self.fail("Verbindung", url)
        req = self.OpenRequest(conn, "GET", path, None, None, None, 0x00800000 if secure else 0)  # FLAG_SECURE
        if not req:
            self.Close(conn)
            self.fail("Anfrage", url)
        try:
            low = self.w.DWORD(2)  # WINHTTP_AUTOLOGON_SECURITY_LEVEL_LOW: Windows logon for any proxy/server
            self.SetOption(req, 77, self.c.byref(low), 4)  # 77 = WINHTTP_OPTION_AUTOLOGON_POLICY
            hdrs = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            if hdrs:
                self.AddHeaders(req, hdrs, 0xFFFFFFFF, 0x20000000)  # ADDREQ_FLAG_ADD
            stage = 0  # 0: nothing tried, 1: Windows logon tried, 2: stored logon tried
            for _ in range(4):
                if not self.Send(req, None, 0, None, 0, 0, 0):
                    self.fail("Senden", url)
                if not self.Receive(req, None):
                    self.fail("Empfangen", url)
                code = self.status(req)
                if code != 407:
                    break
                sup, first, target = self.w.DWORD(), self.w.DWORD(), self.w.DWORD()
                if not self.QueryAuth(req, self.c.byref(sup), self.c.byref(first), self.c.byref(target)):
                    break
                # schemes: 0x10 Negotiate, 0x2 NTLM, 0x1 Basic, 0x8 Digest; target 1 = proxy
                if stage == 0 and sup.value & (0x10 | 0x2):  # Windows logon, no password needed
                    stage = 1
                    ok = self.SetCreds(req, 1, 0x10 if sup.value & 0x10 else 0x2, None, None, None)
                elif stage < 2 and (cred := win_credential(CRED_TARGET)):  # Credential Manager entry
                    stage = 2
                    scheme = next((s for s in (0x10, 0x2, 0x1, 0x8) if sup.value & s), first.value)
                    ok = self.SetCreds(req, 1, scheme, cred[0], cred[1], None)
                else:
                    break
                if not ok:
                    break
            if code >= 400:
                raise urllib.error.HTTPError(url, code, self.header(req, 20), None, None)  # 20 = STATUS_TEXT
            length = self.header(req, 5)  # 5 = CONTENT_LENGTH
            return _WinHttpResponse(self, conn, req, int(length) if length.isdigit() else 0)
        except BaseException:
            self.Close(req)
            self.Close(conn)
            raise

    def proxy_info(self, url):
        """Describe how Windows would reach url (for 'dvpkg netcheck')."""
        c, w = self.c, self.w

        class IECFG(c.Structure):
            _fields_ = [("fAutoDetect", w.BOOL), ("lpszAutoConfigUrl", w.LPWSTR),
                        ("lpszProxy", w.LPWSTR), ("lpszProxyBypass", w.LPWSTR)]

        class AUTOOPT(c.Structure):
            _fields_ = [("dwFlags", w.DWORD), ("dwAutoDetectFlags", w.DWORD),
                        ("lpszAutoConfigUrl", w.LPCWSTR), ("lpvReserved", c.c_void_p),
                        ("dwReserved", w.DWORD), ("fAutoLogonIfChallenged", w.BOOL)]

        class PINFO(c.Structure):
            _fields_ = [("dwAccessType", w.DWORD), ("lpszProxy", w.LPWSTR), ("lpszProxyBypass", w.LPWSTR)]

        dll = c.WinDLL("winhttp", use_last_error=True)
        dll.WinHttpGetIEProxyConfigForCurrentUser.argtypes = [c.POINTER(IECFG)]
        dll.WinHttpGetIEProxyConfigForCurrentUser.restype = w.BOOL
        dll.WinHttpGetProxyForUrl.argtypes = [w.HANDLE, w.LPCWSTR, c.POINTER(AUTOOPT), c.POINTER(PINFO)]
        dll.WinHttpGetProxyForUrl.restype = w.BOOL
        lookup = self.Open(UA, 1, None, None, 0)  # separate session (1 = NO_PROXY) just for the lookup
        lines = []
        cfg = IECFG()
        if dll.WinHttpGetIEProxyConfigForCurrentUser(c.byref(cfg)):
            lines.append(f"Automatisch erkennen (WPAD): {'ja' if cfg.fAutoDetect else 'nein'}")
            lines.append(f"Konfigurationsskript (PAC):  {cfg.lpszAutoConfigUrl or '-'}")
            lines.append(f"Fester Proxy:                {cfg.lpszProxy or '-'}")
        opt = AUTOOPT()
        if cfg.lpszAutoConfigUrl:
            opt.dwFlags, opt.lpszAutoConfigUrl = 0x2, cfg.lpszAutoConfigUrl  # AUTO_CONFIG_URL
        else:
            opt.dwFlags, opt.dwAutoDetectFlags = 0x1, 0x1 | 0x2  # AUTO_DETECT via DHCP + DNS
        opt.fAutoLogonIfChallenged = True
        pi = PINFO()
        if (cfg.lpszAutoConfigUrl or cfg.fAutoDetect) and lookup and dll.WinHttpGetProxyForUrl(lookup, url, c.byref(opt), c.byref(pi)):
            lines.append(f"Proxy fuer {url}: {pi.lpszProxy or 'direkt'}")
        elif cfg.lpszAutoConfigUrl or cfg.fAutoDetect:
            code = c.get_last_error()
            lines.append(f"Proxy-Ermittlung fehlgeschlagen: WinHTTP-Fehler {code} {WINHTTP_ERRORS.get(code, '')}")
        if lookup:
            self.Close(lookup)
        return "\n".join(lines)


class _WinHttpResponse:
    def __init__(self, api, conn, req, length):
        self.api, self.conn, self.req, self.length = api, conn, req, length

    def read(self, size=-1):
        c, out = self.api.c, []
        want = size if size and size > 0 else None
        got = 0
        buf = c.create_string_buffer(1 << 16)
        n = self.api.w.DWORD(0)
        while want is None or got < want:
            ask = min(len(buf), want - got) if want else len(buf)
            if not self.api.Read(self.req, buf, ask, c.byref(n)):
                self.api.fail("Lesen")
            if not n.value:
                break
            out.append(buf.raw[:n.value])
            got += n.value
        return b"".join(out)

    def close(self):
        self.api.Close(self.req)
        self.api.Close(self.conn)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _UrllibResponse:
    def __init__(self, r):
        self.r = r
        self.length = int(r.headers.get("Content-Length") or 0)

    def read(self, size=-1):
        return self.r.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.r.close()


_WINHTTP = None


def http_open(url, headers):
    global _WINHTTP
    if use_winhttp():
        if _WINHTTP is None:
            _WINHTTP = _WinHttp()
        return _WINHTTP.open(url, headers)
    req = urllib.request.Request(url, headers=headers)
    return _UrllibResponse(opener().open(req, timeout=60))


def fetch(url, dest=None, extra_headers=None):
    headers = {"User-Agent": UA, **(extra_headers or {})}
    serial = os.environ.get("DV_SERIAL")  # the official loader sends this header
    if serial:
        headers["x-dv-serial"] = serial
    with http_open(url, headers) as r:
        if dest is None:
            return r.read()
        tmp = dest + ".part"
        total = r.length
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


def cmd_netcheck(a):
    global _WINHTTP
    print(f"Python {sys.version.split()[0]} auf {sys.platform}")
    if use_winhttp():
        if _WINHTTP is None:
            _WINHTTP = _WinHttp()
        print("Netzwerk: WinHTTP (Proxy wie im Browser, Windows-Anmeldung am Proxy)")
        print(_WINHTTP.proxy_info(f"{BASE}/feeds.json"))
    else:
        print("Netzwerk: Python urllib, Proxy:", urllib.request.getproxies().get("https") or "direkt")
    stored = win_credential(CRED_TARGET)
    print(f"Gespeicherte Proxy-Anmeldung '{CRED_TARGET}':", f"ja ({stored[0]})" if stored else "nein")
    print("Teste Abruf von feeds.json ...")
    n = len(jget("feeds.json"))
    print(f"OK, {n} Kanaele gefunden.")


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
    sp.add_parser("netcheck", help="show proxy detection and test the connection").set_defaults(fn=cmd_netcheck)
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
        sys.exit(f"Verbindung fehlgeschlagen: {e.reason}\nDiagnose: dvpkg netcheck")


PROXY_HINT = (
    "Der Proxy verlangt eine Anmeldung (HTTP 407).\n"
    "Einmalig im Windows-Anmeldespeicher hinterlegen (Passwort wird verdeckt abgefragt):\n"
    f"  cmdkey /generic:{CRED_TARGET} /user:DOMAIN\\benutzername /pass\n"
    "Danach den Befehl erneut ausfuehren. Pruefen mit: cmdkey /list:" + CRED_TARGET)


if __name__ == "__main__":
    main()
