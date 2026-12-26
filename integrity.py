"""Check a file against a CRC-64, at the speed of the C library Python already ships.

Quark's download servers send each file's CRC-64 (x-oss-hash-crc64ecma). It is the same CRC the .xz format uses,
which Python has no function for, but its lzma module checks it when unpacking. So the file is fed to lzma as the
contents of an .xz made of uncompressed chunks that claims the expected CRC, and lzma says whether it is right.
"""

import lzma
import struct
import zlib

CHUNK = 1 << 16  # the most an uncompressed LZMA2 chunk can hold


def _with_crc32(data):
    return data + struct.pack("<I", zlib.crc32(data))


def crc64_matches(path, crc):
    """True if the file's CRC-64 (ECMA-182, as in .xz) is crc."""
    xz = lzma.LZMADecompressor(lzma.FORMAT_XZ)
    # Stream header (check type 4: CRC-64), then a block header with one filter: LZMA2, 8 MiB dictionary.
    xz.decompress(b"\xfd7zXZ\x00" + _with_crc32(b"\x00\x04") + _with_crc32(b"\x02\x00\x21\x01\x16\x00\x00\x00"))
    size, control = 0, b"\x01"  # the first chunk resets the dictionary
    with open(path, "rb") as f:
        while data := f.read(CHUNK):
            xz.decompress(control + struct.pack(">H", len(data) - 1) + data)
            size += 3 + len(data)
            control = b"\x02"
    size += 1  # the end marker
    try:
        xz.decompress(b"\x00" + bytes(-size % 4) + struct.pack("<Q", crc))
    except lzma.LZMAError:
        return False
    return True
