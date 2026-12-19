"""F16 tests - photo/video import and metadata."""
import io
import re
import shutil
import subprocess

import pytest
from PIL import Image

from app.route_report.media_service import (MediaService, MediaValidationError,
                                            parse_iso6709, read_video_metadata, sanitize_filename)


def make_jpeg(path_or_buf, gps=True, taken="2026:12:10 10:00:00", offset=None, model="Demo Cam", gps_time=False):
    im = Image.new("RGB", (32, 24), (10, 80, 160))
    exif = Image.Exif()
    if model:
        exif[0x0110] = model
    if taken:
        ifd = exif.get_ifd(0x8769)
        ifd[0x9003] = taken
        if offset:
            ifd[0x9011] = offset
    if gps:
        g = exif.get_ifd(0x8825)
        g[1], g[2] = "N", (19.0, 27.0, 0.0)
        g[3], g[4] = "E", (72.0, 48.0, 36.0)
    if gps_time:
        g = exif.get_ifd(0x8825)
        g[29] = "2026:12:10"
        g[7] = (4.0, 30.0, 15.0)
    im.save(path_or_buf, "JPEG", exif=exif)
    return path_or_buf


def jpeg_bytes(**kw):
    b = io.BytesIO()
    make_jpeg(b, **kw)
    return io.BytesIO(b.getvalue())


@pytest.fixture
def svc(tmp_path):
    return MediaService(tmp_path)


def test_photo_metadata_extraction_with_gps_utc(svc):
    rec = svc.import_stream("IMG_0001.JPG", jpeg_bytes(gps_time=True))
    assert rec["evidence_type"] == "photo"
    assert rec["latitude"] == pytest.approx(19.45, abs=1e-6)
    assert rec["longitude"] == pytest.approx(72.81, abs=1e-6)
    assert rec["camera_model"] == "Demo Cam"
    assert rec["capture_timestamp_utc"] == "2026-12-10T04:30:15.000Z"
    assert rec["timestamp_basis"] == "gps_utc"
    assert rec["validation_status"] == "complete"
    assert rec["evidence_source"] == "operator_upload"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rec["import_timestamp_utc"])
    assert rec["file_size_bytes"] > 0 and len(rec["sha256"]) == 64
    assert "trip" not in rec  # never assigns trips


def test_exif_time_with_offset_converted_to_utc(svc):
    rec = svc.import_stream("a.jpg", jpeg_bytes(offset="+05:30", gps_time=False))
    assert rec["capture_timestamp_utc"] == "2026-12-10T04:30:00.000Z"
    assert rec["timestamp_basis"] == "exif_with_offset"


def test_time_without_zone_is_not_invented_as_utc(svc):
    rec = svc.import_stream("a.jpg", jpeg_bytes())
    assert rec["capture_timestamp_utc"] is None
    assert rec["capture_time_raw"] == "2026:12:10 10:00:00"
    assert rec["timestamp_basis"] == "camera_local_unknown_zone"
    assert rec["validation_status"] == "partial"
    assert any("time zone" in w for w in rec["metadata_warnings"])


def test_missing_metadata_stays_null(svc):
    b = io.BytesIO()
    Image.new("RGB", (8, 8)).save(b, "PNG")
    rec = svc.import_stream("plain.png", io.BytesIO(b.getvalue()))
    assert rec["evidence_type"] == "photo"
    assert rec["latitude"] is None and rec["longitude"] is None
    assert rec["capture_timestamp_utc"] is None and rec["camera_model"] is None
    assert rec["validation_status"] == "no_metadata"


def test_valid_jpeg_is_accepted_after_full_decode(svc):
    rec = svc.import_stream("valid.jpg", jpeg_bytes(gps_time=True))
    assert rec["evidence_type"] == "photo"
    assert rec["width"] == 32 and rec["height"] == 24
    assert rec["capture_timestamp_utc"] == "2026-12-10T04:30:15.000Z"


def test_valid_png_without_exif_is_accepted_and_stays_null(svc, tmp_path):
    b = io.BytesIO()
    Image.new("RGB", (8, 8)).save(b, "PNG")
    raw = b.getvalue()
    rec = svc.import_stream("plain.png", io.BytesIO(raw))
    assert rec["evidence_type"] == "photo"
    assert rec["width"] == 8 and rec["height"] == 8
    assert rec["capture_timestamp_utc"] is None
    assert rec["latitude"] is None and rec["longitude"] is None
    assert (tmp_path / "evidence" / rec["stored_filename"]).read_bytes() == raw


def test_photo_without_gps_has_null_coordinates_not_zero(svc):
    rec = svc.import_stream("a.jpg", jpeg_bytes(gps=False, gps_time=True))
    assert rec["latitude"] is None and rec["longitude"] is None
    assert rec["validation_status"] == "partial"


def test_invalid_files_rejected_and_not_stored(svc, tmp_path):
    for name, data in [("doc.pdf", b"%PDF-1.4"), ("x.gif", b"GIF89a"), ("noext", b"abc"),
                       ("fake.jpg", b"this is not a jpeg"), ("empty.jpg", b""),
                       ("fake.mp4", b"0123456789abcdef"), ("fake.png", b"\xff\xd8\xff\xe0" + b"0" * 30)]:
        with pytest.raises(MediaValidationError):
            svc.import_stream(name, io.BytesIO(data))
    assert list((tmp_path / "evidence").glob("ev-*")) == []  # nothing left behind
    assert svc.list_records() == []


def test_truncated_image_rejected(svc):
    data = jpeg_bytes().getvalue()
    with pytest.raises(MediaValidationError):
        svc.import_stream("cut.jpg", io.BytesIO(data[: len(data) // 3]))


def test_one_third_jpeg_that_passed_header_verification_is_rejected_and_not_stored(svc, tmp_path):
    # Reproduce the 16x12, 633-byte JPEG found in the audit: its first 211 bytes
    # pass header verification but cannot be fully decoded.
    b = io.BytesIO()
    Image.new("RGB", (16, 12), (40, 90, 150)).save(b, "JPEG")
    original = b.getvalue()
    truncated = original[: len(original) // 3]
    assert len(original) == 633 and len(truncated) == 211

    with pytest.raises(MediaValidationError, match="could not be read as an image"):
        svc.import_stream("truncated.jpg", io.BytesIO(truncated))

    assert list((tmp_path / "evidence").glob("ev-*")) == []
    assert svc.list_records() == []


def test_corrupt_image_data_rejected_and_not_stored(svc, tmp_path):
    corrupt = b"\xff\xd8\xff" + b"\x00" * 128
    with pytest.raises(MediaValidationError, match="could not be read as an image"):
        svc.import_stream("corrupt.jpg", io.BytesIO(corrupt))
    assert list((tmp_path / "evidence").glob("ev-*")) == []
    assert svc.list_records() == []


def test_size_limit(svc, monkeypatch):
    monkeypatch.setattr("app.route_report.media_service.MAX_IMAGE_BYTES", 100)
    with pytest.raises(MediaValidationError, match="larger"):
        svc.import_stream("big.jpg", jpeg_bytes())


def test_filename_preserved_and_sanitised(svc, tmp_path):
    rec = svc.import_stream("../../My Photo (1) ü.JPG", jpeg_bytes())
    assert rec["original_filename"] == "My Photo (1) ü.JPG"  # preserved, path removed
    assert rec["stored_filename"].startswith(rec["evidence_id"])
    assert ".." not in rec["stored_filename"] and "/" not in rec["stored_filename"]
    assert (tmp_path / "evidence" / rec["stored_filename"]).exists()  # original kept
    assert sanitize_filename("a b/c\\..\\x$y.JPG") == "x_y.jpg"
    assert sanitize_filename("....") == "file"


def test_listing_keeps_records_across_instances(svc, tmp_path):
    svc.import_stream("one.jpg", jpeg_bytes())
    assert len(MediaService(tmp_path).list_records()) == 1


def test_drone_id_handling(svc):
    r1 = svc.import_stream("DRONE02_a.jpg", jpeg_bytes())
    assert r1["drone_id"] is None and r1["drone_id_source"] is None
    r2 = svc.import_stream("a.jpg", jpeg_bytes(), drone_id=17)
    assert r2["drone_id"] == 17 and r2["drone_id_source"] == "operator_entered"
    assert svc.import_stream("first.jpg", jpeg_bytes(), drone_id=1)["drone_id"] == 1
    assert svc.import_stream("last.jpg", jpeg_bytes(), drone_id=255)["drone_id"] == 255
    r3 = svc.import_stream("b.jpg", jpeg_bytes())
    assert r3["drone_id"] is None
    with pytest.raises(MediaValidationError, match="integer"):
        svc.import_stream("c.jpg", jpeg_bytes(), drone_id="17")
    for invalid in (0, 256, -1):
        with pytest.raises(MediaValidationError, match="1 and 255"):
            svc.import_stream("invalid.jpg", jpeg_bytes(), drone_id=invalid)


# ------------------------------------------------------------------ video
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 40


def probe_ok(_p):
    return {"streams": [{"codec_type": "video", "width": 1920, "height": 1080}],
            "format": {"duration": "12.5", "tags": {"creation_time": "2026-12-10T04:30:00.000000Z",
                                                      "location": "+19.4500+072.8100+010.0/",
                                                      "com.apple.quicktime.model": "Cam V"}}}


def test_video_metadata_parsing_with_mock_probe(tmp_path):
    m = read_video_metadata(tmp_path / "x.mp4", probe=probe_ok)
    assert m["capture_timestamp_utc"] == "2026-12-10T04:30:00.000Z"
    assert (m["latitude"], m["longitude"]) == (19.45, 72.81)
    assert m["camera_model"] == "Cam V" and m["duration_s"] == 12.5 and m["width"] == 1920


def test_video_missing_metadata_and_epoch_ignored(tmp_path):
    probe = lambda p: {"streams": [{"codec_type": "video"}],
                       "format": {"tags": {"creation_time": "1970-01-01T00:00:00.000000Z"}}}
    m = read_video_metadata(tmp_path / "x.mp4", probe=probe)
    assert m["capture_timestamp_utc"] is None and m["latitude"] is None
    assert any("epoch" in w for w in m["warnings"])


def test_video_without_video_stream_rejected(tmp_path):
    with pytest.raises(MediaValidationError):
        read_video_metadata(tmp_path / "x.mp4", probe=lambda p: {"streams": [{"codec_type": "audio"}]})


def test_video_import_through_service_with_mock_probe(svc):
    rec = svc.import_stream("clip.MOV", io.BytesIO(FAKE_MP4), video_probe=probe_ok)
    assert rec["evidence_type"] == "video" and rec["validation_status"] == "complete"
    assert rec["original_filename"] == "clip.MOV"


def test_video_reader_unavailable_is_reported_not_faked(svc, monkeypatch):
    monkeypatch.setattr("app.route_report.media_service.ffprobe_available", lambda: False)
    rec = svc.import_stream("clip.mp4", io.BytesIO(FAKE_MP4))
    assert rec["validation_status"] == "reader_unavailable"
    assert rec["capture_timestamp_utc"] is None and rec["latitude"] is None


def test_iso6709():
    assert parse_iso6709("+19.4500+072.8100+010.0/") == (19.45, 72.81)
    assert parse_iso6709("-33.8688+151.2093/") == (-33.8688, 151.2093)
    assert parse_iso6709("garbage") is None and parse_iso6709(None) is None


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
def test_real_video_with_ffprobe(svc, tmp_path):
    out = tmp_path / "t.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
                    "-metadata", "creation_time=2026-12-10T04:30:00Z",
                    "-metadata", "location=+19.4500+072.8100/", "-y", str(out)], check=True)
    rec = svc.import_stream("real.mp4", io.BytesIO(out.read_bytes()))
    assert rec["evidence_type"] == "video"
    assert rec["capture_timestamp_utc"] == "2026-12-10T04:30:00.000Z"
    assert rec["width"] == 64


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe not installed")
def test_corrupt_video_with_valid_header_rejected_by_ffprobe(svc):
    with pytest.raises(MediaValidationError):
        svc.import_stream("bad.mp4", io.BytesIO(b"\x00\x00\x00\x18ftypmp42" + b"junk" * 20))
