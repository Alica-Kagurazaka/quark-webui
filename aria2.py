"""Downloads through aria2: several connections per file, retries and resume.

The server starts aria2c on first use, with its JSON-RPC on 127.0.0.1 behind a random secret, and stops it
when the server exits (--stop-with-process). aria2c is found via ARIA2C, PATH, or winget's install folder.
"""

import glob
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

def downloads_folder():
    """The user's Downloads folder, wherever Windows has it (it can be moved)."""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                value, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
            return os.path.expandvars(value)
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


KEYS = ["gid", "status", "totalLength", "completedLength", "downloadSpeed", "errorMessage", "files"]


def global_options(settings):
    """The settings aria2 applies to all downloads together; they can change while it runs."""
    limit = settings["speed_limit"]
    return {"max-concurrent-downloads": str(settings["concurrent"]),
            "max-overall-download-limit": f"{limit}M" if limit else "0"}


def file_options(settings):
    """The settings each new download starts with."""
    n = str(settings["connections"])
    options = {"split": n, "max-connection-per-server": n, "min-split-size": f"{settings['piece_mb']}M",
               "max-tries": str(settings["retries"]), "retry-wait": str(settings["retry_wait"]),
               "connect-timeout": str(settings["connect_timeout"])}
    if settings["existing"] == "overwrite":
        # Without a control file (.aria2) beside it the file is downloaded again from the start; with one,
        # it is an unfinished download of this file and is resumed.
        options.update({"allow-overwrite": "true", "auto-file-renaming": "false", "continue": "false"})
    return options


class Aria2Error(Exception):
    pass


def find_aria2c():
    found = os.environ.get("ARIA2C") or shutil.which("aria2c")
    if found:
        return found
    # winget installs it here; its PATH change only reaches shells started afterwards.
    pattern = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages",
                           "aria2.aria2_*", "*", "aria2c.exe")
    hits = sorted(glob.glob(pattern))
    return hits[-1] if hits else None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Aria2:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.port = None
        self.secret = secrets.token_hex(16)
        self.settings = None  # set by configure() before the first download

    def configure(self, settings):
        """Use these settings: for new downloads, and at once for the speed limit and how many run together."""
        with self.lock:
            self.settings = settings
            running = self.proc and self.proc.poll() is None
        if running:
            self._rpc("aria2.changeGlobalOption", global_options(settings))

    def _rpc(self, method, *params, timeout=10):
        body = json.dumps({"jsonrpc": "2.0", "id": "qp", "method": method,
                           "params": [f"token:{self.secret}", *params]}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/jsonrpc", data=body,
                                     headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                reply = json.load(r)
        except urllib.error.HTTPError as e:
            reply = json.load(e)
        if "error" in reply:
            raise Aria2Error(f"aria2: {reply['error'].get('message')}")
        return reply["result"]

    def _ensure(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            exe = find_aria2c()
            if not exe:
                raise Aria2Error("aria2c not found. Install it (winget install aria2.aria2) or set ARIA2C.")
            os.makedirs(self.settings["dir"], exist_ok=True)
            self.port = free_port()
            self.proc = subprocess.Popen([
                exe, "--enable-rpc", f"--rpc-listen-port={self.port}", "--rpc-listen-all=false",
                f"--rpc-secret={self.secret}", f"--stop-with-process={os.getpid()}",
                f"--dir={self.settings['dir']}", "--continue=true", "--file-allocation=none",
                # A different file already there is kept: the new one is saved as name.1.ext, name.2.ext, ...
                # A partial download (its .aria2 file beside it) is resumed instead.
                "--auto-file-renaming=true", "--allow-overwrite=false",
                *(f"--{k}={v}" for k, v in global_options(self.settings).items()),
                # Quark's download host resolves to rotating server groups, and some are unreachable from some
                # networks. aria2 keeps retrying the same cached address, so fail fast instead of waiting
                # minutes, and resolve through Windows like the browser does. The server also pins a server
                # that answers and tunnels aria2 to it (cdn.py); this is the fallback when no probe succeeds.
                "--timeout=20", "--async-dns=false",
                "--console-log-level=warn", "--summary-interval=0",
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            deadline = time.time() + 10
            while True:
                try:
                    self._rpc("aria2.getVersion", timeout=2)
                    return
                except (OSError, Aria2Error):
                    if self.proc.poll() is not None or time.time() > deadline:
                        raise Aria2Error("aria2c did not start.")
                    time.sleep(0.2)

    def add(self, url, name, headers, folder, proxy=None, paused=False):
        self._ensure()
        options = {**file_options(self.settings), "out": name, "header": headers,
                   "pause": "true" if paused else "false", "dir": folder}
        if proxy:
            options["all-proxy"] = proxy
        return self._rpc("aria2.addUri", [url], options)

    def busy(self):
        """True while a download is running or queued."""
        return any(t["status"] in ("active", "waiting", "paused") for t in self.tasks())

    def restart(self):
        """Stop aria2 so the next add starts a fresh one; aria2 caches DNS answers for its lifetime."""
        with self.lock:
            if self.proc and self.proc.poll() is None:
                try:
                    self._rpc("aria2.shutdown")
                    self.proc.wait(5)
                except (OSError, Aria2Error, subprocess.TimeoutExpired):
                    self.proc.kill()
            self.proc = None

    def tasks(self):
        if not (self.proc and self.proc.poll() is None):
            return []
        found = (self._rpc("aria2.tellActive", KEYS) + self._rpc("aria2.tellWaiting", 0, 10000, KEYS)
                 + self._rpc("aria2.tellStopped", 0, 10000, KEYS))
        out = []
        for t in found:
            path = t["files"][0]["path"] if t["files"] else ""
            out.append({
                "gid": t["gid"], "status": t["status"],  # active waiting paused complete error removed
                "path": path,
                "total": int(t["totalLength"]), "done": int(t["completedLength"]),
                "speed": int(t["downloadSpeed"]), "error": t.get("errorMessage", ""),
            })
        return out

    def control(self, action, gid):
        self._ensure()
        if action == "pause":
            return self._rpc("aria2.pause", gid)
        if action == "resume":
            return self._rpc("aria2.unpause", gid)
        if action == "remove":
            try:
                self._rpc("aria2.forceRemove", gid)  # running, queued or paused; fails once finished
            except Aria2Error:
                pass
            for _ in range(100):  # removal finishes asynchronously
                try:
                    status = self._rpc("aria2.tellStatus", gid, ["status"])["status"]
                except Aria2Error:
                    return "OK"  # gone entirely (a cancelled paused download leaves no record)
                if status in ("removed", "complete", "error"):
                    return self._rpc("aria2.removeDownloadResult", gid)
                time.sleep(0.1)
            raise Aria2Error("aria2 did not remove the download.")
        raise Aria2Error(f"unknown action {action}")

    def clear_finished(self, keep=()):
        """Forget the downloads that have ended, except the gids in keep."""
        if self.proc and self.proc.poll() is None:
            for t in self._rpc("aria2.tellStopped", 0, 10000, ["gid"]):
                if t["gid"] not in keep:
                    self._rpc("aria2.removeDownloadResult", t["gid"])


def open_folder(path):
    os.makedirs(path, exist_ok=True)
    if os.name == "nt":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if shutil.which("open") else "xdg-open", path])
