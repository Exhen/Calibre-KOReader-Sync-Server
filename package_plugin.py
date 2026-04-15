#!/usr/bin/env python3
"""
快速打包 calibre 插件目录为 zip。

用法:
  python3 package_plugin.py
  python3 package_plugin.py src
  python3 package_plugin.py /absolute/path/to/plugin_dir
"""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
from pathlib import Path


EXCLUDE_DIRS = {"__pycache__", ".git", ".idea", ".vscode"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}


def resolve_plugin_dir(script_dir: Path, raw_input: str) -> Path:
    input_path = Path(raw_input)
    if input_path.is_absolute():
        plugin_dir = input_path
    else:
        plugin_dir = script_dir / input_path
    return plugin_dir.resolve()


def package_plugin(plugin_dir: Path, output_zip: Path) -> None:
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(plugin_dir):
            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
            root_path = Path(root)
            for filename in files:
                file_path = root_path / filename
                if file_path.suffix in EXCLUDE_SUFFIXES:
                    continue
                rel_path = file_path.relative_to(plugin_dir)
                zf.write(file_path, rel_path.as_posix())


def main() -> int:
    parser = argparse.ArgumentParser(description="打包 calibre 插件目录为 zip")
    parser.add_argument(
        "plugin_dir",
        nargs="?",
        default="src",
        help="插件目录（默认: src）",
    )
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    plugin_dir = resolve_plugin_dir(script_dir, args.plugin_dir)

    if not plugin_dir.is_dir():
        print(f"插件目录不存在: {plugin_dir}", file=sys.stderr)
        return 1

    output_zip = script_dir / f"calibre_koreader_sync_plugin.zip"

    print(f"开始打包: {plugin_dir}")
    print(f"输出文件: {output_zip}")
    package_plugin(plugin_dir, output_zip)
    print(f"打包完成: {output_zip}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

