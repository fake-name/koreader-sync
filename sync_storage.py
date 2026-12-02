"""SQLite book identities and document aliases shared by the server and scanner."""
from contextlib import contextmanager
from collections import defaultdict
from pathlib import Path
import sqlite3
import uuid

SCHEMA_VERSION = 2
CONTENT_KEY = 1
FILENAME_KEY = 2
SIDECAR_DEVICE_ID = "kosync-sidecar-import-v1"
HISTORY_LIMIT = 100
POSITION_FIELDS = ("progress", "percentage", "device", "device_id", "timestamp")


@contextmanager
def database(path, readonly=False, create=False):
    mode = "ro" if readonly else ("rwc" if create else "rw")
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=" + mode, uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def init_db(path, *, migrate=False):
    with database(path, create=True) as db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise sqlite3.DatabaseError("Database schema is newer than this server")
        if version < 0:
            raise sqlite3.DatabaseError("Unsupported database schema version")
        objects = dict(db.execute("SELECT name, type FROM sqlite_master"))
        if version < SCHEMA_VERSION and objects and not migrate:
            raise sqlite3.DatabaseError(
                "Database migration required; run setup-koreader-sync.sh to stop "
                "the API and scanner before upgrading")
        if version == 0:
            _create_identity_schema(db)
        if version < 2:
            db.execute("ALTER TABLE books ADD COLUMN filename TEXT")
            db.execute("ALTER TABLE books ADD COLUMN last_document TEXT")
            db.execute("ALTER TABLE document_aliases ADD COLUMN key_types INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE sync_requests (
                id INTEGER PRIMARY KEY, username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                timestamp INTEGER NOT NULL, document TEXT NOT NULL, outcome TEXT NOT NULL,
                progress TEXT, percentage REAL, device TEXT)""")
            db.execute("CREATE INDEX requests_by_user ON sync_requests(username, id)")
            db.execute("PRAGMA user_version = 2")
        objects = dict(db.execute("SELECT name, type FROM sqlite_master"))
        for name, kind, columns in (
            ("users", "table", "username, userkey"),
            ("books", "table", "username, book_id, progress, percentage, device, device_id, timestamp, filename, last_document"),
            ("document_aliases", "table", "username, document, book_id, key_types"),
            ("sync_requests", "table", "id, username, timestamp, document, outcome, progress, percentage, device"),
            ("progress", "view", "username, document, progress, percentage, device, device_id, timestamp"),
        ):
            if objects.get(name) != kind:
                raise sqlite3.DatabaseError(f"Invalid schema: expected {name} to be a {kind}")
            db.execute(f"SELECT {columns} FROM {name} LIMIT 0")


def _create_identity_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS users (
        username TEXT PRIMARY KEY NOT NULL, userkey TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS books (
        username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        book_id TEXT NOT NULL,
        progress TEXT, percentage REAL, device TEXT, device_id TEXT,
        timestamp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (username, book_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS document_aliases (
        username TEXT NOT NULL, document TEXT NOT NULL, book_id TEXT NOT NULL,
        PRIMARY KEY (username, document),
        FOREIGN KEY (username, book_id) REFERENCES books(username, book_id)
            ON DELETE CASCADE)""")
    db.execute("CREATE INDEX IF NOT EXISTS aliases_by_book ON document_aliases(username, book_id)")
    old = db.execute("SELECT type FROM sqlite_master WHERE name = 'progress'").fetchone()
    if old and old[0] == "table":
        # Each previously unrelated key starts as its own identity. Only
        # the importer may establish that two keys describe the same book.
        for row in db.execute("SELECT * FROM progress").fetchall():
            book_id = uuid.uuid4().hex
            db.execute("INSERT INTO books VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (row["username"], book_id, *(row[key] for key in POSITION_FIELDS)))
            db.execute("INSERT INTO document_aliases(username, document, book_id) VALUES (?, ?, ?)",
                       (row["username"], row["document"], book_id))
        # Retain the original rows for recovery, in addition to setup's
        # consistent backup. This archive is never read for live sync.
        db.execute("ALTER TABLE progress RENAME TO progress_legacy")
    db.execute("""CREATE VIEW IF NOT EXISTS progress AS
        SELECT a.username, a.document, b.progress, b.percentage, b.device,
               b.device_id, b.timestamp
        FROM document_aliases AS a JOIN books AS b
            ON a.username = b.username AND a.book_id = b.book_id""")


def snapshot(db, username):
    return {row["document"]: dict(row) for row in db.execute("""
        SELECT a.document, a.key_types, b.book_id, b.filename, b.last_document, b.progress, b.percentage, b.device, b.device_id, b.timestamp
        FROM document_aliases AS a JOIN books AS b
            ON a.username = b.username AND a.book_id = b.book_id
        WHERE a.username = ? ORDER BY a.document
    """, (username,))}


def lookup_position(db, username, document):
    row = db.execute("""SELECT document, progress, percentage, device, device_id, timestamp
        FROM progress WHERE username = ? AND document = ?""", (username, document)).fetchone()
    if row is None:
        return {}, "unknown_key"
    if row["progress"] is None or row["percentage"] is None:
        return {}, "no_position"
    return dict(row), "returned"


def put_position(db, username, document, position, timestamp):
    # Caller holds a write transaction, serializing alias creation/merging
    # with uploads and periodic scans. Unknown keys remain independent.
    row = db.execute("SELECT book_id FROM document_aliases WHERE username = ? AND document = ?",
                     (username, document)).fetchone()
    if row:
        book_id = row[0]
    else:
        book_id = uuid.uuid4().hex
        db.execute("INSERT INTO books(username, book_id) VALUES (?, ?)", (username, book_id))
        db.execute("INSERT INTO document_aliases(username, document, book_id) VALUES (?, ?, ?)", (username, document, book_id))
    db.execute("""UPDATE books SET last_document=?, progress=?, percentage=?, device=?, device_id=?, timestamp=?
        WHERE username=? AND book_id=?""",
        (document, position.get("progress"), position.get("percentage"), position.get("device"),
         position.get("device_id"), timestamp, username, book_id))


def apply_link(db, username, operation):
    """Apply one reviewed identity merge and optional position update."""
    book_id = operation["book_id"]
    db.execute("INSERT OR IGNORE INTO books(username, book_id) VALUES (?, ?)", (username, book_id))
    for previous in operation["previous_ids"]:
        if previous != book_id:
            db.execute("UPDATE document_aliases SET book_id=? WHERE username=? AND book_id=?",
                       (book_id, username, previous))
            db.execute("DELETE FROM books WHERE username=? AND book_id=?", (username, previous))
    for document, key_types in operation["key_types"].items():
        db.execute("""INSERT INTO document_aliases(username, document, book_id, key_types)
            VALUES (?, ?, ?, ?) ON CONFLICT(username, document) DO UPDATE SET
            key_types = document_aliases.key_types | excluded.key_types""",
            (username, document, book_id, key_types))
    db.execute("UPDATE books SET filename=? WHERE username=? AND book_id=?",
               (operation["filename"], username, book_id))
    position = operation["position"]
    if position is not None:
        db.execute("""UPDATE books SET last_document=?, progress=?, percentage=?, device=?, device_id=?, timestamp=?
            WHERE username=? AND book_id=?""",
            (position["last_document"], *(position[key] for key in POSITION_FIELDS), username, book_id))


def record_request(db, username, document, timestamp, outcome, position):
    db.execute("""INSERT INTO sync_requests(username, document, timestamp, outcome, progress, percentage, device)
        VALUES (?, ?, ?, ?, ?, ?, ?)""", (username, document, timestamp, outcome, position.get("progress"),
        position.get("percentage"), position.get("device")))
    db.execute("""DELETE FROM sync_requests WHERE username=? AND id <= (
        SELECT id FROM sync_requests WHERE username=? ORDER BY id DESC LIMIT 1 OFFSET ?)""",
        (username, username, HISTORY_LIMIT))


def dashboard_rows(db, username):
    recent = db.execute("""SELECT b.book_id, b.filename, b.last_document, COALESCE(b.last_document, (
            SELECT min(document) FROM document_aliases WHERE username=b.username AND book_id=b.book_id
        )) AS document, a.key_types, b.progress, b.percentage, b.timestamp, b.device,
        (b.last_document IS NULL AND b.device_id=?) AS imported
        FROM books b LEFT JOIN document_aliases a ON a.username=b.username AND a.document=b.last_document
        WHERE b.username=? AND b.progress IS NOT NULL AND b.percentage IS NOT NULL
        ORDER BY b.timestamp DESC, b.book_id LIMIT 50""", (SIDECAR_DEVICE_ID, username)).fetchall()
    requests = db.execute("""SELECT r.*, b.filename, a.key_types
        FROM sync_requests r LEFT JOIN document_aliases a ON a.username=r.username AND a.document=r.document
        LEFT JOIN books b ON b.username=a.username AND b.book_id=a.book_id
        WHERE r.username=? ORDER BY r.timestamp DESC, r.id DESC LIMIT ?""", (username, HISTORY_LIMIT)).fetchall()
    aliases = defaultdict(list)
    if recent:
        slots = ", ".join("?" for _ in recent)
        for row in db.execute(f"""SELECT book_id, document, key_types FROM document_aliases
                WHERE username=? AND book_id IN ({slots}) ORDER BY book_id, document""",
                (username, *(row["book_id"] for row in recent))):
            aliases[row["book_id"]].append(row)
    return recent, requests, aliases


def project_links(existing, operations):
    """Project a preview without modifying the database or its metadata."""
    projected = {key: dict(row) for key, row in existing.items()}
    positions = {}
    keys_by_book = defaultdict(set)
    for key, row in existing.items():
        positions[row["book_id"]] = row
        keys_by_book[row["book_id"]].add(key)
    for operation in operations:
        target = operation["book_id"]
        current = positions.get(target)
        position = operation["position"] or current or dict(
            progress=None, percentage=None, device=None, device_id=None, timestamp=0)
        aliases = set(operation["aliases"]).union(
            *(keys_by_book[book_id] for book_id in operation["previous_ids"]))
        for document in aliases:
            projected[document] = dict(document=document, book_id=target,
                                      **{key: position[key] for key in POSITION_FIELDS})
        positions[target] = position
        keys_by_book[target] = aliases
    return projected
