"""Where the harness keeps its state. PROACT_DATA_DIR isolates a run (evaluation, experiments)."""
import os
from pathlib import Path

DATA = Path(os.environ.get("PROACT_DATA_DIR") or Path(__file__).resolve().parent / "data")
