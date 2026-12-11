"""Milestone 1 helper: `python -m nmf.render <deezer_album_id>` renders one Story for review."""
import sys

from ..config import load_config
from ..pipeline import render_one

if __name__ == "__main__":
    cfg = load_config()
    print(render_one(cfg, int(sys.argv[1])))
