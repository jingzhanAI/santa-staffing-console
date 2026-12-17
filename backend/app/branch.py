"""Branches: throwaway copies of the database.

Create a branch, run actions against it (request header `X-Branch: <name>`), diff it against main, then
promote it (overwrite main with it, after saving a backup of main) or discard it. Main is never touched until promote.
"""
import json
import re
import sqlite3
from pathlib import Path

from . import db
from .util import AppError, NotFound

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
# primary keys, for row-level diffs
TABLE_PK = {"elf_allocations": "allocation_id", "staffing_issues": "issue_id", "scheduling_recommendations": "recommendation_id",
            "elves": "elf_id", "absences": "absence_id", "recommendation_runs": "run_id", "issue_meta": "issue_id",
            "recommendation_details": "recommendation_id"}


class BranchManager:
    def __init__(self, main_conn, main_path: str):
        self.main, self.main_path = main_conn, main_path
        self.dir = None if main_path == ":memory:" else Path(main_path).resolve().parent / "branches"
        self.conns: dict[str, sqlite3.Connection] = {}
        if self.dir is not None and self.dir.is_dir():            # branches survive a restart
            for f in sorted(self.dir.glob("*.sqlite")):
                if NAME.match(f.stem):
                    c = db.connect(str(f))
                    c.row_factory = sqlite3.Row
                    self.conns[f.stem] = c

    def _path(self, name):
        return ":memory:" if self.dir is None else str(self.dir / f"{name}.sqlite")

    def create(self, name: str):
        if not NAME.match(name or ""):
            raise AppError("branch name: lowercase letters, digits, - or _ (max 41 chars)")
        if name in self.conns:
            raise AppError(f"branch {name!r} already exists")
        self.main.commit()
        path = self._path(name)
        if path != ":memory:":
            self.dir.mkdir(parents=True, exist_ok=True)
            Path(path).unlink(missing_ok=True)
        conn = db.connect(path)
        self.main.backup(conn)
        conn.row_factory = sqlite3.Row
        self.conns[name] = conn
        return {"name": name, "path": path}

    def get(self, name: str):
        if name not in self.conns:
            raise NotFound(f"branch {name!r} not found")
        return self.conns[name]

    def list(self):
        return sorted(self.conns)

    def discard(self, name: str):
        conn = self.get(name)
        conn.close()
        del self.conns[name]
        if self.dir is not None:
            Path(self._path(name)).unlink(missing_ok=True)
        return {"discarded": name}

    def diff(self, name: str, sample: int = 25):
        b = self.get(name)
        out = {}
        for table, pk in TABLE_PK.items():
            m = {r[pk]: dict(r) for r in self.main.execute(f"SELECT * FROM {table}")}
            n = {r[pk]: dict(r) for r in b.execute(f"SELECT * FROM {table}")}
            added = [n[k] for k in n if k not in m]
            removed = [m[k] for k in m if k not in n]
            changed = [{"before": m[k], "after": n[k]} for k in n if k in m and m[k] != n[k]]
            if added or removed or changed:
                out[table] = {"added": len(added), "removed": len(removed), "changed": len(changed),
                              "added_sample": added[:sample], "removed_sample": removed[:sample], "changed_sample": changed[:sample]}
        return out

    def promote(self, name: str):
        """Overwrite main with the branch. A backup of main is written next to the branches first."""
        b = self.get(name)
        b.commit()
        self.main.commit()
        backup = None
        if self.dir is not None:
            backup = str(self.dir / f"{name}.main-before-promote.sqlite")
            Path(backup).unlink(missing_ok=True)
            bk = sqlite3.connect(backup)
            self.main.backup(bk)
            bk.close()
        b.backup(self.main)
        self.main.row_factory = sqlite3.Row
        return {"promoted": name, "main_backup": backup}
