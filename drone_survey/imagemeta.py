"""Read GPS, capture time and altitude from DJI photos.

DJI writes standard EXIF (DateTimeOriginal, GPS) plus an XMP packet with
``drone-dji:RelativeAltitude`` / ``AbsoluteAltitude``. XMP is read straight
from the file bytes so this works for JPG and the M3M multispectral TIFFs.
EXIF needs Pillow; without it only XMP and the file time are used.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

IMAGE_EXTS = {".jpg", ".jpeg", ".tif", ".tiff", ".dng"}
_XMP_ATTR = re.compile(rb'drone-dji:(\w+)="([^"]*)"')
_XMP_ELEM = re.compile(rb"<drone-dji:(\w+)>([^<]*)</drone-dji:\1>")


@dataclass
class ImageMeta:
    path: Path
    size: int
    sha256: str
    captured_at: datetime | None
    lat: float | None
    lon: float | None
    abs_alt: float | None
    rel_alt: float | None


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def _float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _dms(value, ref) -> float | None:
    try:
        d, m, s = (float(x) for x in value)
    except (TypeError, ValueError):
        return None
    deg = d + m / 60 + s / 3600
    return -deg if str(ref).upper() in ("S", "W") else deg


def read_xmp(path: Path, limit: int = 256 * 1024) -> dict[str, str]:
    with open(path, "rb") as f:
        head = f.read(limit)
    out = {}
    for rx in (_XMP_ATTR, _XMP_ELEM):
        for k, v in rx.findall(head):
            out.setdefault(k.decode(), v.decode(errors="replace").strip())
    return out


def read_exif(path: Path) -> dict:
    if Image is None:
        return {}
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            sub = exif.get_ifd(0x8769)
            gps = exif.get_ifd(0x8825)
    except Exception:
        return {}
    out = {}
    dt = sub.get(36867) or exif.get(306)
    if dt:
        try:
            out["captured_at"] = datetime.strptime(str(dt).strip("\x00 "), "%Y:%m:%d %H:%M:%S")
        except ValueError:
            pass
    if gps:
        out["lat"] = _dms(gps.get(2), gps.get(1))
        out["lon"] = _dms(gps.get(4), gps.get(3))
        alt = _float(gps.get(6))
        if alt is not None and gps.get(5) in (1, b"\x01"):
            alt = -alt
        out["gps_alt"] = alt
    return out


def read_image(path: Path, sha256: str | None = None) -> ImageMeta:
    path = Path(path)
    exif = read_exif(path)
    xmp = read_xmp(path)
    captured = exif.get("captured_at") or datetime.fromtimestamp(path.stat().st_mtime)
    lat = exif.get("lat")
    lon = exif.get("lon")
    if lat is None:
        lat = _float(xmp.get("GpsLatitude"))
    if lon is None:
        lon = _float(xmp.get("GpsLongitude") or xmp.get("GpsLongtitude"))  # DJI's own typo
    abs_alt = _float(xmp.get("AbsoluteAltitude"))
    if abs_alt is None:
        abs_alt = exif.get("gps_alt")
    return ImageMeta(
        path=path,
        size=path.stat().st_size,
        sha256=sha256 or sha256_file(path),
        captured_at=captured,
        lat=lat,
        lon=lon,
        abs_alt=abs_alt,
        rel_alt=_float(xmp.get("RelativeAltitude")),
    )
