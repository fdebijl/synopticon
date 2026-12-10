import numpy as np

from synopticon.pipeline.person_scan import score_faces


def test_identifies_outlier_across_photos():
    samples = [(i, i, np.array([1., 0.])) for i in range(4)]
    samples.append((4, 10, np.array([0., 1.])))
    assert score_faces(samples, .55) == [
        {"photo_id": 4, "face_id": 10, "score": 0., "reason": "Low similarity"}
    ]


def test_multiple_faces_from_same_photo_do_not_supply_independent_references():
    samples = [(i % 3, i, np.array([1., 0.])) for i in range(10)]
    assert all(r["score"] is None for r in score_faces(samples, .55))


def test_scan_only_reads_selected_person_photos_and_reports_unmatched(db_helpers, monkeypatch):
    from types import SimpleNamespace
    from synopticon.config import Settings
    from synopticon.pipeline import person_scan

    db = db_helpers
    for space, photo, person in [
        ("personal", 10, 5), ("personal", 11, 6), ("shared", 10, 5), ("personal", 12, 5),
    ]:
        db.insert_photo(space, photo)
        db.insert_person_photo(space, person, photo)
    db.conn.execute("UPDATE photos SET type='photo'")
    db.insert_syno_face("personal", 8, 10, 5, (0, 0, 1, 1))
    db.commit()

    detector = SimpleNamespace(detect=lambda img: [])
    monkeypatch.setattr(person_scan.CompositeDetector, "from_settings", lambda *_: detector)
    monkeypatch.setattr(person_scan, "EmbeddingEnsemble", lambda *_: None)
    monkeypatch.setattr(person_scan, "load_image_bgr", lambda _: np.zeros((48, 48, 3)))
    fetched = []
    report = person_scan.scan_person(
        db.conn, Settings(), "personal", 5, lambda row: fetched.append((row["space"], row["id"]))
    )
    assert fetched == [("personal", 10), ("personal", 12)]
    assert report["findings"] == [
        {"photo_id": 10, "face_id": 8, "reason": "No matching detection"},
        {"photo_id": 12, "reason": "No synced face box for this person"},
    ]


def test_next_original_loads_during_inference_and_failures_stay_with_photo(db_helpers, monkeypatch):
    from threading import Event, get_ident
    from types import SimpleNamespace
    from synopticon.config import Settings
    from synopticon.pipeline import person_scan

    db = db_helpers
    for pid in (1, 2, 3):
        db.insert_photo("personal", pid)
        db.insert_person_photo("personal", 8, pid)
    db.conn.execute("UPDATE photos SET type='photo'")
    db.commit()

    detecting, fetched_next = Event(), Event()
    caller = get_ident()

    def detect(image):
        if image[0, 0, 0] == 1:
            detecting.set()
            assert fetched_next.wait(3)
        return []

    def fetch(row):
        assert get_ident() == caller
        if row["id"] == 2:
            assert detecting.wait(3)
            fetched_next.set()
            raise FileNotFoundError("missing")
        return row["id"]

    monkeypatch.setattr(person_scan.CompositeDetector, "from_settings",
                        lambda *_: SimpleNamespace(detect=detect))
    monkeypatch.setattr(person_scan, "EmbeddingEnsemble", lambda *_: None)
    monkeypatch.setattr(person_scan, "load_image_bgr", lambda pid: np.full((2, 2, 3), pid))
    report = person_scan.scan_person(db.conn, Settings(), "personal", 8, fetch)
    assert fetched_next.is_set()
    assert [r["photo_id"] for r in report["findings"]] == [1, 2, 3]
    assert [r["reason"] for r in report["findings"]][::2] == ["No synced face box for this person"] * 2


def test_spread_references_do_not_bias_a_true_match_low():
    # Distinct reference vectors have pairwise cosine 0.6. Their centroid is
    # shorter than one, but the query has cosine 0.75 to its unit direction.
    references = np.zeros((10, 12))
    references[:, 0] = np.sqrt(.6)
    references[np.arange(10), np.arange(1, 11)] = np.sqrt(.4)
    centroid = references.mean(axis=0)
    centroid /= np.linalg.norm(centroid)
    query = .75 * centroid
    query[-1] = np.sqrt(1 - .75**2)
    samples = [(i, i, v) for i, v in enumerate(references)] + [(10, 99, query)]
    assert not any(r['face_id'] == 99 for r in score_faces(samples, .7))


def test_per_photo_means_are_normalized_before_equal_weighting():
    query = np.array([1., 0.])
    samples = [(0, 0, query)]
    for photo in range(1, 4):
        samples.extend([(photo, photo*2, np.array([.6, .8])),
                        (photo, photo*2+1, np.array([.6, -.8]))])
    assert not any(r['face_id'] == 0 for r in score_faces(samples, .9))


def test_rescan_matches_quarter_turned_photo(monkeypatch):
    from types import SimpleNamespace
    from synopticon.pipeline import person_scan

    detection = SimpleNamespace(bbox=(10., 20., 20., 20.))
    detector = SimpleNamespace(detect=lambda _: [detection])
    tags = [dict(syno_face_id=8, person_id=7, x1=.8, y1=.1, x2=.9, y2=.3)]
    monkeypatch.setattr(person_scan, '_aligned_crop', lambda *_: np.zeros((112, 112, 3)))
    monkeypatch.setattr(person_scan, 'fuse', lambda _: np.array([[1., 0.]]))
    ensemble = SimpleNamespace(run=lambda _: (None,))
    samples, issues = person_scan._scan_image(
        np.zeros((200, 100, 3)), tags, 7, 42, detector, ensemble,
        dict(width=100, height=200, orientation=6),
    )
    assert not issues
    assert [(p, f) for p, f, _ in samples] == [(42, 8)]
