"""Quark Pan web UI: a local server that talks to Quark's web API with your cookie.

Run:  python server.py   (opens http://127.0.0.1:18792 in your default browser; --no-browser to skip)
"""

import email.utils
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aria2
import cdn
import integrity


HERE = os.path.dirname(os.path.abspath(__file__))
PLEX_LINK = b'<link rel="stylesheet" href="/fonts/plex.css">\n'  # optional: `quark.bat fonts` installs IBM Plex
CONFIG_PATH = os.path.join(HERE, "config.json")
HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "18792"))

DRIVE = "https://drive-pc.quark.cn/1/clouddrive"
# The PC client's user agent: the web one gets code 23018 / size limits on download.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 Electron/24.1.3.8 Safari/537.36 "
    "Channel/pckk_other_ch"
)
BASE_QS = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}


class QuarkError(Exception):
    def __init__(self, message, status=502, refused=False, login=False):
        super().__init__(message)
        self.status = status
        self.refused = refused  # Quark answered with an error code (not a network failure)
        self.login = login      # the saved login is missing or Quark no longer accepts it


# ---------------------------------------------------------------- config

def load_cookie():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f).get("cookie", "")
    except (FileNotFoundError, json.JSONDecodeError):
        return ""


def save_cookie(cookie):
    with COOKIE_LOCK:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"cookie": cookie}, f)


COOKIE_LOCK = threading.RLock()


def _expired(morsel):
    if morsel["max-age"]:
        return morsel["max-age"].lstrip("-").isdigit() and int(morsel["max-age"]) <= 0
    if morsel["expires"]:
        try:
            return email.utils.parsedate_to_datetime(morsel["expires"]).timestamp() <= time.time()
        except (TypeError, ValueError):
            return False
    return False


def merge_cookies(set_cookie_lines):
    """Keep the saved login current, as a browser would: Quark re-issues __puus (valid 24 h) on drive requests."""
    if not set_cookie_lines:
        return
    with COOKIE_LOCK:
        jar = dict(p.strip().split("=", 1) for p in load_cookie().split(";") if "=" in p)
        before = dict(jar)
        for line in set_cookie_lines:
            parsed = SimpleCookie()
            try:
                parsed.load(line)
            except CookieError:
                continue
            for name, morsel in parsed.items():
                if _expired(morsel):
                    jar.pop(name, None)
                else:
                    jar[name] = morsel.value
        if jar != before and jar:
            save_cookie("; ".join(f"{k}={v}" for k, v in jar.items()))


# ---------------------------------------------------------------- Quark API

def _headers(cookie):
    return {
        "cookie": cookie,
        "user-agent": USER_AGENT,
        "content-type": "application/json",
        "origin": "https://pan.quark.cn",
        "referer": "https://pan.quark.cn/",
    }


def quark(method, url, params=None, body=None, cookie=None, auth=True):
    saved = cookie is None  # refresh the saved login only, not a cookie being checked before saving
    cookie = load_cookie() if saved else cookie
    if auth and not cookie:
        raise QuarkError("Not logged in. Log in to Quark first.", 401, login=True)
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=_headers(cookie))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if saved and cookie:
                merge_cookies(r.headers.get_all("set-cookie"))
            payload = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            payload = json.load(e)
        except Exception:
            raise QuarkError(f"Quark returned HTTP {e.code}")
    except urllib.error.URLError as e:
        raise QuarkError(f"Cannot reach Quark: {e.reason}")
    if payload.get("code") == 31001 and auth:  # "require login": the login has ended
        raise QuarkError(LOGIN_ENDED, 401, refused=True, login=True)
    # drive-pc endpoints answer code 0; pan.quark.cn/account/info answers code "OK".
    if payload.get("code", 0) not in (0, "OK") or payload.get("status", 200) >= 400:
        raise QuarkError(f"Quark: {payload.get('message') or 'error'} (code {payload.get('code')})", refused=True)
    return payload


LOGIN_ENDED = "Your Quark login has ended. Log in again."


def account_info(cookie=None):
    rejected = (QuarkError(LOGIN_ENDED, 401, login=True) if cookie is None else
                QuarkError("Quark did not accept this cookie. Copy it again from a logged-in pan.quark.cn tab.", 401))
    try:
        r = quark("GET", "https://pan.quark.cn/account/info",
                  {"fr": "pc", "platform": "pc"}, cookie=cookie)
    except QuarkError as e:
        if e.refused:
            raise rejected
        raise
    if not r.get("data"):
        raise rejected
    return {"nickname": r["data"].get("nickname", "")}


def parse_share_url(url):
    m = re.search(r"/s/(\w+)", url)
    if not m:
        raise QuarkError("Not a Quark share link (expected https://pan.quark.cn/s/...).", 400)
    # ?pwd=1234 in the link, or 提取码：1234 in the text Quark's share button copies
    pwd = re.search(r"(?:pwd=|提取码\s*[:：]?\s*)(\w+)", url)
    return m.group(1), pwd.group(1) if pwd else ""


def share_token(pwd_id, passcode):
    r = quark("POST", f"{DRIVE}/share/sharepage/token", {"pr": "ucpro", "fr": "pc"},
              {"pwd_id": pwd_id, "passcode": passcode}, auth=False)
    d = r["data"]
    return d["stoken"], d.get("title", "")


def _paged(url, params, auth=True):
    items, page = [], 1
    while True:
        r = quark("GET", url, {**params, "_page": page, "_size": 100, "_fetch_total": 1}, auth=auth)
        batch = r["data"]["list"]
        items += batch
        if not batch or len(items) >= r["metadata"]["_total"]:
            return items
        page += 1


def _item(f, share=False):
    out = {
        "fid": f["fid"],
        "name": f["file_name"],
        "dir": bool(f.get("dir")),
        "size": f.get("size", 0),
        "updated_at": f.get("updated_at", 0),
        "count": f.get("include_items"),
    }
    if share:
        out["token"] = f.get("share_fid_token")
    return out


def share_list(pwd_id, stoken, pdir_fid):
    files = _paged(f"{DRIVE}/share/sharepage/detail", {
        "pr": "ucpro", "fr": "pc", "pwd_id": pwd_id, "stoken": stoken,
        "pdir_fid": pdir_fid, "force": 0, "_fetch_banner": 0, "_fetch_share": 0,
        "_sort": "file_type:asc,file_name:asc", "ver": 2,
    }, auth=False)
    return [_item(f, share=True) for f in files]


def drive_list(pdir_fid):
    files = _paged(f"{DRIVE}/file/sort", {
        **BASE_QS, "pdir_fid": pdir_fid, "_fetch_sub_dirs": 0,
        "_sort": "file_type:asc,file_name:asc", "fetch_all_file": 1,
        "fetch_risk_file_name": 1,
    })
    return [_item(f) for f in files]


def wait_task(task_id, timeout=120):
    deadline, retry = time.time() + timeout, 0
    while time.time() < deadline:
        r = quark("GET", f"{DRIVE}/task", {**BASE_QS, "task_id": task_id, "retry_index": retry})
        if r["data"].get("status") == 2:
            return r["data"]
        retry += 1
        time.sleep(0.5)
    raise QuarkError("Quark task did not finish in time; check your drive later.", 504)


def share_save(pwd_id, stoken, fids, tokens, to_pdir_fid):
    if not fids or len(fids) != len(tokens):
        raise QuarkError("Nothing selected to save.", 400)
    saved = []
    for i in range(0, len(fids), 100):  # task reports at most 100 saved fids
        r = quark("POST", f"{DRIVE}/share/sharepage/save", {**BASE_QS, "app": "clouddrive"}, {
            "fid_list": fids[i:i + 100], "fid_token_list": tokens[i:i + 100],
            "to_pdir_fid": to_pdir_fid, "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": "0", "scene": "link",
        })
        task = wait_task(r["data"]["task_id"])
        saved += task.get("save_as", {}).get("save_as_top_fids", [])
    return saved


def _finish(r):
    """Move and delete run as Quark tasks: wait for the task when the reply names one."""
    task_id = (r.get("data") or {}).get("task_id")
    if task_id:
        wait_task(task_id)


def _check_name(name):
    name = (name or "").strip()
    if not name:
        raise QuarkError("Give a name.", 400)
    return name


def make_folder(pdir_fid, name):
    r = quark("POST", f"{DRIVE}/file", BASE_QS, {
        "pdir_fid": pdir_fid, "file_name": _check_name(name), "dir_path": "", "dir_init_lock": False})
    return r["data"]["fid"]


def rename_item(fid, name):
    quark("POST", f"{DRIVE}/file/rename", BASE_QS, {"fid": fid, "file_name": _check_name(name)})


def move_items(fids, to_pdir_fid):
    if not fids:
        raise QuarkError("Nothing selected to move.", 400)
    _finish(quark("POST", f"{DRIVE}/file/move", BASE_QS, {
        "action_type": 1, "to_pdir_fid": to_pdir_fid, "filelist": fids, "exclude_fids": []}))


def delete_items(fids):
    """Moves the items to Quark's recycle bin, from where they can be restored on pan.quark.cn."""
    if not fids:
        raise QuarkError("Nothing selected to delete.", 400)
    _finish(quark("POST", f"{DRIVE}/file/delete", BASE_QS, {"action_type": 2, "filelist": fids, "exclude_fids": []}))


def download_links(fids):
    links = []
    for i in range(0, len(fids), 50):
        r = quark("POST", f"{DRIVE}/file/download", BASE_QS, {"fids": fids[i:i + 50]})
        links += [(d["fid"], d["download_url"], d["file_name"]) for d in r.get("data") or [] if d.get("download_url")]
    if not links:
        raise QuarkError("No download link returned (folders cannot be downloaded directly).", 400)
    return links


# ---------------------------------------------------------------- download settings

SETTINGS_PATH = os.path.join(HERE, "settings.json")
SETTING_DEFAULTS = {
    "dir": os.environ.get("DOWNLOAD_DIR") or aria2.downloads_folder(),
    "keep_structure": True, "share_folder": False, "existing": "rename", "notify": True, "open_when_done": False,
    "concurrent": 3, "connections": 8, "speed_limit": 0, "retries": 5, "retry_wait": 3, "connect_timeout": 10,
    "piece_mb": 8,
}
# The whole-number settings: lowest, highest, and the name the settings dialog shows.
SETTING_RANGES = {
    "concurrent": (1, 10, "Downloads at the same time"), "connections": (1, 16, "Connections per file"),
    "speed_limit": (0, 100000, "Speed limit"), "retries": (0, 100, "Retries"),
    "retry_wait": (0, 600, "Wait between retries"), "connect_timeout": (1, 600, "Connect timeout"),
    "piece_mb": (1, 1024, "Piece size"),
}
EXISTING = ("rename", "skip", "overwrite")


def local_folder(path):
    """A folder on this computer, as typed in the page: it must be a full path."""
    path = os.path.expandvars(os.path.expanduser(str(path).strip()))
    if not os.path.isabs(path):
        raise QuarkError("Give the download folder as a full path, like D:\\Downloads.", 400)
    return os.path.normpath(path)


def make_local_folder(path):
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        raise QuarkError(f"Cannot use {path}: {e.strerror or e}", 400)
    return path


def clean_settings(new, old):
    s = dict(old)
    for key, value in new.items():
        if key == "dir":
            s[key] = local_folder(value)
        elif key == "existing":
            if value not in EXISTING:
                raise QuarkError(f"Unknown choice for files that are already there: {value}", 400)
            s[key] = value
        elif key in SETTING_RANGES:
            low, high, label = SETTING_RANGES[key]
            try:
                n = int(value)
            except (TypeError, ValueError):
                n = None
            if n is None or not low <= n <= high:
                raise QuarkError(f"{label} must be a whole number from {low} to {high}.", 400)
            s[key] = n
        elif key in SETTING_DEFAULTS:  # the yes/no ones
            s[key] = bool(value)
    return s


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return clean_settings(json.load(f), SETTING_DEFAULTS)
    except (OSError, ValueError, AttributeError, QuarkError):
        return dict(SETTING_DEFAULTS)


def save_settings(new):
    global SETTINGS
    s = clean_settings(new, SETTINGS)
    make_local_folder(s["dir"])
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    SETTINGS = s
    ARIA2.configure(s)
    return s


PICK_LOCK = threading.Lock()


def pick_local_folder(start):
    """Ask with Windows' own folder dialog, as the page cannot see paths on this computer. None if cancelled."""
    try:
        import tkinter
        from tkinter import filedialog
    except ImportError:
        raise QuarkError("No folder picker here (Python has no tkinter): type the path instead.", 501)
    if not PICK_LOCK.acquire(blocking=False):
        raise QuarkError("A folder picker is already open: look for it behind the browser.", 409)
    try:
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)  # else it can open behind the browser
        try:
            path = filedialog.askdirectory(parent=root, title="Download to", mustexist=False,
                                           initialdir=start if start and os.path.isdir(start) else None)
        finally:
            root.destroy()
    finally:
        PICK_LOCK.release()
    return os.path.normpath(path) if path else None


SETTINGS = load_settings()
ARIA2 = aria2.Aria2()
ARIA2.configure(SETTINGS)
# Each download, by aria2 gid: {"fid", "dir", "out", "paused"}. Saved to downloads.json so unfinished downloads
# come back after a restart, with fresh links (Quark's links expire); aria2 resumes the partial files.
DOWNLOADS = {}
ROOTS = {}  # gid -> the folder its batch went into, so the panel names files from there
LAST_ROOT = None  # the folder of the latest batch: "open the folder when done" opens it
DOWNLOADS_PATH = os.path.join(HERE, "downloads.json")
AUTO_RETRIED = set()  # fids already retried once without being asked
RETRIED_AS = {}  # old gid -> new gid: a click from a page that has not seen a retry yet acts on its new gid
RETRY_LOCK = threading.RLock()
# Finished downloads, by gid, and how they compare with Quark's checksum: {"state": "checking", "ok", "damaged" or
# "unchecked", "entry", "path"}, plus "mtime" when damaged and "reason" when unchecked.
CHECKS = {}
CHECK_QUEUE = queue.Queue()
MAX_FILES = 5000


def _save_downloads():
    with RETRY_LOCK:
        with open(DOWNLOADS_PATH, "w", encoding="utf-8") as f:
            json.dump(list(DOWNLOADS.values()), f, ensure_ascii=False, indent=1)


WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def _safe_name(name):
    """A file or folder name Windows accepts, that cannot climb out of the download folder."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    if name.split(".")[0].upper() in WINDOWS_RESERVED:
        name = "_" + name
    return name if name not in ("", ".", "..") else "_"


def _shown_name(path, root):
    """The path inside its batch's folder, so files from a folder show their subfolder."""
    if not path:
        return "(starting)"
    try:
        rel = os.path.relpath(path, root)
    except ValueError:  # another drive
        rel = ".."
    return os.path.basename(path) if rel.startswith("..") else rel.replace("\\", "/")


def _already_there(entry):
    """A finished file of that name is in the way (an unfinished one has its .aria2 control file beside it)."""
    path = os.path.join(entry["dir"], entry["out"])
    return os.path.isfile(path) and not os.path.exists(path + ".aria2")


def expand(fids, pdir_fid, root, keep_structure):
    """The files to download for items picked in folder pdir_fid, into folder root: folders bring every file
    inside them, placed in matching subfolders of root when keep_structure is set, else all in root."""
    by_fid = {f["fid"]: f for f in drive_list(pdir_fid)}
    entries = []

    def walk(item, parts):
        if len(entries) >= MAX_FILES:
            raise QuarkError(f"More than {MAX_FILES} files picked; download fewer at a time.", 400)
        if item["dir"]:
            for child in drive_list(item["fid"]):
                walk(child, parts + [_safe_name(item["name"])])
        else:
            entries.append({"fid": item["fid"], "dir": os.path.join(root, *parts) if keep_structure else root,
                            "out": _safe_name(item["name"]), "root": root})

    for fid in fids:
        if fid in by_fid:
            walk(by_fid[fid], [])
    if not entries:
        raise QuarkError("Nothing to download: the picked folders are empty.", 400)
    return entries


def _link_headers():
    """aria2 fetches with the same cookie and client user agent the link was issued to."""
    return {k: v for k, v in _headers(load_cookie()).items() if k != "content-type"}


def start_downloads(entries):
    """Add the downloads to aria2. Returns how many were added and how many skipped as already there."""
    skipped = 0
    if SETTINGS["existing"] == "skip":
        kept = [e for e in entries if not _already_there(e)]
        skipped, entries = len(entries) - len(kept), kept
        if not entries:
            return 0, skipped
    headers = _link_headers()
    urls = {fid: url for fid, url, _ in download_links([e["fid"] for e in entries])}
    proxies = {}  # one probe per download host
    with RETRY_LOCK:
        for e in entries:
            url = urls.get(e["fid"])
            if not url:
                continue
            host = urllib.parse.urlsplit(url).hostname
            if host not in proxies:
                proxies[host] = f"http://{HOST}:{PORT}" if cdn.choose(url, headers) else None
            gid = ARIA2.add(url, e["out"], [f"{k}: {v}" for k, v in headers.items()], e["dir"], proxies[host],
                            paused=e.get("paused", False))
            DOWNLOADS[gid] = e
            ROOTS[gid] = e.get("root", SETTINGS["dir"])
        _save_downloads()
    return sum(1 for e in entries if e["fid"] in urls), skipped


def download_batch(fids, pdir_fid, folder=None, subfolder=None, paused=False):
    """Download picked drive items. folder: this batch's folder in place of the usual one; subfolder: a folder
    made for the batch in there."""
    global LAST_ROOT
    root = make_local_folder(local_folder(folder)) if folder else SETTINGS["dir"]
    if subfolder:
        root = os.path.join(root, _safe_name(subfolder))
    entries = expand(fids, pdir_fid, root, SETTINGS["keep_structure"])
    if paused:
        entries = [{**e, "paused": True} for e in entries]
    added, skipped = start_downloads(entries)
    LAST_ROOT = root
    return {"added": added, "skipped": skipped, "dir": root}


def check_download(gid):
    """Compare a finished download with the checksum Quark's download server has for it."""
    check = CHECKS.get(gid)
    if not check:  # removed from the list meanwhile
        return
    try:
        url = download_links([check["entry"]["fid"]])[0][1]  # a fresh link: the first may have expired
        crc = cdn.crc64(url, _link_headers())
        if crc is None:
            result = {"state": "unchecked", "reason": "Quark sent no checksum"}
        else:
            mtime = os.stat(check["path"]).st_mtime_ns
            result = {"state": "ok"} if integrity.crc64_matches(check["path"], crc) else {
                "state": "damaged", "mtime": mtime}
    except Exception as e:  # whatever went wrong, the worker goes on to the next file
        result = {"state": "unchecked", "reason": str(e)}
    check.update(result)


def check_worker():
    while True:
        check_download(CHECK_QUEUE.get())


def _remove_damaged(check):
    """Delete a damaged download so it can be fetched again, unless the file was changed since the check."""
    try:
        if os.stat(check["path"]).st_mtime_ns == check["mtime"]:
            os.remove(check["path"])
    except FileNotFoundError:
        pass


def retry_download(gid):
    """Start a download again with a fresh link: after a dead server or an expired link. When nothing else is
    running aria2 is restarted too, for fresh DNS answers. The partial file is resumed; a finished but damaged
    one is deleted and fetched from the start."""
    with RETRY_LOCK:
        check = CHECKS.get(gid)
        if check and check["state"] == "damaged":
            _remove_damaged(check)
            del CHECKS[gid]
            DOWNLOADS[gid] = {**check["entry"], "out": os.path.basename(check["path"])}
        entry = DOWNLOADS.pop(gid, None)
        if not entry:
            raise QuarkError("This download can no longer be retried; start it again from My Drive.", 400)
        ARIA2.control("remove", gid)
        # A restart empties aria2's list, so not while it shows files being checked or found damaged.
        if not ARIA2.busy() and not any(c["state"] in ("checking", "damaged") for c in CHECKS.values()):
            ARIA2.restart()
        start_downloads([{**entry, "paused": False}])
        new = next((g for g, e in DOWNLOADS.items() if e["fid"] == entry["fid"] and e["dir"] == entry["dir"]), None)
        if new:
            RETRIED_AS[gid] = new


def control_download(action, gid):
    with RETRY_LOCK:
        while gid in RETRIED_AS and gid not in DOWNLOADS:
            gid = RETRIED_AS[gid]
        if action == "retry":
            return retry_download(gid)
        if action == "remove":  # forget it even if aria2 is slow to let go, so it never comes back
            DOWNLOADS.pop(gid, None)
            CHECKS.pop(gid, None)
            _save_downloads()
            return ARIA2.control(action, gid)
        ARIA2.control(action, gid)
        if gid in DOWNLOADS:
            DOWNLOADS[gid]["paused"] = action == "pause"
            _save_downloads()


def clear_downloads():
    with RETRY_LOCK:
        checking = {gid: c for gid, c in CHECKS.items() if c["state"] == "checking"}
        ARIA2.clear_finished(keep=checking)
        for gid in CHECKS.keys() - checking.keys():
            del CHECKS[gid]


def download_status():
    with RETRY_LOCK:
        tasks, changed = ARIA2.tasks(), False
        for t in tasks:
            entry = DOWNLOADS.get(t["gid"])
            if not entry:
                continue
            if t["status"] == "complete":
                CHECKS[t["gid"]] = {"state": "checking", "entry": DOWNLOADS.pop(t["gid"]), "path": t["path"]}
                CHECK_QUEUE.put(t["gid"])
                changed = True
            elif t["status"] == "error" and entry["fid"] not in AUTO_RETRIED:
                AUTO_RETRIED.add(entry["fid"])  # retry each failed download once on its own
                retry_download(t["gid"])
                changed = True
        if changed:
            _save_downloads()
            tasks = ARIA2.tasks()
        for t in tasks:
            t["name"] = _shown_name(t.pop("path"), ROOTS.get(t["gid"], SETTINGS["dir"]))
            check = CHECKS.get(t["gid"])
            if check and t["status"] == "complete":
                t["check"] = check["state"]
                if check["state"] == "checking":
                    t["status"] = "checking"
                elif check["state"] == "damaged":
                    t.update(status="error", error="the file is damaged (it does not match Quark's checksum). "
                                                   "Retry deletes it and downloads it again")
                elif check["state"] == "unchecked":
                    t["reason"] = check["reason"]
        return {"dir": SETTINGS["dir"], "tasks": tasks}


def restore_downloads():
    """Re-add the downloads that were unfinished when the server last stopped."""
    try:
        with open(DOWNLOADS_PATH, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    if not saved or not load_cookie():
        return
    try:
        n, _ = start_downloads(saved)
        sys.stderr.write(f"Restored {n} unfinished download(s)\n")
    except (QuarkError, aria2.Aria2Error, OSError) as e:
        sys.stderr.write(f"Could not restore downloads: {e}\n")  # kept in downloads.json for the next start


# ---------------------------------------------------------------- HTTP

STATIC_TYPES = {".woff2": "font/woff2", ".css": "text/css; charset=utf-8"}


class Handler(BaseHTTPRequestHandler):
    server_version = "QuarkWebUI"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    # Only answer requests addressed to this machine by name (blocks DNS rebinding).
    def do_CONNECT(self):
        # Tunnel for aria2 to a probed Quark download server (see cdn.py); no other destination.
        host, _, port = self.path.rpartition(":")
        if port != "443" or host not in cdn.PINS:
            return self.send_error(403)
        try:
            upstream = cdn.connect(host)
        except OSError:
            return self.send_error(502)
        self.send_response(200, "Connection established")
        self.end_headers()
        with upstream:
            cdn.pipe(self.connection, upstream)
        self.close_connection = True

    def _host_ok(self):
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if not self._host_ok():
            return self.send_error(403)
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/":
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    body = f.read()
                if not os.path.isfile(os.path.join(HERE, "fonts", "plex.css")):
                    body = body.replace(PLEX_LINK, b"")  # system fonts, without a request that would fail
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path.startswith("/fonts/"):
                self._static(u.path)
            elif u.path == "/api/account":
                self._json(account_info() if load_cookie() else {"nickname": None})
            elif u.path == "/api/share/list":
                self._json({"items": share_list(q["pwd_id"], q["stoken"], q.get("pdir_fid", "0"))})
            elif u.path == "/api/drive/list":
                self._json({"items": drive_list(q.get("pdir_fid", "0"))})
            elif u.path == "/api/downloads":
                self._json(download_status())
            elif u.path == "/api/settings":
                self._json({"settings": SETTINGS, "defaults": SETTING_DEFAULTS})
            else:
                self.send_error(404)
        except QuarkError as e:
            self._json({"error": str(e), "login": e.login}, e.status)
        except (aria2.Aria2Error, OSError) as e:
            self._json({"error": str(e)}, 500)
        except KeyError as e:
            self._json({"error": f"missing parameter {e}"}, 400)

    def do_POST(self):
        # A custom header forces a CORS preflight, which we never grant: blocks CSRF.
        if not self._host_ok() or self.headers.get("x-quark-ui") != "1":
            return self.send_error(403)
        try:
            b = self._body()
            if self.path == "/api/cookie":
                cookie = b.get("cookie", "").strip()
                info = account_info(cookie)
                save_cookie(cookie)
                self._json(info)
            elif self.path == "/api/share/open":
                pwd_id, passcode = parse_share_url(b["url"])
                passcode = b.get("passcode") or passcode
                stoken, title = share_token(pwd_id, passcode)
                self._json({"pwd_id": pwd_id, "stoken": stoken, "title": title,
                            "items": share_list(pwd_id, stoken, "0")})
            elif self.path == "/api/share/save":
                fids = share_save(b["pwd_id"], b["stoken"], b["fids"], b["tokens"],
                                  b.get("to_pdir_fid", "0"))
                self._json({"saved_fids": fids})
            elif self.path == "/api/drive/mkdir":
                self._json({"fid": make_folder(b["pdir_fid"], b["name"])})
            elif self.path == "/api/drive/rename":
                rename_item(b["fid"], b["name"])
                self._json({})
            elif self.path == "/api/drive/move":
                move_items(b["fids"], b["to_pdir_fid"])
                self._json({})
            elif self.path == "/api/drive/delete":
                delete_items(b["fids"])
                self._json({})
            elif self.path == "/api/downloads":
                self._json(download_batch(b["fids"], b.get("pdir_fid", "0"), b.get("dir"), b.get("subfolder"),
                                          bool(b.get("paused"))))
            elif self.path == "/api/downloads/control":
                control_download(b["action"], b["gid"])
                self._json({})
            elif self.path == "/api/downloads/clear":
                clear_downloads()
                self._json({})
            elif self.path == "/api/downloads/open-folder":
                # Only folders the server chose: never a path from the request, which startfile could run.
                aria2.open_folder(LAST_ROOT if b.get("last") and LAST_ROOT else SETTINGS["dir"])
                self._json({})
            elif self.path == "/api/settings":
                self._json({"settings": save_settings(b)})
            elif self.path == "/api/pick-folder":
                self._json({"dir": pick_local_folder(b.get("start"))})
            else:
                self.send_error(404)
        except QuarkError as e:
            self._json({"error": str(e), "login": e.login}, e.status)
        except (aria2.Aria2Error, OSError) as e:
            self._json({"error": str(e)}, 500)
        except (KeyError, json.JSONDecodeError) as e:
            self._json({"error": f"bad request: {e}"}, 400)

    def _static(self, url_path):
        fonts = os.path.join(HERE, "fonts")
        path = os.path.realpath(os.path.join(HERE, urllib.parse.unquote(url_path).lstrip("/")))
        kind = STATIC_TYPES.get(os.path.splitext(path)[1])
        if not path.startswith(fonts + os.sep) or not kind or not os.path.isfile(path):
            return self.send_error(404)
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "public, max-age=604800")
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port already in use; fail instead.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


if __name__ == "__main__":
    url = f"http://{HOST}:{PORT}/"
    try:
        httpd = Server((HOST, PORT), Handler)
    except OSError as e:
        sys.exit(f"Cannot listen on {HOST}:{PORT} ({e.strerror}). Is it already running? Set PORT to use another port.")
    print(f"Quark web UI on {url}  (Ctrl+C to stop)")
    threading.Thread(target=check_worker, daemon=True).start()
    threading.Thread(target=restore_downloads, daemon=True).start()  # needs the server up for its tunnel
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
