"""Chronological contact sheet of synced Synology face assignments."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool

from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageOps

from ..db import store
from ..syno.writeback import SynoWriter
from ..review.queries import photo_syno_match
from ..sync.downloads import original_path
from ..syno import foto
from ..syno.client import SynoError


def _preview_version(row):
    # The sync timestamp is per run, even when every source pixel is unchanged.
    source = (row["photo_id"], row["unit_id"], row["cache_key"] or row["indexed_time"],
              row["x1"], row["y1"], row["x2"], row["y2"])
    return sha256(repr(source).encode()).hexdigest()[:24]


def _thumbnail(source, box):
    with Image.open(source) as raw:
        image = ImageOps.exif_transpose(raw)
        width, height = image.size
        x1, y1, x2, y2 = box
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


PositiveId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class FaceEdit(BaseModel):
    action: Literal["move", "delete"]
    photo_id: PositiveId
    target_id: PositiveId | None = None
    confirm: StrictBool = False
    confirm_phrase: str = ""


def register_face_gallery(app, settings, conn, session, invalidate):
    root = Path(settings.storage.crops_dir).resolve()
    decoders = BoundedSemaphore(2)
    headers = {"Cache-Control": "private, max-age=86400"}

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
            for fid, tag in photo_syno_match(c, space, row["id"]).items():
                if tag["syno_face_id"] == face_id and tag["iou"] >= 0.6:
                    crop = c.execute("SELECT crop_path FROM faces WHERE face_id=?", (fid,)).fetchone()
                    if crop and crop["crop_path"]:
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
            with decoders:
                if cached.is_file():
                    try:
                        from ..pipeline.runner import _ensure_heif
                        _ensure_heif()
                        jpeg = _thumbnail(cached, box)
                    except (OSError, ValueError):
                        pass
                if jpeg is None:
                    try:
                        with session.use() as client:
                            data = b"".join(foto.download_item_thumbnail(
                                client, space, row["id"], row["cache_key"] or "", "xl", unit_id=row["unit_id"]
                            ))
                        jpeg = _thumbnail(BytesIO(data), box)
                    except (SynoError, OSError, ValueError):
                        return JSONResponse({"error": "Face thumbnail unavailable"}, status_code=502)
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

    @app.post("/api/face-gallery/{space}/{person_id}/{face_id}/edit")
    def edit_face(space: str, person_id: int, face_id: int, body: FaceEdit):
        moving = body.action == "move"
        if space not in settings.nas.spaces:
            return JSONResponse({"error": "Unknown library space"}, status_code=422)
        if moving != (body.target_id is not None) or body.target_id == person_id:
            return JSONResponse({"error": "Invalid destination"}, status_code=422)
        if not body.confirm or (not moving and body.confirm_phrase != "delete faces"):
            return JSONResponse({"error": "Confirmation required"}, status_code=428)
        pid = body.photo_id
        c = conn()
        try:
            with session.use() as client:
                local = c.execute(
                    "SELECT person_id FROM syno_faces WHERE space=? AND photo_id=? AND syno_face_id=?",
                    (space, pid, face_id),
                ).fetchone()
                if not local or local["person_id"] != person_id:
                    return JSONResponse({"error": "Selection changed. Reload the gallery."}, status_code=409)
                live = foto.list_item_faces(client, space, pid)
                current = next((f for f in live if f.face_id == face_id), None)
                writer = SynoWriter(client, c, space, action_prefix="gallery")
                # A retry may find the NAS write succeeded before its local mirror was updated.
                if current is not None and current.person_id == person_id:
                    if moving:
                        target = foto.get_person(client, space, body.target_id)
                        if target.id != body.target_id:
                            return JSONResponse({"error": "Destination changed"}, status_code=409)
                        result = writer.reassign(space, face_id, target.id, target.name or "", pid)
                    else:
                        result = writer.delete_face(space, face_id, person_id)
                    if not result.success:
                        return JSONResponse({"error": "NAS write could not be verified"}, status_code=502)
                    live = foto.list_item_faces(client, space, pid)
                    current = next((f for f in live if f.face_id == face_id), None)
                if moving:
                    if current is None or current.person_id != body.target_id:
                        return JSONResponse({"error": "Face assignment changed. Sync and retry."}, status_code=409)
                    c.execute(
                        "UPDATE syno_faces SET person_id=?, name=?, synced_at=? "
                        "WHERE space=? AND photo_id=? AND syno_face_id=?",
                        (body.target_id, current.name, store.now(), space, pid, face_id),
                    )
                    c.execute(
                        "INSERT INTO person_photos (space,person_id,photo_id,synced_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(space,person_id,photo_id) DO NOTHING",
                        (space, body.target_id, pid, store.now()),
                    )
                else:
                    if current is not None:
                        return JSONResponse({"error": "Face still exists. Sync and retry."}, status_code=409)
                    c.execute("DELETE FROM syno_faces WHERE space=? AND photo_id=? AND syno_face_id=?",
                              (space, pid, face_id))
                if not any(f.person_id == person_id for f in live):
                    c.execute("DELETE FROM person_photos WHERE space=? AND person_id=? AND photo_id=?",
                              (space, person_id, pid))
                c.commit()
                invalidate(space)
        except LookupError:
            return JSONResponse({"error": "Destination no longer exists"}, status_code=409)
        except SynoError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        finally:
            c.close()
        return {"ok": True}
