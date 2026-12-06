#!/usr/bin/env python3
"""命令行入口。

给命令行直接调用，等价于 `python -m maya_agent`：

    python cli.py exec_code (CODE | --file F [--arg VALUE]...) [--port P] [--timeout T]
    python cli.py run_maya  [--port P] [--mayapy PATH] [--timeout T]
    python cli.py shutdown  [--port P]

薄封装：把项目根目录加入 sys.path 后转发给包的 CLI，行为完全一致。
"""

from __future__ import annotations

from pathlib import Path
import sys

# 保证无论从哪个 cwd 运行，都能 import 到本目录下的 maya_agent 包
sys.path.insert(0, str(Path(__file__).resolve().parent))

from maya_agent.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
