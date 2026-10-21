"""Repository hygiene checks."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".lock"}


def repo_files():
    out = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True
    ).stdout
    return [
        ROOT / f for f in out.splitlines() if Path(f).suffix not in BINARY and (ROOT / f).exists()
    ]


def test_every_text_file_is_utf8():
    broken = []
    for path in repo_files():
        try:
            path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            broken.append(str(path.relative_to(ROOT)))
    assert broken == []


def test_grafana_dashboard_is_valid_json():
    dashboard = ROOT / "monitoring" / "grafana" / "dashboards" / "slicing.json"
    assert json.loads(dashboard.read_text(encoding="utf-8"))["uid"] == "slicing-live"
