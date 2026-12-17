import inspect

from fastapi import APIRouter, Body, Depends, HTTPException

from .. import actions, db, rules, service, views
from ..deps import Ctx, get_ctx
from ..schemas import AbsenceIn, BranchIn, ElfPatch, ReasonIn
from ..util import AppError

router = APIRouter(prefix="/api")


@router.get("/health")
def health(ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        ctx.conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "ai": {"enabled": ctx.llm is not None, "model": getattr(ctx.llm, "model", None)}}


@router.get("/snapshot")
def snapshot(ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return views.snapshot(ctx.conn, ctx.llm, ctx.settings.enable_reset)


@router.get("/datasets")
def datasets(ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return views.dataset_counts(ctx.conn)


@router.get("/datasets/{name}")
def dataset(name: str, limit: int | None = None, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        rows = views.dataset(ctx.conn, name, limit)
    if rows is None:
        raise HTTPException(404, f"unknown dataset {name!r}")
    return rows


# ---------------------------------------------------------------- action types
@router.get("/actions")
def list_actions():
    return [{"name": a.name, "summary": a.summary, "params": a.params, "edits": a.edits, "uses_ai": a.needs_llm}
            for a in actions.REGISTRY.values()]


@router.post("/actions/{name}")
def run_action(name: str, body: dict = Body(default={}), ctx: Ctx = Depends(get_ctx)):
    """Run any action type by name. Parameters are the JSON body. Honors the X-Branch header."""
    at = actions.REGISTRY.get(name)
    if not at:
        raise HTTPException(404, f"unknown action {name!r}; see GET /api/actions")
    kwargs = dict(body)
    if at.needs_llm:
        kwargs["llm"] = ctx.llm
    try:
        inspect.signature(at.fn.raw).bind(ctx.conn, **kwargs)
    except TypeError as e:
        raise AppError(f"bad parameters for {name}: {e}")
    with ctx.lock:
        return at.fn(ctx.conn, **kwargs)


# ---------------------------------------------------------------- eligibility (read-only)
@router.get("/positions/{position_id}/eligible")
def eligible_for_position(position_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return rules.find_eligible(ctx.conn, position_id)


@router.get("/issues/{issue_id}/eligible")
def eligible_for_issue(issue_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        i = ctx.conn.execute("SELECT position_id FROM staffing_issues WHERE issue_id=?", (issue_id,)).fetchone()
        if not i:
            raise HTTPException(404, f"issue {issue_id} not found")
        out = rules.find_eligible(ctx.conn, i["position_id"])
        out["issue_id"] = issue_id
        return out


@router.get("/elves/{elf_id}/check/{position_id}")
def check(elf_id: int, position_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return rules.evaluate(ctx.conn, elf_id, position_id)


# ---------------------------------------------------------------- workflow endpoints used by the UI
@router.post("/absences")
def record_absence(body: AbsenceIn, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return service.record_absence(ctx.conn, body.elf_id, body.reason, body.start_date, body.end_date, body.shifts, body.note)


@router.post("/absences/{absence_id}/cancel")
def cancel_absence(absence_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return service.cancel_absence(ctx.conn, absence_id)


@router.post("/issues/{issue_id}/regenerate")
def regenerate(issue_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return service.generate_recommendations(ctx.conn, issue_id, llm=ctx.llm)


@router.post("/issues/{issue_id}/dismiss")
def dismiss(issue_id: int, body: ReasonIn | None = None, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        service.dismiss_issue(ctx.conn, issue_id, body.reason if body else "")
    return {"ok": True}


@router.post("/issues/{issue_id}/reopen")
def reopen(issue_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        service.reopen_issue(ctx.conn, issue_id)
    return {"ok": True}


@router.post("/recommendations/{recommendation_id}/approve")
def approve(recommendation_id: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return service.approve_recommendation(ctx.conn, recommendation_id)


@router.post("/recommendations/{recommendation_id}/reject")
def reject(recommendation_id: int, body: ReasonIn | None = None, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        service.reject_recommendation(ctx.conn, recommendation_id, body.reason if body else "")
    return {"ok": True}


@router.patch("/elves/{elf_id}")
def patch_elf(elf_id: int, body: ElfPatch, ctx: Ctx = Depends(get_ctx)):
    fields = {k: getattr(body, k) for k in body.model_fields_set}
    with ctx.lock:
        service.update_elf(ctx.conn, elf_id, fields)
    return {"ok": True}


# ---------------------------------------------------------------- branches
@router.post("/branches")
def create_branch(body: BranchIn, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return ctx.branches.create(body.name)


@router.get("/branches")
def list_branches(ctx: Ctx = Depends(get_ctx)):
    return ctx.branches.list()


@router.get("/branches/{name}/diff")
def diff_branch(name: str, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return ctx.branches.diff(name)


@router.post("/branches/{name}/promote")
def promote_branch(name: str, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return ctx.branches.promote(name)


@router.delete("/branches/{name}")
def discard_branch(name: str, ctx: Ctx = Depends(get_ctx)):
    with ctx.lock:
        return ctx.branches.discard(name)


@router.post("/admin/reset")
def reset(ctx: Ctx = Depends(get_ctx)):
    """Wipe the database and reload clean datasets + demo overlay (ENABLE_RESET=true). For the soft reset use the ResetDemo action."""
    if not ctx.settings.enable_reset:
        raise HTTPException(403, "reset is disabled (set ENABLE_RESET=true)")
    with ctx.lock:
        db.load_clean_datasets(ctx.conn, ctx.settings.clean_data_dir, ctx.settings.reference_date,
                               ctx.settings.default_max_shifts, reset=True, scenario_file=ctx.settings.scenario_file)
    return {"ok": True}
