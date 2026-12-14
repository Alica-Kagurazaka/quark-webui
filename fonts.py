"""Download IBM Plex (SIL Open Font License) for the page: run once, or `quark.bat fonts`.

Takes the packages from the npm registry: Plex Sans and Plex Mono from Fontsource, and Plex Sans SC (Chinese)
from IBM's own package, which splits it into about 200 small chunks per weight. Every font is split by
unicode-range, so the browser fetches only the chunks for the characters a page shows. Writes the .woff2 chunks
of the weights the page uses to fonts/plex/ and their @font-face rules to fonts/plex.css. Standard library only.
"""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "fonts")
# Weights the page uses: 400 text, 500 labels, 600 headings and buttons.
FONTSOURCE = {"ibm-plex-sans": [400, 500, 600], "ibm-plex-mono": [400]}  # @fontsource/<name>: <weight>.css
IBM_SC = {400: "Regular", 500: "Medium", 600: "SemiBold"}                # @ibm/plex-sans-sc split files
FACE = re.compile(r"@font-face\s*\{(.*?)\}", re.S)
FONTSOURCE_URL = re.compile(r"url\(\./files/([a-z0-9-]+\.woff2)\)")
IBM_URL = re.compile(r"""url\(["']?(IBMPlexSansSC-[A-Za-z]+-\d+\.woff2)["']?\)""")


def fetch(url):
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


def package(name):
    """The package's tarball, checked against the registry's sha512."""
    print(f"{name} ...", flush=True)
    dist = json.loads(fetch(f"https://registry.npmjs.org/{name}/latest"))["dist"]
    data = fetch(dist["tarball"])
    algo, _, digest = dist["integrity"].partition("-")
    if algo != "sha512" or base64.b64decode(digest) != hashlib.sha512(data).digest():
        raise SystemExit(f"{name}: download does not match the registry checksum")
    return tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")


def copy_faces(tar, sheet, url_re, folder, fonts, css):
    """Copy each @font-face's woff2 chunk out of the package and keep the rule, pointing at the copy."""
    total = 0
    for body in FACE.findall(sheet):
        m = url_re.search(body)
        if not m or "unicode-range" not in body:
            continue  # only split chunks: a face without a range would fetch the whole font
        data = tar.extractfile(f"{folder}/{m.group(1)}").read()
        with open(os.path.join(fonts, m.group(1)), "wb") as f:
            f.write(data)
        total += len(data)
        body = re.sub(r"src:[^;]*;", f"src: url(plex/{m.group(1)}) format('woff2');", body)
        css.append("@font-face {" + body + "}")
    return total


def main():
    fonts = os.path.join(OUT, "plex")
    shutil.rmtree(fonts, ignore_errors=True)
    os.makedirs(fonts)
    css, total = [], 0
    for name, weights in FONTSOURCE.items():
        with package(f"@fontsource/{name}") as tar:
            for weight in weights:
                sheet = tar.extractfile(f"package/{weight}.css").read().decode()
                total += copy_faces(tar, sheet, FONTSOURCE_URL, "package/files", fonts, css)
            license_text = tar.extractfile("package/LICENSE").read()
        with open(os.path.join(fonts, f"LICENSE-{name}.txt"), "wb") as f:
            f.write(license_text)
    with package("@ibm/plex-sans-sc") as tar:
        folder = "package/fonts/split/woff2/hinted"
        for style in IBM_SC.values():
            sheet = tar.extractfile(f"{folder}/IBMPlexSansSC-{style}.css").read().decode()
            total += copy_faces(tar, sheet, IBM_URL, folder, fonts, css)
        license_text = tar.extractfile("package/LICENSE.txt").read()
    with open(os.path.join(fonts, "LICENSE-ibm-plex-sans-sc.txt"), "wb") as f:
        f.write(license_text)
    with open(os.path.join(OUT, "plex.css"), "w", encoding="utf-8", newline="\n") as f:
        f.write("/* IBM Plex, SIL Open Font License 1.1 (see plex/LICENSE-*.txt). Written by fonts.py. */\n")
        f.write("\n".join(css) + "\n")
    print(f"Wrote {len(css)} font chunks ({total / 2**20:.1f} MB) and fonts/plex.css")


if __name__ == "__main__":
    main()
