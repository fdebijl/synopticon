from __future__ import annotations

import numpy as np
import pytest

from synopticon.eval import holdout


def test_perfect_clustering_recovers(db_helpers, tmp_settings):
    h = db_helpers
    # Two persons, 5 faces each, well-separated embeddings, all labeled.
    persons = {1: [1.0, 0.0, 0.0, 0.0], 2: [0.0, 1.0, 0.0, 0.0]}
    for pid, name in ((1, "Alice"), (2, "Bob")):
        h.insert_person("personal", pid, name)

    photo_id = 0
    syno_id = 0
    face_id = 0
    for pid, vec in persons.items():
        for _ in range(5):
            h.insert_photo("personal", photo_id)
            fid = h.insert_face("personal", photo_id, 100, 100, 200, 200)
            face_id = fid
            h.insert_embedding(fid, "arcface", vec)
            syno_id += 1
            h.insert_syno_face("personal", syno_id, photo_id, pid, (0.1, 0.1, 0.3, 0.3))
            photo_id += 1
    h.commit()

    metrics = holdout.run_holdout(h.conn, tmp_settings, mask_fraction=0.2, seed=42)

    assert metrics["recovery_recall"] >= 0.99
    assert metrics["bcubed_f1"] >= 0.99
    assert metrics["pairwise_f1"] >= 0.99
    assert metrics["merge_false_positives"] == 0


def test_grid_search_writes_csv(db_helpers, tmp_settings):
    h = db_helpers
    for pid in (1, 2):
        h.insert_person("personal", pid, f"P{pid}")
    vecs = {1: [1.0, 0.0, 0.0, 0.0], 2: [0.0, 1.0, 0.0, 0.0]}
    photo_id = 0
    syno_id = 0
    for pid, vec in vecs.items():
        for _ in range(4):
            h.insert_photo("personal", photo_id)
            fid = h.insert_face("personal", photo_id, 100, 100, 200, 200)
            h.insert_embedding(fid, "arcface", vec)
            syno_id += 1
            h.insert_syno_face("personal", syno_id, photo_id, pid, (0.1, 0.1, 0.3, 0.3))
            photo_id += 1
    h.commit()

    grid = {"edge_threshold": [0.4, 0.6], "majority": [0.6]}
    rows = holdout.grid_search(h.conn, tmp_settings, grid, mask_fraction=0.2, seed=1, by_source=True)
    assert len(rows) == 2
    csv_path = tmp_settings.storage.data_dir / "eval_grid.csv"
    header = csv_path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert {"cluster_count_at_0.50", "nearest_coverage_at_0.95"} <= set(header)
    assert {"precision_at_0.50", "coverage_at_0.95"} <= set(header)


def test_precision_rises_and_coverage_falls_with_the_confidence_floor(db_helpers, tmp_settings):
    h = db_helpers
    photo = syno = 0
    # B and C are alike enough (0.8) to share one cluster, which maps to B.
    for pid, vec, n in ((1, [1.0, 0.0, 0.0, 0.0], 5), (2, [0.0, 1.0, 0.0, 0.0], 6),
                        (3, [0.0, 0.8, 0.6, 0.0], 4)):
        h.insert_person("personal", pid, f"P{pid}")
        for _ in range(n):
            h.insert_photo("personal", photo)
            fid = h.insert_face("personal", photo, 100, 100, 200, 200)
            h.insert_embedding(fid, "arcface", vec)
            syno += 1
            h.insert_syno_face("personal", syno, photo, pid, (0.1, 0.1, 0.3, 0.3))
            photo += 1
    h.commit()

    m = holdout.run_holdout(h.conn, tmp_settings, mask_fraction=0.4, seed=42)

    # Two masked faces each: A's recovered at 1.0, B's at 0.93, C's mistaken for B at 0.87.
    assert m["precision_at_0.50"] == pytest.approx(4 / 6)
    assert m["precision_at_0.90"] == m["precision_at_0.95"] == 1.0
    coverage = [m[f"coverage_at_{t}"] for t in ("0.50", "0.85", "0.90", "0.95")]
    assert coverage == pytest.approx([1, 1, 4 / 6, 2 / 6])


def test_sources_include_predictions_suppressed_by_photo_tags(db_helpers, tmp_settings, monkeypatch):
    h = db_helpers
    for pid, vec in enumerate(([1., 0.], [0., 1.]), 1):
        h.insert_person("personal", pid, f"P{pid}")
        for i in range(5):
            photo = 5 * pid + i
            h.insert_photo("personal", photo)
            fid = h.insert_face("personal", photo, 100, 100, 200, 200)
            h.insert_embedding(fid, "arcface", vec)
            h.insert_person_photo("personal", pid, photo)
    h.commit()
    # Only the first person has a mapped cluster. The second relies on nearest.
    monkeypatch.setattr(holdout.crossref, "_cluster_labels",
                        lambda *_: np.array([0] * 5 + [1, 2, 3, 4, 5]))
    tmp_settings.crossref.nearest_person_sim = 0.7
    pooled = holdout.run_holdout(h.conn, tmp_settings)
    m = holdout.run_holdout(h.conn, tmp_settings, by_source=True)
    assert "cluster_count_at_0.90" not in pooled
    assert {k: m[k] for k in pooled} == pooled
    for source in ("cluster", "nearest"):
        assert m[f"{source}_count_at_0.90"] == 1
        assert m[f"{source}_precision_at_0.90"] == 1.0
        assert m[f"{source}_coverage_at_0.90"] == 0.5


def test_source_precision_is_local_but_recall_uses_all_corrupted_tags():
    scores = {"cluster": [(0.9, True)], "nearest": [(0.9, False), (0.8, True)]}
    m = holdout.source_metrics(scores, 4, measure="recall")
    assert m["cluster_precision_at_0.90"] == 1
    assert m["nearest_precision_at_0.90"] == 0
    assert m["nearest_precision_at_0.80"] == 0.5
    assert m["nearest_recall_at_0.80"] == 0.25
    assert m["nearest_precision_at_0.95"] is None
    empty = holdout.source_metrics({}, 0, measure="coverage")
    assert empty["cluster_coverage_at_0.90"] is None
