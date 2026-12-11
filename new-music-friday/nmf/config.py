"""Loads config.yaml and .env, and works out which Friday a run is for."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent


def parse_env(text: str) -> dict[str, str]:
    env = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def update_env_file(path: Path, key: str, value: str) -> None:
    """Replace one key in .env, leaving the rest alone. Written atomically."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, found = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == key and not line.lstrip().startswith("#"):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={value}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Config:
    data: dict
    env: dict
    root: Path = ROOT

    def __getitem__(self, key):
        return self.data[key]

    def path(self, value: str | Path) -> Path:
        p = Path(value)
        return p if p.is_absolute() else self.root / p

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.data["timezone"])

    @property
    def db_path(self) -> Path:
        return self.root / "data" / "nmf.db"

    @property
    def output_dir(self) -> Path:
        return self.root / "output"


def load_config(root: Path = ROOT) -> Config:
    data = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    env_file = root / ".env"
    env = parse_env(env_file.read_text(encoding="utf-8")) if env_file.exists() else {}
    for key, value in os.environ.items():
        if key.startswith(("IG_", "NOTIFY_", "MB_")):
            env[key] = value
    cfg = Config(data=data, env=env, root=root)
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    purple = cfg["brand"]["purple"]
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", str(purple)):
        raise ValueError(f"brand.purple must be a #RRGGBB colour, got {purple!r}")
    if not 0 <= cfg["brand"]["overlay_opacity"] <= 1:
        raise ValueError("brand.overlay_opacity must be between 0 and 1")
    # Unquoted `on`/`off` parse as booleans in YAML; accept both spellings.
    mode = cfg["audio"]["mode"]
    cfg["audio"]["mode"] = {True: "on", False: "off"}.get(mode, mode)
    if cfg["audio"]["mode"] not in ("on", "off"):
        raise ValueError("audio.mode must be on or off")
    if cfg["publish"].get("method", "email") not in ("email", "instagram"):
        raise ValueError("publish.method must be email or instagram")
    if cfg["publish"]["login_flow"] not in ("instagram", "facebook"):
        raise ValueError("publish.login_flow must be instagram or facebook")
    if cfg["picks"]["min"] > cfg["picks"]["max"]:
        raise ValueError("picks.min is greater than picks.max")


def friday_for(today: date) -> date:
    """The Friday on or after a date (a Friday maps to itself)."""
    return today + timedelta(days=(4 - today.weekday()) % 7)


def resolve_week(week_arg: str | None, cfg: Config) -> date:
    """A run's identity is its Friday. --week accepts any date in that week."""
    if week_arg:
        return friday_for(date.fromisoformat(week_arg))
    return friday_for(datetime.now(cfg.tz).date())


def release_window(friday: date, window_days: int) -> tuple[date, date]:
    """Inclusive. Includes last Friday because Thursday-night runs miss same-day drops."""
    return friday - timedelta(days=window_days), friday
