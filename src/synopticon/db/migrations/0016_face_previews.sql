CREATE TABLE face_previews (
    space TEXT NOT NULL,
    syno_face_id INTEGER NOT NULL,
    version TEXT NOT NULL,
    jpeg BLOB NOT NULL,
    PRIMARY KEY (space, syno_face_id),
    FOREIGN KEY (space, syno_face_id) REFERENCES syno_faces(space, syno_face_id) ON DELETE CASCADE
);
