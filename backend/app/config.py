"""Configuration from environment variables (twelve-factor). Nothing here is a secret except the optional API key."""
import os
from dataclasses import dataclass
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _find_clean_dir() -> str:
    """CLEAN_DATA_DIR if set; else the repo's data/clean (local) or /app/data/clean (container)."""
    env = os.environ.get("CLEAN_DATA_DIR")
    if env:
        return env
    for p in (APP_DIR.parent.parent / "data" / "clean", APP_DIR.parent / "data" / "clean"):
        if p.is_dir():
            return str(p)
    return str(APP_DIR.parent.parent / "data" / "clean")


def _find_scenario() -> str | None:
    env = os.environ.get("SCENARIO_FILE")
    if env is not None:
        return env or None
    for p in (APP_DIR.parent.parent / "data" / "scenario" / "demo_overlay.json",
              APP_DIR.parent / "data" / "scenario" / "demo_overlay.json"):
        if p.is_file():
            return str(p)
    return None


@dataclass(frozen=True)
class Settings:
    database_path: str
    clean_data_dir: str
    seed_on_start: bool          # load the clean datasets into an empty database on start
    enable_reset: bool           # expose POST /api/admin/reset (wipes + reloads); demo convenience
    reference_date: str | None   # "today" for the app; default = seed_date in seed_manifests
    default_max_shifts: int      # used when an elf's max_shifts_per_day is blank
    anthropic_api_key: str | None
    model: str
    ai_timeout: int
    ai_provider: str             # 'anthropic' (needs ANTHROPIC_API_KEY) or 'manual' (a person/session answers via files)
    manual_llm_dir: str | None
    scenario_file: str | None    # demo overlay applied after the clean datasets (empty string disables)


def get_settings() -> Settings:
    return Settings(
        database_path=os.environ.get("DATABASE_PATH", str(APP_DIR.parent / "santa.sqlite")),
        clean_data_dir=_find_clean_dir(),
        seed_on_start=_bool("SEED_ON_START", True),
        enable_reset=_bool("ENABLE_RESET", False),
        reference_date=os.environ.get("REFERENCE_DATE") or None,
        default_max_shifts=int(os.environ.get("DEFAULT_MAX_SHIFTS_PER_DAY", "2")),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY") or None,
        model=os.environ.get("AI_MODEL", "claude-sonnet-5-5"),
        ai_timeout=int(os.environ.get("AI_TIMEOUT_SECONDS", "25")),
        ai_provider=os.environ.get("AI_PROVIDER", "anthropic"),
        manual_llm_dir=os.environ.get("MANUAL_LLM_DIR") or None,
        scenario_file=_find_scenario(),
    )
