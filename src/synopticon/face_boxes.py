"""Geometry shared by extraction and cross-reference."""

def _iou(box: tuple[float, float, float, float], other: tuple) -> float:
    ax1, ay1, ax2, ay2 = box
    bx1, by1, bx2, by2 = other
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


#: IoU at which one of our boxes and one of Synology's are the same face.
MATCH_IOU = 0.3


def match_boxes(
    ours: list[tuple[int, tuple[float, float, float, float]]],
    theirs: list[tuple[int, tuple[float, float, float, float]]],
    min_iou: float = MATCH_IOU,
) -> list[tuple[int, int, float]]:
    """Greedy one-to-one pairing of two box lists, best pair first.

    ``ours`` and ``theirs`` are ``(key, (x1, y1, x2, y2))`` in one coordinate
    space. The rule cross-reference labels with, exposed so that
    diagnostics report the pairs clustering sees. Returns
    ``[(our_key, their_key, iou)]``; a key absent from it went unmatched.
    """
    pairs = []
    for okey, obox in ours:
        for ti, (_, tbox) in enumerate(theirs):
            iou = _iou(tuple(obox), tuple(tbox))
            if iou >= min_iou:
                pairs.append((iou, okey, ti))
    pairs.sort(reverse=True)
    used_ours: set = set()
    used_theirs: set[int] = set()
    out: list[tuple[int, int, float]] = []
    for iou, okey, ti in pairs:
        if okey in used_ours or ti in used_theirs:
            continue
        used_ours.add(okey)
        used_theirs.add(ti)
        out.append((okey, theirs[ti][0], iou))
    return out
