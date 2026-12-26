"""Pick a Quark download server that actually answers, and tunnel aria2 to it.

Quark's download host name rotates between server groups every few minutes, and from some networks whole
groups accept connections but never answer. aria2 cannot skip such an address, so before each download the
server probes the candidates with a 1-byte request for the real file and pins the fastest one that answers.
aria2 then reaches the host through this server's CONNECT tunnel, which connects to the pinned address. TLS
still runs end to end between aria2 and the host name, so the certificate is checked as usual.
"""

import concurrent.futures
import json
import os
import socket
import ssl
import threading
import urllib.parse

SAVED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "servers.json")
PINS = {}  # host -> address the tunnel connects to
_lock = threading.Lock()


def _load():
    try:
        with open(SAVED, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


KNOWN_GOOD = _load()  # host -> addresses that answered before, newest first (DNS rotation hides them)


def _head(url, ip, headers, timeout=5):
    """The reply headers (names in lower case) of a 1-byte request for url to the server at ip."""
    u = urllib.parse.urlsplit(url)
    lines = [f"GET {u.path}?{u.query} HTTP/1.1", f"Host: {u.hostname}", "Range: bytes=0-0", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    with socket.create_connection((ip, 443), timeout=timeout) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) as s:
            s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            with s.makefile("rb") as reply:
                if not reply.readline(1024).startswith((b"HTTP/1.1 20", b"HTTP/1.0 20")):
                    raise OSError("unexpected reply")
                found = {}
                while (line := reply.readline(65536)).strip():
                    name, _, value = line.decode("latin-1").partition(":")
                    found[name.strip().lower()] = value.strip()
    return found


def _probe(url, ip, headers):
    _head(url, ip, headers)
    return ip


def crc64(url, headers):
    """The CRC-64 the download server has for url's file, or None if it does not say."""
    host = urllib.parse.urlsplit(url).hostname
    try:
        found = _head(url, PINS[host], headers)
    except (KeyError, OSError):  # no server pinned, or it stopped answering
        ip = choose(url, headers)
        if not ip:
            raise OSError("no download server answered")
        found = _head(url, ip, headers)
    value = found.get("x-oss-hash-crc64ecma", "")
    return int(value) if value.isdigit() else None


def choose(url, headers):
    """Pin and return the first address of url's host that serves the file, or None if none did."""
    host = urllib.parse.urlsplit(url).hostname
    try:
        current = [a[4][0] for a in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)]
    except OSError:
        current = []
    candidates = list(dict.fromkeys(current + KNOWN_GOOD.get(host, [])))
    pool = concurrent.futures.ThreadPoolExecutor(len(candidates) or 1)
    jobs = [pool.submit(_probe, url, ip, headers) for ip in candidates]
    good, deadline = [], 8  # after the first answer, give the others one more second
    try:
        for job in concurrent.futures.as_completed(jobs, timeout=deadline):
            if not job.exception():
                good.append(job.result())
                if len(good) == 1:
                    concurrent.futures.wait([j for j in jobs if not j.done()], timeout=1)
                    good += [j.result() for j in jobs if j.done() and not j.exception() and j.result() not in good]
                    break
    except concurrent.futures.TimeoutError:
        pass
    pool.shutdown(wait=False, cancel_futures=True)
    with _lock:
        if good:
            PINS[host] = good[0]
        else:
            PINS.pop(host, None)
        dead = {ip for ip, j in zip(candidates, jobs) if j.done() and j.exception()}
        KNOWN_GOOD[host] = list(dict.fromkeys(good + [ip for ip in KNOWN_GOOD.get(host, []) if ip not in dead]))[:32]
        try:
            with open(SAVED, "w", encoding="utf-8") as f:
                json.dump(KNOWN_GOOD, f, indent=1)
        except OSError:
            pass
    return good[0] if good else None


def connect(host):
    """A socket to host's pinned address on 443; KeyError if host has no pin."""
    upstream = socket.create_connection((PINS[host], 443), timeout=10)
    upstream.settimeout(None)
    return upstream


def pipe(a, b):
    """Copy bytes both ways between two sockets until either side closes."""
    def copy(src, dst):
        try:
            while data := src.recv(1 << 16):
                dst.sendall(data)
        except OSError:
            pass
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    other = threading.Thread(target=copy, args=(b, a), daemon=True)
    other.start()
    copy(a, b)
    other.join()
