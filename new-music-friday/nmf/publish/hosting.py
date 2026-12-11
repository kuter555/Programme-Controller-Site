"""Puts an MP4 where Instagram can fetch it, under a name nobody can guess."""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path


def public_url(base: str, name: str) -> str:
    return base.rstrip("/") + "/" + name


def host_file(mp4: Path, local_dir: Path, public_base_url: str) -> tuple[Path, str]:
    local_dir.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4()}.mp4"
    target = local_dir / name
    shutil.copyfile(mp4, target)
    return target, public_url(public_base_url, name)
