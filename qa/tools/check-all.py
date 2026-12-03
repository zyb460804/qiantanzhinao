#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一门禁入口（v9 治理维度）

一条命令跑完小程序 UI 的全部质量门禁，输出一张表，有 FAIL 时 exit 1。

用法：
  python qa/tools/check-all.py              # 默认 --fast：纯静态，毫秒级，适合 pre-commit
  python qa/tools/check-all.py --full       # 加跑产物级门禁（需要 34 页渲染产物 + Playwright）
  python qa/tools/check-all.py --json       # 机器读，CI 可解析
  python qa/tools/check-all.py --install-hook   # 把 --fast 装进 .git/hooks/pre-commit

门禁清单（fast / 6 套，均不依赖浏览器）：
  wxss_lint.py        WXSS 语法与禁用规则
  design-audit.py     W-1 字重 / W-2 正文档位 / W-3 字面量 / W-4 令牌 / W-5 读屏标签 / W-6 文案实体
  ui-gates.py         G-2 桥接覆盖 / G-3 原生弹层 / G-4 宿主挂载 / G-5 1x 走查
  verify-v6.py        V-1…V-9 一致性核验
  ui-selftest.js      19 项交互层运行时自测
  icon-audit.py       emoji 清理与刻意保留清单

门禁清单（full 追加 / 2 套，依赖 render/*.html）：
  type-audit.js       TY-1 成句正文 ≥28rpx / TY-2 正文行高
  touch-audit.js      T-1 真实命中面积 ≥44×44pt
  render-report       34/34 + componentStyleMissing=0 + runtimeErrors=0
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MP = ROOT / "qiantan-brain" / "miniprogram"
PY = sys.executable
NODE = "node"

STATIC = [
    ("WXSS 语法",        [PY, "qiantan-brain/scripts/wxss_lint.py"],                 False),
    ("设计系统 W-1…W-6", [PY, "qa/tools/design-audit.py", "--strict"],              True),
    ("UI 门禁 G-2…G-5",  [PY, "qiantan-brain/scripts/ui-gates.py"],                 False),
    ("一致性 V-1…V-9",   [PY, "qa/tools/verify-v6.py"],                             False),
    ("运行时自测 19 项", [NODE, "qa/tools/ui-selftest.js"],                          False),
    ("图标 emoji 审计",  [PY, "qa/tools/icon-audit.py"],                             False),
]

PRODUCT = [
    ("正文可读性 TY-1/2", [NODE, "qa/tools/type-audit.js", "--strict"],  True),
    ("触控热区 T-1",      [NODE, "qa/tools/touch-audit.js", "--strict"], True),
]


def run_one(name, cmd, use_strict):
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        out = (p.stdout or "") + (p.stderr or "")
        rc = p.returncode
    except subprocess.TimeoutExpired:
        return {"name": name, "status": "FAIL", "seconds": 300, "detail": "超时 300s"}
    except Exception as e:
        return {"name": name, "status": "FAIL", "seconds": 0, "detail": str(e)}
    sec = round(time.time() - t0, 2)

    lines = [l.strip() for l in out.splitlines() if l.strip()]
    # 关键字判定：脚本退出码不一定完整（部分工具把 WARN 也当 0），双保险
    # 注意：只认行首的 [FAIL]/[WARN]，不能匹配「无 ERROR 级问题（WARN 见上）」
    # 这类「说明里有 WARN 字样」的正常输出，否则会把 PASS 误报成 WARN。
    tagged = [l for l in lines if l.startswith("[FAIL]") or l.startswith("[WARN]")]
    fail_words = ("[FAIL]", "结论：存在 ERROR", "SYNTAX FAIL", "Error:")
    has_fail = any(w in out for w in fail_words) or any(l.startswith("[FAIL]") for l in tagged) or rc != 0
    has_warn = any(l.startswith("[WARN]") for l in tagged)

    if has_fail:
        status = "FAIL"
    elif has_warn:
        status = "WARN"
    else:
        status = "PASS"

    # 取最有信息量的几行
    keep = [l for l in lines if l.startswith("[") or l.startswith("结论") or l.startswith("结果")
            or "结论：" in l or "PASS（" in l or "全部通过" in l or "全部达标" in l]
    detail = " | ".join(keep[:4])[-320:] or (lines[-1][-200:] if lines else "")
    return {"name": name, "status": status, "seconds": sec, "exitCode": rc, "detail": detail}


def check_render_report():
    f = ROOT / "qa" / "workflow-20261108" / "render-report.json"
    if not f.exists():
        return {"name": "34 页渲染产物", "status": "SKIP", "seconds": 0,
                "detail": "render-report.json 不存在，先跑 node build.js"}
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        pages, ok = d.get("pages", 0), d.get("ok", 0)
        miss = len(d.get("componentStyleMissing", []))
        errs = len(d.get("runtimeErrors", []))
        bad = pages != ok or miss or errs
        return {"name": "34 页渲染产物", "status": "FAIL" if bad else "PASS", "seconds": 0,
                "detail": f"ok={ok}/{pages}  componentStyleMissing={miss}  runtimeErrors={errs}"}
    except Exception as e:
        return {"name": "34 页渲染产物", "status": "FAIL", "seconds": 0, "detail": str(e)}


HOOK = '''#!/bin/sh
# 千摊智脑 · pre-commit 静态 UI 门禁（由 qa/tools/check-all.py --install-hook 生成）
# 只跑纯静态门禁，不依赖浏览器与渲染产物，保证提交在 2 秒内完成。
cd "$(git rev-parse --show-toplevel)" || exit 1
exec python qa/tools/check-all.py --fast
'''


def install_hook():
    hooks = ROOT / ".git" / "hooks"
    if not hooks.exists():
        print("找不到 .git/hooks，跳过安装"); return 1
    f = hooks / "pre-commit"
    if f.exists():
        old = f.read_text(encoding="utf-8", errors="replace")
        if "check-all.py" not in old:
            (hooks / "pre-commit.bak").write_text(old, encoding="utf-8")
            print("已备份原 hook 到 .git/hooks/pre-commit.bak")
        else:
            print("pre-commit 已接入 check-all.py，无需改动"); return 0
    f.write_text(HOOK, encoding="utf-8")
    try:
        f.chmod(f.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except Exception:
        pass
    print("已安装：" + str(f))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fast", action="store_true", help="只跑纯静态门禁（默认）")
    ap.add_argument("--full", action="store_true", help="追加产物级门禁")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--install-hook", action="store_true")
    a = ap.parse_args()
    if a.install_hook:
        sys.exit(install_hook())

    jobs = list(STATIC)
    if a.full:
        jobs += PRODUCT

    rows = [run_one(*j) for j in jobs]
    if a.full:
        rows.append(check_render_report())

    n_fail = sum(1 for r in rows if r["status"] == "FAIL")
    n_warn = sum(1 for r in rows if r["status"] == "WARN")
    n_pass = sum(1 for r in rows if r["status"] == "PASS")
    total_sec = round(sum(r["seconds"] for r in rows), 2)
    result = {
        "mode": "full" if a.full else "fast",
        "summary": {"PASS": n_pass, "WARN": n_warn, "FAIL": n_fail, "seconds": total_sec},
        "gates": rows,
    }

    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print("千摊智脑 · UI 门禁总表（" + result["mode"] + "）")
        print("=" * 72)
        for r in rows:
            mark = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]", "SKIP": "[SKIP]"}[r["status"]]
            sec = f"{r['seconds']:>6.2f}s"
            print(f"{mark}  {r['name']:<22} {sec}   {r['detail'][:110]}")
        print("=" * 72)
        print(f"结论：PASS={n_pass}  WARN={n_warn}  FAIL={n_fail}  用时 {total_sec}s")
        if not a.full:
            print("提示：加 --full 可追加正文可读性 / 触控热区 / 渲染产物三项（需 Playwright）")

    if n_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
