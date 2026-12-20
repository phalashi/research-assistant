from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "research_assistant.egg-info",
}
EXCLUDED_FILES = {".env"}


def build_release_zip(output_path: Path | None = None) -> Path:
    dest = output_path or (ROOT / "dist" / "research-assistant-release.zip")
    dest.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT)
            if any(part in EXCLUDED_DIRS for part in rel.parts):
                continue
            if rel.name in EXCLUDED_FILES or rel.suffix in {".pyc", ".pyo", ".zip"}:
                continue
            zf.write(path, arcname=str(Path("research-assistant") / rel))
    return dest


if __name__ == "__main__":
    out = build_release_zip()
    print(f"Created clean release archive: {out}")
