"""End-to-end runner tests with injected fake detector/ensemble (no models/network)."""

from __future__ import annotations

import numpy as np
import pytest

from synopticon.config import load_settings
from synopticon.db import store
from synopticon.pipeline.detect.base import Detection
from synopticon.pipeline import runner
from synopticon.pipeline.runner import (
    ExtractStats,
    pipeline_version,
    run_extract,
    skip_reason,
)


# --- fakes ----------------------------------------------------------------

_LM = np.array([[30, 35], [55, 35], [42, 50], [33, 62], [52, 62]], dtype=np.float32)


class FakeDetector:
    """Returns a fixed pair of detections: one landmarked (scrfd), one not (yolo)."""

    def detect(self, img_bgr):
        return [
            Detection(bbox=(20.0, 20.0, 40.0, 40.0), score=0.9, landmarks=_LM.copy(), detector="scrfd"),
            Detection(bbox=(100.0, 100.0, 40.0, 40.0), score=0.7, landmarks=None, detector="yolo"),
        ]


class FakeEnsemble:
    """Deterministic embeddings derived from each crop's mean pixel value."""

    model_versions = {"arcface_r100": "fake", "magface_r100": "fake"}
    available_models = ["arcface_r100", "magface_r100"]

    def run(self, crops):
        arr = np.asarray(crops)
        if arr.ndim == 3:
            arr = arr[None, ...]
        vecs, norms = [], []
        for c in arr:
            s = float(np.mean(c)) / 40.0
            v = np.array([np.cos(s), np.sin(s), 0.2, 0.1], dtype=np.float32)
            v /= np.linalg.norm(v)
            vecs.append(v)
            norms.append(float(50.0 + np.mean(c) / 10.0))
        vecs = np.stack(vecs)
        norms = np.array(norms, dtype=np.float32)
        return {"arcface_r100": vecs.copy(), "magface_r100": vecs.copy()}, norms


def _zeros_restore(ctx_crop_bgr, fidelity):
    return np.zeros_like(ctx_crop_bgr)


# --- fixtures -------------------------------------------------------------

@pytest.fixture
def env(tmp_path):
    conn = store.connect(tmp_path / "synopticon.db")
    settings = load_settings(
        storage={"data_dir": tmp_path, "models_dir": tmp_path / "models"}
    )
    conn.execute(
        "INSERT INTO photos (id, space, type, cache_key, width, height, synced_at, deleted) "
        "VALUES (?,?,?,?,?,?,?,0)",
        (1, "personal", "photo", "ck1", 200, 200, store.now()),
    )
    conn.commit()

    ys, xs = np.mgrid[0:200, 0:200]
    img = np.stack([(xs % 256), (ys % 256), ((xs + ys) % 256)], axis=-1).astype(np.uint8)
    img_path = tmp_path / "orig_1.png"
    import cv2

    cv2.imwrite(str(img_path), img)

    def fetch_original(row):
        return img_path

    return conn, settings, fetch_original


def _run(env, **kw):
    conn, settings, fetch = env
    return run_extract(
        conn, settings, fetch,
        detector_factory=lambda: FakeDetector(),
        ensemble_factory=lambda: FakeEnsemble(),
        **kw,
    )


# --- tests ----------------------------------------------------------------

def test_basic_extract_writes_faces_embeddings_and_log(env):
    conn, settings, _ = env
    stats = _run(env)
    assert isinstance(stats, ExtractStats)
    assert stats.photos_processed == 1
    assert stats.faces_found == 2
    assert stats.detector_counts == {"scrfd": 1, "yolo": 1}

    faces = conn.execute("SELECT * FROM faces ORDER BY face_id").fetchall()
    assert len(faces) == 2
    # scrfd face has landmarks; yolo landmark-less face has NULL landmarks.
    lm_flags = sorted(f["landmarks"] is None for f in faces)
    assert lm_flags == [False, True]
    # quality populated from the MagFace norm.
    assert all(f["quality"] is not None for f in faces)
    # crops written to {crops_dir}/{face_id%256:02x}/.
    for f in faces:
        assert f["crop_path"] and f["ctx_crop_path"]
        from pathlib import Path

        assert Path(f["crop_path"]).is_file()
        assert Path(f["ctx_crop_path"]).is_file()

    embs = conn.execute("SELECT * FROM embeddings").fetchall()
    assert len(embs) == 4  # 2 faces x 2 models
    assert {e["model"] for e in embs} == {"arcface_r100", "magface_r100"}
    assert {e["variant"] for e in embs} == {"orig"}
    assert all(e["model_version"] == "fake" for e in embs)

    log = conn.execute("SELECT * FROM extract_log").fetchall()
    assert len(log) == 1
    assert log[0]["face_count"] == 2
    assert log[0]["cache_key"] == "ck1"


def test_second_run_is_noop(env):
    _run(env)
    stats2 = _run(env)
    assert stats2.photos_processed == 0
    assert stats2.faces_found == 0
    conn = env[0]
    assert conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 2


def test_cache_key_change_triggers_reextract(env):
    conn, settings, _ = env
    _run(env)
    conn.execute("UPDATE photos SET cache_key = 'ck2' WHERE id = 1")
    conn.commit()
    stats = _run(env)
    assert stats.photos_processed == 1
    assert conn.execute("SELECT cache_key FROM extract_log").fetchone()[0] == "ck2"
    # Faces replaced, not duplicated.
    assert conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 2


def test_detection_config_change_bumps_pipeline_version_and_reextracts(env):
    conn, settings, fetch = env
    v1 = pipeline_version(settings, settings.storage.models_dir)
    _run(env)
    # Bump a detection threshold -> new pipeline_version.
    settings.detection.scrfd_score = 0.5
    v2 = pipeline_version(settings, settings.storage.models_dir)
    assert v1 != v2
    stats = _run(env)
    assert stats.photos_processed == 1
    assert conn.execute("SELECT pipeline_version FROM extract_log").fetchone()[0] == v2


def test_live_photos_are_extracted_and_videos_are_not(env):
    conn, _, _ = env
    conn.execute(
        "INSERT INTO photos (id, space, type, cache_key, width, height, synced_at, deleted) "
        "VALUES (?,?,?,?,?,?,?,0), (?,?,?,?,?,?,?,0)",
        (2, "personal", "live", "ck2", 200, 200, store.now(),
         3, "personal", "video", "ck3", 200, 200, store.now()),
    )
    conn.commit()
    stats = _run(env)
    assert stats.photos_processed == 2
    logged = {r[0] for r in conn.execute("SELECT photo_id FROM extract_log").fetchall()}
    assert logged == {1, 2}


def test_photo_id_bypasses_skip_filter(env):
    conn, _, _ = env
    _run(env)
    # Already logged; explicit photo_id reprocesses anyway.
    stats = _run(env, photo_id=1)
    assert stats.photos_processed == 1


def test_restoration_pass_writes_restored_embeddings_and_review_queue(env):
    conn, settings, _ = env
    settings.restoration.enabled = True
    stats = run_extract(
        conn, settings, env[2],
        detector_factory=lambda: FakeDetector(),
        ensemble_factory=lambda: FakeEnsemble(),
        restore_fn=_zeros_restore,
    )
    assert stats.restored == 2  # both faces < trigger_px (40 < 80)
    restored_faces = conn.execute(
        "SELECT * FROM faces WHERE restored = 1"
    ).fetchall()
    assert len(restored_faces) == 2
    assert all(f["restore_disagreement"] is not None for f in restored_faces)

    restored_embs = conn.execute(
        "SELECT COUNT(*) FROM embeddings WHERE variant = 'restored'"
    ).fetchone()[0]
    assert restored_embs == 4  # 2 faces x 2 models

    queue = conn.execute(
        "SELECT * FROM review_queue WHERE kind = 'restore_disagreement'"
    ).fetchall()
    assert len(queue) >= 1
    assert stats.disagreements == len(queue)


def test_bad_photo_is_skipped_with_error(env):
    conn, settings, _ = env

    def bad_fetch(row):
        from pathlib import Path

        return Path("/nonexistent/does_not_exist.png")

    stats = run_extract(
        conn, settings, bad_fetch,
        detector_factory=lambda: FakeDetector(),
        ensemble_factory=lambda: FakeEnsemble(),
    )
    assert stats.skipped == 1
    assert stats.errors == 1
    assert stats.photos_processed == 0
    assert conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 0
    assert stats.skip_reasons == {"the downloaded original is missing from the cache": 1}


def test_skip_is_logged_with_reason_filename_and_link(env, caplog):
    conn, settings, _ = env
    settings.nas.url = "https://nas.example:5001"
    conn.execute("UPDATE photos SET filename = 'IMG_0001.png' WHERE id = 1")
    conn.commit()

    def bad_fetch(row):
        raise OSError("image file is truncated (7 bytes not processed)")

    with caplog.at_level("WARNING", logger="synopticon.pipeline.runner"):
        run_extract(
            conn, settings, bad_fetch,
            detector_factory=lambda: FakeDetector(),
            ensemble_factory=lambda: FakeEnsemble(),
        )

    line = caplog.messages[0]
    assert "skipped photo 1 (IMG_0001.png)" in line
    assert "the image file is truncated or corrupt" in line
    assert "OSError: image file is truncated" in line
    assert "https://nas.example:5001/?launchApp=SYNO.Foto.AppInstance" in line
    assert "timeline/item/1" in line
    # ...and a run-level summary so the per-photo lines needn't be scrolled back to.
    assert any("skipped 1 of 1 photo(s)" in m for m in caplog.messages)


@pytest.mark.parametrize(
    "exc, filename, expected",
    [
        (FileNotFoundError("x"), "a.jpg", "the downloaded original is missing from the cache"),
        (MemoryError(), "a.jpg", "the image is too large to decode safely"),
        (OSError("No space left on device"), "a.jpg", "the disk is full"),
        (ConnectionError("reset"), "a.jpg", "the NAS was unreachable while downloading the original"),
        (ValueError("nope"), "a.jpg", "unexpected error"),
    ],
)
def test_skip_reason_classification(exc, filename, expected):
    assert skip_reason(exc, filename) == expected


def test_skip_reason_names_the_synology_error_code():
    from synopticon.syno.client import SynoApiError

    reason = skip_reason(SynoApiError(105, "SYNO.Foto.Download", "download"), "a.jpg")
    assert reason == "downloading the original from the NAS failed (Synology error code 105)"


def test_skip_reason_points_at_pillow_heif_for_heic(monkeypatch):
    from PIL import UnidentifiedImageError

    monkeypatch.setattr(runner, "_HEIF_AVAILABLE", False)
    assert "pillow-heif" in skip_reason(UnidentifiedImageError("nope"), "IMG.HEIC")

    monkeypatch.setattr(runner, "_HEIF_AVAILABLE", True)
    assert skip_reason(UnidentifiedImageError("nope"), "IMG.HEIC") == "the file is not a decodable image"


# --- unreadable photos ----------------------------------------------------


def _undecodable(tmp_path):
    """A fetch whose original is a file Pillow cannot identify (a RAW, a clip)."""
    path = tmp_path / "IMG_0001.CR3"
    path.write_bytes(b"not an image")
    calls: list[int] = []

    def fetch(row):
        calls.append(int(row["id"]))
        return path

    return fetch, calls


def _run_with(env, fetch, **kw):
    conn, settings, _ = env
    return run_extract(
        conn, settings, fetch,
        detector_factory=lambda: FakeDetector(),
        ensemble_factory=lambda: FakeEnsemble(),
        **kw,
    )


def test_an_undecodable_photo_is_not_fetched_again(env, tmp_path):
    conn, _, _ = env
    fetch, calls = _undecodable(tmp_path)

    first = _run_with(env, fetch)
    assert first.skip_reasons == {runner.UNDECODABLE_REASON: 1}
    assert conn.execute("SELECT reason FROM extract_skips").fetchone()[0] == runner.UNDECODABLE_REASON

    second = _run_with(env, fetch)
    assert calls == [1]
    assert second.skipped == 0
    assert second.unreadable == 1


def test_a_failure_that_may_not_recur_is_retried(env):
    conn, _, _ = env
    calls: list[int] = []

    def missing(row):
        from pathlib import Path

        calls.append(int(row["id"]))
        return Path("/nonexistent/does_not_exist.png")

    _run_with(env, missing)
    _run_with(env, missing)
    assert calls == [1, 1]
    assert conn.execute("SELECT COUNT(*) FROM extract_skips").fetchone()[0] == 0


def test_a_changed_file_is_tried_again(env, tmp_path):
    conn, _, good_fetch = env
    fetch, _ = _undecodable(tmp_path)
    _run_with(env, fetch)

    conn.execute("UPDATE photos SET cache_key = 'ck2' WHERE id = 1")
    conn.commit()
    stats = _run_with(env, good_fetch)
    assert stats.photos_processed == 1
    assert stats.unreadable == 0


def test_a_pipeline_change_tries_it_again(env, tmp_path):
    _, settings, good_fetch = env
    fetch, _ = _undecodable(tmp_path)
    _run_with(env, fetch)

    settings.detection.scrfd_score = 0.5
    assert _run_with(env, good_fetch).photos_processed == 1


def test_retry_skipped_tries_again_and_success_clears_the_record(env, tmp_path):
    conn, _, good_fetch = env
    fetch, _ = _undecodable(tmp_path)
    _run_with(env, fetch)

    assert _run_with(env, good_fetch).photos_processed == 0
    stats = _run_with(env, good_fetch, retry_skipped=True)
    assert stats.photos_processed == 1
    assert conn.execute("SELECT COUNT(*) FROM extract_skips").fetchone()[0] == 0


def test_photo_id_tries_an_unreadable_photo_anyway(env, tmp_path):
    _, _, good_fetch = env
    fetch, _ = _undecodable(tmp_path)
    _run_with(env, fetch)
    assert _run_with(env, good_fetch, photo_id=1).photos_processed == 1


def _annotation(conn, sid, box, photo=1):
    conn.execute(
        "INSERT INTO syno_faces (space, syno_face_id, photo_id, person_id, x1, y1, x2, y2, synced_at) "
        "VALUES ('personal', ?, ?, 9, ?, ?, ?, ?, 1)",
        (sid, photo, *box),
    )


def test_validation_reuses_extraction_and_current_annotation_assessments(env, monkeypatch):
    from synopticon.cluster.crossref import label_faces_with_ids
    from synopticon.db.annotation_assessments import list_assessments

    conn, settings, fetch = env
    _run(env)
    initial_ids = [r[0] for r in conn.execute("SELECT face_id FROM faces ORDER BY face_id")]
    _annotation(conn, 10, (0.1, 0.1, 0.3, 0.3))
    _annotation(conn, 20, (0.5, 0.5, 0.7, 0.7))  # YOLO-only detection
    _annotation(conn, 30, (0.7, 0.1, 0.9, 0.3))  # Synology-only box
    conn.execute("UPDATE syno_faces SET synced_at = 10")
    conn.commit()
    assert len(label_faces_with_ids(conn, settings)[0]) == 2

    settings.detection.validate_annotations = True
    checked = []
    original = runner.assess_photo

    def track(*args):
        checked.append(args[2]["id"])
        return original(*args)

    monkeypatch.setattr(runner, "assess_photo", track)

    class CropDetector:
        def detect(self, img):
            return []

    def extract():
        return run_extract(
            conn, settings, fetch,
            detector_factory=CropDetector, ensemble_factory=FakeEnsemble,
        )

    assert extract().photos_processed == 1
    assert [r[0] for r in conn.execute("SELECT face_id FROM faces ORDER BY face_id")] == initial_ids
    assert [(a["syno_face_id"], a["verdict"]) for a in list_assessments(conn, settings)] == [
        (10, "usable"), (20, "uncertain"), (30, "uncertain"),
    ]
    excluded = set()
    assert label_faces_with_ids(conn, settings, excluded=excluded) == (
        {initial_ids[0]: ("personal", 9)}, {initial_ids[0]: 10, initial_ids[1]: 20},
    )
    assert not excluded

    conn.execute("UPDATE syno_faces SET synced_at = 11")
    conn.commit()
    assert extract().photos_processed == 0
    assert checked == [1]

    conn.execute("UPDATE syno_faces SET person_id = 12, name = 'New' WHERE syno_face_id = 10")
    conn.commit()
    assert extract().photos_processed == 0
    assert label_faces_with_ids(conn, settings)[0] == {initial_ids[0]: ("personal", 12)}
    conn.execute("UPDATE syno_faces SET x1 = .11 WHERE syno_face_id = 10")
    conn.commit()
    assert next(list_assessments(conn, settings))["verdict"] == "unscanned"
    assert not label_faces_with_ids(conn, settings)[0]
    assert extract().photos_processed == 1

    settings.detection.min_face_px += 1
    assert not label_faces_with_ids(conn, settings)[0]
    assert extract().photos_processed == 1
    conn.execute("UPDATE photos SET cache_key = 'new' WHERE id = 1")
    conn.commit()
    assert all(a["face_id"] is None for a in list_assessments(conn, settings))
    assert extract().photos_processed == 1


def test_validation_closes_photo_level_fallback(env):
    from synopticon.cluster.crossref import label_faces

    conn, settings, _ = env
    _run(env)
    conn.execute("DELETE FROM faces WHERE detector = 'yolo'")
    conn.execute(
        "INSERT INTO person_photos (space, photo_id, person_id, synced_at) "
        "VALUES ('personal', 1, 9, 1)"
    )
    assert len(label_faces(conn, settings)) == 1
    settings.detection.validate_annotations = True
    assert label_faces(conn, settings) == {}


def test_crop_assessments_abstain_on_textured_negatives_and_difficult_faces():
    from synopticon.pipeline.annotation_validation import assess_box

    # Synthetic pixels exercise decisions with model outcomes stubbed:
    # pet/object textures and a detector-missed occluded face stay uncertain.
    y, x = np.indices((160, 160))
    img = np.repeat(((x + 2 * y) % 256)[:, :, None], 3, axis=2).astype(np.uint8)
    box = (0.25, 0.25, 0.75, 0.75)

    class Detector:
        def __init__(self, mode):
            self.mode = mode

        def detect(self, crop):
            if self.mode == "none":
                return []
            border = (crop.shape[0] - 80) // 2
            return [Detection(
                (border, border, 80, 80), 0.85 if self.mode == "landmarked" else 0.5,
                landmarks=_LM if self.mode == "landmarked" else None, detector="scrfd",
            )]

    pet = np.repeat(((x * y) % 80 + 60)[:, :, None], 3, axis=2).astype(np.uint8)
    occluded = img.copy()
    occluded[80:120, 40:120] = 128
    for fixture, pixels in (("pet", pet), ("textured object", img), ("occluded face", occluded)):
        assert assess_box(pixels, box, Detector("none"), None, 0.65)[0] == "uncertain", fixture
    assert assess_box(img, box, Detector("weak"), None, 0.65)[0] == "uncertain"
    verdict, _, fid = assess_box(img, box, Detector("landmarked"), None, 0.65)
    assert (verdict, fid) == ("usable", None)  # real crop evidence without an embedding
    assert assess_box(img, box, Detector("landmarked"), (41, (40, 40, 120, 120), .4, False, "yolo"), .65)[2] == 41

    img[40:120, 40:120] = 128
    assert assess_box(img, box, Detector("none"), None, 0.65)[0] == "high_confidence_non_face"
    img[:] = 128
    assert assess_box(img, box, Detector("none"), None, 0.65)[0] == "uncertain"


def test_unreadable_annotation_is_uncertain(env, tmp_path):
    from synopticon.db.annotation_assessments import list_assessments

    conn, settings, _ = env
    settings.detection.validate_annotations = True
    _annotation(conn, 10, (0.1, 0.1, 0.3, 0.3))
    conn.commit()
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"corrupt")
    assert _run((conn, settings, lambda row: broken)).skipped == 1
    finding = next(list_assessments(conn, settings))
    assert finding["verdict"] == "uncertain"
    assert "could not read" in finding["reason"]


def test_validation_failure_keeps_detection_and_retries_only_assessment(env, monkeypatch):
    from synopticon.db.annotation_assessments import list_assessments

    conn, settings, _ = env
    settings.detection.validate_annotations = True
    _annotation(conn, 10, (0.1, 0.1, 0.3, 0.3))
    conn.commit()
    assess = runner.assess_photo

    def fail_after_write(*args):
        assess(*args)
        raise OSError("validation failed after writing evidence")

    with monkeypatch.context() as patch:
        patch.setattr(runner, "assess_photo", fail_after_write)
        stats = _run(env)
    assert (stats.photos_processed, stats.skipped, stats.errors) == (1, 0, 1)
    assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM extract_skips").fetchone()[0] == 0
    assert next(list_assessments(conn, settings))["verdict"] == "unscanned"
    assert _run(env).faces_found == 0
    assert next(list_assessments(conn, settings))["verdict"] == "usable"
    assert _run(env).photos_processed == 0


def test_only_non_faces_leave_grouping(env):
    from synopticon.cluster.crossref import label_faces_with_ids, run_clustering

    conn, settings, _ = env
    settings.detection.validate_annotations = True
    _run(env)
    _annotation(conn, 10, (0.1, 0.1, 0.3, 0.3))
    _annotation(conn, 20, (0.5, 0.5, 0.7, 0.7))
    conn.commit()
    labels, matched = label_faces_with_ids(conn, settings)
    assert labels == {}
    assert len(matched) == 2

    def grouped():
        run = run_clustering(conn, settings)
        return {r[0] for r in conn.execute(
            "SELECT face_id FROM cluster_members WHERE run_id = ?", (run,)
        )}

    assert grouped() == set(matched)
    _run(env)
    conn.execute("UPDATE annotation_assessments SET verdict = 'uncertain' WHERE syno_face_id = 10")
    conn.execute("UPDATE annotation_assessments SET verdict = 'high_confidence_non_face' WHERE syno_face_id = 20")
    conn.commit()
    assert grouped() == {fid for fid, sid in matched.items() if sid == 10}
    assert conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 0
