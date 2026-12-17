import dataclasses
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
CLEAN = ROOT / "data" / "clean"
RAW = ROOT / "data" / "raw"
SCENARIO = ROOT / "data" / "scenario" / "demo_overlay.json"


def make_settings(tmp_path, **kw) -> Settings:
    base = Settings(database_path=str(tmp_path / "t.sqlite"), clean_data_dir=str(CLEAN), seed_on_start=True,
                    enable_reset=True, reference_date=None, default_max_shifts=2, anthropic_api_key=None,
                    model="test-model", ai_timeout=1, ai_provider="anthropic", manual_llm_dir=None,
                    scenario_file=str(SCENARIO))
    return dataclasses.replace(base, **kw)


class ScoreOrderLLM:
    """Test double for the model: returns a VALID answer ordering the candidates by deterministic score."""
    model = "test-llm"

    def __init__(self):
        self.calls = []

    def __call__(self, system, user):
        p = json.loads(user)
        self.calls.append(p)
        top = sorted(p["eligible_candidates"], key=lambda c: (-c["deterministic_score"], c["elf_id"]))[:3]
        return json.dumps({"summary": "test summary", "ranking": [
            {"rank": i, "elf_id": c["elf_id"], "reason": f"score {c['deterministic_score']}"} for i, c in enumerate(top, 1)]})


class World:
    """A running app + helpers. `ctx.conn` is the live SQLite connection for white-box assertions."""

    def __init__(self, client, app):
        self.c, self.app = client, app

    @property
    def ctx(self):
        return self.app.state.ctx

    @property
    def conn(self):
        return self.ctx.conn

    def snap(self):
        return self.c.get("/api/snapshot").json()

    def issue(self, issue_id):
        return next(i for i in self.snap()["issues"] if i["id"] == issue_id)

    def gen(self, issue_id):
        r = self.c.post(f"/api/issues/{issue_id}/regenerate")
        assert r.status_code == 200, r.text
        return self.issue(issue_id)

    def act(self, name, **body):
        return self.c.post(f"/api/actions/{name}", json=body)

    def state(self):
        """Everything an action could change, for 'nothing changed' assertions."""
        tables = ["elf_allocations", "staffing_issues", "scheduling_recommendations", "recommendation_runs",
                  "recommendation_details", "absences", "audit_log"]
        return {t: [tuple(r) for r in self.conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables}

    def elf_id(self, name):
        return self.conn.execute("SELECT elf_id FROM elves WHERE elf_name=?", (name,)).fetchone()["elf_id"]

    def alloc(self, allocation_id):
        return dict(self.conn.execute("SELECT * FROM elf_allocations WHERE allocation_id=?", (allocation_id,)).fetchone())


@pytest.fixture()
def world(tmp_path):
    app = create_app(make_settings(tmp_path), llm=ScoreOrderLLM())
    with TestClient(app) as client:
        yield World(client, app)


@pytest.fixture()
def make_world(tmp_path):
    """For tests that need a custom llm / settings."""
    opened = []

    def _make(llm=None, **kw):
        app = create_app(make_settings(tmp_path, **kw), llm=llm)
        cm = TestClient(app)
        cm.__enter__()
        opened.append(cm)
        return World(cm, app)

    yield _make
    for cm in opened:
        cm.__exit__(None, None, None)
