from __future__ import annotations

import json

import numpy as np
import pytest

from synopticon.cluster import crossref
from synopticon.config import load_settings


def _norm(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def test_iou_label_matching(db_helpers):
    h = db_helpers
    h.insert_photo("personal", 1)
    # our face normalized [0.1,0.1,0.3,0.3]
    f_match = h.insert_face("personal", 1, 100, 100, 200, 200)
    # our face far away -> no syno match
    f_nomatch = h.insert_face("personal", 1, 700, 700, 100, 100)
    h.insert_syno_face("personal", 1, 1, 5, (0.1, 0.1, 0.3, 0.3))
    h.commit()

    labels = crossref.label_faces(h.conn, load_settings())
    assert labels.get(f_match) == ("personal", 5)
    assert f_nomatch not in labels


def test_photo_level_fallback(db_helpers):
    h = db_helpers
    h.insert_photo("personal", 2)
    f = h.insert_face("personal", 2, 100, 100, 200, 200)  # exactly one face
    h.insert_person_photo("personal", 9, 2)  # exactly one tagged person, no syno_faces
    h.commit()

    labels = crossref.label_faces(h.conn, load_settings())
    assert labels.get(f) == ("personal", 9)


def _core_inputs(face_specs, labels, label_map):
    """face_specs: list of (face_id, vec). Returns args for _crossref_core."""
    face_ids = np.array([fid for fid, _ in face_specs], dtype=np.int64)
    X = np.stack([_norm(v) for _, v in face_specs]).astype(np.float32)
    meta = {
        fid: {"space": "personal", "photo_id": 1000 + i, "bbox_norm": [0.1, 0.1, 0.2, 0.2]}
        for i, (fid, _) in enumerate(face_specs)
    }
    return face_ids, X, np.asarray(labels), label_map, meta


def test_majority_mapping_and_assign_split():
    settings = load_settings()
    # One cluster (labels all 0): 3 labeled A, one near unlabeled (assign),
    # one far unlabeled (low_confidence).
    specs = [
        (1, [1, 0, 0, 0]),
        (2, [1, 0, 0, 0]),
        (3, [1, 0, 0, 0]),
        (4, [1, 0, 0, 0]),          # near -> assign
        (5, [0.4, 0.9, 0, 0]),      # cos ~0.4 -> low_confidence
    ]
    label_map = {1: ("personal", 100), 2: ("personal", 100), 3: ("personal", 100)}
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    assert result.clusters[0].mapped_person == ("personal", 100)
    kinds = {a["payload"]["face_id"]: a["kind"] for a in result.assigns}
    assert kinds[4] == "assign"
    assert kinds[5] == "low_confidence"


def test_no_mapping_below_min_labeled():
    settings = load_settings()
    specs = [(1, [1, 0, 0, 0]), (2, [1, 0, 0, 0])]
    label_map = {1: ("personal", 100), 2: ("personal", 100)}  # only 2 labeled < 3
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0, 0], label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    assert result.clusters[0].mapped_person is None
    assert result.assigns == []


def _loose_cluster():
    # Six mutually orthogonal faces, three of them tagged as one person.
    specs = [(i + 1, np.eye(6)[i]) for i in range(6)]
    label_map = {1: ("personal", 100), 2: ("personal", 100), 3: ("personal", 100)}
    return _core_inputs(specs, [0] * 6, label_map)


def test_incoherent_cluster_maps_to_nobody():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _loose_cluster()
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    info = result.clusters[0]
    assert info.vote_fraction == 1.0
    assert abs(info.cohesion) < 1e-6
    assert info.mapped_person is None
    assert result.assigns == []
    assert result.predicted_person == {}


def test_min_cohesion_switched_off_at_minus_one():
    settings = load_settings()
    settings.crossref.min_cohesion = -1.0
    face_ids, X, labels, lm, meta = _loose_cluster()
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    assert result.clusters[0].mapped_person == ("personal", 100)
    assert {a["payload"]["face_id"] for a in result.assigns} == {4, 5, 6}


def test_cohesion_is_the_mean_pairwise_similarity():
    settings = load_settings()
    specs = [(1, [1, 0, 0]), (2, [0.8, 0.6, 0]), (3, [0.6, 0, 0.8])]
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0, 0, 1], {})
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    assert abs(result.clusters[0].cohesion - 0.8) < 1e-6
    assert result.clusters[1].cohesion is None


def test_merge_from_split_person():
    settings = load_settings()
    # 3 person A + 2 person B in one cluster: both >= merge_vote_fraction 0.3.
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {
        1: ("personal", 10),
        2: ("personal", 10),
        3: ("personal", 10),
        4: ("personal", 20),
        5: ("personal", 20),
    }
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    assert len(result.merges) == 1
    m = result.merges[0]
    pair = tuple(sorted([m["person_key_a"], m["person_key_b"]]))
    assert pair == (("personal", 10), ("personal", 20))


def test_reassign_detected_for_mislabeled_face():
    settings = load_settings()
    # One cluster: 4 labeled X, 1 labeled Y (Synology got it wrong).
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("personal", 200)
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set(),
        syno_face_ids={5: 555},
    )
    assert len(result.reassigns) == 1
    item = result.reassigns[0]
    assert item["person_key"] == ("personal", 100)
    assert item["from_person_key"] == ("personal", 200)
    p = item["payload"]
    assert p["face_id"] == 5
    assert p["syno_face_id"] == 555
    assert p["from_person_id"] == 200
    assert p["person_id"] == 100
    assert p["confidence"] > 0.99
    # Existing semantics untouched: the disputed face still predicts X, and
    # no assigns appear (every face is labeled).
    assert result.predicted_person[5] == ("personal", 100)
    assert result.assigns == []


def test_reassign_requires_loo_support():
    settings = load_settings()
    # 2 X + 1 Y: full mapping holds (2/3 >= 0.6, labeled_total 3 >= min_labeled 3)
    # but excluding the disputed vote leaves 2 < min_labeled -> no reassign.
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 4)]
    label_map = {1: ("personal", 100), 2: ("personal", 100), 3: ("personal", 200)}
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 3, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set(),
        syno_face_ids={3: 555},
    )
    assert result.clusters[0].mapped_person == ("personal", 100)
    assert result.reassigns == []


def test_reassign_skips_photo_fallback_labels():
    settings = load_settings()
    # Same as the detection case, but the mislabeled face has no syno_faces
    # row (photo-level fallback label) -> nothing to separate on the NAS.
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("personal", 200)
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set(),
        syno_face_ids={},
    )
    assert result.reassigns == []


def test_reassign_below_assign_sim_not_emitted():
    settings = load_settings()
    # The Y-labeled face sits in the cluster but is dissimilar to the X
    # members (cos ~0.4 < assign_sim 0.55) -> too weak to contradict Synology.
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 5)]
    specs.append((5, [0.4, 0.9, 0, 0]))
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("personal", 200)
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set(),
        syno_face_ids={5: 555},
    )
    assert result.reassigns == []


def test_reassign_skips_cross_space_moves():
    settings = load_settings()
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("shared", 200)  # Synology label lives in the other space
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set(),
        syno_face_ids={5: 555},
    )
    assert result.reassigns == []


def test_assign_never_targets_a_person_in_another_space():
    settings = load_settings()
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {i: ("personal", 100) for i in range(1, 4)}
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    meta[5]["space"] = "shared"  # unlabelled face from the other library
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set()
    )
    assert result.clusters[0].mapped_person == ("personal", 100)
    assert [a["payload"]["face_id"] for a in result.assigns] == [4]


def test_core_backward_compatible_without_syno_ids():
    settings = load_settings()
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("personal", 200)
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    # Positional call exactly as eval/holdout does it -> no reassign pass.
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())
    assert result.reassigns == []


def test_reassign_from_similarity_evidence():
    settings = load_settings()
    # Cluster 0: 4 X + 1 mislabeled Y. Cluster 1: 2 genuine Y faces far away.
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    specs += [(6, [0, 1, 0, 0]), (7, [0, 1, 0, 0])]
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("personal", 200)
    label_map[6] = ("personal", 200)
    label_map[7] = ("personal", 200)
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5 + [1] * 2, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, person_photos=set(),
        syno_face_ids={5: 555},
    )
    assert len(result.reassigns) == 1
    from_sim = result.reassigns[0]["payload"]["from_similarity"]
    assert from_sim is not None and from_sim < 0.1  # orthogonal to the real Ys

    # Without any other Y-labeled face, the evidence is None.
    label_map2 = {i: ("personal", 100) for i in range(1, 5)}
    label_map2[5] = ("personal", 200)
    face_ids2, X2, labels2, lm2, meta2 = _core_inputs(specs[:5], [0] * 5, label_map2)
    result2 = crossref._crossref_core(
        face_ids2, X2, labels2, lm2, settings, meta2, person_photos=set(),
        syno_face_ids={5: 555},
    )
    assert len(result2.reassigns) == 1
    assert result2.reassigns[0]["payload"]["from_similarity"] is None


def test_run_clustering_reassign_row_and_dedup(db_helpers, tmp_settings):
    h = db_helpers
    h.insert_person("personal", 100, "Alice")
    h.insert_person("personal", 200, "Bob")
    # 5 identical faces in distinct photos; Synology labeled 4 as Alice and
    # one (photo 4) wrongly as Bob.
    for i in range(5):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)  # -> [0.1,0.1,0.3,0.3]
    for fid in range(1, 6):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for photo in range(4):
        h.insert_syno_face("personal", photo + 1, photo, 100, (0.1, 0.1, 0.3, 0.3))
    h.insert_syno_face("personal", 5, 4, 200, (0.1, 0.1, 0.3, 0.3))
    h.commit()

    crossref.run_clustering(h.conn, tmp_settings)
    crossref.run_clustering(h.conn, tmp_settings)  # second run must not duplicate

    import json

    rows = h.conn.execute(
        "SELECT payload_json FROM review_queue WHERE kind = 'reassign'"
    ).fetchall()
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert p["syno_face_id"] == 5
    assert p["from_person_id"] == 200
    assert p["from_person_name"] == "Bob"
    assert p["person_id"] == 100
    assert p["person_name"] == "Alice"


def test_run_clustering_dedup_across_runs(db_helpers, tmp_settings):
    h = db_helpers
    h.insert_person("personal", 100, "Alice")
    # 4 faces of Alice in distinct photos; 3 labeled via syno_faces, 1 unlabeled.
    for i in range(4):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)  # -> [0.1,0.1,0.3,0.3]
    # face_ids are 1..4
    for fid in range(1, 5):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for si, photo in enumerate([0, 1, 2]):
        h.insert_syno_face("personal", si + 1, photo, 100, (0.1, 0.1, 0.3, 0.3))
    h.commit()

    run1 = crossref.run_clustering(h.conn, tmp_settings)
    run2 = crossref.run_clustering(h.conn, tmp_settings)
    assert run1 != run2

    rows = h.conn.execute(
        "SELECT payload_json FROM review_queue WHERE kind IN ('assign','low_confidence')"
    ).fetchall()
    import json

    identities = [
        (json.loads(r["payload_json"])["face_id"], json.loads(r["payload_json"])["person_id"])
        for r in rows
    ]
    # The single unlabeled face (id 4) -> exactly one assign identity, no dupes.
    assert len(identities) == len(set(identities))
    assert (4, 100) in identities


def test_hidden_new_person_is_not_reproposed(db_helpers, tmp_settings):
    """Hiding is the sticky counterpart to rejecting: a hidden cluster must not
    come back on the next run, where a rejected one deliberately does."""
    h = db_helpers
    for i in range(8):  # crossref.new_person_min_photos default
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)
    for fid in range(1, 9):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    h.commit()

    crossref.run_clustering(h.conn, tmp_settings)
    rows = h.conn.execute(
        "SELECT item_id FROM review_queue WHERE kind = 'new_person'"
    ).fetchall()
    assert len(rows) == 1

    h.conn.execute(
        "UPDATE review_queue SET status = 'hidden' WHERE item_id = ?",
        (rows[0]["item_id"],),
    )
    h.conn.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert (
        h.conn.execute(
            "SELECT COUNT(*) AS c FROM review_queue WHERE kind = 'new_person'"
        ).fetchone()["c"]
        == 1
    )

    # A rejected one, by contrast, is offered again.
    h.conn.execute("UPDATE review_queue SET status = 'rejected'")
    h.conn.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert (
        h.conn.execute(
            "SELECT COUNT(*) AS c FROM review_queue WHERE kind = 'new_person'"
        ).fetchone()["c"]
        == 2
    )


def _alice_with_one_untagged_face(h):
    h.insert_person("personal", 100, "Alice")
    for i in range(4):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)
    for fid in range(1, 5):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for si, photo in enumerate([0, 1, 2]):
        h.insert_syno_face("personal", si + 1, photo, 100, (0.1, 0.1, 0.3, 0.3))
    h.commit()


def _count(h, where):
    return h.conn.execute(
        f"SELECT COUNT(*) AS c FROM review_queue WHERE {where}"
    ).fetchone()["c"]


def test_hidden_assign_is_not_reproposed(db_helpers, tmp_settings):
    h = db_helpers
    _alice_with_one_untagged_face(h)
    kinds = "kind IN ('assign','low_confidence')"

    crossref.run_clustering(h.conn, tmp_settings)
    assert _count(h, kinds) == 1

    h.conn.execute(f"UPDATE review_queue SET status = 'hidden' WHERE {kinds}")
    h.conn.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert _count(h, kinds) == 1

    h.conn.execute(f"UPDATE review_queue SET status = 'rejected' WHERE {kinds}")
    h.conn.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert _count(h, kinds) == 2


def test_hidden_merge_is_not_reproposed(db_helpers, tmp_settings):
    h = db_helpers
    _split_person_cluster(h, "Alice", "Bob")
    merges = "kind LIKE 'merge%'"

    crossref.run_clustering(h.conn, tmp_settings)
    assert _count(h, merges) == 1

    h.conn.execute(f"UPDATE review_queue SET status = 'hidden' WHERE {merges}")
    h.conn.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert _count(h, merges) == 1

    h.conn.execute(f"UPDATE review_queue SET status = 'rejected' WHERE {merges}")
    h.conn.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert _count(h, merges) == 2


def test_hidden_pair_blocks_both_assign_and_reassign(db_helpers):
    """Hiding says "this face is not P" whatever Synology holds for the face, so
    the pair must not come back as the other kind either. An open row stays
    within its own kind."""
    h = db_helpers
    rows = [
        ("reassign", "hidden", {"face_id": 1, "person_id": 10}),
        ("low_confidence", "hidden", {"face_id": 2, "person_id": 20}),
        ("assign", "pending", {"face_id": 3, "person_id": 30}),
        ("reassign", "pending", {"face_id": 4, "person_id": 40}),
    ]
    for kind, status, payload in rows:
        h.conn.execute(
            "INSERT INTO review_queue (kind, status, payload_json, created_at) "
            "VALUES (?,?,?,?)",
            (kind, status, json.dumps(payload), "2026-01-01T00:00:00"),
        )
    h.conn.commit()

    seen = crossref._existing_identities(h.conn)
    assert {(1, 10), (2, 20)} <= seen["assign"]
    assert {(1, 10), (2, 20)} <= seen["reassign"]
    assert (3, 30) in seen["assign"] and (3, 30) not in seen["reassign"]
    assert (4, 40) in seen["reassign"] and (4, 40) not in seen["assign"]


def test_new_person_needs_photos_not_just_faces(db_helpers, tmp_settings):
    """Enough faces, too few photos: a burst of one moment is not a person."""
    h = db_helpers
    for photo in range(2):
        h.insert_photo("personal", photo)
        for n in range(5):
            h.insert_face("personal", photo, 100 * n, 100, 80, 80)
    for fid in range(1, 11):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    h.commit()

    crossref.run_clustering(h.conn, tmp_settings)
    assert (
        h.conn.execute(
            "SELECT COUNT(*) AS c FROM review_queue WHERE kind = 'new_person'"
        ).fetchone()["c"]
        == 0
    )

    tmp_settings.crossref.new_person_min_photos = 2
    crossref.run_clustering(h.conn, tmp_settings)
    row = h.conn.execute(
        "SELECT payload_json FROM review_queue WHERE kind = 'new_person'"
    ).fetchone()
    assert row is not None
    import json

    payload = json.loads(row["payload_json"])
    assert payload["size"] == 10
    assert payload["photo_count"] == 2


def test_retargeted_assign_does_not_resurrect_the_old_suggestion(
    db_helpers, tmp_settings
):
    import json

    h = db_helpers
    h.insert_person("personal", 100, "Alice")
    h.insert_person("personal", 200, "Bob")
    for i in range(4):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)
    for fid in range(1, 5):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for si, photo in enumerate([0, 1, 2]):
        h.insert_syno_face("personal", si + 1, photo, 100, (0.1, 0.1, 0.3, 0.3))
    h.commit()

    crossref.run_clustering(h.conn, tmp_settings)
    row = h.conn.execute(
        "SELECT item_id, payload_json FROM review_queue WHERE kind = 'assign'"
    ).fetchone()
    payload = json.loads(row["payload_json"])
    assert (payload["face_id"], payload["person_id"]) == (4, 100)

    # A human says "no, that's Bob" — the (4, 100) identity now exists nowhere.
    from synopticon.review import queries

    queries.retarget_item(h.conn, row["item_id"], "personal", 200, "Bob")

    crossref.run_clustering(h.conn, tmp_settings)
    identities = [
        (json.loads(r["payload_json"])["face_id"], json.loads(r["payload_json"])["person_id"])
        for r in h.conn.execute(
            "SELECT payload_json FROM review_queue WHERE kind IN ('assign','low_confidence')"
        )
    ]
    assert identities == [(4, 200)]


def test_open_suggestion_blocks_the_same_person_on_another_face_of_its_photo(
    db_helpers, tmp_settings
):
    import json

    h = db_helpers
    h.insert_person("personal", 100, "Alice")
    for i in range(4):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)
    for fid in range(1, 5):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for si, photo in enumerate([0, 1, 2]):
        h.insert_syno_face("personal", si + 1, photo, 100, (0.1, 0.1, 0.3, 0.3))
    h.commit()
    crossref.run_clustering(h.conn, tmp_settings)  # pending (4, Alice) on photo 3

    # A second untagged Alice-like face turns up on that same photo.
    h.insert_face("personal", 3, 500, 500, 600, 600)
    h.insert_embedding(5, "arcface", [1.0, 0.0, 0.0, 0.0])
    h.commit()

    def queued():
        return sorted(
            json.loads(r["payload_json"])["face_id"]
            for r in h.conn.execute(
                "SELECT payload_json FROM review_queue WHERE kind IN ('assign','low_confidence')"
            )
        )

    crossref.run_clustering(h.conn, tmp_settings)
    assert queued() == [4]

    # Hiding (4, Alice) says face 4 is not Alice, so face 5 is fair game.
    h.conn.execute("UPDATE review_queue SET status = 'hidden'")
    h.commit()
    crossref.run_clustering(h.conn, tmp_settings)
    assert queued() == [4, 5]


def _split_person_cluster(h, name_a, name_b):
    """5 identical faces in one cluster: 3 labeled person 10, 2 labeled person 20."""
    h.insert_person("personal", 10, name_a)
    h.insert_person("personal", 20, name_b)
    for i in range(5):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)  # -> [0.1,0.1,0.3,0.3]
    for fid in range(1, 6):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for photo in range(3):  # 3 faces -> person 10 (majority)
        h.insert_syno_face("personal", photo + 1, photo, 10, (0.1, 0.1, 0.3, 0.3))
    for photo in (3, 4):  # 2 faces -> person 20
        h.insert_syno_face("personal", photo + 1, photo, 20, (0.1, 0.1, 0.3, 0.3))
    h.commit()


def test_run_clustering_named_merge_gets_distinct_kind(db_helpers, tmp_settings):
    # Both split persons are named -> the merge is the dangerous 'merge_named'.
    h = db_helpers
    _split_person_cluster(h, "Alice", "Bob")
    crossref.run_clustering(h.conn, tmp_settings)

    rows = h.conn.execute(
        "SELECT kind FROM review_queue WHERE kind LIKE 'merge%'"
    ).fetchall()
    assert [r["kind"] for r in rows] == ["merge_named"]


def test_run_clustering_unnamed_side_stays_plain_merge(db_helpers, tmp_settings):
    # One side unnamed -> ordinary 'merge', not 'merge_named'.
    h = db_helpers
    _split_person_cluster(h, "Alice", None)
    crossref.run_clustering(h.conn, tmp_settings)

    rows = h.conn.execute(
        "SELECT kind FROM review_queue WHERE kind LIKE 'merge%'"
    ).fetchall()
    assert [r["kind"] for r in rows] == ["merge"]


def test_disabled_proposal_kinds_are_not_queued(db_helpers, tmp_settings):
    h = db_helpers
    _split_person_cluster(h, "Alice", "Bob")
    tmp_settings.crossref.proposal_kinds = ["merge", "new_person"]
    crossref.run_clustering(h.conn, tmp_settings)
    assert h.conn.execute("SELECT COUNT(*) AS c FROM review_queue").fetchone()["c"] == 0

    # Nothing was recorded for the suppressed kind, so enabling it proposes it.
    tmp_settings.crossref.proposal_kinds = ["merge_named"]
    crossref.run_clustering(h.conn, tmp_settings)
    rows = h.conn.execute("SELECT kind FROM review_queue").fetchall()
    assert [r["kind"] for r in rows] == ["merge_named"]


def _hidden_target_cluster(h):
    """One cluster mapped to hidden person 100: four faces tagged 100, one tagged
    (visible) Bob 200 and one untagged, all identical."""
    h.insert_person("personal", 100, None, show=0)
    h.insert_person("personal", 200, "Bob", show=1)
    for i in range(6):
        h.insert_photo("personal", i)
        h.insert_face("personal", i, 100, 100, 200, 200)  # -> [0.1,0.1,0.3,0.3]
    for fid in range(1, 7):
        h.insert_embedding(fid, "arcface", [1.0, 0.0, 0.0, 0.0])
    for photo in range(4):
        h.insert_syno_face("personal", photo + 1, photo, 100, (0.1, 0.1, 0.3, 0.3))
    h.insert_syno_face("personal", 5, 4, 200, (0.1, 0.1, 0.3, 0.3))
    h.commit()


def _queued(h):
    return sorted(
        (r["kind"], json.loads(r["payload_json"])["person_id"])
        for r in h.conn.execute("SELECT kind, payload_json FROM review_queue")
    )


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("suggest", [("assign", 100), ("reassign", 100)]),
        ("confident_only", [("assign", 100), ("reassign", 100)]),
        ("skip", []),
    ],
)
def test_hidden_persons_mode_filters_confident_suggestions(
    db_helpers, tmp_settings, mode, expected
):
    h = db_helpers
    _hidden_target_cluster(h)
    tmp_settings.crossref.hidden_persons = mode
    crossref.run_clustering(h.conn, tmp_settings)
    assert _queued(h) == expected


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("suggest", [("low_confidence", 100), ("reassign", 100)]),
        ("confident_only", [("reassign", 100)]),
        ("skip", []),
    ],
)
def test_hidden_persons_mode_filters_low_confidence(
    db_helpers, tmp_settings, mode, expected
):
    h = db_helpers
    _hidden_target_cluster(h)
    # Above any reachable similarity, so the untagged face lands in low_confidence.
    tmp_settings.crossref.assign_sim = 2.0
    tmp_settings.crossref.hidden_persons = mode
    crossref.run_clustering(h.conn, tmp_settings)
    assert _queued(h) == expected


def test_suggestions_skipped_for_a_hidden_person_are_not_recorded(
    db_helpers, tmp_settings
):
    h = db_helpers
    _hidden_target_cluster(h)
    tmp_settings.crossref.hidden_persons = "skip"
    crossref.run_clustering(h.conn, tmp_settings)
    assert _queued(h) == []

    tmp_settings.crossref.hidden_persons = "suggest"
    crossref.run_clustering(h.conn, tmp_settings)
    assert _queued(h) == [("assign", 100), ("reassign", 100)]


def test_skip_keeps_merges_and_moves_out_of_a_hidden_person(db_helpers, tmp_settings):
    h = db_helpers
    _split_person_cluster(h, "Alice", None)
    h.conn.execute("UPDATE persons SET show = 0 WHERE id = 20")
    h.commit()
    tmp_settings.crossref.hidden_persons = "skip"
    crossref.run_clustering(h.conn, tmp_settings)

    rows = h.conn.execute("SELECT kind, payload_json FROM review_queue").fetchall()
    kinds = sorted(r["kind"] for r in rows)
    assert kinds == ["merge", "reassign", "reassign"]
    for r in rows:
        if r["kind"] == "reassign":
            p = json.loads(r["payload_json"])
            assert (p["from_person_id"], p["person_id"]) == (20, 10)


def test_migration_0005_reclassifies_pending_named_merges(tmp_path):
    import json
    from pathlib import Path

    from synopticon.db import store

    conn = store.connect(tmp_path / "db.sqlite")
    named = json.dumps({"person_a": {"name": "A"}, "person_b": {"name": "B"}})
    half = json.dumps({"person_a": {"name": "A"}, "person_b": {"name": ""}})
    for status in ("pending", "approved", "applied", "rejected"):
        conn.execute(
            "INSERT INTO review_queue (kind, payload_json, status, created_at) "
            "VALUES ('merge', ?, ?, 0)",
            (named, status),
        )
    conn.execute(
        "INSERT INTO review_queue (kind, payload_json, status, created_at) "
        "VALUES ('merge', ?, 'pending', 0)",
        (half,),
    )
    conn.commit()

    sql = (
        Path(store.__file__).parent / "migrations" / "0005_split_merge_named.sql"
    ).read_text()
    conn.executescript(sql)

    reclassified = {
        r["status"]
        for r in conn.execute("SELECT status FROM review_queue WHERE kind = 'merge_named'")
    }
    # Only un-applied both-named rows move; historical + half-named stay 'merge'.
    assert reclassified == {"pending", "approved"}
    assert conn.execute(
        "SELECT COUNT(*) c FROM review_queue WHERE kind = 'merge'"
    ).fetchone()["c"] == 3


# --------------------------------------------------------------------------- #
# Nearest person: untagged faces stranded outside every mapped cluster
# --------------------------------------------------------------------------- #
_A, _B = ("personal", 100), ("personal", 200)


def _stranded_inputs(extra_specs, extra_labels):
    """Cluster 0 is three tagged A faces, cluster 1 three tagged B faces; the
    extra faces follow with the cluster labels given."""
    specs = [
        (1, [1, 0, 0, 0]),
        (2, [1, 0.05, 0, 0]),
        (3, [1, 0, 0.05, 0]),
        (4, [0, 1, 0, 0]),
        (5, [0.05, 1, 0, 0]),
        (6, [0, 1, 0.05, 0]),
        *extra_specs,
    ]
    label_map = {1: _A, 2: _A, 3: _A, 4: _B, 5: _B, 6: _B}
    return _core_inputs(specs, [0, 0, 0, 1, 1, 1, *extra_labels], label_map)


def _nearest(result):
    return {
        a["payload"]["face_id"]: a for a in result.assigns if "nearest_person" in a["payload"]
    }


def test_stranded_face_is_attributed_to_its_nearest_person():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [2])
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert result.clusters[2].mapped_person is None
    item = _nearest(result)[7]
    assert item["kind"] == "low_confidence"
    assert item["person_key"] == _A
    assert item["payload"]["person_id"] == 100
    assert item["confidence"] > 0.9
    assert item["payload"]["nearest_person"]["runner_up_person_id"] == 200
    assert result.predicted_person[7] == _A


def test_look_alike_between_two_people_is_not_attributed():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 1, 0, 0])], [2])
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert 7 not in _nearest(result)
    assert 7 not in result.predicted_person


def test_faces_in_a_mapped_cluster_are_left_to_the_cluster():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [0])
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert [a["payload"]["face_id"] for a in result.assigns] == [7]
    assert 7 not in _nearest(result)


def test_already_tagged_photo_is_predicted_but_not_proposed():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [2])
    tagged = {("personal", 100, meta[7]["photo_id"])}
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, tagged)

    assert 7 not in _nearest(result)
    assert result.predicted_person[7] == _A


@pytest.mark.parametrize("cluster", [0, 2], ids=["mapped_cluster", "nearest_person"])
def test_predicted_face_carries_the_confidence_its_assign_would(cluster):
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [cluster])
    proposed = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())
    tagged = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, {("personal", 100, meta[7]["photo_id"])}
    )

    [assign] = [a for a in proposed.assigns if a["payload"]["face_id"] == 7]
    assert proposed.predicted_confidence == {7: assign["confidence"]}
    assert tagged.predicted_confidence == {7: assign["confidence"]}


def test_one_proposal_per_person_per_photo():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs(
        [(7, [1, 0.3, 0, 0]), (8, [1, 0.1, 0, 0])], [2, 3]
    )
    meta[8]["photo_id"] = meta[7]["photo_id"]
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert list(_nearest(result)) == [8]  # the closer of the two
    assert result.predicted_person[7] == result.predicted_person[8] == _A


def test_mapped_cluster_proposes_one_face_per_photo():
    settings = load_settings()
    specs = [
        (1, [1, 0, 0, 0]),
        (2, [1, 0, 0, 0]),
        (3, [1, 0, 0, 0]),
        (4, [1, 0.3, 0, 0]),
        (5, [1, 0.1, 0, 0]),  # closer to A than face 4
    ]
    label_map = {1: _A, 2: _A, 3: _A}
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    meta[5]["photo_id"] = meta[4]["photo_id"]
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert [a["payload"]["face_id"] for a in result.assigns] == [5]
    assert result.predicted_person[4] == result.predicted_person[5] == _A


def test_cluster_and_nearest_person_never_propose_one_person_twice_on_a_photo():
    settings = load_settings()
    extra = [(7, [1, 0.3, 0, 0]), (8, [1, 0.1, 0, 0])]
    face_ids, X, labels, lm, meta = _stranded_inputs(extra, [0, 2])  # 7 mapped, 8 stranded
    apart = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())
    by_face = {a["payload"]["face_id"]: a for a in apart.assigns}
    assert "nearest_person" not in by_face[7]["payload"]
    assert "nearest_person" in by_face[8]["payload"]

    meta[8]["photo_id"] = meta[7]["photo_id"]
    together = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    [kept] = together.assigns
    winner = max((by_face[7], by_face[8]), key=lambda a: a["confidence"])
    assert kept["payload"]["face_id"] == winner["payload"]["face_id"]


def test_reassign_skipped_when_target_already_on_the_photo():
    settings = load_settings()
    # As test_reassign_detected_for_mislabeled_face, but Synology already has
    # X on another face of face 5's photo: moving 5 would tag X twice.
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 6)]
    label_map = {i: ("personal", 100) for i in range(1, 5)}
    label_map[5] = ("personal", 200)
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 5, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta,
        person_photos={("personal", 100, meta[5]["photo_id"])},
        syno_face_ids={5: 555},
    )
    assert result.reassigns == []


def test_stranded_face_is_never_attributed_across_spaces():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [2])
    meta[7]["space"] = "shared"
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert _nearest(result) == {}


def test_nearest_person_switched_off_at_similarity_one():
    settings = load_settings()
    settings.crossref.nearest_person_sim = 1.0
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [2])
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert _nearest(result) == {}
    assert 7 not in result.predicted_person


def test_unlisted_person_is_never_a_target():
    """Synology's unlisted one-face persons label our faces but are no target:
    their single best match would outbid every listed person."""
    settings = load_settings()
    unlisted = ("personal", 999)
    face_ids, X, labels, lm, meta = _stranded_inputs(
        [(7, [1, 0.3, 0, 0]), (8, [1, 0.3, 0, 0])], [2, 3]
    )
    lm[8] = unlisted
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(), known_persons={_A, _B}
    )

    assert _nearest(result)[7]["person_key"] == _A


def test_yolo_only_faces_are_neither_probe_nor_reference():
    """Unconfirmed detections share one region of embedding space: a person
    Synology filled with them would otherwise attract every stranded one."""
    settings = load_settings()
    junk = [0, 0, 0, 1]
    face_ids, X, labels, lm, meta = _stranded_inputs(
        [
            (7, junk), (8, junk), (9, junk),  # person C's tags, all YOLO-only
            (10, [0, 0, 0.1, 1]),  # stranded YOLO-only face
            (11, [0, 0.05, 0.1, 1]),  # stranded face SCRFD confirmed
        ],
        [2, 2, 2, 3, 4],
    )
    for fid in (7, 8, 9, 10):
        meta[fid]["detector"] = "yolo"
    meta[11]["detector"] = "merged"
    lm.update({7: ("personal", 300), 8: ("personal", 300), 9: ("personal", 300)})
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert _nearest(result) == {}
    assert 10 not in result.predicted_person
    assert 11 not in result.predicted_person


# --------------------------------------------------------------------------- #
# Unlisted persons: they vote in merges, never as a target
# --------------------------------------------------------------------------- #
def test_unlisted_votes_do_not_dilute_a_listed_majority():
    settings = load_settings()
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 8)]
    label_map = {1: _A, 2: _A, 3: _A, 4: ("personal", 901), 5: ("personal", 902),
                 6: ("personal", 903)}
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 7, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(),
        syno_face_ids={4: 44, 5: 55, 6: 66}, known_persons={_A},
    )

    assert result.clusters[0].mapped_person == _A
    assert [a["payload"]["face_id"] for a in result.assigns] == [7]
    assert sorted(r["payload"]["face_id"] for r in result.reassigns) == [4, 5, 6]
    assert {r["person_key"] for r in result.reassigns} == {_A}


def test_unlisted_majority_maps_nothing_but_still_merges():
    settings = load_settings()
    hidden = ("personal", 900)
    specs = [(i, [1, 0, 0, 0]) for i in range(1, 7)]
    label_map = {1: hidden, 2: hidden, 3: hidden, 4: _A, 5: _A}
    face_ids, X, labels, lm, meta = _core_inputs(specs, [0] * 6, label_map)
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(), known_persons={_A},
    )

    assert result.clusters[0].mapped_person is None
    assert all(a["person_key"] != hidden for a in result.assigns)
    assert {(m["person_key_a"], m["person_key_b"]) for m in result.merges} == {(_A, hidden)}


def test_face_held_by_an_unlisted_person_is_reassigned_to_its_nearest_person():
    settings = load_settings()
    hidden = ("personal", 900)
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.3, 0, 0])], [2])
    lm[7] = hidden
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(),
        syno_face_ids={7: 77}, known_persons={_A, _B},
    )

    (item,) = result.reassigns
    assert item["kind"] == "reassign"
    assert (item["from_person_key"], item["person_key"]) == (hidden, _A)
    assert item["payload"]["syno_face_id"] == 77
    assert item["payload"]["from_similarity"] is None
    assert item["payload"]["nearest_person"]["runner_up_person_id"] == 200
    assert 7 not in _nearest(result)


def test_plainly_wrong_listed_tag_is_reassigned():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.1, 0, 0])], [2])
    lm[7] = _B
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(),
        syno_face_ids={7: 77}, known_persons={_A, _B},
    )

    (item,) = result.reassigns
    assert (item["from_person_key"], item["person_key"]) == (_B, _A)
    assert item["payload"]["from_similarity"] < 0.2


def test_tag_its_cluster_agrees_with_is_left_alone():
    settings = load_settings()
    face_ids, X, labels, lm, meta = _stranded_inputs([(7, [1, 0.1, 0, 0])], [1])
    lm[7] = _B
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(),
        syno_face_ids={7: 77}, known_persons={_A, _B},
    )

    assert result.clusters[1].mapped_person == _B
    assert result.reassigns == []


def test_person_with_too_few_tags_is_not_a_target():
    settings = load_settings()
    small = ("personal", 300)
    face_ids, X, labels, lm, meta = _stranded_inputs(
        [(7, [0, 0, 1, 0]), (8, [0, 0, 1, 0.05]), (9, [0, 0, 1, 0.1])], [2, 2, 3]
    )
    lm.update({7: small, 8: small})
    result = crossref._crossref_core(face_ids, X, labels, lm, settings, meta, set())

    assert 9 not in _nearest(result)


@pytest.mark.parametrize("grouped", [True, False])
def test_withheld_annotation_cannot_be_proposed_as_a_new_assignment(grouped):
    settings = load_settings(detection={"validate_annotations": True})
    specs = [(i, [1, 0]) for i in range(1, 6)]
    trusted = {i: ("personal", 10) for i in range(1, 4)}
    ids, X, labels, lm, meta = _core_inputs(specs, [0, 0, 0, 0, 0] if grouped else list(range(5)), trusted)
    result = crossref._crossref_core(
        ids, X, labels, lm, settings, meta, set(), syno_face_ids={4: 104},
    )
    assert [item["payload"]["face_id"] for item in result.assigns] == [5]
    assert not result.reassigns


@pytest.mark.parametrize(
    "case, expected, reassigned",
    [
        ("strong_disagreement", True, False),
        ("disabled", False, False),
        ("sparse", False, False),
        ("withheld_peer", False, False),
        ("same_day_burst", False, False),
        ("same_photo", False, False),
        ("child_years_apart", False, False),
        ("old_child_group_with_one_recent_example", False, False),
        ("lookalike_with_close_current_reference", False, False),
        ("occluded_probe", False, False),
        ("no_cluster_corroboration", False, False),
        ("actual_reassignment", False, True),
    ],
)
def test_identity_disagreement_requires_independent_corroboration(case, expected, reassigned):
    current = ("personal", 10)
    other = ("personal", 20)
    specs = [(i, [1, 0, 0]) for i in range(1, 6)] + [(i, [0, 1, 0]) for i in range(6, 9)]
    cluster_ids = [0] * 5 + [1] * 3
    label_map = {i: current for i in range(1, 7)}
    syno_ids = {i: 100 + i for i in label_map}
    if case == "withheld_peer":
        syno_ids[7] = 107
    if case == "sparse":
        del label_map[3], label_map[4], label_map[5]
        del syno_ids[3], syno_ids[4], syno_ids[5]
    if case == "actual_reassignment":
        specs += [(i, [0, 1, 0]) for i in range(9, 12)]
        cluster_ids += [1] * 3
        label_map.update({i: other for i in range(7, 12)})
        syno_ids.update({i: 100 + i for i in range(7, 12)})
    if case == "no_cluster_corroboration":
        cluster_ids[6:] = [2, 3]
    if case == "lookalike_with_close_current_reference":
        specs[4] = (5, [0.65, 0.75, 0])

    face_ids, X, labels, lm, meta = _core_inputs(specs, cluster_ids, label_map)
    for i, m in meta.items():
        m.update(taken_at=(19000 + 7 * i) * 86400, reliable_face=True)
    if case == "same_day_burst":
        for i in range(1, 6):
            meta[i]["taken_at"] = 19000 * 86400
    if case == "same_photo":
        for i in range(1, 6):
            meta[i]["photo_id"] = meta[6]["photo_id"]
    if case in ("child_years_apart", "old_child_group_with_one_recent_example"):
        for i in range(1, 6 if case == "child_years_apart" else 5):
            meta[i]["taken_at"] -= 3 * 365 * 86400
    if case == "occluded_probe":
        meta[6]["reliable_face"] = False

    settings = load_settings(crossref={"flag_identity_disagreements": case != "disabled"})
    result = crossref._crossref_core(
        face_ids, X, labels, lm, settings, meta, set(), syno_face_ids=syno_ids
    )
    assert bool(result.identity_disagreements) == expected
    assert bool(result.reassigns) == reassigned
    if expected:
        (item,) = result.identity_disagreements
        assert item["syno_face_id"] == 106
        assert item["current_person_id"] == 10
        assert item["reference_face_ids"] == [1, 2, 3, 4, 5]
        assert item["peer_face_ids"] == [7, 8]
        assert item["max_current_cosine"] == 0
        assert "person_id" not in item
        assert all(row["payload"]["face_id"] != 6 for row in result.assigns)


def test_disagreement_report_stays_out_of_decisions(db_helpers, tmp_settings, monkeypatch):
    import json

    from synopticon.cluster.identity_review import has_front_facing_landmarks
    from synopticon.review.report import generate

    h = db_helpers
    h.insert_person("personal", 10, "Current identity")
    landmarks = np.array([[120, 130], [160, 130], [140, 148], [125, 165], [155, 165]], dtype=np.float32)
    assert has_front_facing_landmarks(landmarks)
    profile = landmarks.copy()
    profile[2, 0] = 155
    assert not has_front_facing_landmarks(profile)
    for i in range(1, 9):
        h.insert_photo("personal", i)
        h.conn.execute("UPDATE photos SET time = ? WHERE id = ?", ((19000 + 7 * i) * 86400, i))
        fid = h.insert_face("personal", i, 100, 100, 100, 100)
        h.conn.execute(
            "UPDATE faces SET detector = 'scrfd', det_score = .9, landmarks = ? WHERE face_id = ?",
            (landmarks.tobytes(), fid),
        )
        if i <= 6:
            h.insert_syno_face("personal", i + 100, i, 10, (0.1, 0.1, 0.2, 0.2))
    h.commit()
    X = np.array([[1., 0.]] * 5 + [[0., 1.]] * 3, dtype=np.float32)
    monkeypatch.setattr(crossref.graph, "load_fused", lambda *_: (np.arange(1, 9), X))
    monkeypatch.setattr(crossref.graph, "build_or_load_graph", lambda *_: (None, None))
    monkeypatch.setattr(crossref, "_cluster_labels", lambda *_: np.array([0] * 5 + [1] * 3))
    tmp_settings.crossref.flag_identity_disagreements = True
    run = crossref.run_clustering(h.conn, tmp_settings)
    report = generate(h.conn, tmp_settings, run)
    assert "Existing identity disagreements (1)" in report.read_text()
    assert "Synology annotation 106" in report.read_text()
    assert "Current identity" in report.read_text()
    assert "Closest match to another photo of this person · score 0.000" in report.read_text()
    assert "higher means a closer match" in report.read_text()
    assert "two untagged faces" in report.read_text()
    assert report.with_name("decisions.jsonl").read_text() == ""
    assert h.conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 0

    h.conn.execute(
        "INSERT INTO review_queue (run_id, kind, payload_json, created_at) VALUES (?, 'reassign', ?, 0)",
        (run, json.dumps({"space": "personal", "face_id": 6, "syno_face_id": 106,
                          "from_person_id": 10, "person_id": 20})),
    )
    h.commit()
    next_run = crossref.run_clustering(h.conn, tmp_settings)
    assert "Existing identity disagreements" not in generate(h.conn, tmp_settings, next_run).read_text()
