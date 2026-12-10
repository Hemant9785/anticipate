"""Exercise actual chat stream JavaScript without a browser or live model."""
import subprocess
from pathlib import Path


def test_chat_final_releases_input_and_late_stream_is_guarded():
    root = Path(__file__).resolve().parents[2]
    subprocess.run(["node", "harness/tests/chat_stream_test.js"], cwd=root, check=True, timeout=10)
