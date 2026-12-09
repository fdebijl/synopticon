"""Current annotation evidence, checked against the synced source snapshots."""

from __future__ import annotations

import hashlib
import json

from ..config import Settings
from . import Connection

# Bump this when the assessment algorithm or its fixed thresholds change.
_ALGORITHM_VERSION = b"1"


def assessment_version(settings: Settings) -> str:
    manifest = settings.storage.models_dir / "manifest.json"
    models = manifest.read_bytes() if manifest.is_file() else b""
    config = json.dumps(settings.detection.model_dump(), sort_keys=True).encode()
    return hashlib.sha256(_ALGORITHM_VERSION + models + config).hexdigest()


# Keep these comparisons independent of synced_at: a sync rewrites identical rows.
JOIN_CURRENT = """
LEFT JOIN annotation_assessments a ON a.space = s.space AND a.syno_face_id = s.syno_face_id
    AND a.photo_id = s.photo_id AND a.person_id IS s.person_id AND a.name IS s.name
    AND a.x1 = s.x1 AND a.y1 = s.y1 AND a.x2 = s.x2 AND a.y2 = s.y2
    AND a.cache_key IS p.cache_key AND a.indexed_time IS p.indexed_time
    AND a.filesize IS p.filesize AND a.version = ?
"""


def list_assessments(conn: Connection, settings: Settings, space: str | None = None):
    """Yield the current verdict per synced box, including boxes awaiting assessment."""
    sql = f"""
    SELECT s.space, s.photo_id, s.syno_face_id, s.person_id, s.x1, s.y1, s.x2, s.y2,
           a.face_id, a.verdict, a.reason, e.reason AS skip_reason
    FROM syno_faces s JOIN photos p ON p.space = s.space AND p.id = s.photo_id
    {JOIN_CURRENT}
    LEFT JOIN extract_skips e ON e.space = p.space AND e.photo_id = p.id AND e.cache_key IS p.cache_key
    WHERE p.deleted = 0
    """
    params = [assessment_version(settings)]
    if space is not None:
        sql += " AND s.space = ?"
        params.append(space)
    for row in conn.execute(sql + " ORDER BY s.space, s.photo_id, s.syno_face_id", params):
        result = dict(row)
        skip = result.pop("skip_reason")
        if result["verdict"] is None:
            reason = (
                f"The last extraction could not read the original ({skip})."
                if skip else "No current assessment. Run extract with validation enabled."
            )
            result.update(verdict="uncertain", reason=reason)
        yield result
