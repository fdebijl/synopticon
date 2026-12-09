"""Cross-reference clustered faces against Synology ground truth.

Produces the review queue (assign / low_confidence / new_person / merge).
The cluster+map logic is factored into ``_crossref_core`` so evaluation
(holdout) can reuse it with an injected label map and no DB writes.

Module-boundary rule: no imports from syno/ or pipeline/.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field

import numpy as np

from ..db import Connection

from ..config import Settings
from ..db import store
from ..db.annotation_assessments import list_assessments
from ..face_boxes import MATCH_IOU, _iou, match_boxes
from ..progress import get_emitter
from . import chinese_whispers, graph, hdbscan_alt
from .identity_review import add_face_quality, find_disagreements

PersonKey = tuple[str, int]  # (space, person_id)


# --------------------------------------------------------------------------- #
# Ground-truth labelling
# --------------------------------------------------------------------------- #
def _load_face_meta(conn: Connection) -> dict[int, dict]:
    """face_id -> {space, photo_id, detector, bbox_norm:[x1,y1,x2,y2]} in normalized coords."""
    dims: dict[tuple[str, int], tuple[int, int]] = {}
    for row in conn.execute("SELECT space, id, width, height FROM photos"):
        if row["width"] and row["height"]:
            dims[(row["space"], int(row["id"]))] = (int(row["width"]), int(row["height"]))

    meta: dict[int, dict] = {}
    for row in conn.execute(
        "SELECT face_id, space, photo_id, detector, x, y, w, h FROM faces"
    ):
        space, pid = row["space"], int(row["photo_id"])
        wh = dims.get((space, pid))
        if wh is None:
            bbox = None
        else:
            W, H = wh
            bbox = [
                float(row["x"]) / W,
                float(row["y"]) / H,
                (float(row["x"]) + float(row["w"])) / W,
                (float(row["y"]) + float(row["h"])) / H,
            ]
        meta[int(row["face_id"])] = {
            "space": space,
            "photo_id": pid,
            "detector": row["detector"],
            "bbox_norm": bbox,
        }
    return meta


def label_faces(conn: Connection, settings: Settings) -> dict[int, PersonKey]:
    """Map our detected faces to ground-truth persons (labels only)."""
    return label_faces_with_ids(conn, settings)[0]


def label_faces_with_ids(
    conn: Connection, settings: Settings, *, excluded: set[int] | None = None,
) -> tuple[dict[int, PersonKey], dict[int, int]]:
    """Map our detected faces to ground-truth persons.

    Face-level ground truth first (IoU >= 0.3 greedy match against
    ``syno_faces``), then a photo-level fallback for photos with no syno_faces
    rows AND exactly one detected face AND exactly one tagged person.

    Returns ``(labels, syno_face_ids)`` where ``syno_face_ids`` maps our
    face_id to the matched Synology face id. Only the IoU branch contributes
    to it — photo-level fallback labels have no syno_faces row, so those
    faces are ineligible for reassignment (nothing to separate). With validation
    enabled a matched ID can also be present without a trusted identity label.
    """
    meta = _load_face_meta(conn)
    assessments = (
        {(r["space"], r["syno_face_id"]): r for r in list_assessments(conn, settings)}
        if settings.detection.validate_annotations else None
    )

    # Group our faces by (space, photo_id).
    faces_by_photo: dict[tuple[str, int], list[int]] = {}
    for fid, m in meta.items():
        faces_by_photo.setdefault((m["space"], m["photo_id"]), []).append(fid)

    # Syno faces (with a person) by (space, photo_id).
    syno_by_photo: dict[tuple[str, int], list[dict]] = {}
    photos_with_syno: set[tuple[str, int]] = set()
    box_sql = "SELECT space, syno_face_id, photo_id, person_id, x1, y1, x2, y2 FROM syno_faces"
    if assessments is not None:
        box_sql += " ORDER BY syno_face_id"
    for row in conn.execute(box_sql):
        key = (row["space"], int(row["photo_id"]))
        photos_with_syno.add(key)
        if row["person_id"] is None and assessments is None:
            continue
        syno_by_photo.setdefault(key, []).append(
            {
                "syno_face_id": int(row["syno_face_id"]),
                "person_id": row["person_id"],
                "box": (
                    float(row["x1"]),
                    float(row["y1"]),
                    float(row["x2"]),
                    float(row["y2"]),
                ),
            }
        )

    labels: dict[int, PersonKey] = {}
    syno_face_ids: dict[int, int] = {}

    # Face-level IoU matching (greedy, best pair first).
    for key, syno_list in syno_by_photo.items():
        space = key[0]
        our = [(fid, tuple(meta[fid]["bbox_norm"])) for fid in faces_by_photo.get(key, [])
               if meta[fid]["bbox_norm"]]
        for fid, si, _ in match_boxes(our, [(i, sf["box"]) for i, sf in enumerate(syno_list)]):
            sf = syno_list[si]
            if assessments is not None:
                assessment = assessments.get((space, sf["syno_face_id"]))
                if assessment and assessment["verdict"] == "high_confidence_non_face":
                    if excluded is not None:
                        excluded.add(fid)
                    continue
                if not assessment or assessment["verdict"] != "usable" or assessment["face_id"] != fid:
                    # Preserve occupancy so a withheld label cannot turn into a fresh assign.
                    syno_face_ids[fid] = sf["syno_face_id"]
                    continue
            if sf["person_id"] is not None:
                labels[fid] = (space, int(sf["person_id"]))
                syno_face_ids[fid] = sf["syno_face_id"]

    if assessments is not None:
        # Without a synced face box the photo tag cannot be validated.
        return labels, syno_face_ids

    # Photo-level fallback.
    person_photos_by_photo: dict[tuple[str, int], list[int]] = {}
    for row in conn.execute(
        "SELECT space, person_id, photo_id FROM person_photos"
    ):
        person_photos_by_photo.setdefault(
            (row["space"], int(row["photo_id"])), []
        ).append(int(row["person_id"]))

    for key, our in faces_by_photo.items():
        if key in photos_with_syno:
            continue
        persons = person_photos_by_photo.get(key, [])
        if len(our) == 1 and len(persons) == 1:
            labels[our[0]] = (key[0], persons[0])

    return labels, syno_face_ids


# --------------------------------------------------------------------------- #
# Cross-reference core (no DB writes)
# --------------------------------------------------------------------------- #
@dataclass
class ClusterInfo:
    cluster_id: int
    members: list[int]  # positions into face_ids / X
    votes: dict[PersonKey, int] = field(default_factory=dict)
    labeled_total: int = 0
    listed_total: int = 0  # votes for persons Synology lists — the only mapping targets
    mapped_person: PersonKey | None = None
    vote_fraction: float | None = None
    cohesion: float | None = None  # mean pairwise similarity; None for a singleton
    centroid: np.ndarray | None = None


@dataclass
class ClusterResult:
    face_ids: np.ndarray
    labels: np.ndarray  # contiguous cluster id per position
    clusters: dict[int, ClusterInfo]
    assigns: list[dict]
    new_persons: list[dict]
    merges: list[dict]
    # face_id -> mapped person of its cluster, else its nearest person
    predicted_person: dict[int, PersonKey]
    # face_id -> the confidence its assign carries, proposed or not; untagged faces only
    predicted_confidence: dict[int, float]
    reassigns: list[dict] = field(default_factory=list)
    identity_disagreements: list[dict] = field(default_factory=list)


def _relabel_contiguous(labels: np.ndarray) -> np.ndarray:
    """Map arbitrary labels to 0..C-1; each ``-1`` (noise) becomes a singleton."""
    out = np.empty(labels.shape[0], dtype=np.int64)
    next_id = 0
    mapping: dict[int, int] = {}
    for i, lab in enumerate(labels.tolist()):
        if lab == -1:
            out[i] = next_id
            next_id += 1
            continue
        if lab not in mapping:
            mapping[lab] = next_id
            next_id += 1
        out[i] = mapping[lab]
    return out


def _crossref_core(
    face_ids: np.ndarray,
    X: np.ndarray,
    labels: np.ndarray,
    label_map: dict[int, PersonKey],
    settings: Settings,
    face_meta: dict[int, dict],
    person_photos: set[tuple[str, int, int]],
    *,
    syno_face_ids: dict[int, int] | None = None,
    known_persons: set[PersonKey] | None = None,
    one_per_photo: bool = True,
) -> ClusterResult:
    cfg = settings.crossref
    labels = _relabel_contiguous(labels)
    pos_of = {int(fid): i for i, fid in enumerate(face_ids.tolist())}

    clusters: dict[int, ClusterInfo] = {}
    for pos, cid in enumerate(labels.tolist()):
        clusters.setdefault(cid, ClusterInfo(cluster_id=cid, members=[])).members.append(pos)

    predicted_person: dict[int, PersonKey] = {}
    predicted_confidence: dict[int, float] = {}
    incoherent: list[ClusterInfo] = []

    for cid, info in clusters.items():
        member_fids = [int(face_ids[p]) for p in info.members]
        for fid in member_fids:
            pk = label_map.get(fid)
            if pk is not None:
                info.votes[pk] = info.votes.get(pk, 0) + 1
        info.labeled_total = sum(info.votes.values())
        if X.shape[0]:
            total = X[info.members].sum(axis=0, dtype=np.float64)
            info.centroid = _l2(total).astype(X.dtype)
            n = len(info.members)
            if n > 1:
                # Rows are unit vectors, so |sum|^2 = n + the sum over ordered pairs.
                info.cohesion = float((total @ total - n) / (n * (n - 1)))
        # Synology's unlisted persons still vote in the intra-cluster merge
        # below — that is how their faces reach a real person in bulk — but
        # they can never be a target, nor drag a listed person under majority.
        listed = {
            pk: n for pk, n in info.votes.items()
            if known_persons is None or pk in known_persons
        }
        info.listed_total = sum(listed.values())
        if info.listed_total:
            top_pk, top_count = max(listed.items(), key=lambda kv: (kv[1], kv[0]))
            info.vote_fraction = top_count / info.listed_total
            if info.listed_total >= cfg.min_labeled and info.vote_fraction >= cfg.majority:
                if info.cohesion is not None and info.cohesion < cfg.min_cohesion:
                    incoherent.append(info)
                    continue
                info.mapped_person = top_pk
                # The mean similarity to the tagged faces is the similarity to their mean.
                tagged_mean = X[
                    [p for p, f in zip(info.members, member_fids) if f in label_map]
                ].mean(axis=0, dtype=np.float64)
                for pos, fid in zip(info.members, member_fids):
                    predicted_person[fid] = top_pk
                    if fid not in label_map:
                        predicted_confidence[fid] = float(X[pos] @ tagged_mean)

    assigns: list[dict] = []
    new_persons: list[dict] = []
    merges: list[dict] = []
    reassigns: list[dict] = []
    merge_pairs_seen: set[tuple] = set()

    # Corpus-wide index of labeled positions per person, for reassign evidence
    # (mean similarity of a disputed face to the rest of its Synology person).
    positions_by_person: dict[PersonKey, list[int]] = {}
    if syno_face_ids is not None:
        for fid, pk in label_map.items():
            pos = pos_of.get(fid)
            if pos is not None:
                positions_by_person.setdefault(pk, []).append(pos)

    emitter = get_emitter()
    mapped = sum(1 for i in clusters.values() if i.mapped_person is not None)
    emitter.log(
        "info",
        f"cluster.crossref: {len(clusters)} cluster(s), {mapped} mapped to a known person, "
        f"{len(label_map)} ground-truth labelled face(s)",
        phase="cluster.crossref",
    )
    if incoherent:
        emitter.log(
            "warning",
            f"cluster.crossref: {len(incoherent)} cluster(s) holding "
            f"{sum(len(i.members) for i in incoherent)} face(s) have a majority but are "
            f"too loose to be one person (cohesion below {cfg.min_cohesion}); left unmapped",
            phase="cluster.crossref",
        )
    for done, (cid, info) in enumerate(clusters.items()):
        emitter.progress("cluster.crossref", done, len(clusters))

        # --- assigns / low_confidence ---
        if info.mapped_person is not None:
            p_space, p_id = info.mapped_person
            for pos in info.members:
                fid = int(face_ids[pos])
                if fid in label_map or (syno_face_ids is not None and fid in syno_face_ids):
                    continue
                meta = face_meta.get(fid)
                if meta is None or meta["space"] != p_space:
                    continue  # a person id only means something in its own space
                photo_id = meta["photo_id"]
                if (p_space, p_id, photo_id) in person_photos:
                    continue  # photo already tagged with this person
                conf = predicted_confidence[fid]
                payload = {
                    "face_id": fid,
                    "photo_id": photo_id,
                    "space": meta["space"],
                    "person_id": p_id,
                    "person_name": None,
                    "bbox_normalized": meta["bbox_norm"],
                    "confidence": conf,
                }
                kind = "assign" if conf >= cfg.assign_sim else "low_confidence"
                assigns.append({"kind": kind, "confidence": conf, "payload": payload,
                                "person_key": info.mapped_person})

        # --- reassign: Synology says Y, this cluster says X ---
        # Leave-one-out: dropping the disputed face's non-X vote can only
        # raise X's vote fraction, so the LOO majority condition is implied
        # by the full mapping — only the support floor can fail. Do not
        # "fix" this by recomputing the fraction; it is intentional.
        if (
            syno_face_ids is not None
            and info.mapped_person is not None
            and info.listed_total - 1 >= cfg.min_labeled
        ):
            x_pk = info.mapped_person
            x_positions = [
                p for p in info.members if label_map.get(int(face_ids[p])) == x_pk
            ]
            x_mat = X[x_positions]
            for pos in info.members:
                fid = int(face_ids[pos])
                y_pk = label_map.get(fid)
                if y_pk is None or y_pk == x_pk:
                    continue
                sfid = syno_face_ids.get(fid)
                if sfid is None:
                    continue  # photo-fallback label: no syno face to separate
                meta = face_meta.get(fid)
                if meta is None or meta["bbox_norm"] is None:
                    continue
                if y_pk[0] != x_pk[0] or meta["space"] != x_pk[0]:
                    continue  # cannot move a face across spaces
                if (x_pk[0], x_pk[1], meta["photo_id"]) in person_photos:
                    continue  # X already holds another face on this photo
                conf = float((X[pos] @ x_mat.T).mean()) if x_mat.shape[0] else 0.0
                if conf < cfg.assign_sim:
                    continue  # a weak "Synology is wrong" claim is noise
                others = [p for p in positions_by_person.get(y_pk, []) if p != pos]
                from_sim = (
                    float((X[pos] @ X[others].T).mean()) if others else None
                )
                reassigns.append(
                    {
                        "kind": "reassign",
                        "confidence": conf,
                        "person_key": x_pk,
                        "from_person_key": y_pk,
                        "payload": {
                            "face_id": fid,
                            "photo_id": meta["photo_id"],
                            "space": meta["space"],
                            "syno_face_id": sfid,
                            "from_person_id": y_pk[1],
                            "from_person_name": None,
                            "person_id": x_pk[1],
                            "person_name": None,
                            "bbox_normalized": meta["bbox_norm"],
                            "confidence": conf,
                            "from_similarity": from_sim,
                        },
                    }
                )

        # --- new_person ---
        if info.labeled_total == 0 and len(info.members) >= cfg.new_person_min_faces:
            if syno_face_ids and any(int(face_ids[p]) in syno_face_ids for p in info.members):
                continue
            # Distinct photos, not faces: a burst of near-identical shots is one
            # moment, and a stranger caught in one is not a person worth creating.
            photos = {
                (meta["space"], meta["photo_id"])
                for meta in (face_meta.get(int(face_ids[p])) for p in info.members)
                if meta is not None
            }
            if len(photos) >= cfg.new_person_min_photos:
                exemplars = sorted(int(face_ids[p]) for p in info.members)[:20]
                new_persons.append(
                    {
                        "kind": "new_person",
                        "confidence": None,
                        "payload": {
                            "face_ids": exemplars,
                            "size": len(info.members),
                            "photo_count": len(photos),
                            "suggested_name": None,
                        },
                    }
                )

        # --- merge: two persons splitting a single cluster ---
        if info.labeled_total:
            strong = [
                pk
                for pk, cnt in info.votes.items()
                if cnt / info.labeled_total >= cfg.merge_vote_fraction
            ]
            for a, b in itertools.combinations(sorted(strong), 2):
                pair = (a, b)
                if pair in merge_pairs_seen:
                    continue
                merge_pairs_seen.add(pair)
                merges.append(
                    _merge_payload(
                        a,
                        b,
                        evidence={
                            "cluster_id": cid,
                            "vote_fractions": {
                                _pk_str(a): info.votes[a] / info.labeled_total,
                                _pk_str(b): info.votes[b] / info.labeled_total,
                            },
                            "exemplars": {
                                _pk_str(a): _exemplars(face_ids, info, label_map, a),
                                _pk_str(b): _exemplars(face_ids, info, label_map, b),
                            },
                        },
                    )
                )

    # --- merge: two clusters mapped to different persons, close centroids ---
    mapped = [info for info in clusters.values() if info.mapped_person is not None]
    for ca, cb in itertools.combinations(mapped, 2):
        if ca.mapped_person == cb.mapped_person:
            continue
        if ca.centroid is None or cb.centroid is None:
            continue
        sim = float(ca.centroid @ cb.centroid)
        if sim <= cfg.merge_centroid_sim:
            continue
        a, b = sorted([ca.mapped_person, cb.mapped_person])
        if (a, b) in merge_pairs_seen:
            continue
        merge_pairs_seen.add((a, b))
        # Order exemplar lookup by which cluster maps to which person.
        info_a, info_b = (ca, cb) if ca.mapped_person == a else (cb, ca)
        merges.append(
            _merge_payload(
                a,
                b,
                evidence={
                    "cluster_ids": [info_a.cluster_id, info_b.cluster_id],
                    "centroid_sim": sim,
                    "exemplars": {
                        _pk_str(a): _exemplars(face_ids, info_a, label_map, a),
                        _pk_str(b): _exemplars(face_ids, info_b, label_map, b),
                    },
                },
            )
        )

    emitter.progress("cluster.crossref", len(clusters), len(clusters))
    emitter.log(
        "info",
        f"cluster.crossref: proposed {len(assigns)} assign(s), {len(reassigns)} reassign(s), "
        f"{len(merges)} merge(s), {len(new_persons)} new person(s)",
        phase="cluster.crossref",
    )

    nearest_assigns, nearest_reassigns, nearest_predicted = _nearest_person(
        face_ids, X, label_map, predicted_person, settings, face_meta, person_photos,
        known_persons, syno_face_ids, {r["payload"]["face_id"] for r in reassigns},
    )
    assigns.extend(nearest_assigns)
    reassigns.extend(nearest_reassigns)
    for fid, (pk, conf) in nearest_predicted.items():
        predicted_person[fid] = pk
        predicted_confidence[fid] = conf
    if one_per_photo:
        assigns, reassigns = _split_kinds(_one_per_photo([*assigns, *reassigns]))

    return ClusterResult(
        face_ids=face_ids,
        labels=labels,
        clusters=clusters,
        assigns=assigns,
        new_persons=new_persons,
        merges=merges,
        predicted_person=predicted_person,
        reassigns=reassigns,
        predicted_confidence=predicted_confidence,
        identity_disagreements=(
            find_disagreements(
                face_ids, X, labels, label_map, settings, face_meta, syno_face_ids, reassigns
            )
            if cfg.flag_identity_disagreements else []
        ),
    )


def _one_per_photo(items: list[dict]) -> list[dict]:
    """Keep the most confident proposal per (space, photo, target person).

    Two faces in one photo cannot both be the same person, whichever path
    proposed them. Ties go to the lower face id; survivors keep their order.
    """
    best: dict[tuple[str, int, PersonKey], dict] = {}
    for item in items:
        p = item["payload"]
        key = (p["space"], p["photo_id"], item["person_key"])
        held = best.get(key)
        if held is None or (item["confidence"], -p["face_id"]) > (
            held["confidence"], -held["payload"]["face_id"]
        ):
            best[key] = item
    kept = {id(item) for item in best.values()}
    return [item for item in items if id(item) in kept]


def _split_kinds(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """(assigns, reassigns)."""
    return (
        [a for a in items if a["kind"] != "reassign"],
        [a for a in items if a["kind"] == "reassign"],
    )


#: Tagged faces averaged per person when scoring a stranded face: a single best
#: match is too easily won by one look-alike photo of someone else.
_NEAREST_TOPK = 5
_NEAREST_CHUNK = 1024
#: A detection only YOLO made, which SCRFD never confirmed. Profiles, the back
#: of a head and outright non-faces (pets, flowers, blur) all land in one region
#: of embedding space, so as probe or reference they match each other instead
#: of an identity.
_UNCONFIRMED_DETECTOR = "yolo"


def _nearest_person(
    face_ids: np.ndarray,
    X: np.ndarray,
    label_map: dict[int, PersonKey],
    predicted_person: dict[int, PersonKey],
    settings: Settings,
    face_meta: dict[int, dict],
    person_photos: set[tuple[str, int, int]],
    known_persons: set[PersonKey] | None,
    syno_face_ids: dict[int, int] | None = None,
    reassigned: set[int] = frozenset(),
) -> tuple[list[dict], list[dict], dict[int, tuple[PersonKey, float]]]:
    """Attribute faces cluster mapping cannot reach straight to a known person.

    Each probe is scored against every person in its space by mean similarity
    to that person's ``_NEAREST_TOPK`` closest tagged faces (never itself), and
    attributed when the best score clears ``nearest_person_sim`` by
    ``nearest_person_margin`` over the runner-up, and the winner has at least
    ``min_labeled`` tagged faces. Two kinds of probe:

    - an untagged face outside every mapped cluster — most of all a singleton —
      becomes a ``low_confidence`` assign, and its prediction and score feed
      ``predicted_person`` and ``predicted_confidence`` (made before the
      already-tagged-photo filter, as for clusters);
    - a tagged face (given ``syno_face_ids``) whose best person is not the one
      Synology gave it becomes a ``reassign``, which moves the existing face.
      That covers faces in Synology's unlisted persons and plainly wrong tags.
      Skipped when its cluster maps to the person Synology gave it, or when
      the cluster pass already proposed a reassign for it (``reassigned``).

    Only ``known_persons`` are candidates (``None``: every labelled person),
    and a face only YOLO detected is neither probe nor reference: let in, the
    person Synology has given the most such faces attracts every other one.
    Synology keeps thousands of unlisted one- and two-face persons whose faces
    still label ours; as targets they are useless, and with one face their
    score is a single best match, which outbids every real person.
    """
    cfg = settings.crossref
    if cfg.nearest_person_sim >= 1.0 or not X.shape[0]:
        return [], [], {}

    pos_of = {int(fid): i for i, fid in enumerate(face_ids.tolist())}
    tagged: dict[str, dict[PersonKey, list[int]]] = {}
    for fid, pk in label_map.items():
        pos = pos_of.get(fid)
        if (
            pos is not None
            and (known_persons is None or pk in known_persons)
            and _confirmed(face_meta.get(fid))
        ):
            tagged.setdefault(pk[0], {}).setdefault(pk, []).append(pos)

    probes: dict[str, list[int]] = {}
    for pos, fid in enumerate(face_ids.tolist()):
        meta = face_meta.get(int(fid))
        if not _confirmed(meta) or meta["space"] not in tagged:
            continue
        current = label_map.get(fid)
        if current is None:
            if fid in predicted_person or (syno_face_ids is not None and fid in syno_face_ids):
                continue
        elif (
            syno_face_ids is None
            or fid not in syno_face_ids
            or fid in reassigned
            or current[0] != meta["space"]  # cannot move a face across spaces
            or predicted_person.get(fid) == current
        ):
            continue
        probes.setdefault(meta["space"], []).append(pos)

    emitter = get_emitter()
    emitter.phase("cluster.nearest")
    total = sum(len(p) for p in probes.values())
    done = 0
    predicted: dict[int, tuple[PersonKey, float]] = {}
    found: list[dict] = []
    for space, positions in sorted(probes.items()):
        persons = sorted(tagged[space])
        pidx = {pk: j for j, pk in enumerate(persons)}
        cols = np.concatenate([np.asarray(tagged[space][pk]) for pk in persons])
        bounds = np.cumsum([0] + [len(tagged[space][pk]) for pk in persons])
        L = X[cols]
        for start in range(0, len(positions), _NEAREST_CHUNK):
            emitter.progress("cluster.nearest", done, total)
            chunk = np.asarray(positions[start : start + _NEAREST_CHUNK])
            S = X[chunk] @ L.T
            S[chunk[:, None] == cols[None, :]] = -np.inf  # a tagged probe is no evidence for itself
            scores = np.empty((len(chunk), len(persons)), dtype=np.float32)
            for j in range(len(persons)):
                seg = S[:, bounds[j] : bounds[j + 1]]
                k = min(_NEAREST_TOPK, seg.shape[1])
                top = np.partition(seg, seg.shape[1] - k, axis=1)[:, -k:]
                finite = np.isfinite(top)
                n = finite.sum(axis=1)
                scores[:, j] = np.where(
                    n > 0, np.where(finite, top, 0.0).sum(axis=1) / np.maximum(n, 1), -1.0
                )
            order = np.argsort(-scores, axis=1, kind="stable")
            for row, pos in enumerate(chunk.tolist()):
                best_j = int(order[row, 0])
                best = float(scores[row, best_j])
                runner_j = int(order[row, 1]) if len(persons) > 1 else None
                margin = (
                    best - float(scores[row, runner_j]) if runner_j is not None else float("inf")
                )
                if best < cfg.nearest_person_sim or margin < cfg.nearest_person_margin:
                    continue
                fid = int(face_ids[pos])
                pk = persons[best_j]
                current = label_map.get(fid)
                if current == pk or len(tagged[space][pk]) < cfg.min_labeled:
                    continue
                if current is None:
                    predicted[fid] = (pk, best)
                meta = face_meta[fid]
                if (pk[0], pk[1], meta["photo_id"]) in person_photos:
                    continue
                payload = {
                    "face_id": fid,
                    "photo_id": meta["photo_id"],
                    "space": space,
                    "person_id": pk[1],
                    "person_name": None,
                    "bbox_normalized": meta["bbox_norm"],
                    "confidence": best,
                    "nearest_person": {
                        "margin": None if runner_j is None else margin,
                        "runner_up_person_id": (
                            None if runner_j is None else persons[runner_j][1]
                        ),
                    },
                }
                item = {"confidence": best, "person_key": pk, "payload": payload}
                if current is None:
                    item["kind"] = "low_confidence"
                else:
                    from_j = pidx.get(current)
                    item["kind"] = "reassign"
                    item["from_person_key"] = current
                    payload.update(
                        syno_face_id=syno_face_ids[fid],
                        from_person_id=current[1],
                        from_person_name=None,
                        from_similarity=None if from_j is None else float(scores[row, from_j]),
                    )
                found.append(item)
            done += len(chunk)
    emitter.progress("cluster.nearest", total, total)

    found.sort(key=lambda a: a["payload"]["face_id"])
    assigns = [a for a in found if a["kind"] == "low_confidence"]
    reassigns = [a for a in found if a["kind"] == "reassign"]
    emitter.log(
        "info",
        f"cluster.nearest: {total} face(s) scored; {len(assigns)} assign(s) and "
        f"{len(reassigns)} reassign(s) proposed",
        phase="cluster.nearest",
    )
    return assigns, reassigns, predicted


def _confirmed(meta: dict | None) -> bool:
    return meta is not None and meta.get("detector") != _UNCONFIRMED_DETECTOR


def _l2(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v if n == 0 else (v / n)


def _pk_str(pk: PersonKey) -> str:
    return f"{pk[0]}:{pk[1]}"


def _exemplars(
    face_ids: np.ndarray, info: ClusterInfo, label_map: dict[int, PersonKey], pk: PersonKey
) -> list[int]:
    out = [
        int(face_ids[p])
        for p in info.members
        if label_map.get(int(face_ids[p])) == pk
    ]
    return sorted(out)[:8]


def _merge_payload(a: PersonKey, b: PersonKey, evidence: dict) -> dict:
    return {
        "kind": "merge",
        "confidence": None,
        "person_a": {"space": a[0], "person_id": a[1], "name": None},
        "person_b": {"space": b[0], "person_id": b[1], "name": None},
        "person_key_a": a,
        "person_key_b": b,
        "payload": {
            "person_a": {"space": a[0], "person_id": a[1], "name": None},
            "person_b": {"space": b[0], "person_id": b[1], "name": None},
            "evidence": evidence,
        },
    }


# --------------------------------------------------------------------------- #
# Orchestration (writes DB)
# --------------------------------------------------------------------------- #
def _cluster_labels(indices, sims, settings: Settings) -> np.ndarray:
    if settings.clustering.algorithm == "hdbscan":
        return hdbscan_alt.cluster_hdbscan(indices, sims, settings)
    return chinese_whispers.chinese_whispers(
        indices,
        sims,
        edge_threshold=settings.clustering.edge_threshold,
        iterations=settings.clustering.cw_iterations,
        seed=settings.clustering.seed,
    )


def _load_person_photos(conn: Connection) -> set[tuple[str, int, int]]:
    return {
        (row["space"], int(row["person_id"]), int(row["photo_id"]))
        for row in conn.execute(
            "SELECT space, person_id, photo_id FROM person_photos"
        )
    }


def load_known_persons(conn: Connection) -> set[PersonKey]:
    """Persons Synology still lists — the only valid targets for a suggestion."""
    return {
        (row["space"], int(row["id"]))
        for row in conn.execute("SELECT space, id FROM persons WHERE deleted = 0")
    }


def load_hidden_persons(conn: Connection) -> set[PersonKey]:
    """Persons hidden in Synology Photos (``persons.show = 0``)."""
    return {
        (row["space"], int(row["id"]))
        for row in conn.execute(
            "SELECT space, id FROM persons WHERE show = 0 AND deleted = 0"
        )
    }


def _suppressed_for_hidden(kind: str, mode: str) -> bool:
    """Whether ``[crossref] hidden_persons`` drops a ``kind`` aimed at a hidden person."""
    if mode == "skip":
        return True
    return mode == "confident_only" and kind == "low_confidence"


def _load_person_names(conn: Connection) -> dict[PersonKey, str | None]:
    return {
        (row["space"], int(row["id"])): row["name"]
        for row in conn.execute("SELECT space, id, name FROM persons")
    }


def _existing_identities(conn: Connection) -> dict[str, set]:
    """Payload identities already pending/approved/applied/hidden from ANY run.

    ``hidden`` counts as seen — that is the whole difference between hiding a
    suggestion and rejecting it. A rejected row is deliberately re-proposed on
    the next run; a hidden one is a human saying "never again".

    ``photo_person`` is the (space, photo, person) each open assign or reassign
    puts a person on, so a second face on that photo is never proposed for the
    same person. A hidden row is left out of it: hiding A -> X says A is not X,
    which leaves B -> X on the same photo open.

    A hidden face -> person pair lands in both ``assign`` and ``reassign``:
    hiding says the face is not that person whatever Synology currently holds
    for it, so a hidden reassign must not come back as an assign once Synology
    untags the face, nor the other way round.
    """
    assigns: set[tuple[int, int]] = set()
    merges: set[tuple] = set()
    new_persons: set[tuple] = set()
    reassigns: set[tuple[int, int]] = set()
    active_reassign_sources: set[tuple[str, int, int]] = set()
    photo_person: set[tuple[str, int, int]] = set()
    for row in conn.execute(
        "SELECT kind, status, payload_json FROM review_queue "
        "WHERE status IN ('pending','approved','applied','hidden')"
    ):
        try:
            payload = json.loads(row["payload_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        kind = row["kind"]
        if (
            kind in ("assign", "low_confidence", "reassign")
            and row["status"] != "hidden"
            and "photo_id" in payload
            and "person_id" in payload
        ):
            photo_person.add(
                (
                    str(payload.get("space") or "personal"),
                    int(payload["photo_id"]),
                    int(payload["person_id"]),
                )
            )
        if kind in ("assign", "low_confidence"):
            if "face_id" in payload and "person_id" in payload:
                assigns.add((int(payload["face_id"]), int(payload["person_id"])))
                # A human retargeted this face: the suggestion they overruled is
                # no longer in any payload, so register it too or the next run
                # proposes the wrong person all over again.
                if payload.get("original_person_id") is not None:
                    assigns.add(
                        (int(payload["face_id"]), int(payload["original_person_id"]))
                    )
        elif kind in ("merge", "merge_named"):
            pa, pb = payload.get("person_a"), payload.get("person_b")
            if pa and pb:
                key = tuple(
                    sorted(
                        [
                            (pa["space"], int(pa["person_id"])),
                            (pb["space"], int(pb["person_id"])),
                        ]
                    )
                )
                merges.add(key)
        elif kind == "new_person":
            fids = payload.get("face_ids")
            if fids:
                new_persons.add(tuple(sorted(int(f) for f in fids)))
        elif kind == "reassign":
            # Keyed on (our face, target person): the claim "this face is X"
            # stays the same even if Synology relabels it to a different
            # wrong person between runs.
            if "face_id" in payload and "person_id" in payload:
                reassigns.add((int(payload["face_id"]), int(payload["person_id"])))
            if row["status"] in ("pending", "approved") and all(
                payload.get(k) is not None for k in ("space", "syno_face_id", "from_person_id")
            ):
                active_reassign_sources.add((
                    payload["space"], int(payload["syno_face_id"]), int(payload["from_person_id"])
                ))
        if (
            row["status"] == "hidden"
            and kind in ("assign", "low_confidence", "reassign")
            and "face_id" in payload
            and "person_id" in payload
        ):
            pair = (int(payload["face_id"]), int(payload["person_id"]))
            assigns.add(pair)
            reassigns.add(pair)
    return {
        "assign": assigns,
        "merge": merges,
        "new_person": new_persons,
        "reassign": reassigns,
        "active_reassign_sources": active_reassign_sources,
        "photo_person": photo_person,
    }


def _photo_person(item: dict) -> tuple[str, int, int]:
    p = item["payload"]
    return (p["space"], int(p["photo_id"]), int(item["person_key"][1]))


def run_clustering(conn: Connection, settings: Settings) -> int:
    """Full clustering + cross-reference pass. Returns the new run_id.

    Deterministic given ``settings.clustering.seed``.
    """
    emitter = get_emitter()

    emitter.phase("cluster.load")
    face_ids, X = graph.load_fused(conn, settings)

    excluded: set[int] = set()
    all_labels, all_syno_ids = label_faces_with_ids(conn, settings, excluded=excluded)
    if excluded:
        keep = ~np.isin(face_ids, list(excluded))
        face_ids, X = face_ids[keep], X[keep]

    emitter.phase("cluster.graph")
    indices, sims = graph.build_or_load_graph(settings, face_ids, X)

    emitter.phase("cluster.labels")
    labels = _cluster_labels(indices, sims, settings)

    emitter.phase("cluster.crossref")
    present = set(int(f) for f in face_ids.tolist())
    label_map = {fid: pk for fid, pk in all_labels.items() if fid in present}
    syno_face_ids = {
        fid: sfid for fid, sfid in all_syno_ids.items() if fid in present
    }
    face_meta = _load_face_meta(conn)
    if settings.crossref.flag_identity_disagreements:
        add_face_quality(conn, face_meta)
        source_boxes = {
            (r["space"], r["syno_face_id"]): (r["x1"], r["y1"], r["x2"], r["y2"])
            for r in conn.execute("SELECT space, syno_face_id, x1, y1, x2, y2 FROM syno_faces")
        }
        for fid, source_id in syno_face_ids.items():
            meta = face_meta[fid]
            source = source_boxes.get((meta["space"], source_id))
            if meta.get("reliable_face") and (source is None or _iou(tuple(meta["bbox_norm"]), source) < 0.5):
                meta["reliable_face"] = False
    person_photos = _load_person_photos(conn)
    result = _crossref_core(
        face_ids, X, labels, label_map, settings, face_meta, person_photos,
        syno_face_ids=syno_face_ids, known_persons=load_known_persons(conn),
        one_per_photo=False,
    )

    emitter.phase("cluster.persist")
    names = _load_person_names(conn)

    def name_of(pk: PersonKey) -> str | None:
        return names.get(pk)

    existing = _existing_identities(conn)
    enabled = set(settings.crossref.proposal_kinds)
    hidden_mode = settings.crossref.hidden_persons
    hidden = load_hidden_persons(conn) if hidden_mode != "suggest" else set()
    hidden_skipped = 0
    ts = store.now()

    params = {
        "clustering": settings.clustering.model_dump(),
        "crossref": settings.crossref.model_dump(),
    }
    if settings.crossref.flag_identity_disagreements:
        # Keep the read-only findings with the run that produced them, outside
        # review_queue, where bulk approval and the writer look for actions.
        params["identity_disagreements"] = [
            {**finding, "current_person_name": name_of((finding["space"], finding["current_person_id"]))}
            for finding in result.identity_disagreements
            if (finding["space"], finding["syno_face_id"], finding["current_person_id"])
            not in existing["active_reassign_sources"]
        ]
    cur = conn.execute(
        "INSERT INTO cluster_runs (params_json, created_at) VALUES (?, ?)",
        (json.dumps(params), ts),
    )
    run_id = int(cur.lastrowid)

    # clusters + cluster_members
    for done, cid in enumerate(sorted(result.clusters)):
        emitter.progress("cluster.persist", done, len(result.clusters))
        info = result.clusters[cid]
        mapped = info.mapped_person
        conn.execute(
            "INSERT INTO clusters (run_id, cluster_id, size, mapped_person_id, "
            "map_space, vote_fraction, labeled_count, cohesion) VALUES (?,?,?,?,?,?,?,?)",
            (
                run_id,
                cid,
                len(info.members),
                mapped[1] if mapped else None,
                mapped[0] if mapped else None,
                info.vote_fraction,
                info.labeled_total,
                info.cohesion,
            ),
        )
        for pos in info.members:
            conn.execute(
                "INSERT INTO cluster_members (run_id, cluster_id, face_id) VALUES (?,?,?)",
                (run_id, cid, int(face_ids[pos])),
            )

    # review_queue with cross-run dedup. The per-photo contest runs only on
    # what survives these filters, or an already-seen winner would block the
    # runner-up for good.
    def queueable(item: dict) -> bool:
        nonlocal hidden_skipped
        kind = item["kind"]
        pk = item["person_key"]
        seen = existing["reassign" if kind == "reassign" else "assign"]
        if (
            kind not in enabled
            or (item["payload"]["face_id"], pk[1]) in seen
            or _photo_person(item) in existing["photo_person"]
        ):
            return False
        if pk in hidden and _suppressed_for_hidden(kind, hidden_mode):
            hidden_skipped += 1
            return False
        return True

    assigns, reassigns = _split_kinds(
        _one_per_photo([a for a in [*result.assigns, *result.reassigns] if queueable(a)])
    )
    for item in sorted(assigns, key=lambda x: x["payload"]["face_id"]):
        pk = item["person_key"]
        payload = dict(item["payload"])
        payload["person_name"] = name_of(pk)
        conn.execute(
            "INSERT INTO review_queue (run_id, kind, payload_json, confidence, created_at) "
            "VALUES (?,?,?,?,?)",
            (run_id, item["kind"], json.dumps(payload), item["confidence"], ts),
        )

    for item in sorted(reassigns, key=lambda x: x["payload"]["face_id"]):
        pk = item["person_key"]
        payload = dict(item["payload"])
        payload["person_name"] = name_of(pk)
        payload["from_person_name"] = name_of(item["from_person_key"])
        conn.execute(
            "INSERT INTO review_queue (run_id, kind, payload_json, confidence, created_at) "
            "VALUES (?,?,?,?,?)",
            (run_id, "reassign", json.dumps(payload), item["confidence"], ts),
        )

    for item in result.new_persons:
        key = tuple(sorted(item["payload"]["face_ids"]))
        if "new_person" not in enabled or key in existing["new_person"]:
            continue
        existing["new_person"].add(key)
        conn.execute(
            "INSERT INTO review_queue (run_id, kind, payload_json, confidence, created_at) "
            "VALUES (?,?,?,?,?)",
            (run_id, "new_person", json.dumps(item["payload"]), None, ts),
        )

    for item in result.merges:
        a, b = item["person_key_a"], item["person_key_b"]
        key = tuple(sorted([a, b]))
        name_a, name_b = name_of(a), name_of(b)
        # Joining two already-named people destroys a human label and is
        # irreversible — split it into a distinct, more strictly gated kind.
        kind = (
            "merge_named"
            if (name_a or "").strip() and (name_b or "").strip()
            else "merge"
        )
        if kind not in enabled or key in existing["merge"]:
            continue
        existing["merge"].add(key)
        payload = item["payload"]
        payload["person_a"]["name"] = name_a
        payload["person_b"]["name"] = name_b
        conn.execute(
            "INSERT INTO review_queue (run_id, kind, payload_json, confidence, created_at) "
            "VALUES (?,?,?,?,?)",
            (run_id, kind, json.dumps(payload), None, ts),
        )

    emitter.progress("cluster.persist", len(result.clusters), len(result.clusters))
    queue_inserts = conn.execute(
        "SELECT COUNT(*) FROM review_queue WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
    conn.commit()
    emitter.log(
        "info",
        f"cluster run {run_id}: {len(result.clusters)} cluster(s) stored, "
        f"{queue_inserts} new review item(s) queued (cross-run duplicates skipped)",
        phase="cluster.persist",
    )
    if hidden_skipped:
        emitter.log(
            "info",
            f"cluster run {run_id}: {hidden_skipped} suggestion(s) for people hidden in "
            f"Synology Photos left out (crossref.hidden_persons = {hidden_mode})",
            phase="cluster.persist",
        )
    emitter.result(
        stats={
            "run_id": run_id,
            "clusters": len(result.clusters),
            "queue_inserts": int(queue_inserts),
            "hidden_skipped": hidden_skipped,
        }
    )
    return run_id
