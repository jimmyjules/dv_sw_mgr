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
import argparse, json, os, shutil, sys, urllib.parse, urllib.request, urllib.error

BASE = os.environ.get("DVPKG_BASE", "https://repository.d-velop.de")
UA = "dvpkg/0.5"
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


# --------------------------------------------------------------------------
# Installed packages on a d.velop server
# The software manager keeps its base path in HKLM\SOFTWARE\d.velop\dpi
# (32-bit view: WOW6432Node), a local package index packages.json there,
# and a .dpi\package.dc in every installed package folder.
# --------------------------------------------------------------------------

def registry_paths():
    """Existing directories named in the d.velop dpi registry key (Windows only)."""
    if os.name != "nt":
        return []
    import winreg
    found = []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub in (r"SOFTWARE\d.velop\dpi", r"SOFTWARE\WOW6432Node\d.velop\dpi"):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    k = winreg.OpenKey(hive, sub, 0, winreg.KEY_READ | view)
                except OSError:
                    continue
                with k:
                    i = 0
                    while True:
                        try:
                            name, val, typ = winreg.EnumValue(k, i)
                        except OSError:
                            break
                        i += 1
                        if isinstance(val, str) and os.path.isdir(val) and val not in found:
                            found.append(val)
    return found


def _ver_key(v):
    return [int(x) if x.isdigit() else x for x in str(v).replace("-", ".").split(".")]


def _read_json(path):
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            with open(path, encoding=enc) as f:
                return json.load(f)
        except (ValueError, UnicodeError):
            continue
        except OSError:
            return None
    return None


def _entries(data):
    """Yield (id, version) from a packages.json / package.dc structure."""
    if isinstance(data, dict):
        pk = data.get("Packages") or data.get("packages")
        if isinstance(pk, list):
            data = pk
        else:
            pid = data.get("id") or data.get("Id") or data.get("ID")
            if pid:
                yield str(pid), str(data.get("version") or data.get("Version") or "")
            return
    if isinstance(data, list):
        for e in data:
            if isinstance(e, dict) and (e.get("id") or e.get("Id")):
                yield str(e.get("id") or e.get("Id")), str(e.get("version") or e.get("Version") or "")


def find_installed(paths, verbose=False):
    """Return ({id: version}, report lines) for d.velop installations under paths."""
    found, notes = {}, []
    for base in paths:
        idx = os.path.join(base, "packages.json")
        if os.path.isfile(idx):
            n = 0
            for pid, ver in _entries(_read_json(idx)):
                found.setdefault(pid, ver)
                n += 1
            notes.append(f"{idx}: {n} Paket(e)")
        # every installed package folder has .dpi\package.dc (search 3 levels deep)
        base_depth = base.rstrip("\\/").count(os.sep)
        for root, dirs, files in os.walk(base):
            if root.count(os.sep) - base_depth >= 3:
                dirs[:] = []
            if ".dpi" in dirs:
                dc = os.path.join(root, ".dpi", "package.dc")
                if os.path.isfile(dc):
                    ents = list(_entries(_read_json(dc)))
                    pid, ver = ents[0] if ents else (os.path.basename(root), "")
                    if pid not in found or (ver and not found[pid]):
                        found[pid] = ver
                    if verbose:
                        notes.append(f"{dc}: {pid} {ver or '(Version unbekannt)'}")
            dirs[:] = [d for d in dirs if d not in (".dpi", ".backup", ".trash", "node_modules")]
    return found, notes


def installed_ids(a, pkgs):
    """Installed package ids that exist in the feed, case-insensitive."""
    paths = a.path or registry_paths()
    if not paths:
        sys.exit("Keine d.velop-Installation gefunden. Pfad angeben, z. B.: --path D:\\d3  "
                 "oder vom Arbeitsplatz aus: --path \\\\server\\d$\\d3")
    found, notes = find_installed(paths, getattr(a, "verbose", False))
    lower = {k.lower(): k for k in pkgs}
    by_file = {os.path.splitext(p["package"])[0].lower(): k for k, p in pkgs.items()}
    ids, unknown = {}, []
    for pid, ver in found.items():
        k = lower.get(pid.lower()) or by_file.get(pid.lower())
        if k:
            ids[k] = ver
        else:
            unknown.append(pid)
    return ids, unknown, paths, notes


def cmd_installed(a):
    feed = feed_path(a.feed)
    pkgs = index(feed)
    ids, unknown, paths, notes = installed_ids(a, pkgs)
    print("Gesucht in: " + ", ".join(paths))
    for n in notes:
        print("  " + n)
    if not ids:
        sys.exit("Keine installierten Pakete erkannt. Mit --verbose sieht man, was gefunden wurde.")
    print(f"\n{'Paket':<28} {'installiert':<18} {feed:<18} Status")
    upd = 0
    for k in sorted(ids, key=str.lower):
        have, avail = ids[k], pkgs[k]["version"]
        if not have:
            st = "?"
        elif _ver_key(avail) > _ver_key(have):
            st, upd = "Update verfügbar", upd + 1
        else:
            st = "aktuell"
        print(f"{k:<28} {have or '-':<18} {avail:<18} {st}")
    if unknown:
        print(f"\nNicht im Kanal {feed}: " + ", ".join(sorted(unknown)))
    total = sum(pkgs[k].get("packagesize", 0) for k in resolve(pkgs, list(ids)))
    print(f"\n{len(ids)} installiert, {upd} mit Update. Download inkl. Abhängigkeiten: {total/1e9:.1f} GB")
    print(f"Laden:  dvpkg mirror -f {feed} -o ORDNER --installed" + (f" --path {paths[0]}" if a.path else ""))


def selected_ids(a, pkgs):
    """ids from --only / positional ids, plus --installed."""
    ids = list(getattr(a, "only", None) or getattr(a, "ids", None) or [])
    if getattr(a, "installed", False):
        inst, unknown, paths, _ = installed_ids(a, pkgs)
        print(f"Installiert erkannt ({', '.join(paths)}): {len(inst)} Paket(e)")
        ids += [i for i in inst if i not in ids]
    return ids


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
    roots = selected_ids(a, pkgs)
    if not roots:
        sys.exit("Keine Pakete angegeben (Paket-IDs oder --installed).")
    ids = resolve(pkgs, roots) if a.deps else roots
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
    roots = selected_ids(a, pkgs)
    ids = resolve(pkgs, roots) if roots else sorted(pkgs)
    todo = [i for i in ids if not is_current(pkgs[i], os.path.join(a.out, pkgs[i]["package"]))]
    need = sum(pkgs[i].get("packagesize", 0) for i in todo)
    total = sum(pkgs[i].get("packagesize", 0) for i in ids)
    print(f"{feed}: {len(ids)} Pakete ({total/1e9:.1f} GB), davon zu laden: {len(todo)} ({need/1e9:.1f} GB)")
    free = shutil.disk_usage(a.out).free
    if need > free:
        sys.exit(f"Nicht genug Platz in {a.out}: frei {free/1e9:.1f} GB, benötigt {need/1e9:.1f} GB")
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
    print(f"Fertig: {changed} Paket(e) neu geladen, Spiegel in {a.out}")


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


HELP = r"""
dvpkg - Pakete aus dem d.velop-Repository laden, ohne d.velop Software Manager

BEFEHLE
  feeds       Release-Kanäle anzeigen (annual_2026, annual_2025, current)
  list        Pakete eines Kanals auflisten, mit -g durchsuchen
  info        Details zu Paketen: Beschreibung, Abhängigkeiten, Changelog
  download    Einzelne Pakete laden, mit --deps inklusive Abhängigkeiten
  mirror      Kompletten Kanal (oder Auswahl) als Offline-Paket spiegeln
  installed   Installierte Pakete dieses d.velop-Servers ermitteln und vergleichen
  diff        Zeigen, was upstream neu ist gegenüber einem lokalen Spiegel
  netcheck    Proxy-Erkennung anzeigen und Verbindung testen
  help        Diese Hilfe; "dvpkg help BEFEHL" zeigt Details zu einem Befehl

HÄUFIGE AUFGABEN
  Paket suchen:
    dvpkg list -f annual_2026 -g invoice
  Paket mit allen Abhängigkeiten laden:
    dvpkg download -f annual_2026 einvoiceconverter --deps -o C:\ddp
  Komplettes Offline-Paket eines Kanals (ca. 13 GB):
    dvpkg mirror -f annual_2026 -o D:\dvelop\annual_2026
  Nur das spiegeln, was auf dem d.velop-Server installiert ist:
    dvpkg installed -f annual_2026
    dvpkg mirror -f annual_2026 -o D:\dvelop\annual_2026 --installed
  Nur ausgewählte Pakete spiegeln:
    dvpkg mirror -f annual_2026 -o D:\dvelop\annual_2026 --only einvoiceconverter identityprovider
  Prüfen, was es Neues gibt, dann Spiegel aktualisieren:
    dvpkg diff   -f annual_2026 -o D:\dvelop\annual_2026
    dvpkg mirror -f annual_2026 -o D:\dvelop\annual_2026

KANAL (-f)
  annual_2026, annual_2025, current (Standard) - oder die IDs aus "dvpkg feeds".

HINWEISE
  * Vorhandene Dateien mit passender Größe werden übersprungen. Abgebrochene
    Downloads einfach neu starten, es geht beim fehlenden Paket weiter.
  * Installiert wird weiterhin mit dem offiziellen d.velop-Setup.
  * Unter Windows wird der Proxy wie im Browser gefunden (WinHTTP). Verlangt
    der Proxy Benutzer/Passwort:  cmdkey /generic:dvpkg-proxy /user:DOMAIN\name /pass

UMGEBUNGSVARIABLEN
  DV_SERIAL          Seriennummer, wird wie beim Original-Loader mitgeschickt
  HTTPS_PROXY        Proxy fest vorgeben (dann ohne automatische Erkennung)
  DVPKG_BACKEND      winhttp oder urllib erzwingen
  DVPKG_PROXY_CRED   Name des Eintrags in der Anmeldeinformationsverwaltung
  DVPKG_BASE         Anderes Repository (Standard: https://repository.d-velop.de)

Doku: README.md im Projekt bzw. im Release-Zip.
"""

CMD_HELP = {
    "feeds": ("Release-Kanäle anzeigen", "  dvpkg feeds"),
    "netcheck": ("Proxy-Erkennung anzeigen und Verbindung zum Repository testen", "  dvpkg netcheck"),
    "list": ("Pakete eines Kanals auflisten: ID, Version, Größe, Name.\n"
             "Mit -g wird in ID und Name gesucht (Groß-/Kleinschreibung egal).",
             "  dvpkg list -f annual_2026\n  dvpkg list -f annual_2026 -g invoice\n  dvpkg list -f annual_2026 | more"),
    "info": ("Alle Angaben zu einem oder mehreren Paketen aus dem Paketindex.",
             "  dvpkg info -f annual_2026 einvoiceconverter"),
    "download": ("Einzelne Pakete (.ddp) laden. Mit --deps werden alle Abhängigkeiten\n"
                 "rekursiv ergänzt. Vorhandene Dateien mit passender Größe werden übersprungen.",
                 "  dvpkg download -f annual_2026 einvoiceconverter --deps -o C:\\ddp\n"
                 "  dvpkg download -f annual_2026 java17 procmgr -o C:\\ddp"),
    "mirror": ("Offline-Paket: spiegelt einen Kanal mit derselben Struktur wie auf dem\n"
               "Server (Pakete, packages.json, products.json, Changelogs, EULA).\n"
               "Ohne --only der komplette Kanal (annual_2026: 124 Pakete, ca. 13 GB).\n"
               "Zeigt vorher, was noch zu laden ist, und prüft den freien Speicherplatz.\n"
               "Erneut ausführen aktualisiert den Spiegel; nur Neues wird geladen.",
               "  dvpkg mirror -f annual_2026 -o D:\\dvelop\\annual_2026\n"
               "  dvpkg mirror -f annual_2026 -o D:\\dvelop\\annual_2026 --only einvoiceconverter\n"
               "  dvpkg mirror -f annual_2026 -o D:\\dvelop\\annual_2026 --installed"),
    "installed": ("Ermittelt die auf diesem d.velop-Server installierten Pakete und\n"
                  "vergleicht sie mit dem Kanal. Den Installationsordner liest dvpkg aus der\n"
                  "Registry (HKLM\\SOFTWARE\\d.velop\\dpi). Vom Arbeitsplatz aus den Ordner\n"
                  "per --path angeben, z. B. als Freigabe \\\\server\\d$\\d3.",
                  "  dvpkg installed -f annual_2026\n"
                  "  dvpkg installed -f annual_2026 --path \\\\dvserver\\d$\\d3\n"
                  "  dvpkg mirror -f annual_2026 -o D:\\dvelop\\annual_2026 --installed"),
    "diff": ("Vergleicht den Kanal mit der packages.json eines lokalen Spiegels:\n"
             "  + neu   - entfallen   ~ andere Version",
             "  dvpkg diff -f annual_2026 -o D:\\dvelop\\annual_2026"),
}


_DE = {"usage: ": "Aufruf: ", "options": "Optionen", "positional arguments": "Argumente",
       "show this help message and exit": "diese Hilfe anzeigen",
       "the following arguments are required: %s": "fehlende Angabe: %s",
       "invalid choice: %(value)r (choose from %(choices)s)": "unbekannter Befehl %(value)r (möglich: %(choices)s)",
       "%(prog)s: error: %(message)s\n": "%(prog)s: Fehler: %(message)s\nHilfe: dvpkg help\n"}


def main():
    argparse._ = lambda t: _DE.get(t, t)  # German argparse texts
    argv = sys.argv[1:]
    if not argv or argv[0] in ("/?", "-?", "-h", "--help", "help") and len(argv) == 1:
        print(HELP.strip())
        return
    if argv[0] == "help":
        argv = [argv[1], "-h"]
    argv = ["-h" if x == "/?" else x for x in argv]

    ap = argparse.ArgumentParser(prog="dvpkg", add_help=False)
    sp = ap.add_subparsers(dest="cmd", required=True, metavar="BEFEHL")

    def cmd(name, fn):
        desc, ex = CMD_HELP[name]
        s = sp.add_parser(name, description=desc, epilog="Beispiele:\n" + ex,
                          formatter_class=argparse.RawDescriptionHelpFormatter)
        s.set_defaults(fn=fn)
        return s

    def feed(s):
        s.add_argument("-f", "--feed", default="current", metavar="KANAL",
                       help="annual_2026, annual_2025 oder current (Standard: current)")

    cmd("feeds", cmd_feeds)
    cmd("netcheck", cmd_netcheck)
    s = cmd("list", cmd_list); feed(s)
    s.add_argument("-g", "--grep", metavar="TEXT", help="nur Pakete, deren ID oder Name TEXT enthält")
    s = cmd("info", cmd_info); feed(s)
    s.add_argument("ids", nargs="+", metavar="PAKET", help="Paket-ID(s), siehe 'list'")
    def inst(s):
        s.add_argument("--installed", action="store_true",
                       help="installierte Pakete dieses Servers verwenden (siehe 'installed')")
        s.add_argument("--path", action="append", metavar="ORDNER",
                       help="d.velop-Installationsordner, falls nicht aus der Registry ermittelbar (mehrfach möglich)")

    s = cmd("installed", cmd_installed); feed(s)
    s.add_argument("--path", action="append", metavar="ORDNER",
                   help="d.velop-Installationsordner (Standard: aus der Registry dieses Servers)")
    s.add_argument("-v", "--verbose", action="store_true", help="jede gefundene package.dc anzeigen")
    s = cmd("download", cmd_download); feed(s); inst(s)
    s.add_argument("ids", nargs="*", metavar="PAKET", help="Paket-ID(s), siehe 'list'")
    s.add_argument("--deps", action="store_true", help="Abhängigkeiten mitladen")
    s.add_argument("-o", "--out", default=".", metavar="ORDNER", help="Zielordner (Standard: aktueller Ordner)")
    s = cmd("mirror", cmd_mirror); feed(s); inst(s)
    s.add_argument("-o", "--out", required=True, metavar="ORDNER", help="Zielordner des Spiegels")
    s.add_argument("--only", nargs="*", metavar="PAKET", help="nur diese Pakete (plus Abhängigkeiten)")
    s = cmd("diff", cmd_diff); feed(s)
    s.add_argument("-o", "--out", required=True, metavar="ORDNER", help="Ordner des lokalen Spiegels")
    a = ap.parse_args(argv)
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
