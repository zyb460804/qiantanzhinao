#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图标体系审计（v7 GUI）

背景：彩色 emoji 与线描图标体系混排会破坏视觉一致性，且跨端字形不一致、深色模式无法跟随。
但**不是所有 emoji 都该删**——识别结果、农事节气、演示素材里的 emoji 承载语义内容，删了就丢信息。
本脚本把「待清理」与「刻意保留」分开统计，作为常驻门禁。

用法：
  python qa/tools/icon-audit.py            # 人读
  python qa/tools/icon-audit.py --json     # 机器读
  python qa/tools/icon-audit.py --strict   # 待清理 > 0 时 exit 1

注意：Python 的 re 字符类里连续多个 \\uXXXX-\\uXXXX 区间在某些写法下会静默失配，
这里改为逐段 join 构造 pattern（曾因此把 45 处误报为 0 处）。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MP = ROOT / "qiantan-brain" / "miniprogram"

# 逐段构造，避免字符类范围静默失效
RANGES = ["\U0001F300-\U0001FAFF", "\u2B00-\u2BFF", "\u23F0-\u23FF", "\u2600-\u26FF"]
EMOJI = re.compile("[" + "".join(RANGES) + "]")

PAGE_DIRS = ["pages"] + [d.name for d in MP.glob("pkg-*") if d.is_dir()]

# 刻意保留：键为相对路径前缀，值为保留理由
KEEP = {
    "pages/vision/": "识别结果本身（🥬🍅🍎 表示认出了什么菜），换成线描会丢语义",
    "pages/styleguide/": "组件演示页，emoji 是演示素材",
    "pages/calendar/": "农事节气内容（🌾🌱），属业务语义",
    "pages/sandbox/": "沙盘演示的天气/庆祝符号",
    "pkg-customer/pages/order-status/": "顾客端品牌语气，与摊主端不冲突",
    "pkg-insight/regulars/": "🌱 表示新客成长，属业务语义",
}

# 纯符号（黑白字形，非彩色 emoji），允许保留
SYMBOLS = set("★☆✓✗✕●○◆◇⚠⏱→←↑↓═·—…")


def keep_reason(rel: str):
    for prefix, why in KEEP.items():
        if rel.startswith(prefix):
            return why
    return None


def main():
    as_json = "--json" in sys.argv
    strict = "--strict" in sys.argv
    pending = []
    kept = []
    for base in PAGE_DIRS:
        d = MP / base
        if not d.exists():
            continue
        for p in d.rglob("*"):
            if p.suffix not in (".wxml", ".js") or ".test." in p.name:
                continue
            rel = str(p.relative_to(MP)).replace("\\", "/")
            try:
                txt = p.read_text(encoding="utf-8")
            except Exception:
                continue
            hits = [(txt.count("\n", 0, m.start()) + 1, m.group(0)) for m in EMOJI.finditer(txt)]
            if not hits:
                continue
            real = [(ln, ch) for ln, ch in hits if ch not in SYMBOLS]
            if not real:
                continue
            reason = keep_reason(rel)
            row = {"file": rel, "count": len(real), "chars": sorted(set(c for _, c in real)), "lines": [ln for ln, _ in real][:8]}
            if reason:
                row["reason"] = reason
                kept.append(row)
            else:
                pending.append(row)

    total_pending = sum(r["count"] for r in pending)
    total_kept = sum(r["count"] for r in kept)

    if as_json:
        print(json.dumps({
            "pending": pending, "pendingTotal": total_pending,
            "kept": kept, "keptTotal": total_kept,
        }, ensure_ascii=False, indent=1))
    else:
        print("图标体系审计（彩色 emoji 与线描图标混排）")
        print("=" * 62)
        print(f"[{'FAIL' if total_pending else 'PASS'}] 待清理 {total_pending} 处 / {len(pending)} 文件")
        for r in sorted(pending, key=lambda x: -x["count"]):
            print(f"    {r['count']:>3}  {r['file']}  L{r['lines'][:4]}  {''.join(r['chars'][:6])}")
        print(f"[KEEP] 刻意保留 {total_kept} 处 / {len(kept)} 文件")
        for r in sorted(kept, key=lambda x: -x["count"]):
            print(f"    {r['count']:>3}  {r['file']}  — {r['reason']}")
        print("=" * 62)
        print("结论：" + ("存在待清理项" if total_pending else "业务页图标体系已统一"))

    if strict and total_pending:
        sys.exit(1)


if __name__ == "__main__":
    main()
