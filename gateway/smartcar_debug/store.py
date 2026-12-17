"""Durable gateway state and content-addressed indexes."""

from collections import OrderedDict
from hashlib import sha256
import json
import sqlite3

from .index import PARSER, canonical, parse_artifact, validate_index


class Store:
    def __init__(self, path):
        path.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path / "gateway.sqlite3")
        self.db.execute("PRAGMA journal_mode=WAL")
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS idx
                  (digest TEXT PRIMARY KEY, artifact TEXT NOT NULL, parser INTEGER NOT NULL,
                   build_id TEXT UNIQUE, body BLOB NOT NULL, source TEXT NOT NULL);
            """)
        self.parses = 0
        self.cached = OrderedDict()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, canonical(value)))

    def list_indexes(self):
        columns = ("digest", "artifact", "build_id", "source")
        return [dict(zip(columns, row)) for row in self.db.execute(
            "SELECT digest, artifact, build_id, source FROM idx ORDER BY rowid DESC")]

    def index(self, key):
        if key in self.cached:
            self.cached.move_to_end(key)
            return self.cached[key]
        row = self.db.execute("SELECT body FROM idx WHERE digest=?", (key,)).fetchone()
        if not row:
            raise KeyError(key)
        result = json.loads(row[0])
        self.cached[key] = result
        if len(self.cached) > 8:
            self.cached.popitem(last=False)
        return result

    def parse_existing(self, data):
        row = self.db.execute("SELECT digest FROM idx WHERE artifact=? AND parser=?",
                              (sha256(data).hexdigest(), PARSER)).fetchone()
        return self.index(row[0]) if row else None

    def insert(self, index, source):
        validate_index(index)
        if index["build_id"]:
            row = self.db.execute("SELECT digest FROM idx WHERE build_id=?", (index["build_id"],)).fetchone()
            if row and row[0] != index["digest"]:
                raise ValueError("同一固件标识已对应另一份索引")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO idx VALUES (?, ?, ?, ?, ?, ?)", (
                index["digest"], index["artifact"], index["parser"], index["build_id"], canonical(index), source))
        return index

    @staticmethod
    def parse(data):
        return parse_artifact(data)
