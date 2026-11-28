import json
from pathlib import Path

from devpilot.main import app

destination = Path(__file__).resolve().parents[1] / "docs/api/openapi.json"
destination.write_text(
    json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
    newline="\n",
)
print("Exported OpenAPI schema.")
