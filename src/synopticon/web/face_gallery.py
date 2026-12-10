"""Chronological contact sheet of synced Synology face assignments."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated

from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from ..review.gallery import queue_action
from ..geometry import resolve_frame, rotate_box
from ..cluster.crossref import match_boxes
from ..sync.downloads import original_path
from ..syno import foto
from ..syno.client import SynoError



class GalleryTarget(BaseModel):
    target_id: Annotated[int, Field(strict=True, gt=0)]


def _preview_version(row):
    # The sync timestamp is per run, even when every source pixel is unchanged.
    source = (row["photo_id"], row["unit_id"], row["cache_key"] or row["indexed_time"],
              row["x1"], row["y1"], row["x2"], row["y2"])
    return sha256(repr(source).encode()).hexdigest()[:24]


def _thumbnail(source, box, frame=None, rotation=0):
    with Image.open(source) as raw:
        image = ImageOps.exif_transpose(raw)
        width, height = image.size
        x1, y1, x2, y2 = box
        if frame is not None:
            local = rotate_box({"x": x1, "y": y1, "w": x2-x1, "h": y2-y1}, (-rotation) % 360)
            x1, y1 = local["x"] * frame[0] / width, local["y"] * frame[1] / height
            x2 = x1 + local["w"] * frame[0] / width
            y2 = y1 + local["h"] * frame[1] / height
        bounds = (
            max(0, round(x1 * width)), max(0, round(y1 * height)),
            min(width, round(x2 * width)), min(height, round(y2 * height)),
        )
        if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
            raise ValueError("Empty face box")
        face = image.crop(bounds).convert("RGB")
        face.thumbnail((112, 112), Image.Resampling.LANCZOS)
        output = BytesIO()
        face.save(output, "JPEG", quality=82)
        return output.getvalue()


def register_face_gallery(app, settings, conn, session):
    root = Path(settings.storage.crops_dir).resolve()
    decoders = BoundedSemaphore(2)
    headers = {"Cache-Control": "private, max-age=86400"}

    def queue(space, person_id, face_id, target_id=None):
        if space not in settings.nas.spaces:
            return JSONResponse({"error": "Unknown library space"}, status_code=422)
        c = conn()
        try:
            return queue_action(c, space, person_id, face_id, target_id)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        finally:
            c.close()

    @app.post("/api/face-gallery/{space}/{person_id}/{face_id}/reassign")
    def queue_reassign(space: str, person_id: int, face_id: int, body: GalleryTarget):
        return queue(space, person_id, face_id, body.target_id)

    @app.get("/api/face-gallery/people")
    def people():
        c = conn()
        try:
            return [{"id": row["id"], "space": row["space"], "name": row["name"]}
                    for row in c.execute("SELECT id,space,name FROM persons WHERE deleted=0 ORDER BY name,space,id")
                    if row["space"] in settings.nas.spaces]
        finally:
            c.close()

    @app.get("/api/face-gallery/{space}/{person_id}")
    def gallery(space: str, person_id: int):
        if space not in settings.nas.spaces:
            return JSONResponse({"error": "Unknown library space"}, status_code=422)
        c = conn()
        try:
            person = c.execute(
                "SELECT name FROM persons WHERE space=? AND id=? AND deleted=0", (space, person_id)
            ).fetchone()
            if person is None:
                return JSONResponse({"error": "Person is no longer in the library"}, status_code=404)
            rows = c.execute(
                "SELECT s.syno_face_id AS id, s.photo_id, p.time, s.synced_at, p.cache_key, p.unit_id, "
                "p.indexed_time, s.x1, s.y1, s.x2, s.y2 "
                "FROM syno_faces s JOIN photos p ON p.space=s.space AND p.id=s.photo_id "
                "WHERE s.space=? AND s.person_id=? AND p.deleted=0 "
                "ORDER BY CASE WHEN p.time IS NULL OR p.time=0 THEN 1 ELSE 0 END, "
                "p.time, p.id, s.syno_face_id", (space, person_id),
            ).fetchall()
            missing = c.execute(
                "SELECT p.id, p.filename, p.time, p.unit_id, p.cache_key FROM person_photos t JOIN photos p ON p.id=t.photo_id "
                "AND p.space=t.space WHERE t.space=? AND t.person_id=? AND p.deleted=0 "
                "AND NOT EXISTS (SELECT 1 FROM syno_faces s WHERE s.space=t.space "
                "AND s.photo_id=t.photo_id AND s.person_id=t.person_id) "
                "ORDER BY CASE WHEN p.time IS NULL OR p.time=0 THEN 1 ELSE 0 END, p.time, p.id",
                (space, person_id),
            ).fetchall()
            return {
                "name": person["name"], "missing": len(missing),
                "missing_photos": [dict(r) for r in missing],
                "faces": [{"id": r["id"], "photo_id": r["photo_id"], "time": r["time"],
                           "version": _preview_version(r), "unit_id": r["unit_id"],
                           "cache_key": r["cache_key"], "synced_at": r["synced_at"]} for r in rows],
            }
        finally:
            c.close()

    @app.get("/api/face-gallery/{space}/{person_id}/{face_id}")
    def thumbnail(space: str, person_id: int, face_id: int):
        if space not in settings.nas.spaces:
            return JSONResponse({"error": "Unknown library space"}, status_code=422)
        c = conn()
        try:
            row = c.execute(
                "SELECT p.*, s.photo_id, s.x1, s.x2, s.y1, s.y2 FROM syno_faces s "
                "JOIN photos p ON p.space=s.space AND p.id=s.photo_id "
                "WHERE s.space=? AND s.person_id=? AND s.syno_face_id=? AND p.deleted=0",
                (space, person_id, face_id),
            ).fetchone()
            if row is None:
                return Response(status_code=404)
            version = _preview_version(row)
            hit = c.execute(
                "SELECT jpeg FROM face_previews WHERE space=? AND syno_face_id=? AND version=?",
                (space, face_id, version),
            ).fetchone()
            if hit is not None:
                return Response(bytes(hit["jpeg"]), media_type="image/jpeg", headers=headers)
            jpeg = None
            faces = c.execute("SELECT face_id,x,y,w,h,crop_path FROM faces WHERE space=? AND photo_id=?",
                              (space, row["id"])).fetchall()
            tags = c.execute("SELECT * FROM syno_faces WHERE space=? AND photo_id=?",
                             (space, row["id"])).fetchall()
            frame, rotation, _ = resolve_frame(row, faces, tags)
            boxes = []
            if frame[0] and frame[1]:
                for face in faces:
                    box = rotate_box({"x": face["x"] / frame[0], "y": face["y"] / frame[1],
                                      "w": face["w"] / frame[0], "h": face["h"] / frame[1]}, rotation)
                    boxes.append((face["face_id"], (box["x"], box["y"], box["x"]+box["w"], box["y"]+box["h"])))
            pairs = match_boxes(boxes, [(t["syno_face_id"], (t["x1"], t["y1"], t["x2"], t["y2"])) for t in tags])
            for fid, tag, iou in pairs:
                if tag == face_id and iou >= 0.6:
                    crop = next(f for f in faces if f["face_id"] == fid)
                    if crop["crop_path"]:
                        path = Path(crop["crop_path"]).resolve()
                        if path.is_relative_to(root) and path.is_file():
                            try:
                                jpeg = path.read_bytes()
                            except OSError:
                                pass
                            break
        finally:
            c.close()

        box = tuple(row[key] for key in ("x1", "y1", "x2", "y2"))
        cached = original_path(settings, row)
        if jpeg is None:
            if not decoders.acquire(blocking=False):
                return Response(status_code=503, headers={"Retry-After": "1"})
            try:
                if cached.is_file():
                    try:
                        import pillow_heif
                        pillow_heif.register_heif_opener()
                        jpeg = _thumbnail(cached, box, frame if faces else None, rotation)
                    except (OSError, ValueError):
                        pass
                if jpeg is None:
                    try:
                        with session.use() as client:
                            data = b"".join(foto.download_item_thumbnail(
                                client, space, row["id"], row["cache_key"] or "", "xl"
                            ))
                        jpeg = _thumbnail(BytesIO(data), box)
                    except (SynoError, OSError, ValueError):
                        return JSONResponse({"error": "Face thumbnail unavailable"}, status_code=502)
            finally:
                decoders.release()
        c = conn()
        try:
            c.execute(
                "INSERT INTO face_previews (space,syno_face_id,version,jpeg) "
                "SELECT space,syno_face_id,?,? FROM syno_faces "
                "WHERE space=? AND syno_face_id=? AND person_id=? AND photo_id=? "
                "ON CONFLICT(space,syno_face_id) DO UPDATE SET version=excluded.version, jpeg=excluded.jpeg",
                (version, jpeg, space, face_id, person_id, row["id"]),
            )
            c.commit()
        finally:
            c.close()
        return Response(jpeg, media_type="image/jpeg", headers=headers)
