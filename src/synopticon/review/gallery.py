"""Queue gallery decisions locally; NAS writes belong to apply."""

import json

from ..db import store
from ..geometry import resolve_frame, rotate_box
from ..cluster.crossref import match_boxes
from .queries import _supersede_face_rows


def queue_action(conn, space, person_id, syno_face_id, target_id):
    row = conn.execute(
        "SELECT s.*, p.deleted FROM syno_faces s JOIN photos p "
        "ON p.space=s.space AND p.id=s.photo_id WHERE s.space=? AND s.syno_face_id=?",
        (space, syno_face_id),
    ).fetchone()
    if row is None or row["deleted"] or row["person_id"] != person_id:
        raise LookupError("Face assignment changed. Sync and reload the gallery.")
    target = conn.execute(
        "SELECT name FROM persons WHERE space=? AND id=? AND deleted=0 AND show=1",
        (space, target_id),
    ).fetchone()
    if target is None or not target["name"] or target_id == person_id:
        raise ValueError("Choose a different named person in the same library space.")
    payload = {"space": space, "photo_id": row["photo_id"], "syno_face_id": syno_face_id,
               "from_person_id": person_id, "from_person_name": row["name"],
               "person_id": target_id, "person_name": target["name"], "manual_target": True,
               "source": "face-gallery"}
    faces = conn.execute("SELECT face_id,x,y,w,h FROM faces WHERE space=? AND photo_id=?",
                         (space, row["photo_id"])).fetchall()
    photo = conn.execute("SELECT * FROM photos WHERE space=? AND id=?", (space, row["photo_id"])).fetchone()
    tags = conn.execute("SELECT * FROM syno_faces WHERE space=? AND photo_id=?", (space, row["photo_id"])).fetchall()
    frame, rotation, _ = resolve_frame(photo, faces, tags)
    boxes = []
    if frame[0] and frame[1]:
        for face in faces:
            box = rotate_box({"x": face["x"]/frame[0], "y": face["y"]/frame[1],
                              "w": face["w"]/frame[0], "h": face["h"]/frame[1]}, rotation)
            boxes.append((face["face_id"], (box["x"],box["y"],box["x"]+box["w"],box["y"]+box["h"])))
    for fid, native_id, _ in match_boxes(boxes, [(t["syno_face_id"],(t["x1"],t["y1"],t["x2"],t["y2"])) for t in tags]):
        if native_id == syno_face_id:
            payload["face_id"] = fid
            break
    competing = []
    for previous in conn.execute("SELECT item_id,payload_json FROM review_queue WHERE kind='reassign' AND status IN ('pending','approved','failed')"):
        try: old=json.loads(previous["payload_json"])
        except (TypeError,ValueError): continue
        if old.get("space")==space and old.get("syno_face_id")==syno_face_id:
            competing.append((previous["item_id"],old))
    now=store.now()
    cur=conn.execute("INSERT INTO review_queue (kind,payload_json,confidence,status,decided_at,decided_by,created_at) VALUES ('reassign',?,NULL,'approved',?,'face-gallery',?)",(json.dumps(payload),now,now))
    item_id=int(cur.lastrowid)
    for old_id,old in competing:
        old["superseded_by"]=item_id
        conn.execute("UPDATE review_queue SET status='hidden',payload_json=? WHERE item_id=?",(json.dumps(old),old_id))
    if payload.get("face_id") is not None: _supersede_face_rows(conn,payload["face_id"],item_id)
    conn.commit()
    return {"item_id":item_id,"kind":"reassign","status":"approved"}
