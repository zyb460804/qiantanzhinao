#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""设计系统审计（v8.1）：字重 / 字号档位 / 字面量 / 令牌有效性

四个维度都不依赖浏览器，纯静态扫描，毫秒级，适合进 pre-commit。
热区审计需要渲染产物，见 qa/tools/touch-audit.js。

用法：
  python qa/tools/design-audit.py            # 人读
  python qa/tools/design-audit.py --json     # 机器读
  python qa/tools/design-audit.py --strict   # 有 FAIL 时 exit 1

维度：
  W-1 字重令牌     font-weight 必须走 var(--fw-*)；裸数字 >600 一律 FAIL。
                   PingFang SC 实字重只有 100–600，>600 在 iOS 回退 Semibold、
                   在 Android 渲染真 Bold，同一份代码两端不一致。
  W-2 字号档位     只统计「正文区间（≤32rpx）」解析后的档位数，阈值 5。
                   微信/CoDesign 说的「常用 5 档」指正文层级，把 hero 金额、
                   页头标题、展示型数字也算进去本来就是口径错配（v8.1 曾因此
                   把正文压到 22rpx 换 PASS，v9 已纠正）。标题档单独报告不 FAIL。
  W-3 字面量泄漏   font-size / border-radius 的 rpx 字面量必须为 0；
                   同时禁止 var(--x, Nrpx) 这种带 rpx 回退的写法
                   （回退值会让令牌改名时静默走错值）。
  W-4 令牌有效性   页面里 var(--x) 引用的令牌必须在 app.wxss 定义过，
                   否则浏览器直接丢弃该声明（如曾经的 --radius-lg）。
  W-5 图标读屏标签  <icon name="x"> 的每个静态图标名都必须在
                   components/icon/icon.js 的中文 LABELS 里，否则读屏
                   会念出英文音节。动态 name="{{...}}" 跳过。
  W-6 文案实体泄漏  WXML 里出现 &lt; / &gt; / &amp; 等 HTML 实体时，
                   小程序不会可靠解码，用户会看到字面量「&lt;」。
                   改用中文描述或 {{'<'}} 插值。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MP = ROOT / "qiantan-brain" / "miniprogram"
APP = MP / "app.wxss"
PAGE_DIRS = ["pages"] + [d.name for d in MP.glob("pkg-*") if d.is_dir()]

VALID_WEIGHTS = {100, 200, 300, 400, 500, 600}
FONT_TIER_LIMIT = 5
BODY_MAX_RPX = 32          # 正文区间上限；标题/展示档不计入正文层级判定
COMMENT = re.compile(r"/\*.*?\*/", re.S)


def iter_wxss(under_pages=True):
    bases = PAGE_DIRS if under_pages else ["."]
    for base in bases:
        d = MP / base
        if not d.exists():
            continue
        for p in d.rglob("*.wxss"):
            if "miniprogram_npm" in str(p) or "node_modules" in str(p):
                continue
            yield p


def read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except Exception:
        return ""


def strip(s: str) -> str:
    return COMMENT.sub("", s)


def norm(p: Path) -> str:
    return str(p.relative_to(MP)).replace("\\", "/")


def load_tokens():
    """返回 app.wxss 中 page{} / 主题块定义的令牌 → 字面值。"""
    txt = strip(read(APP))
    toks = {}
    for m in re.finditer(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", txt):
        toks.setdefault(m.group(1), m.group(2).strip())
    return toks


def resolve_rpx(tok: str, toks, depth=0):
    """把令牌解析成 rpx 数值；非 rpx 值返回 None。"""
    if depth > 6:
        return None
    v = toks.get(tok)
    if v is None:
        return None
    m = re.fullmatch(r"([\d.]+)rpx", v.strip())
    if m:
        return float(m.group(1))
    m = re.fullmatch(r"var\((--[a-z0-9-]+)\)", v.strip())
    if m:
        return resolve_rpx(m.group(1), toks, depth + 1)
    return None


def audit_weight():
    rows, total, invalid = [], 0, 0
    for p in iter_wxss(under_pages=False):
        txt = strip(read(p))
        hits = [int(v) for v in re.findall(r"font-weight\s*:\s*(\d{3})", txt)]
        if not hits:
            continue
        total += len(hits)
        bad = [v for v in hits if v not in VALID_WEIGHTS]
        invalid += len(bad)
        if bad:
            rows.append({"file": norm(p), "invalid": len(bad), "values": sorted(set(bad))})
    rows.sort(key=lambda r: -r["invalid"])
    return {"total": total, "invalid": invalid, "files": rows}


def audit_font_scale(toks):
    rows = []
    for p in iter_wxss(under_pages=True):
        txt = strip(read(p))
        used = sorted(set(re.findall(r"var\((--fs-[a-z0-9-]+)\)", txt)))
        body = [t for t in used if not t.startswith("--fs-num-")]
        bodyTiers, titleTiers, unresolved = set(), set(), []
        for t in body:
            v = resolve_rpx(t, toks)
            if v is None:
                unresolved.append(t)
            elif v <= BODY_MAX_RPX:
                bodyTiers.add(v)
            else:
                titleTiers.add(v)
        if len(bodyTiers) > FONT_TIER_LIMIT:
            rows.append({
                "file": norm(p),
                "count": len(bodyTiers),
                "tiers": sorted(bodyTiers),
                "titleTiers": sorted(titleTiers),
                "tokens": body,
            })
        elif unresolved:
            rows.append({
                "file": norm(p), "count": len(bodyTiers),
                "unresolved": unresolved, "tokens": body,
            })
    rows.sort(key=lambda r: -r["count"])
    return rows


def audit_literals():
    rows = []
    for p in iter_wxss(under_pages=True):
        txt = strip(read(p))
        fs = re.findall(r"font-size\s*:\s*[\d.]+rpx", txt)
        rd = re.findall(r"border-radius\s*:\s*(?:[^;{}]*?\s)?[\d.]+rpx", txt)
        fb = re.findall(r"var\(--[a-z0-9-]+,\s*[\d.]+rpx\)", txt)
        if fs or rd or fb:
            rows.append({
                "file": norm(p),
                "fontSize": len(fs), "radius": len(rd), "fallback": len(fb),
            })
    rows.sort(key=lambda r: -(r["fontSize"] + r["radius"] + r["fallback"]))
    return rows


def audit_tokens(toks):
    """页面引用了 app.wxss 没定义的令牌。"""
    rows = []
    for p in iter_wxss(under_pages=False):
        txt = strip(read(p))
        if p.name == "app.wxss":
            # app.wxss 里自身定义的局部变量也要算
            local = set(re.findall(r"(--[a-z0-9-]+)\s*:", txt))
        else:
            local = set()
        missing = sorted({
            t for t in re.findall(r"var\((--[a-z0-9-]+)\)", txt)
            if t not in toks and t not in local
        })
        if missing:
            rows.append({"file": norm(p), "missing": missing})
    rows.sort(key=lambda r: -len(r["missing"]))
    return rows


def audit_icon_labels():
    """静态图标名必须能在中文标签表里找到。"""
    js = read(MP / "components" / "icon" / "icon.js")
    block = re.search(r"var\s+LABELS\s*=\s*\{(.*?)\};", js, re.S)
    labels = set()
    if block:
        labels = set(re.findall(r"['\"]?([a-z0-9-]+)['\"]?\s*:", block.group(1)))
    missing = []
    used = set()
    for d in PAGE_DIRS:
        base = MP / d
        if not base.exists():
            continue
        for p in base.rglob("*.wxml"):
            if "miniprogram_npm" in str(p):
                continue
            txt = strip(read(p))
            for m in re.finditer(r"<icon\b[^>]*?\bname=\"([a-z0-9-]+)\"", txt):
                used.add(m.group(1))
                if m.group(1) not in labels:
                    missing.append({"file": norm(p), "name": m.group(1)})
    return {"totalLabels": len(labels), "used": len(used), "items": missing}


def audit_entities():
    """WXML 里的 HTML 实体：小程序不保证解码，会显示成字面量。"""
    pat = re.compile(r"&(lt|gt|amp|quot|apos|nbsp|#\d+);")
    rows = []
    for d in PAGE_DIRS + ["components"]:
        base = MP / d
        if not base.exists():
            continue
        for p in base.rglob("*.wxml"):
            txt = read(p)
            for m in pat.finditer(txt):
                line = txt.count("\n", 0, m.start()) + 1
                rows.append({"file": norm(p), "line": line, "entity": m.group(0)})
    return rows


def main():
    as_json = "--json" in sys.argv
    strict = "--strict" in sys.argv
    toks = load_tokens()
    w = audit_weight()
    fs = audit_font_scale(toks)
    lit = audit_literals()
    orphan = audit_tokens(toks)
    icons = audit_icon_labels()
    ent = audit_entities()

    hard_fail = bool(w["invalid"] or lit or orphan or fs or icons["items"] or ent)

    res = {
        "W-1 字重令牌": {
            "status": "FAIL" if w["invalid"] else "PASS",
            "total": w["total"], "invalid": w["invalid"],
            "ratio": round(w["invalid"] / w["total"] * 100, 1) if w["total"] else 0.0,
            "topFiles": w["files"][:12],
        },
        "W-2 字号档位": {
            "status": "FAIL" if fs else "PASS",
            "limit": FONT_TIER_LIMIT, "bodyMaxRpx": BODY_MAX_RPX,
            "overPages": len(fs),
            "items": fs[:12],
        },
        "W-3 字面量泄漏": {
            "status": "FAIL" if lit else "PASS",
            "files": len(lit), "items": lit[:12],
        },
        "W-4 令牌有效性": {
            "status": "FAIL" if orphan else "PASS",
            "files": len(orphan), "items": orphan[:12],
        },
        "W-5 图标读屏标签": {
            "status": "FAIL" if icons["items"] else "PASS",
            "labels": icons["totalLabels"], "used": icons["used"],
            "missing": len(icons["items"]), "items": icons["items"][:12],
        },
        "W-6 文案实体泄漏": {
            "status": "FAIL" if ent else "PASS",
            "count": len(ent), "items": ent[:12],
        },
    }

    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print("设计系统审计（v8.1）")
        print("=" * 66)
        print(f"[{res['W-1 字重令牌']['status']}] W-1 字重：{w['total']} 处声明，"
              f"{w['invalid']} 处裸数字超出实字重范围")
        print("    规范：PingFang SC 仅 100–600；>600 在 iOS 回退 Semibold、Android 渲染真 Bold")
        for r in w["files"][:8]:
            print(f"    {r['invalid']:>4}  {r['file']}  {r['values']}")
        print(f"[{res['W-2 字号档位']['status']}] W-2 字号档位：{len(fs)} 个页面正文档位超过 {FONT_TIER_LIMIT} 档"
              f"（只计 ≤{BODY_MAX_RPX}rpx 的正文，标题/展示数字不计）")
        for r in fs[:8]:
            extra = r.get("tiers") or r.get("unresolved")
            print(f"    {r['count']:>2} 档  {r['file']}  {extra}")
        print(f"[{res['W-3 字面量泄漏']['status']}] W-3 字面量：{len(lit)} 个文件仍含 rpx 字面量 / rpx 回退")
        for r in lit[:8]:
            print(f"    font-size {r['fontSize']:>2} / radius {r['radius']:>2} / fallback {r['fallback']:>2}  {r['file']}")
        print(f"[{res['W-4 令牌有效性']['status']}] W-4 令牌有效性：{len(orphan)} 个文件引用了未定义令牌")
        for r in orphan[:8]:
            print(f"    {r['file']}  {r['missing'][:6]}")
        ic = res['W-5 图标读屏标签']
        print(f"[{ic['status']}] W-5 图标读屏标签：中文表 {ic['labels']} 项，页面用到 {ic['used']} 种，缺 {ic['missing']} 项")
        for r in ic["items"][:8]:
            print(f"    {r['file']}  name={r['name']}")
        e = res['W-6 文案实体泄漏']
        print(f"[{e['status']}] W-6 文案实体泄漏：{e['count']} 处 HTML 实体")
        for r in e["items"][:8]:
            print(f"    {r['file']}:{r['line']}  {r['entity']}")
        print("=" * 66)
        print("结论：" + ("存在 ERROR" if hard_fail else "全部 PASS"))

    if strict and hard_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
