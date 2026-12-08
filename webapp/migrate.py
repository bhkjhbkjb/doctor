"""Upgrade every local knowledge data file to the current schema version."""

from pathlib import Path

import kb


def data_files() -> list[Path]:
    files = []
    if kb.DATA_FILE.exists():
        files.append(kb.DATA_FILE)
    if kb.USERS_DIR.exists():
        files.extend(sorted(kb.USERS_DIR.glob("*/data.json")))
    return files


def main() -> None:
    files = data_files()
    changed = 0
    for path in files:
        if kb.migrate_data_file(path):
            changed += 1
            print(f"已升级：{path}")
        else:
            print(f"无需升级：{path}")
    print(f"完成：检查 {len(files)} 个文件，升级 {changed} 个。")


if __name__ == "__main__":
    main()
