"""Project-local SQLite store for durable context and indexes."""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import RouterError
from .security import is_sensitive_path, sensitive_reasons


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
                updated_at TEXT NOT NULL,
                stable_key TEXT,
                value TEXT,
                unit TEXT,
                revision TEXT,
                superseded_by INTEGER,
                approval_state TEXT NOT NULL DEFAULT 'unconfirmed'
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
                created_at TEXT NOT NULL,
                workspace_identity TEXT NOT NULL DEFAULT '',
                workspace_revision TEXT,
                input_fingerprints_json TEXT NOT NULL DEFAULT '{}',
                dependency_fingerprints_json TEXT NOT NULL DEFAULT '{}',
                run_artifacts_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'legacy',
                session_id TEXT
            );
            CREATE TABLE IF NOT EXISTS checkpoint_files (
                checkpoint_id TEXT NOT NULL REFERENCES checkpoints(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                sha256 TEXT,
                size INTEGER,
                mtime_ns INTEGER,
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
            CREATE TABLE IF NOT EXISTS workspace_indexes (
                workspace_identity TEXT PRIMARY KEY,
                root TEXT NOT NULL,
                revision TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workspace_manifest (
                workspace_identity TEXT NOT NULL,
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                sha256 TEXT,
                PRIMARY KEY (workspace_identity,path)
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
                start_line INTEGER NOT NULL DEFAULT 0,
                end_line INTEGER NOT NULL DEFAULT 0,
                qualified_name TEXT NOT NULL DEFAULT '',
                signature TEXT NOT NULL DEFAULT '',
                dependencies_json TEXT NOT NULL DEFAULT '[]',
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
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                objective TEXT NOT NULL,
                route TEXT NOT NULL,
                mode TEXT NOT NULL,
                workspace TEXT NOT NULL,
                workspace_identity TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'planned',
                latest_checkpoint TEXT,
                latest_run TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_leases (
                task_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                expires_at REAL NOT NULL,
                heartbeat_at REAL NOT NULL
            );
            """
        )
        self._migrate_columns()
        try:
            self.connection.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS repo_fts USING fts5(path UNINDEXED, content)"
            )
            self.fts_available = True
            self._migrate_index_namespace()
            self.connection.commit()
            return True
        except sqlite3.OperationalError:
            self.fts_available = False
            self._migrate_index_namespace()
            self.connection.commit()
            return False

    def _migrate_index_namespace(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 4:
            # Prior path/revision namespaces are derived data. Clear them once because
            # V0.1 keeps a stable per-workspace namespace and stores revision separately.
            if self.fts_available:
                self.connection.execute("DELETE FROM repo_fts")
            self.connection.execute("DELETE FROM repo_files")
            self.connection.execute("DELETE FROM workspace_indexes")
            self.connection.execute("PRAGMA user_version=4")
        if version < 5:
            self.connection.execute("PRAGMA user_version=5")
        if version < 6:
            self.connection.execute("PRAGMA user_version=6")

    def _migrate_columns(self) -> None:
        """Apply additive SQLite migrations without discarding existing local state."""
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(checkpoints)")}
        additions = {
            "workspace_identity": "TEXT NOT NULL DEFAULT ''",
            "workspace_revision": "TEXT",
            "input_fingerprints_json": "TEXT NOT NULL DEFAULT '{}'",
            "dependency_fingerprints_json": "TEXT NOT NULL DEFAULT '{}'",
            "run_artifacts_json": "TEXT NOT NULL DEFAULT '[]'",
            "status": "TEXT NOT NULL DEFAULT 'legacy'",
            "session_id": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in columns:
                self.connection.execute(f"ALTER TABLE checkpoints ADD COLUMN {name} {declaration}")
        file_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(checkpoint_files)")}
        for name in ("size", "mtime_ns"):
            if name not in file_columns:
                self.connection.execute(f"ALTER TABLE checkpoint_files ADD COLUMN {name} INTEGER")
        memory_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(memory)")}
        memory_additions = {
            "stable_key": "TEXT",
            "value": "TEXT",
            "unit": "TEXT",
            "revision": "TEXT",
            "superseded_by": "INTEGER",
            "approval_state": "TEXT NOT NULL DEFAULT 'unconfirmed'",
        }
        for name, declaration in memory_additions.items():
            if name not in memory_columns:
                self.connection.execute(f"ALTER TABLE memory ADD COLUMN {name} {declaration}")
        self.connection.execute(
            "UPDATE memory SET approval_state=CASE WHEN approved=1 THEN 'approved' ELSE 'unconfirmed' END "
            "WHERE approval_state='unconfirmed' AND approved=1"
        )
        self.connection.execute("CREATE INDEX IF NOT EXISTS memory_stable_key_idx ON memory(stable_key)")
        symbol_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(repo_symbols)")}
        symbol_additions = {
            "start_line": "INTEGER NOT NULL DEFAULT 0",
            "end_line": "INTEGER NOT NULL DEFAULT 0",
            "qualified_name": "TEXT NOT NULL DEFAULT ''",
            "dependencies_json": "TEXT NOT NULL DEFAULT '[]'",
        }
        for name, declaration in symbol_additions.items():
            if name not in symbol_columns:
                self.connection.execute(f"ALTER TABLE repo_symbols ADD COLUMN {name} {declaration}")
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def add_memory(
        self,
        kind: str,
        title: str,
        content: str,
        source_ref: str = "",
        approved: bool = False,
        *,
        stable_key: str | None = None,
        value: str | None = None,
        unit: str | None = None,
        revision: str | None = None,
        supersedes_id: int | None = None,
    ) -> int:
        if sensitive_reasons(
            "\n".join(item or "" for item in (title, content, source_ref, stable_key, value, unit, revision))
        ):
            raise RouterError("Sensitive content cannot be added to persistent project memory; redact it first.")
        if kind == "constraint" and stable_key:
            active = self.connection.execute(
                "SELECT * FROM memory WHERE kind='constraint' AND stable_key=? AND superseded_by IS NULL ORDER BY id DESC",
                (stable_key,),
            ).fetchall()
            if supersedes_id is not None and not any(row["id"] == supersedes_id for row in active):
                raise RouterError("--supersedes must identify the active record with this stable key.")
            if active:
                active_values = {(row["value"], row["unit"]) for row in active}
                if len(active_values) > 1:
                    raise RouterError(
                        f"Constraint key {stable_key!r} already has multiple active values; resolve that conflict first."
                    )
                if supersedes_id is None:
                    previous = active[0]
                    if (previous["value"], previous["unit"]) != (value, unit):
                        raise RouterError(
                            f"Constraint key {stable_key!r} conflicts with active record {previous['id']}; "
                            "provide --supersedes after review."
                        )
        elif supersedes_id is not None:
            raise RouterError("A superseded record requires a constraint stable_key.")
        now = utc_now()
        cursor = self.connection.execute(
            "INSERT INTO memory(kind,title,content,source_ref,approved,created_at,updated_at,stable_key,value,unit,revision,approval_state) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (kind, title, content, source_ref, int(approved), now, now, stable_key, value, unit, revision,
             "approved" if approved else "unconfirmed"),
        )
        record_id = int(cursor.lastrowid)
        if supersedes_id is not None:
            self.connection.execute(
                "UPDATE memory SET superseded_by=?,updated_at=? WHERE id=? AND kind='constraint' AND stable_key=? AND superseded_by IS NULL",
                (record_id, now, supersedes_id, stable_key),
            )
        self.connection.commit()
        return record_id

    def list_memory(self, kind: str | None = None, *, include_superseded: bool = True) -> list[dict[str, Any]]:
        filters = []
        params: list[Any] = []
        if kind:
            filters.append("kind=?")
            params.append(kind)
        if not include_superseded:
            filters.append("superseded_by IS NULL")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        rows = self.connection.execute("SELECT * FROM memory" + where + " ORDER BY id", params)
        return [dict(row) for row in rows]

    def read_cached_text(self, path: Path) -> tuple[str, bool]:
        """Return cached UTF-8 text and whether a physical file read was needed."""
        path = path.resolve()
        if is_sensitive_path(path):
            raise RouterError(f"Sensitive path excluded from context: {path}")
        info = path.stat()
        key = str(path)
        row = self.connection.execute("SELECT size,mtime_ns,content FROM text_cache WHERE path=?", (key,)).fetchone()
        if row and row["size"] == info.st_size and row["mtime_ns"] == info.st_mtime_ns:
            if sensitive_reasons(row["content"]):
                self.connection.execute("DELETE FROM text_cache WHERE path=?", (key,))
                self.connection.commit()
                raise RouterError(f"Sensitive content detected in cached context file {path}; remove or redact it.")
            return row["content"], False
        content = path.read_text(encoding="utf-8")
        reasons = sensitive_reasons(content)
        if reasons:
            self.connection.execute("DELETE FROM text_cache WHERE path=?", (key,))
            self.connection.commit()
            raise RouterError(f"Sensitive content detected in {path} ({', '.join(reasons)}); remove or redact it.")
        self.connection.execute(
            "INSERT OR REPLACE INTO text_cache(path,size,mtime_ns,content,cached_at) VALUES(?,?,?,?,?)",
            (key, info.st_size, info.st_mtime_ns, content, utc_now()),
        )
        self.connection.commit()
        return content, True

    def save_checkpoint(
        self,
        checkpoint: dict[str, Any],
        file_hashes: dict[str, str | None],
        file_metadata: dict[str, dict[str, int | None]] | None = None,
    ) -> None:
        self.connection.execute(
            """INSERT INTO checkpoints (
                id,task_id,objective,route,mode,workspace,completed_json,pending_json,
                decisions_json,assumptions_json,modified_files_json,git_commit,validation_json,
                next_action,created_at,workspace_identity,workspace_revision,
                input_fingerprints_json,dependency_fingerprints_json,run_artifacts_json,status,session_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                checkpoint["id"], checkpoint["task_id"], checkpoint["objective"], checkpoint["route"],
                checkpoint["mode"], checkpoint["workspace"], json.dumps(checkpoint["completed"]),
                json.dumps(checkpoint["pending"]), json.dumps(checkpoint["decisions"]),
                json.dumps(checkpoint["assumptions"]), json.dumps(checkpoint["modified_files"]),
                checkpoint.get("git_commit"), json.dumps(checkpoint["validation_results"]),
                checkpoint["next_action"], checkpoint["created_at"], checkpoint.get("workspace_identity", ""),
                checkpoint.get("workspace_revision"), json.dumps(checkpoint.get("input_fingerprints", {})),
                json.dumps(checkpoint.get("dependency_fingerprints", {})),
                json.dumps(checkpoint.get("run_artifacts", [])), checkpoint.get("status", "checkpointed"),
                checkpoint.get("session_id"),
            ),
        )
        for path, sha256 in file_hashes.items():
            metadata = (file_metadata or {}).get(path, {})
            self.connection.execute(
                "INSERT INTO checkpoint_files(checkpoint_id,path,sha256,size,mtime_ns) VALUES(?,?,?,?,?)",
                (checkpoint["id"], path, sha256, metadata.get("size"), metadata.get("mtime_ns")),
            )
        self.connection.commit()
        self.connection.execute(
            """INSERT OR IGNORE INTO tasks(
                task_id,project,objective,route,mode,workspace,workspace_identity,status,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (checkpoint["task_id"], checkpoint.get("project", ""), checkpoint["objective"], checkpoint["route"], checkpoint["mode"],
             checkpoint["workspace"], checkpoint.get("workspace_identity", ""), checkpoint.get("status", "checkpointed"),
             checkpoint["created_at"]),
        )
        self.connection.execute(
            "UPDATE tasks SET project=CASE WHEN project='' THEN ? ELSE project END,latest_checkpoint=?,status=?,updated_at=? WHERE task_id=?",
            (checkpoint.get("project", ""), checkpoint["id"], checkpoint.get("status", "checkpointed"),
             checkpoint["created_at"], checkpoint["task_id"]),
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
            "input_fingerprints": "input_fingerprints_json",
            "dependency_fingerprints": "dependency_fingerprints_json",
            "run_artifacts": "run_artifacts_json",
        }
        for key, column in json_columns.items():
            checkpoint[key] = json.loads(checkpoint.pop(column))
        checkpoint["file_hashes"] = {
            item["path"]: item["sha256"]
            for item in self.connection.execute(
                "SELECT path,sha256 FROM checkpoint_files WHERE checkpoint_id=?", (checkpoint_id,)
            )
        }
        checkpoint["checkpoint_fingerprints"] = dict(checkpoint["file_hashes"])
        checkpoint["checkpoint_file_metadata"] = {
            item["path"]: {"size": item["size"], "mtime_ns": item["mtime_ns"]}
            for item in self.connection.execute(
                "SELECT path,size,mtime_ns FROM checkpoint_files WHERE checkpoint_id=?", (checkpoint_id,)
            )
        }
        return checkpoint

    def ensure_task(self, task: dict[str, Any]) -> None:
        existing = self.connection.execute("SELECT * FROM tasks WHERE task_id=?", (task["task_id"],)).fetchone()
        if existing:
            for key in ("objective", "route", "mode", "workspace", "workspace_identity"):
                if existing[key] != task[key]:
                    raise RouterError(f"Task ID {task['task_id']} is already bound to a different {key}.")
            self.connection.execute(
                "UPDATE tasks SET project=CASE WHEN project='' THEN ? ELSE project END,"
                "latest_run=COALESCE(?,latest_run),status='running',updated_at=? WHERE task_id=?",
                (task["project"], task.get("latest_run"), utc_now(), task["task_id"]),
            )
        else:
            self.connection.execute(
                """INSERT INTO tasks(
                    task_id,project,objective,route,mode,workspace,workspace_identity,status,latest_run,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (task["task_id"], task["project"], task["objective"], task["route"], task["mode"],
                 task["workspace"], task["workspace_identity"], "running", task.get("latest_run"), utc_now()),
            )
        self.connection.commit()

    def list_tasks(self, limit: int = 100) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?", (limit,)
            )
        ]

    def update_task_status(self, task_id: str, status: str, run_id: str | None = None) -> None:
        self.connection.execute(
            "UPDATE tasks SET status=?,latest_run=COALESCE(?,latest_run),updated_at=? WHERE task_id=?",
            (status, run_id, utc_now(), task_id),
        )
        self.connection.commit()

    def list_checkpoints(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id:
            rows = self.connection.execute(
                "SELECT id FROM checkpoints WHERE task_id=? ORDER BY created_at DESC", (task_id,)
            )
        else:
            rows = self.connection.execute("SELECT id FROM checkpoints ORDER BY created_at DESC")
        return [item for row in rows if (item := self.get_checkpoint(row["id"])) is not None]

    def remove_index_file(self, path: str, *, commit: bool = True) -> None:
        if self.fts_available:
            self.connection.execute("DELETE FROM repo_fts WHERE path=?", (path,))
        self.connection.execute("DELETE FROM repo_files WHERE path=?", (path,))
        if commit:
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
        symbols: list[tuple[str, str, str, int, int, str, str]],
        imports: list[tuple[str, int]],
        git_changed: bool,
        commit: bool = True,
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
            "INSERT INTO repo_symbols(path,name,kind,qualified_name,line,start_line,end_line,signature,dependencies_json) VALUES(?,?,?,?,?,?,?,?,?)",
            [(path, name, kind_name, qualified, line, line, end_line, signature, dependencies)
             for name, kind_name, qualified, line, end_line, signature, dependencies in symbols],
        )
        self.connection.executemany(
            "INSERT INTO repo_imports(path,module,line) VALUES(?,?,?)",
            [(path, module, line) for module, line in imports],
        )
        if commit:
            self.connection.commit()

    def indexed_file(self, path: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM repo_files WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def mark_git_changed(self, path: str, changed: bool, *, commit: bool = True) -> None:
        self.connection.execute("UPDATE repo_files SET git_changed=? WHERE path=?", (int(changed), path))
        if commit:
            self.connection.commit()

    def index_paths(self, workspace_identity: str | None = None) -> set[str]:
        if workspace_identity is None:
            rows = self.connection.execute("SELECT path FROM repo_files")
        else:
            rows = self.connection.execute(
                "SELECT path FROM repo_files WHERE path LIKE ?", (workspace_identity + "::%",)
            )
        return {row[0] for row in rows}

    def workspace_revision(self, workspace_identity: str) -> str | None:
        row = self.connection.execute(
            "SELECT revision FROM workspace_indexes WHERE workspace_identity=?", (workspace_identity,)
        ).fetchone()
        return row["revision"] if row else None

    def save_workspace_revision(
        self, workspace_identity: str, root: str, revision: str | None, *, commit: bool = True
    ) -> None:
        self.connection.execute(
            "INSERT INTO workspace_indexes(workspace_identity,root,revision,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(workspace_identity) DO UPDATE SET root=excluded.root,revision=excluded.revision,updated_at=excluded.updated_at",
            (workspace_identity, root, revision, utc_now()),
        )
        if commit:
            self.connection.commit()

    def filesystem_manifest(self, workspace_identity: str) -> dict[str, dict[str, Any]]:
        return {
            row["path"]: {"size": row["size"], "mtime_ns": row["mtime_ns"], "sha256": row["sha256"]}
            for row in self.connection.execute(
                "SELECT path,size,mtime_ns,sha256 FROM workspace_manifest WHERE workspace_identity=?",
                (workspace_identity,),
            )
        }

    def save_filesystem_manifest(
        self, workspace_identity: str, manifest: dict[str, dict[str, Any]]
    ) -> None:
        self.connection.execute("DELETE FROM workspace_manifest WHERE workspace_identity=?", (workspace_identity,))
        self.connection.executemany(
            "INSERT INTO workspace_manifest(workspace_identity,path,size,mtime_ns,sha256) VALUES(?,?,?,?,?)",
            [
                (workspace_identity, path, item["size"], item["mtime_ns"], item.get("sha256"))
                for path, item in manifest.items()
            ],
        )
        self.connection.commit()

    def repository_stats(self) -> dict[str, int]:
        return {
            "files": self.connection.execute("SELECT COUNT(*) FROM repo_files").fetchone()[0],
            "python_symbols": self.connection.execute("SELECT COUNT(*) FROM repo_symbols").fetchone()[0],
        }

    def search_repository(
        self, terms: list[str], limit: int = 10, workspace_identity: str | None = None
    ) -> list[dict[str, Any]]:
        terms = list(dict.fromkeys(term.lower() for term in terms if len(term) > 1))[:20]
        if not terms:
            return []
        if self.fts_available:
            query = " OR ".join('"' + term.replace('"', '""') + '"*' for term in terms)
            try:
                identity_filter = " AND f.path LIKE ?" if workspace_identity else ""
                params: tuple[Any, ...] = (query, limit)
                if workspace_identity:
                    params = (query, workspace_identity + "::%", limit)
                rows = self.connection.execute(
                    "SELECT f.path,d.content,bm25(repo_fts) AS rank "
                    "FROM repo_fts JOIN repo_documents d ON d.path=repo_fts.path "
                    "JOIN repo_files f ON f.path=repo_fts.path "
                    "WHERE repo_fts MATCH ?" + identity_filter + " ORDER BY rank LIMIT ?",
                    params,
                )
                found = [self._public_index_row(dict(row)) for row in rows]
                if found:
                    return found
            except sqlite3.OperationalError:
                pass
        if workspace_identity:
            rows = self.connection.execute(
                "SELECT f.path,d.content FROM repo_files f JOIN repo_documents d ON d.path=f.path WHERE f.path LIKE ?",
                (workspace_identity + "::%",),
            )
        else:
            rows = self.connection.execute(
                "SELECT f.path,d.content FROM repo_files f JOIN repo_documents d ON d.path=f.path"
            )
        scored = []
        for row in rows:
            content = row["content"]
            lowered = (row["path"] + " " + content).lower()
            score = sum(lowered.count(term) for term in terms)
            if score:
                    scored.append(self._public_index_row({"path": row["path"], "content": content, "rank": -score}))
        return sorted(scored, key=lambda item: item["rank"])[:limit]

    @staticmethod
    def _public_index_row(row: dict[str, Any]) -> dict[str, Any]:
        index_path = row["path"]
        relative = index_path.split("::", 1)[1] if "::" in index_path else index_path
        return {**row, "path": relative, "index_path": index_path}

    def symbols_for(self, path: str, workspace_identity: str | None = None) -> list[dict[str, Any]]:
        if workspace_identity:
            path = f"{workspace_identity}::{path}"
        elif not self.indexed_file(path):
            # Compatibility for callers that historically passed a relative path.
            row = self.connection.execute(
                "SELECT path FROM repo_files WHERE path LIKE ? ORDER BY indexed_at DESC LIMIT 1",
                ("%::" + path,),
            ).fetchone()
            if row:
                path = row["path"]
        return [
            {**dict(row), "dependencies": json.loads(row["dependencies_json"])}
            for row in self.connection.execute(
                "SELECT name,kind,qualified_name,line,start_line,end_line,signature,dependencies_json "
                "FROM repo_symbols WHERE path=? ORDER BY line", (path,)
            )
        ]

    def imports_for(self, path: str) -> list[str]:
        return [
            row[0] for row in self.connection.execute(
                "SELECT module FROM repo_imports WHERE path=? ORDER BY line,module", (path,)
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
