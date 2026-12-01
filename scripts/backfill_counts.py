#!/usr/bin/env python3
"""旧 SQLite 库计数补齐 / 重试的命令行入口。

用法::

    python scripts/backfill_counts.py                 # 补齐所有待补齐板
    python scripts/backfill_counts.py P-001           # 只强制重对齐指定板（重试）
    DB_PATH=/data/coating.db python scripts/backfill_counts.py

退出码：全部板成功（或本就就绪）为 0；至少一块板补齐失败为 2（报告仍打印，
失败板不影响服务查询与补撤，修复数据后可重复执行本命令重试）。

仅依赖标准库 + 项目 app 包（service 层不依赖 FastAPI/Pydantic）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import service  # noqa: E402
from app.db import database_path  # noqa: E402


def main(argv: list[str]) -> int:
    plate_no = argv[1] if len(argv) > 1 else None
    print(f"[backfill] database={database_path()} plate_no={plate_no or '<all pending>'}")
    report = service.backfill_counts(plate_no=plate_no)
    print(json.dumps(report, ensure_ascii=False, indent=2))

    status = service.backfill_status()
    print("[backfill] status:", json.dumps(status, ensure_ascii=False))

    if not report["ok"]:
        print(
            f"[backfill] 有 {report['failed']} 块板补齐失败；服务仍可查询"
            "（未就绪板走同快照计数兜底）与补撤，处理后重新运行本命令即可重试。",
            file=sys.stderr,
        )
        return 2
    print("[backfill] 全部计数汇总已就绪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
