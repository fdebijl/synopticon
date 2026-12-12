-- Local evidence. Synced rows may be deleted and reinserted unchanged during sync.
CREATE TABLE annotation_assessments (
    space TEXT NOT NULL,
    syno_face_id BIGINT NOT NULL,
    photo_id BIGINT NOT NULL,
    person_id BIGINT,
    name TEXT,
    x1 REAL NOT NULL,
    y1 REAL NOT NULL,
    x2 REAL NOT NULL,
    y2 REAL NOT NULL,
    cache_key TEXT,
    indexed_time BIGINT,
    filesize BIGINT,
    version TEXT NOT NULL,
    face_id BIGINT REFERENCES faces (face_id) ON DELETE CASCADE,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (space, syno_face_id)
);
CREATE INDEX idx_annotation_assessments_photo ON annotation_assessments (space, photo_id);
