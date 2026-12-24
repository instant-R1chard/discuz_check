#!/usr/bin/env python3
"""通用签到本地命令行入口。

用法:
  python -m entry.sign [--plugin <id>] <command> [args...]
  python -m entry.sign plugins
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from entry.sign_api import run_command


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    plugin_id = None
    if argv and argv[0] == "--plugin":
        if len(argv) < 2:
            print("缺少 --plugin 参数值", file=sys.stderr)
            return 1
        plugin_id = argv.pop(1)
        argv.pop(0)
    if not argv:
        print(__doc__.strip())
        return 1
    command = argv[0]
    try:
        result = run_command(command, argv[1:], plugin_id=plugin_id)
    except Exception as e:
        print(f"执行失败: {e}", file=sys.stderr)
        return 1
    if command == "plugins":
        print(f"当前插件: {result['active']}")
        for p in result["plugins"]:
            print(f"  - {p['id']}: {p['name']}")
        return 0
    print(result.get("report") or result.get("message") or result.get("error") or result)
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
