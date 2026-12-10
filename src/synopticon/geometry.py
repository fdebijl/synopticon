"""Reconcile detected face coordinates with Synology’s upright frame."""

from typing import Any

#: Quarter-turns clockwise a frame can be out by. Two frames of the same photo
#: differ by one of these or by nothing — any other disagreement is a crop or a
#: stretch, which no rotation fixes.
_ROTATIONS = (0, 90, 180, 270)

#: Mean IoU, over Synology's boxes, below which nothing is landing on anything
#: and the vote has no opinion worth having.
_MIN_FIT = 0.3

#: How much better than the seed a correction must score before it is taken. A
#: single face near the middle of a photo overlaps itself under a half-turn, so
#: a bare `>` lets symmetry flip perfectly good frames; the margin is what makes
#: the vote answer "clearly better" instead of "not worse".
_MIN_MARGIN = 0.15


def _fits(faces: list[Any], width: float, height: float) -> int:
    """How many detections lie inside a ``width`` x ``height`` frame."""
    if not width or not height:
        return 0
    inside = 0
    for f in faces:
        if (
            f["x"] >= -1
            and f["y"] >= -1
            and f["x"] + f["w"] <= width + 1
            and f["y"] + f["h"] <= height + 1
        ):
            inside += 1
    return inside


def frame_candidates(photo, faces: list[Any]) -> tuple[tuple[float, float], ...]:
    """The frames our detections might live in, metadata's favourite first.

    There are only ever two, a resolution and its transpose.

    **``orientation`` deliberately gets no vote here.** It used to lead: EXIF 5-8
    say the corrected frame is rotated, so the stored resolution was swapped
    before use. Measured against Synology's own face boxes over a real library,
    that rule was wrong on roughly nine of every ten rotated photos — Synology
    reports ``width``/``height`` for the frame it *displays*, and hands over the
    EXIF tag beside it, so the swap was applied to dimensions that had already
    been corrected. Every other consumer of these columns
    (``crossref._load_face_meta``, ``queries._face_targets``) has always read
    them unswapped, and clustering works; this was the one place that did not.

    So the stored pair leads, the containment count may reorder it — it is
    proof when it fires, since a box outside a frame cannot have come from it,
    but it only fires when some face sits past the shorter side — and
    :func:`resolve_frame` settles the rest against evidence. With no resolution
    at all there is one candidate: the extent of the boxes themselves.
    """
    width = float(photo["width"] or 0)
    height = float(photo["height"] or 0)
    if width and height:
        stored = (width, height)
        swapped = (height, width)
        if _fits(faces, *swapped) > _fits(faces, *stored):
            return (swapped, stored)
        return (stored, swapped)

    extent_w = max((f["x"] + f["w"] for f in faces), default=0.0)
    extent_h = max((f["y"] + f["h"] for f in faces), default=0.0)
    return ((float(extent_w), float(extent_h)),)


def display_size(photo, faces: list[Any]) -> tuple[float, float]:
    """Metadata's best guess at the frame our detections were made against.

    The seed :func:`resolve_frame` starts from, and the answer when there is no
    evidence to check it against.
    """
    return frame_candidates(photo, faces)[0]


def rotate_box(box: dict, degrees: int) -> dict:
    """A 0..1 box turned ``degrees`` clockwise into the rotated frame.

    Width and height swap on a quarter-turn because the frame they are a
    fraction of does too, which is what keeps a rotated box the same shape in
    pixels.
    """
    x, y, w, h = box["x"], box["y"], box["w"], box["h"]
    if degrees == 90:
        return {"x": 1.0 - y - h, "y": x, "w": h, "h": w}
    if degrees == 180:
        return {"x": 1.0 - x - w, "y": 1.0 - y - h, "w": w, "h": h}
    if degrees == 270:
        return {"x": y, "y": 1.0 - x - w, "w": h, "h": w}
    return {"x": x, "y": y, "w": w, "h": h}


def _corners(box: dict) -> tuple[float, float, float, float]:
    return (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])


def resolve_frame(
    photo, faces: list[Any], syno_faces: list[Any]
) -> tuple[tuple[float, float], int, str]:
    """The frame our boxes live in, the turn onto Synology's, and what said so.

    Two things can put the overlay wrong, and only one of them is a rotation:

    * **The wrong divisor.** :func:`frame_candidates` guessed the transpose, so
      the same pixel boxes were divided by a swapped pair. The picture is not
      turned at all — the boxes are squashed along one axis and slide toward a
      corner. No rotation fixes this; only re-normalizing does.
    * **A real quarter-turn**, where our EXIF-corrected frame and Synology's
      upright one genuinely disagree about which way is up.

    Both are settled by the same evidence and so by one search: score every
    (frame, turn) pair by how well our boxes land on Synology's, and take the
    winner. Synology's boxes are the right arbiter because they are the only
    geometry here that was not derived from the metadata already under
    suspicion — the only geometry here derived from the pixels rather than
    from a column.

    The score is a mean IoU **over Synology's boxes**, not over ours: Synology
    labels a fraction of the faces we find (photo 60251 has one of seven), so
    averaging over ours would bury a perfect match under the faces it never
    named. Each of their boxes asks the same question — is one of our faces
    here? — and every one of them should be able to answer yes.

    A correction has to be *clearly* better than the seed, by :data:`_MIN_MARGIN`,
    and land at all, by :data:`_MIN_FIT`. Both floors earn their keep: a lone
    face near the middle of a photo overlaps itself under a half-turn, so a bare
    "best wins" lets symmetry flip frames that were already right.

    A photo where nothing lands on anything — Synology has no faces on it, which
    is common — reports the seed with ``source="none"``, and the page says so
    rather than implying the frame was checked.
    """
    from .review.queries import box_iou

    candidates = frame_candidates(photo, faces)
    theirs = [
        (float(sf["x1"]), float(sf["y1"]), float(sf["x2"]), float(sf["y2"]))
        for sf in syno_faces
    ]
    if not theirs or not faces:
        return candidates[0], 0, "none"

    def fit(frame: tuple[float, float], degrees: int) -> float:
        width, height = frame
        if not width or not height:
            return 0.0
        ours = [
            rotate_box(
                {
                    "x": float(f["x"]) / width,
                    "y": float(f["y"]) / height,
                    "w": float(f["w"]) / width,
                    "h": float(f["h"]) / height,
                },
                degrees,
            )
            for f in faces
        ]
        return sum(
            max(box_iou(_corners(box), t) for box in ours) for t in theirs
        ) / len(theirs)

    seed = candidates[0]
    seed_score = fit(seed, 0)

    best_frame, best_turn, best_score = seed, 0, seed_score
    for frame in candidates:
        for degrees in _ROTATIONS:
            score = fit(frame, degrees)
            if score > best_score + 1e-9:
                best_frame, best_turn, best_score = frame, degrees, score

    if best_score >= _MIN_FIT and best_score - seed_score >= _MIN_MARGIN:
        return best_frame, best_turn, "synology-faces"
    # The seed stands. Whether that is a checked answer or an unchecked one is
    # the difference between "these boxes are on the faces" and "nothing here
    # disagreed with the metadata", and the page says which.
    if seed_score >= _MIN_FIT:
        return seed, 0, "synology-faces"
    return seed, 0, "none"

