"""Write the changelog section for the current GitHub release."""
import argparse
import re
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "release")
    output = parser.parse_args().output_dir.resolve()
    version = runpy.run_path(str(ROOT / "backend" / "__init__.py"))["__version__"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        parser.error("Use a release version in the form X.Y.Z")

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = re.search(rf"^## {re.escape(version)}(?:[ \t]+[^\n]*)?\n(.*?)(?=^## |\Z)", changelog, re.M | re.S)
    notes = section[1].strip() + "\n" if section else ""
    output.mkdir(parents=True, exist_ok=True)
    (output / "release-notes.md").write_text(notes, encoding="utf-8")


if __name__ == "__main__":
    main()
