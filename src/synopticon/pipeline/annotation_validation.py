"""Conservative face-box validation on original pixels using the existing detector."""

from __future__ import annotations

import numpy as np

from ..face_boxes import _iou, match_boxes
from ..db.annotation_assessments import JOIN_CURRENT


def assess_box(img, box, detector, matched, score_floor):
    """Return a verdict, reason and the matched extraction face ID, if supported."""
    height, width = img.shape[:2]
    box = np.asarray(box, dtype=float) * [width, height, width, height]
    if not np.isfinite(box).all() or (box[:2] < 0).any() or (box[2:] > [width, height]).any():
        return "uncertain", "Annotation extends outside the original image.", None
    x1, y1, x2, y2 = box.astype(int)
    w, h = x2 - x1, y2 - y1
    if min(w, h) < 16:
        return "uncertain", "Annotation is too small or has invalid geometry.", None

    if matched is not None:
        fid, face_box, score, landmarks, kind = matched
        if _iou(box, face_box) >= 0.5 and landmarks and score >= score_floor and kind != "yolo":
            return "usable", "A landmarked full-image detection agrees with the annotation.", fid

    # A tight crop can rescue a small face. Padding avoids drawing conclusions
    # from truncated landmarks and exposes nearby faces the crop might omit.
    positive = []
    weak_overlap = matched is not None
    for padding in (0.25, 0.0):
        left = max(0, x1 - int(w * padding))
        top = max(0, y1 - int(h * padding))
        right = min(width, x2 + int(w * padding))
        bottom = min(height, y2 + int(h * padding))
        for det in detector.detect(img[top:bottom, left:right]):
            expanded = det.xyxy + [left, top, left, top]
            overlap = _iou(box, expanded)
            weak_overlap |= overlap >= 0.3
            if (
                overlap >= 0.5 and det.detector != "yolo"
                and det.landmarks is not None and np.isfinite(det.landmarks).all()
                and det.score >= score_floor
            ):
                positive.append(expanded)
    if positive:
        if matched is not None and any(_iou(b, matched[1]) >= 0.5 for b in positive):
            return "usable", "A landmarked crop detection corroborates the matched face.", matched[0]
        return (
            "usable",
            "A landmarked crop detection supports the box, with no matching extraction embedding.",
            None,
        )

    crop = img[y1:y2, x1:x2]
    # Only flag effectively featureless regions with a textured surround. A
    # textured pet, object, profile or occlusion with no detections is ambiguous.
    if (
        min(w, h) >= 48 and not weak_overlap and np.ptp(crop, axis=(0, 1)).max() <= 2
        and x1 > 0 and y1 > 0 and x2 < width and y2 < height
    ):
        left, top = max(0, x1 - w // 4), max(0, y1 - h // 4)
        right, bottom = min(width, x2 + w // 4), min(height, y2 + h // 4)
        context = img[top:bottom, left:right]
        # Ignore isolated hot pixels when measuring contrast around the box.
        low, high = np.percentile(context[::4, ::4], [5, 95], axis=(0, 1))
        if (high - low).max() >= 40:
            return (
                "high_confidence_non_face",
                "The box is nearly uniform despite contrast in the surrounding image, "
                "and the detector found no face in the tight or padded view.",
                None,
            )
    return "uncertain", "The original crop and surrounding image did not yield reliable face evidence.", None


def assess_photo(conn, settings, photo, version, img, detector):
    annotations = conn.execute(
        f"""SELECT s.*, a.verdict AS cached_verdict
        FROM photos p JOIN syno_faces s ON s.space = p.space AND s.photo_id = p.id
        {JOIN_CURRENT}
        WHERE p.space = ? AND p.id = ? ORDER BY s.syno_face_id""",
        (version, photo["space"], photo["id"]),
    ).fetchall()
    if not any(row["cached_verdict"] is None for row in annotations):
        return
    height, width = img.shape[:2]
    faces = {}
    embedded = set()
    boxes = []
    for row in conn.execute(
        "SELECT f.face_id, f.x, f.y, f.w, f.h, f.detector, f.det_score, f.landmarks, "
        "EXISTS (SELECT 1 FROM embeddings e WHERE e.face_id = f.face_id "
        "AND e.variant = 'orig') AS has_embedding FROM faces f "
        "WHERE f.space = ? AND f.photo_id = ? ORDER BY f.face_id",
        (photo["space"], photo["id"]),
    ):
        x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
        fid = row["face_id"]
        if row["has_embedding"]:
            embedded.add(fid)
        box = (x, y, x + w, y + h)
        faces[fid] = (fid, box, row["det_score"] or 0, bool(row["landmarks"]), row["detector"])
        boxes.append((fid, (x / width, y / height, (x + w) / width, (y + h) / height)))
    source = [(row["syno_face_id"], tuple(row[k] for k in ("x1", "y1", "x2", "y2")))
              for row in annotations]
    matched = {sid: faces[fid] for fid, sid, _ in match_boxes(boxes, source)}
    for row, (sid, box) in zip(annotations, source):
        if row["cached_verdict"] is not None:
            continue
        verdict, reason, fid = assess_box(
            img, box, detector, matched.get(sid), max(0.65, settings.detection.scrfd_score)
        )
        if fid is not None and fid not in embedded:
            fid = None
            reason += " The matched extraction has no original embedding."
        conn.execute(
            "INSERT INTO annotation_assessments (space, syno_face_id, photo_id, person_id, name, "
            "x1, y1, x2, y2, cache_key, indexed_time, filesize, version, face_id, verdict, reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(space, syno_face_id) DO UPDATE SET "
            "photo_id=excluded.photo_id, person_id=excluded.person_id, name=excluded.name, "
            "x1=excluded.x1, y1=excluded.y1, x2=excluded.x2, y2=excluded.y2, "
            "cache_key=excluded.cache_key, indexed_time=excluded.indexed_time, filesize=excluded.filesize, "
            "version=excluded.version, face_id=excluded.face_id, verdict=excluded.verdict, reason=excluded.reason",
            (photo["space"], sid, photo["id"], row["person_id"], row["name"], *box,
             photo["cache_key"], photo["indexed_time"], photo["filesize"], version, fid, verdict, reason),
        )
