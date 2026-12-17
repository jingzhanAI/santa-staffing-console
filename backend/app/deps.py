"""Shared runtime context: one SQLite connection guarded by a lock (sync endpoints run in a threadpool).
A request with header `X-Branch: <name>` runs against that branch's copy of the database instead of main."""
import dataclasses
import threading
from dataclasses import dataclass, field

from fastapi import Request

from .branch import BranchManager
from .config import Settings


@dataclass
class Ctx:
    conn: object
    settings: Settings
    llm: object | None
    branches: BranchManager | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)


def get_ctx(request: Request) -> Ctx:
    ctx = request.app.state.ctx
    name = request.headers.get("x-branch")
    if name:
        return dataclasses.replace(ctx, conn=ctx.branches.get(name))
    return ctx
