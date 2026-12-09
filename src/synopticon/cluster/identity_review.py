"""Read-only evidence against an existing face label."""

from collections import defaultdict
from itertools import combinations

import numpy as np

from ..db import store

_MIN_REFERENCE_DAYS = 4
_MAX_REFERENCE_DISTANCE_DAYS = 365
_MAX_CLOSE_REFERENCE_DISTANCE_DAYS = 90
_MAX_CURRENT_SIMILARITY = 0.25


def has_front_facing_landmarks(points):
    """Use a conservative geometry gate for pose-sensitive negative evidence."""
    if points.size != 10 or not np.isfinite(points).all():
        return False
    left_eye, right_eye, nose, left_mouth, right_mouth = points.reshape(5, 2)
    eyes = right_eye - left_eye
    width_squared = float(eyes @ eyes)
    if width_squared <= 0:
        return False
    nose_position = float((nose - left_eye) @ eyes) / width_squared
    down = np.array([-eyes[1], eyes[0]])
    nose_depth = float((nose - left_eye) @ down) / width_squared
    mouth_depth = float(((left_mouth + right_mouth) / 2 - left_eye) @ down) / width_squared
    return 0.25 <= nose_position <= 0.75 and 0.15 <= nose_depth < mouth_depth <= 1.5


def add_face_quality(conn, face_meta):
    """Attach the evidence gates needed by the opt-in disagreement analysis."""
    for row in conn.execute(
        "SELECT f.face_id, f.det_score, f.landmarks, f.w, f.h, p.time "
        "FROM faces f JOIN photos p ON p.space = f.space AND p.id = f.photo_id "
        "WHERE p.deleted = 0"
    ):
        meta = face_meta.get(row["face_id"])
        if meta is None:
            continue
        bbox = meta["bbox_norm"]
        landmarks = row["landmarks"]
        meta["taken_at"] = row["time"]
        meta["reliable_face"] = (
            bbox is not None and meta["detector"] in ("scrfd", "merged")
            and (row["det_score"] or 0) >= 0.65 and min(row["w"], row["h"]) >= 48
            and all(0 <= v <= 1 for v in bbox)
            and landmarks is not None and len(landmarks) == 40
            and has_front_facing_landmarks(store.blob_to_vec(landmarks))
        )


def _day(meta):
    if (meta is None or not meta.get("reliable_face") or meta.get("taken_at") is None
            or meta["taken_at"] <= 0):
        return None
    return meta["taken_at"] // 86400


def find_disagreements(face_ids, X, labels, label_map, settings, face_meta, syno_face_ids, reassigns):
    """Find supported label disagreements, using other photos on distinct days."""
    if not syno_face_ids:
        return []
    reassigned = {item["payload"]["face_id"] for item in reassigns}
    members = defaultdict(list)
    references = defaultdict(list)
    ids = face_ids.tolist()
    days = [_day(face_meta.get(fid)) for fid in ids]
    photos = [face_meta.get(fid, {}).get("photo_id") for fid in ids]
    for pos, fid in enumerate(ids):
        if days[pos] is None or not np.isfinite(X[pos]).all() or np.linalg.norm(X[pos]) < 0.99:
            continue
        members[labels[pos]].append(pos)
        current = label_map.get(fid)
        if current is not None and fid in syno_face_ids:
            references[current].append(pos)

    strong = max(0.60, settings.crossref.assign_sim)
    findings = []
    for pos, fid in enumerate(ids):
        current = label_map.get(fid)
        if fid not in syno_face_ids or fid in reassigned or days[pos] is None or current is None:
            continue
        meta = face_meta[fid]
        cluster = members[labels[pos]]
        if pos not in cluster or meta["space"] != current[0]:
            continue
        if any(p != pos and label_map.get(ids[p]) == current for p in cluster):
            continue
        # A compact group of independently photographed peers corroborates
        # the embedding. A singleton could be an unusual view of this person.
        peers = [
            p for p in cluster
            if ids[p] not in label_map and ids[p] not in syno_face_ids
            and face_meta[ids[p]]["space"] == current[0]
            and days[p] != days[pos] and photos[p] != photos[pos]
            and float(X[p] @ X[pos]) >= strong
        ]
        corroboration = next(
            ((a, b) for a, b in combinations(peers, 2)
             if days[a] != days[b] and photos[a] != photos[b] and float(X[a] @ X[b]) >= strong),
            None,
        )
        if corroboration is None:
            continue

        refs = [p for p in references[current] if photos[p] != photos[pos]]
        if len(refs) < _MIN_REFERENCE_DAYS:
            continue
        closest = float((X[refs] @ X[pos]).max())
        if closest > _MAX_CURRENT_SIMILARITY:
            continue  # Any credible counterexample vetoes the disagreement.

        by_cluster = defaultdict(dict)
        for p in refs:
            if 0 < abs(days[p] - days[pos]) <= _MAX_REFERENCE_DISTANCE_DAYS:
                by_cluster[labels[p]].setdefault(days[p], p)
        anchor = None
        for by_day in sorted(by_cluster.values(), key=len, reverse=True):
            by_photo = {photos[p]: p for p in by_day.values()}
            n = len(by_photo)
            if n < _MIN_REFERENCE_DAYS:
                continue
            if min(abs(days[p] - days[pos]) for p in by_photo.values()) > _MAX_CLOSE_REFERENCE_DISTANCE_DAYS:
                continue
            selected = list(by_photo.values())
            total = X[selected].sum(axis=0, dtype=np.float64)
            if (total @ total - n) / (n * (n - 1)) >= strong:
                anchor = selected
                break
        if anchor is None:
            continue

        findings.append({
            "space": current[0],
            "photo_id": meta["photo_id"],
            "face_id": fid,
            "syno_face_id": syno_face_ids[fid],
            "current_person_id": current[1],
            "reference_face_ids": [ids[p] for p in anchor],
            "peer_face_ids": [ids[p] for p in corroboration],
            "max_current_cosine": closest,
            "reason": (
                f"The face is dissimilar to its current identity, including a coherent reference "
                f"group photographed on {len(anchor)} separate days near the date of this photo. "
                "It also matches two unlabelled faces photographed on separate days in its own cluster."
            ),
        })
    return findings
