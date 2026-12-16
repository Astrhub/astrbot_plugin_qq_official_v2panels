"""Build the installable QQ V2 panel plugin archive."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = "astrbot_plugin_qq_official_v2panels"
FILES = (
    "LICENSE", "README.md", "__init__.py", "_conf_schema.json", "catalog.py", "control.py",
    "main.py", "manager.py", "metadata.yaml", "migration.py", "reconciliation.py", "store.py",
)
DIRECTORIES = ("pages",)


def package(destination: Path) -> None:
    paths = [ROOT / name for name in FILES]
    for name in DIRECTORIES:
        directory = ROOT / name
        if not directory.is_dir():
            raise FileNotFoundError(directory)
        paths.extend(path for path in sorted(directory.rglob("*"))
                     if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc")

    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(path, f"{PLUGIN}/{path.relative_to(ROOT).as_posix()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    package(parser.parse_args().destination)
