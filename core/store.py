"""Project-local SQLite store for durable context and indexes."""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SQLiteStore:
    def __init__(self, project_dir: Path):
        self.state_dir = project_dir / ".router"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "state.sqlite3"
        self.connection = sqlite3.connect(self.path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=30000")
        self.fts_available = self._initialize()

    def _initialize(self) -> bool:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK(kind IN ('constraint','decision','assumption','module_relationship','reference')),
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                source_ref TEXT NOT NULL DEFAULT '',
                approved INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                objective TEXT NOT NULL,
                route TEXT NOT NULL,
                mode TEXT NOT NULL,
                workspace TEXT NOT NULL,
                completed_json TEXT NOT NULL,
                pending_json TEXT NOT NULL,
                decisions_json TEXT NOT NULL,
                assumptions_json TEXT NOT NULL,
                modified_files_json TEXT NOT NULL,
                git_commit TEXT,
                validation_json TEXT NOT NULL,
                next_action TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkpoint_files (
                checkpoint_id TEXT NOT NULL REFERENCES checkpoints(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                sha256 TEXT,
                PRIMARY KEY (checkpoint_id, path)
            );
            CREATE TABLE IF NOT EXISTS repo_files (
                path TEXT PRIMARY KEY,
                sha256 TEXT,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                kind TEXT NOT NULL,
                indexed_at TEXT NOT NULL,
                git_changed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS repo_documents (
                path TEXT PRIMARY KEY REFERENCES repo_files(path) ON DELETE CASCADE,
                content TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS repo_symbols (
                path TEXT NOT NULL REFERENCES repo_files(path) ON DELETE CASCADE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                line INTEGER NOT NULL,
                signature TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (path, name, kind, line)
            );
            CREATE TABLE IF NOT EXISTS repo_imports (
                path TEXT NOT NULL REFERENCES repo_files(path) ON DELETE CASCADE,
                module TEXT NOT NULL,
                line INTEGER NOT NULL,
                PRIMARY KEY (path, module, line)
            );
            CREATE TABLE IF NOT EXISTS usage (
                run_id TEXT PRIMARY KEY,
                metrics_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS text_cache (
                path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                content TEXT NOT NULL,
                cached_at TEXT NOT NULL
            );
            """
        )
        try:
            self.connection.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS repo_fts USING fts5(path UNINDEXED, content)"
            )
            self.connection.commit()
            return True
        except sqlite3.OperationalError:
            self.connection.commit()
            return False

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def add_memory(
        self, kind: str, title: str, content: str, source_ref: str = "", approved: bool = False
    ) -> int:
        now = utc_now()
        cursor = self.connection.execute(
            "INSERT INTO memory(kind,title,content,source_ref,approved,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (kind, title, content, source_ref, int(approved), now, now),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def list_memory(self, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            rows = self.connection.execute("SELECT * FROM memory WHERE kind=? ORDER BY id", (kind,))
        else:
            rows = self.connection.execute("SELECT * FROM memory ORDER BY id")
        return [dict(row) for row in rows]

    def read_cached_text(self, path: Path) -> tuple[str, bool]:
        """Return cached UTF-8 text and whether a physical file read was needed."""
        path = path.resolve()
        info = path.stat()
        key = str(path)
        row = self.connection.execute("SELECT size,mtime_ns,content FROM text_cache WHERE path=?", (key,)).fetchone()
        if row and row["size"] == info.st_size and row["mtime_ns"] == info.st_mtime_ns:
            return row["content"], False
        content = path.read_text(encoding="utf-8")
        self.connection.execute(
            "INSERT OR REPLACE INTO text_cache(path,size,mtime_ns,content,cached_at) VALUES(?,?,?,?,?)",
            (key, info.st_size, info.st_mtime_ns, content, utc_now()),
        )
        self.connection.commit()
        return content, True

    def save_checkpoint(self, checkpoint: dict[str, Any], file_hashes: dict[str, str | None]) -> None:
        self.connection.execute(
            """INSERT INTO checkpoints (
                id,task_id,objective,route,mode,workspace,completed_json,pending_json,
                decisions_json,assumptions_json,modified_files_json,git_commit,validation_json,
                next_action,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                checkpoint["id"], checkpoint["task_id"], checkpoint["objective"], checkpoint["route"],
                checkpoint["mode"], checkpoint["workspace"], json.dumps(checkpoint["completed"]),
                json.dumps(checkpoint["pending"]), json.dumps(checkpoint["decisions"]),
                json.dumps(checkpoint["assumptions"]), json.dumps(checkpoint["modified_files"]),
                checkpoint.get("git_commit"), json.dumps(checkpoint["validation_results"]),
                checkpoint["next_action"], checkpoint["created_at"],
            ),
        )
        for path, sha256 in file_hashes.items():
            self.connection.execute(
                "INSERT INTO checkpoint_files(checkpoint_id,path,sha256) VALUES(?,?,?)",
                (checkpoint["id"], path, sha256),
            )
        self.connection.commit()

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM checkpoints WHERE id=?", (checkpoint_id,)).fetchone()
        if row is None:
            return None
        checkpoint = dict(row)
        json_columns = {
            "completed": "completed_json",
            "pending": "pending_json",
            "decisions": "decisions_json",
            "assumptions": "assumptions_json",
            "modified_files": "modified_files_json",
            "validation_results": "validation_json",
        }
        for key, column in json_columns.items():
            checkpoint[key] = json.loads(checkpoint.pop(column))
        checkpoint["file_hashes"] = {
            item["path"]: item["sha256"]
            for item in self.connection.execute(
                "SELECT path,sha256 FROM checkpoint_files WHERE checkpoint_id=?", (checkpoint_id,)
            )
        }
        return checkpoint

    def list_checkpoints(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id:
            rows = self.connection.execute(
                "SELECT id FROM checkpoints WHERE task_id=? ORDER BY created_at DESC", (task_id,)
            )
        else:
            rows = self.connection.execute("SELECT id FROM checkpoints ORDER BY created_at DESC")
        return [item for row in rows if (item := self.get_checkpoint(row["id"])) is not None]

    def remove_index_file(self, path: str) -> None:
        if self.fts_available:
            self.connection.execute("DELETE FROM repo_fts WHERE path=?", (path,))
        self.connection.execute("DELETE FROM repo_files WHERE path=?", (path,))
        self.connection.commit()

    def upsert_index_file(
        self,
        *,
        path: str,
        sha256: str | None,
        size: int,
        mtime_ns: int,
        kind: str,
        content: str | None,
        symbols: list[tuple[str, str, int, str]],
        imports: list[tuple[str, int]],
        git_changed: bool,
    ) -> None:
        self.connection.execute(
            """INSERT INTO repo_files(path,sha256,size,mtime_ns,kind,indexed_at,git_changed)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
               sha256=excluded.sha256,size=excluded.size,mtime_ns=excluded.mtime_ns,
               kind=excluded.kind,indexed_at=excluded.indexed_at,git_changed=excluded.git_changed""",
            (path, sha256, size, mtime_ns, kind, utc_now(), int(git_changed)),
        )
        self.connection.execute("DELETE FROM repo_symbols WHERE path=?", (path,))
        self.connection.execute("DELETE FROM repo_imports WHERE path=?", (path,))
        self.connection.execute("DELETE FROM repo_documents WHERE path=?", (path,))
        if self.fts_available:
            self.connection.execute("DELETE FROM repo_fts WHERE path=?", (path,))
        if content is not None:
            self.connection.execute("INSERT INTO repo_documents(path,content) VALUES(?,?)", (path, content))
            if self.fts_available:
                self.connection.execute("INSERT INTO repo_fts(path,content) VALUES(?,?)", (path, content))
        self.connection.executemany(
            "INSERT INTO repo_symbols(path,name,kind,line,signature) VALUES(?,?,?,?,?)",
            [(path, name, kind_name, line, signature) for name, kind_name, line, signature in symbols],
        )
        self.connection.executemany(
            "INSERT INTO repo_imports(path,module,line) VALUES(?,?,?)",
            [(path, module, line) for module, line in imports],
        )
        self.connection.commit()

    def indexed_file(self, path: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM repo_files WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def mark_git_changed(self, path: str, changed: bool) -> None:
        self.connection.execute("UPDATE repo_files SET git_changed=? WHERE path=?", (int(changed), path))
        self.connection.commit()

    def index_paths(self) -> set[str]:
        return {row[0] for row in self.connection.execute("SELECT path FROM repo_files")}

    def repository_stats(self) -> dict[str, int]:
        return {
            "files": self.connection.execute("SELECT COUNT(*) FROM repo_files").fetchone()[0],
            "python_symbols": self.connection.execute("SELECT COUNT(*) FROM repo_symbols").fetchone()[0],
        }

    def search_repository(self, terms: list[str], limit: int = 10) -> list[dict[str, Any]]:
        terms = list(dict.fromkeys(term.lower() for term in terms if len(term) > 1))[:20]
        if not terms:
            return []
        if self.fts_available:
            query = " OR ".join('"' + term.replace('"', '""') + '"*' for term in terms)
            try:
                rows = self.connection.execute(
                    "SELECT f.path,d.content,bm25(repo_fts) AS rank "
                    "FROM repo_fts JOIN repo_documents d ON d.path=repo_fts.path "
                    "JOIN repo_files f ON f.path=repo_fts.path "
                    "WHERE repo_fts MATCH ? ORDER BY rank LIMIT ?",
                    (query, limit),
                )
                found = [dict(row) for row in rows]
                if found:
                    return found
            except sqlite3.OperationalError:
                pass
        rows = self.connection.execute(
            "SELECT f.path,d.content FROM repo_files f JOIN repo_documents d ON d.path=f.path"
        )
        scored = []
        for row in rows:
            content = row["content"]
            lowered = (row["path"] + " " + content).lower()
            score = sum(lowered.count(term) for term in terms)
            if score:
                scored.append({"path": row["path"], "content": content, "rank": -score})
        return sorted(scored, key=lambda item: item["rank"])[:limit]

    def symbols_for(self, path: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.connection.execute(
                "SELECT name,kind,line,signature FROM repo_symbols WHERE path=? ORDER BY line", (path,)
            )
        ]

    def save_usage(self, run_id: str, metrics: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO usage(run_id,metrics_json,created_at) VALUES(?,?,?)",
            (run_id, json.dumps(metrics, ensure_ascii=False), utc_now()),
        )
        self.connection.commit()

    def list_usage(self, limit: int = 100) -> list[dict[str, Any]]:
        return [
            {"run_id": row["run_id"], "created_at": row["created_at"], "metrics": json.loads(row["metrics_json"])}
            for row in self.connection.execute("SELECT * FROM usage ORDER BY created_at DESC LIMIT ?", (limit,))
        ]
