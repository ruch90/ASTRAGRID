"""F16 - Photo / video import and metadata reading.

Rules:
- Metadata is only READ. Missing values stay null. Nothing is invented or guessed.
- No image/video content analysis. No trip numbers. No matching to trips.
- Original filename is preserved; the stored file name is a sanitised copy.
- Accepted originals are never deleted. Rejected uploads are discarded.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePath
from typing import BinaryIO, Callable

import exifread
from PIL import Image, UnidentifiedImageError

from .time_utils import format_utc_millis

IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
VIDEO_EXTS = {".mp4", ".mov"}
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_VIDEO_BYTES = 1024 * 1024 * 1024
CHUNK = 1024 * 1024


class MediaValidationError(ValueError):
    """Upload rejected. Message is shown to the operator."""


# ---------------------------------------------------------------- filenames
def original_filename_clean(name: str) -> str:
    """Keep the operator's filename, minus any directory part and control chars."""
    base = PurePath((name or "").replace("\\", "/")).name
    return re.sub(r"[\x00-\x1f\x7f]", "", base).strip()


def sanitize_filename(name: str) -> str:
    """Safe name for storage on disk (ASCII letters, digits, . _ -)."""
    base = original_filename_clean(name)
    stem, ext = PurePath(base).stem, PurePath(base).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:80] or "file"
    ext = re.sub(r"[^a-z0-9.]", "", ext)
    return f"{stem}{ext}"


# ---------------------------------------------------------------- helpers
def _utc(dt: datetime) -> str:
    return format_utc_millis(dt)


def _ratio(r) -> float | None:
    try:
        if r.den == 0:
            return None
        return float(r.num) / float(r.den)
    except AttributeError:
        try:
            return float(r)
        except (TypeError, ValueError):
            return None


def _dms_to_deg(values, ref: str) -> float | None:
    try:
        parts = [_ratio(v) for v in values.values]
    except AttributeError:
        return None
    if len(parts) != 3 or any(p is None for p in parts):
        return None
    deg = parts[0] + parts[1] / 60.0 + parts[2] / 3600.0
    return -deg if ref.strip().upper() in ("S", "W") else deg


def _valid_coord(lat, lon) -> bool:
    if lat is None or lon is None or not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    return -90 <= lat <= 90 and -180 <= lon <= 180


def parse_iso6709(text: str | None) -> tuple[float, float] | None:
    """'+19.4600+072.8000+012.3/' -> (lat, lon)."""
    if not text:
        return None
    m = re.match(r"^\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)", text)
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    return (lat, lon) if _valid_coord(lat, lon) else None


# ---------------------------------------------------------------- photos
def read_photo_metadata(path: Path) -> dict:
    """Read EXIF with ExifRead and basic image info with Pillow."""
    out = {"capture_timestamp_utc": None, "capture_time_raw": None, "timestamp_basis": None,
           "latitude": None, "longitude": None, "camera_model": None,
           "width": None, "height": None, "warnings": []}
    try:
        with Image.open(path) as im:
            im.verify()
        with Image.open(path) as im:
            # verify() checks the file structure but does not decode the pixel
            # data. Reopen (verify invalidates the image object), then force a
            # complete decode before accepting or storing the upload.
            im.load()
            out["width"], out["height"] = im.size
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError,
            Image.DecompressionBombError) as exc:
        raise MediaValidationError(f"The file could not be read as an image ({exc}).")

    try:
        with open(path, "rb") as fh:
            tags = exifread.process_file(fh, details=False)
    except Exception:  # damaged EXIF must not reject the picture
        tags = {}
        out["warnings"].append("EXIF data could not be read.")

    model = tags.get("Image Model")
    if model and str(model).strip():
        out["camera_model"] = str(model).strip()

    # GPS position
    lat_t, lat_r = tags.get("GPS GPSLatitude"), tags.get("GPS GPSLatitudeRef")
    lon_t, lon_r = tags.get("GPS GPSLongitude"), tags.get("GPS GPSLongitudeRef")
    if lat_t and lat_r and lon_t and lon_r:
        lat, lon = _dms_to_deg(lat_t, str(lat_r)), _dms_to_deg(lon_t, str(lon_r))
        if _valid_coord(lat, lon) and not (lat == 0 and lon == 0):
            out["latitude"], out["longitude"] = round(lat, 7), round(lon, 7)
        else:
            out["warnings"].append("GPS coordinates in the file are invalid or 0,0 and were ignored.")

    # Timestamp: GPS date+time is UTC; else local time + explicit offset; else unknown zone
    raw = tags.get("EXIF DateTimeOriginal") or tags.get("EXIF DateTimeDigitized") or tags.get("Image DateTime")
    raw_s = str(raw).strip() if raw else None
    out["capture_time_raw"] = raw_s
    gps_date, gps_time = tags.get("GPS GPSDate"), tags.get("GPS GPSTimeStamp")
    utc_value = None
    if gps_date and gps_time:
        try:
            h, m, s = [_ratio(v) for v in gps_time.values]
            d = datetime.strptime(str(gps_date).strip(), "%Y:%m:%d").replace(tzinfo=timezone.utc)
            utc_value = d + timedelta(hours=h, minutes=m, seconds=s)
            out["timestamp_basis"] = "gps_utc"
        except (ValueError, TypeError, AttributeError):
            utc_value = None
    if utc_value is None and raw_s:
        offset = tags.get("EXIF OffsetTimeOriginal") or tags.get("EXIF OffsetTime")
        try:
            naive = datetime.strptime(raw_s, "%Y:%m:%d %H:%M:%S")
        except ValueError:
            naive = None
            out["warnings"].append("Capture time in the file has an unreadable format.")
        if naive is not None:
            om = re.match(r"^([+-])(\d{2}):(\d{2})$", str(offset).strip()) if offset else None
            if om:
                delta = timedelta(hours=int(om.group(2)), minutes=int(om.group(3)))
                tz = timezone(delta if om.group(1) == "+" else -delta)
                utc_value = naive.replace(tzinfo=tz)
                out["timestamp_basis"] = "exif_with_offset"
            else:
                out["warnings"].append(
                    "Capture time has no time zone, so a UTC time cannot be stated. "
                    "The raw camera time is kept.")
                out["timestamp_basis"] = "camera_local_unknown_zone"
    if utc_value is not None:
        out["capture_timestamp_utc"] = _utc(utc_value)
    return out


# ---------------------------------------------------------------- videos
def ffprobe_available() -> bool:
    return shutil.which("ffprobe") is not None


def run_ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise MediaValidationError("The file could not be read as a video (ffprobe failed).")
    return json.loads(proc.stdout or "{}")


def read_video_metadata(path: Path, probe: Callable[[Path], dict] | None = None) -> dict:
    """Read video metadata with ffprobe. ``probe`` can be replaced in tests."""
    out = {"capture_timestamp_utc": None, "capture_time_raw": None, "timestamp_basis": None,
           "latitude": None, "longitude": None, "camera_model": None,
           "width": None, "height": None, "duration_s": None, "warnings": [],
           "reader_available": True}
    if probe is None:
        if not ffprobe_available():
            out["reader_available"] = False
            out["warnings"].append("ffprobe is not installed, so video metadata could not be read.")
            return out
        probe = run_ffprobe
    try:
        info = probe(path)
    except MediaValidationError:
        raise
    except Exception as exc:
        raise MediaValidationError(f"The file could not be read as a video ({exc}).")

    streams = info.get("streams") or []
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    if not vstreams:
        raise MediaValidationError("The file does not contain a video stream.")
    out["width"], out["height"] = vstreams[0].get("width"), vstreams[0].get("height")
    fmt = info.get("format") or {}
    try:
        dur = float(fmt.get("duration"))
        out["duration_s"] = round(dur, 3) if math.isfinite(dur) else None
    except (TypeError, ValueError):
        pass

    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    for s in vstreams:
        for k, v in (s.get("tags") or {}).items():
            tags.setdefault(k.lower(), v)

    ct = tags.get("creation_time") or tags.get("com.apple.quicktime.creationdate")
    out["capture_time_raw"] = ct
    if ct:
        try:
            dt = datetime.fromisoformat(str(ct).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                out["timestamp_basis"] = "video_tag_unknown_zone"
                out["warnings"].append("Video creation time has no time zone; UTC not stated.")
            elif dt.year <= 1970:
                out["warnings"].append("Video creation time is empty (epoch value) and was ignored.")
            else:
                out["capture_timestamp_utc"] = _utc(dt)
                out["timestamp_basis"] = "video_creation_time"
        except ValueError:
            out["warnings"].append("Video creation time has an unreadable format.")

    loc = parse_iso6709(tags.get("location") or tags.get("com.apple.quicktime.location.iso6709"))
    if loc and not (loc[0] == 0 and loc[1] == 0):
        out["latitude"], out["longitude"] = round(loc[0], 7), round(loc[1], 7)
    model = tags.get("com.apple.quicktime.model") or tags.get("model")
    if model and str(model).strip():
        out["camera_model"] = str(model).strip()
    return out


# ---------------------------------------------------------------- magic bytes
def _check_signature(ext: str, head: bytes) -> None:
    if ext in (".jpg", ".jpeg"):
        ok = head[:3] == b"\xff\xd8\xff"
    elif ext == ".png":
        ok = head[:8] == b"\x89PNG\r\n\x1a\n"
    elif ext == ".mp4":
        ok = head[4:8] == b"ftyp"
    else:  # .mov
        ok = head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip")
    if not ok:
        raise MediaValidationError(
            f"The file content does not match its '{ext}' extension. It may be corrupt or renamed.")


# ---------------------------------------------------------------- service
class MediaService:
    """Imports evidence files into ``<data_dir>/evidence`` and keeps an index.

    The index is an import log for Person B's matching step - it is not a ledger.
    """

    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir) / "evidence"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "evidence_index.json"
        self._lock = threading.Lock()

    # index
    def _read_index(self) -> list[dict]:
        if not self.index_path.exists():
            return []
        try:
            return json.loads(self.index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []

    def _write_index(self, records: list[dict]) -> None:
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(records, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    def list_records(self) -> list[dict]:
        with self._lock:
            return list(reversed(self._read_index()))

    def set_brain_evidence_id(self, evidence_id: str, brain_evidence_id: int) -> dict:
        """Keep a local cross-reference to B's authoritative evidence ID.

        This is intake metadata only; Brain remains authoritative for the record
        and its association.
        """
        if type(brain_evidence_id) is not int or brain_evidence_id < 1:
            raise ValueError("Brain evidence ID must be a positive integer.")
        with self._lock:
            records = self._read_index()
            for record in records:
                if record.get("evidence_id") == evidence_id:
                    record["brain_evidence_id"] = brain_evidence_id
                    self._write_index(records)
                    return dict(record)
        raise KeyError(evidence_id)

    def replace_sample_records(self, records: list[dict]) -> None:
        """Used by the demo loader only: swaps previous demo records for fresh ones."""
        with self._lock:
            kept = [r for r in self._read_index() if r.get("evidence_source") != "sample_demo"]
            now = _utc(datetime.now(timezone.utc))
            samples = [{**r, "import_timestamp_utc": now, "is_sample": True,
                        "metadata_warnings": ["Demo record - no real file."]} for r in records]
            self._write_index(kept + samples)

    # import
    def import_stream(self, original_name: str, fileobj: BinaryIO,
                      drone_id: int | None = None,
                      video_probe: Callable[[Path], dict] | None = None) -> dict:
        if drone_id is not None and type(drone_id) is not int:
            raise MediaValidationError("Drone ID must be an integer MAVLink system ID or empty.")
        if drone_id is not None and not 1 <= drone_id <= 255:
            raise MediaValidationError("Drone ID must be between 1 and 255, or empty.")
        shown_name = original_filename_clean(original_name)
        ext = PurePath(shown_name).suffix.lower()
        if ext not in IMAGE_EXTS | VIDEO_EXTS:
            raise MediaValidationError(
                f"Unsupported file type '{ext or 'none'}'. Allowed: JPG, JPEG, PNG, MP4, MOV.")
        kind = "photo" if ext in IMAGE_EXTS else "video"
        limit = MAX_IMAGE_BYTES if kind == "photo" else MAX_VIDEO_BYTES

        evidence_id = f"ev-{uuid.uuid4().hex[:12]}"
        final = self.dir / f"{evidence_id}_{sanitize_filename(shown_name)}"
        tmp = self.dir / f"{evidence_id}.part"
        sha, size, head = hashlib.sha256(), 0, b""
        try:
            with open(tmp, "wb") as out:
                while True:
                    chunk = fileobj.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise MediaValidationError(
                            f"The file is larger than the {limit // (1024 * 1024)} MB limit for {kind}s.")
                    if len(head) < 16:
                        head = (head + chunk)[:16]
                    sha.update(chunk)
                    out.write(chunk)
            if size == 0:
                raise MediaValidationError("The file is empty.")
            _check_signature(ext, head)
            tmp.replace(final)
            meta = read_photo_metadata(final) if kind == "photo" else read_video_metadata(final, video_probe)
        except Exception:
            # rejected upload: discard it (never an accepted original)
            tmp.unlink(missing_ok=True)
            if final.exists():
                final.unlink(missing_ok=True)
            raise

        warnings = list(meta.pop("warnings", []))
        reader_available = meta.pop("reader_available", True)
        has_time = meta["capture_timestamp_utc"] is not None
        has_pos = meta["latitude"] is not None and meta["longitude"] is not None
        if not reader_available:
            status = "reader_unavailable"
        elif has_time and has_pos:
            status = "complete"
        elif has_time or has_pos or meta.get("camera_model"):
            status = "partial"
        else:
            status = "no_metadata"

        drone = drone_id
        drone_src = "operator_entered" if drone is not None else None

        record = {
            "evidence_id": evidence_id,
            "original_filename": shown_name,
            "stored_filename": final.name,
            "evidence_type": kind,
            "capture_timestamp_utc": meta["capture_timestamp_utc"],
            "capture_time_raw": meta["capture_time_raw"],
            "timestamp_basis": meta["timestamp_basis"],
            "latitude": meta["latitude"],
            "longitude": meta["longitude"],
            "camera_model": meta["camera_model"],
            "file_size_bytes": size,
            "sha256": sha.hexdigest(),
            "width": meta.get("width"), "height": meta.get("height"),
            "duration_s": meta.get("duration_s"),
            "drone_id": drone, "drone_id_source": drone_src,
            "evidence_source": "operator_upload",
            "import_timestamp_utc": _utc(datetime.now(timezone.utc)),
            "validation_status": status,
            "metadata_warnings": warnings,
            "is_sample": False,
        }
        with self._lock:
            records = self._read_index()
            records.append(record)
            self._write_index(records)
        return record
