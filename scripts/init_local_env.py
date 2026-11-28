import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
destination = root / ".env"
if destination.exists():
    raise SystemExit(".env already exists; it was not overwritten.")
password = secrets.token_urlsafe(24)
template = (root / ".env.example").read_text(encoding="utf-8")
template = template.replace("replace-with-a-local-random-password", password)
template = template.replace(
    "replace-with-a-local-random-key", secrets.token_urlsafe(48)
)
destination.write_text(template, encoding="utf-8", newline="\n")
print("Created local .env; model credentials remain unconfigured.")
