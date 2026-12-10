"""Rescan one person's synced photos and compare assignments across distinct photos."""

from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from ..cluster.crossref import match_boxes
from ..progress import get_emitter
from ..geometry import resolve_frame, rotate_box
from .embed.ensemble import EmbeddingEnsemble, fuse
from .runner import CompositeDetector, _aligned_crop, load_image_bgr, skip_reason


def score_faces(samples, threshold):
    """Use one average vector per reference photo and exclude the entire query photo."""
    groups = defaultdict(list)
    for photo, _, vector in samples:
        groups[photo].append(vector)
    def unit(vector):
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 0 else np.zeros_like(vector)

    means = {photo: unit(np.mean(group, axis=0)) for photo, group in groups.items()}
    total = sum(means.values())
    results = []
    for photo, face, vector in samples:
        score = None
        if len(means) >= 4:
            score = float(unit(vector) @ unit(total - means[photo]))
        if score is None or score < threshold:
            results.append({
                "photo_id": photo, "face_id": face, "score": score,
                "reason": "Too few reference photos" if score is None else "Low similarity",
            })
    return results


def _scan_image(img, tags, person_id, pid, detector, ensemble, photo=None):
    samples, issues = [], []
    targets = {t["syno_face_id"] for t in tags if t["person_id"] == person_id}
    height, width = img.shape[:2]
    detections = detector.detect(img)
    faces = [dict(zip(("x", "y", "w", "h"), detection.bbox)) for detection in detections]
    frame, rotation, _ = resolve_frame(
        photo if photo is not None else {"width": width, "height": height}, faces, tags
    )
    boxes = []
    for j, face in enumerate(faces):
        box = rotate_box({"x": face["x"] / frame[0], "y": face["y"] / frame[1],
                          "w": face["w"] / frame[0], "h": face["h"] / frame[1]}, rotation)
        boxes.append((j, (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])))
    pairs = match_boxes(boxes, [
        (t["syno_face_id"], (t["x1"], t["y1"], t["x2"], t["y2"])) for t in tags
    ])
    matched = [(j, face) for j, face, _ in pairs if face in targets]
    if matched:
        crops = np.stack([_aligned_crop(img, detections[j]) for j, _ in matched])
        vectors = fuse(ensemble.run(crops)[0])
        samples.extend((pid, face, vec) for (_, face), vec in zip(matched, vectors))
    if not targets:
        issues.append({"photo_id": pid, "reason": "No synced face box for this person"})
    for face in sorted(targets - {face for _, face in matched}):
        issues.append({"photo_id": pid, "face_id": face, "reason": "No matching detection"})
    return samples, issues


def scan_person(conn, settings, space, person_id, fetch):
    photos = conn.execute(
        "SELECT * FROM photos WHERE space=? AND deleted=0 AND type IN ('photo','live') "
        "AND id IN (SELECT photo_id FROM person_photos WHERE space=? AND person_id=? "
        "UNION SELECT photo_id FROM syno_faces WHERE space=? AND person_id=?) ORDER BY id",
        (space, space, person_id, space, person_id),
    ).fetchall()
    samples, issues = [], []
    if photos:
        detector = CompositeDetector.from_settings(settings.storage.models_dir, settings)
        ensemble = EmbeddingEnsemble(settings.storage.models_dir, settings.inference)
    emitter = get_emitter()
    emitter.phase("person-rescan")
    def collect(photo, future, completed):
        try:
            matched, findings = future.result()
        except Exception as exc:
            issues.append({"photo_id": photo["id"], "reason": skip_reason(exc, photo["filename"])})
        else:
            samples.extend(matched)
            issues.extend(findings)
        emitter.progress("person-rescan", completed, len(photos))

    # Fetch and fully decode on the owning DB/NAS thread. The cache may evict
    # earlier original files as we fetch, so only pass decoded pixels to inference.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="rescan-inference") as pool:
        pending = None
        for i, photo in enumerate(photos):
            tags = conn.execute(
                "SELECT * FROM syno_faces WHERE space=? AND photo_id=? ORDER BY syno_face_id",
                (space, photo["id"]),
            ).fetchall()
            try:
                img = load_image_bgr(fetch(photo))
            except Exception as exc:
                future = Future()
                future.set_exception(exc)
            else:
                future = None
            if pending is not None:
                collect(photos[i - 1], pending, i)
            if future is None:
                future = pool.submit(_scan_image, img, tags, person_id, photo["id"], detector, ensemble, photo)
                del img
            pending = future
        if pending is not None:
            collect(photos[-1], pending, len(photos))
    threshold = settings.crossref.assign_sim
    results = score_faces(samples, threshold)
    results.sort(key=lambda r: r["score"] if r["score"] is not None else 2)
    return {
        "space": space, "person_id": person_id, "finished_at": datetime.now(timezone.utc).isoformat(),
        "photos": len(photos), "matched": len(samples),
        "flagged": sum(r["score"] is not None for r in results), "threshold": threshold,
        "findings": results + issues,
    }


def save_report(directory: Path, report: dict):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{report['space']}-{report['person_id']}.json"
    with NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(report, handle, allow_nan=False)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return path
