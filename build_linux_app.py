# -*- coding: utf-8 -*-
"""Сборка onec-debug-linux: архив zipapp, который запускается системным python3."""

import argparse
import os
import shutil
import sys
import tempfile
import zipapp

REPO_DIR = os.path.dirname(os.path.abspath(__file__))

MAIN_TEMPLATE = """# -*- coding: utf-8 -*-
import sys

from onec_debug.cli import main

if __name__ == '__main__':
    sys.exit(main())
"""


def build(output_dir=None):
    """Собирает архив и возвращает путь к нему. Каталоги __pycache__ в архив не попадают."""
    output_dir = output_dir or os.path.join(REPO_DIR, "dist")
    os.makedirs(output_dir, exist_ok=True)
    output_bin = os.path.join(output_dir, "onec-debug-linux")

    with tempfile.TemporaryDirectory() as staging:
        shutil.copytree(
            os.path.join(REPO_DIR, "onec_debug"),
            os.path.join(staging, "onec_debug"),
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        with open(os.path.join(staging, "__main__.py"), "w", encoding="utf-8") as f:
            f.write(MAIN_TEMPLATE)
        zipapp.create_archive(source=staging, target=output_bin, interpreter="/usr/bin/env python3")

    return output_bin


def main(argv=None):
    parser = argparse.ArgumentParser(description="Сборка onec-debug-linux (zipapp)")
    parser.add_argument("--output-dir", default=None, help="Каталог для результата (по умолчанию dist/)")
    args = parser.parse_args(argv)

    output_bin = build(args.output_dir)
    print("Created executable:", output_bin, "Size:", os.path.getsize(output_bin), "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
