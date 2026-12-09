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
