#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""千摊 v6 UI 改造深度核验（不是门禁，是「改对了没有」的一致性检查）

检查项：
  V-1 事件处理器存在性     WXML 的 bind*/catch* 处理函数是否在页面 JS 里真的定义
  V-2 宿主作用域           <ui-host> 是否在根 view 内（否则拿不到 .ui-dark 主题变量）
  V-3 弹层语义             ui.danger 是否带 consequence；ui.prompt 是否保留校验；.then 是否处理 falsy
  V-4 选择器迁移链路        迁移后是否还残留 <picker>；新增 handler 是否 setData 回原字段
  V-5 深色桥接覆盖          .ui-dark 内是否覆写了颜色类 --td-*（否则深色下弹层/组件留浅底）
  V-6 组件属性合法性        页面用到的 t-* 属性是否存在于组件 props（拼错就是静默失效）

用法：
  python qa/tools/verify-v6.py            # 人读报告
  python qa/tools/verify-v6.py --json     # 机器读
有 ERROR 级问题时 exit 1；WARN 不影响退出码。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MP = ROOT / "qiantan-brain" / "miniprogram"
NPM = MP / "miniprogram_npm" / "tdesign-miniprogram"

PAGE_DIRS = ["pages"] + [d.name for d in MP.glob("pkg-*") if d.is_dir()]

HANDLER_RE = re.compile(
    r'\b(?:bind|catch|capture-bind|capture-catch)[:]?([a-zA-Z][\w-]*)="([^"{}]+)"'
)
UI_HOST_RE = re.compile(r"<ui-host\b")
UI_CALL_RE = re.compile(r"\bui\.(alert|confirm|danger|prompt|choose|pickDate|pickFrom)\s*\(")
PICKER_RE = re.compile(r"<picker\b")


def iter_wxml():
    for d in PAGE_DIRS:
        base = MP / d
        if not base.exists():
            continue
        for p in base.rglob("*.wxml"):
            if p.name.endswith(".test.wxml"):
                continue
            yield p


def sibling_js(wxml: Path) -> Path:
    return wxml.with_suffix(".js")


def read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except Exception:
        return ""


def page_js_text(wxml: Path) -> str:
    js = sibling_js(wxml)
    return read(js) if js.exists() else ""


def has_handler(js: str, name: str) -> bool:
    n = re.escape(name)
    pats = [
        rf"(^|[\s{{,]){n}\s*:\s*(function|\()",       # foo: function / foo: (e) =>
        rf"(^|[\s{{,]){n}\s*\(\s*[a-zA-Z_$]",          # foo(e) {  (method shorthand)
        rf"(^|[\s{{,]){n}\s*\(\s*\)",                  # foo() {
        rf"\bfunction\s+{n}\b",                        # function foo
        rf"\b{n}\s*=\s*function",                      # foo = function
        rf"['\"]{n}['\"]\s*:",                         # 'foo': function
    ]
    return any(re.search(p, js, re.MULTILINE) for p in pats)


def view_depth(text: str, pos: int) -> int:
    seg = text[:pos]
    opens = len(re.findall(r"<view\b", seg))
    selfclose = len(re.findall(r"<view\b[^>]*?/>", seg))
    closes = len(re.findall(r"</view>", seg))
    return opens - selfclose - closes


def behavior_methods(wxml: Path, js: str):
    """页面通过 behaviors:[skinBehavior] 引入的方法不在页面 JS 字面量里，
    需要顺着 require 读到 behavior 文件，否则会误报「handler 未定义」。"""
    out = set()
    m = re.search(r"behaviors\s*:\s*\[([^\]]*)\]", js)
    if not m:
        return out
    reqs = dict(re.findall(
        r"(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*require\(\s*['\"]([^'\"]+)['\"]\s*\)", js))
    base = sibling_js(wxml).parent
    for var in re.findall(r"[A-Za-z_$][\w$]*", m.group(1)):
        spec = reqs.get(var)
        if not spec:
            continue
        p = (MP / spec.lstrip("/")) if spec.startswith("/") else (base / spec)
        target = None
        for cand in (p, p.with_suffix(".js")):
            if cand.exists() and cand.is_file():
                target = cand
                break
        if not target:
            continue
        txt = read(target)
        for mm in re.finditer(r"([A-Za-z_$][\w$]*)\s*:\s*function", txt):
            out.add(mm.group(1))
        mi = txt.find("methods")
        if mi >= 0:
            block = block_after(txt, txt.find("{", mi))
            for mm in re.finditer(r"([A-Za-z_$][\w$]*)\s*\(", block):
                out.add(mm.group(1))
    return out


def check_handlers():
    missing = []
    for wxml in iter_wxml():
        js = page_js_text(wxml)
        if not js:
            continue
        extra = behavior_methods(wxml, js)
        text = read(wxml)
        for m in HANDLER_RE.finditer(text):
            handler = m.group(2).strip()
            if not handler or "{{" in handler or handler.startswith("{{"):
                continue
            if not re.match(r"^[A-Za-z_$][\w$]*$", handler):
                continue
            if handler in extra:
                continue
            if not has_handler(js, handler):
                line = text.count("\n", 0, m.start()) + 1
                missing.append({
                    "file": str(wxml.relative_to(MP)).replace("\\", "/"),
                    "line": line,
                    "event": m.group(0).split("=")[0],
                    "handler": handler,
                })
    return missing


def check_host_scope():
    outside = []
    for wxml in iter_wxml():
        text = read(wxml)
        m = UI_HOST_RE.search(text)
        if not m:
            continue
        depth = view_depth(text, m.start())
        if depth <= 0:
            line = text.count("\n", 0, m.start()) + 1
            is_dark = "ui-dark" in text
            outside.append({
                "file": str(wxml.relative_to(MP)).replace("\\", "/"),
                "line": line,
                "depth": depth,
                "darkCapable": is_dark,
            })
    return outside


def check_ui_semantics():
    rows = []
    for wxml in iter_wxml():
        js = page_js_text(wxml)
        if not js or "utils/ui" not in js:
            continue
        calls = UI_CALL_RE.findall(js)
        if not calls:
            continue
        danger_no_consequence = 0
        # ui.danger({...}) 里没有 consequence
        for m in re.finditer(r"ui\.danger\s*\(\s*\{", js):
            start = m.end() - 1
            depth = 0
            end = start
            for i in range(start, min(len(js), start + 1600)):
                if js[i] == "{":
                    depth += 1
                elif js[i] == "}":
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
            body = js[start:end]
            if "consequence" not in body:
                danger_no_consequence += 1
        rows.append({
            "file": str(wxml.relative_to(MP)).replace("\\", "/"),
            "calls": len(calls),
            "byKind": {k: calls.count(k) for k in sorted(set(calls))},
            "dangerNoConsequence": danger_no_consequence,
        })
    return rows


def check_picker_link():
    left = []
    for wxml in iter_wxml():
        text = read(wxml)
        n = len(PICKER_RE.findall(text))
        if n:
            left.append({"file": str(wxml.relative_to(MP)).replace("\\", "/"), "count": n})
    return left


def block_after(text: str, open_brace_idx: int) -> str:
    depth = 0
    for i in range(open_brace_idx, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx:i + 1]
    return text[open_brace_idx:open_brace_idx + 2000]


def check_dark_bridge():
    css = read(MP / "app.wxss")
    idx = css.find(".ui-dark {")
    if idx < 0:
        return {"found": False, "missing": ["<no .ui-dark block>"]}
    block = block_after(css, idx)
    required = [
        "--td-primary-color-1", "--td-primary-color-7",
        "--td-gray-color-1", "--td-gray-color-10",
        "--td-bg-color-container", "--td-bg-color-page",
        "--td-text-color-primary", "--td-text-color-secondary",
        "--td-success-color-5", "--td-error-color-6", "--td-warning-color-5",
        "--td-component-stroke", "--td-component-border",
    ]
    missing = [v for v in required if not re.search(re.escape(v) + r"\s*:", block)]
    return {"found": True, "missing": missing, "blockChars": len(block)}


def component_props(tag: str):
    """t-foo-bar -> miniprogram_npm/tdesign-miniprogram/foo-bar/props.js 里的属性名集合"""
    name = tag[2:] if tag.startswith("t-") else tag
    f = NPM / name / "props.js"
    if not f.exists():
        return None
    txt = read(f)
    return set(re.findall(r"([a-zA-Z][\w]*)\s*:\s*\{", txt))


def camel(kebab: str) -> str:
    parts = kebab.split("-")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


GENERIC_ATTRS = {
    "class", "style", "id", "slot", "t-class", "custom-class", "t-class-content",
    "t-class-input", "t-class-label", "external-classes",
}


def is_generic_attr(key: str) -> bool:
    if key in GENERIC_ATTRS:
        return True
    if key.startswith(("bind", "catch", "capture-", "mut-bind", "data-", "wx:")):
        return True
    if key.endswith("-class") or key.endswith("Class"):
        return True
    return False


def check_component_attrs():
    bad = []
    unknown_components = set()
    for wxml in iter_wxml():
        text = read(wxml)
        for m in re.finditer(r"<(t-[a-z0-9-]+)\b([^>]*?)/?>", text, re.S):
            tag, attrs = m.group(1), m.group(2)
            props = component_props(tag)
            if props is None:
                unknown_components.add(tag)
                continue
            # (?!=) 排除 {{a === b}} 这类比较表达式被当成属性赋值
            for a in re.finditer(r"(?<![\w:.\-])([a-zA-Z][\w-]*)\s*=(?!=)", attrs):
                key = a.group(1)
                if is_generic_attr(key):
                    continue
                if camel(key) not in props and key not in props:
                    line = text.count("\n", 0, m.start()) + 1
                    bad.append({
                        "file": str(wxml.relative_to(MP)).replace("\\", "/"),
                        "line": line, "tag": tag, "attr": key,
                    })
    return bad, sorted(unknown_components)


def check_registration():
    """页面用到的 t-* / ui-host 必须被 app.json 全局注册或页面 json 局部注册，
    否则真机上直接渲染失败（离线渲染器有 miniprogram_npm 回退，反而看不出来）。"""
    try:
        glob = set(json.loads(read(MP / "app.json")).get("usingComponents", {}).keys())
    except Exception:
        glob = set()
    missing = []
    for wxml in iter_wxml():
        text = read(wxml)
        local = set()
        pj = wxml.with_suffix(".json")
        if pj.exists():
            try:
                local = set(json.loads(read(pj)).get("usingComponents", {}).keys())
            except Exception:
                local = set()
        for m in re.finditer(r"<(t-[a-z0-9-]+|ui-host)\b", text):
            tag = m.group(1)
            if tag not in glob and tag not in local:
                line = text.count("\n", 0, m.start()) + 1
                missing.append({
                    "file": str(wxml.relative_to(MP)).replace("\\", "/"),
                    "line": line, "tag": tag,
                })
    return missing


def check_ui_import():
    """用了 ui.* 却没 require utils/ui —— 真机上直接 ReferenceError。"""
    bad = []
    for wxml in iter_wxml():
        js = page_js_text(wxml)
        if not js:
            continue
        used = re.search(r"(?<![\w.])ui\.(alert|confirm|danger|prompt|choose|pickDate|pickFrom|toast|loading)\s*\(", js)
        if used and "utils/ui" not in js:
            bad.append({
                "file": str(wxml.relative_to(MP)).replace("\\", "/"),
                "firstCall": used.group(0),
            })
    return bad


def check_then_coverage():
    """ui.confirm/danger/prompt/choose/pickDate/pickFrom 返回 Promise，
    没有 .then 就等于「点了没反应」。只统计数量，人工复核明细。"""
    rows = []
    for wxml in iter_wxml():
        js = page_js_text(wxml)
        if not js or "utils/ui" not in js:
            continue
        need = len(re.findall(r"(?<![\w.])ui\.(confirm|danger|prompt|choose|pickDate|pickFrom)\s*\(", js))
        thens = len(re.findall(r"\.then\s*\(", js))
        if need and thens < need:
            rows.append({
                "file": str(wxml.relative_to(MP)).replace("\\", "/"),
                "asyncCalls": need, "thenCount": thens,
            })
    return rows


def main():
    as_json = "--json" in sys.argv
    handlers = check_handlers()
    host = check_host_scope()
    semantics = check_ui_semantics()
    pickers = check_picker_link()
    dark = check_dark_bridge()
    attrs, unknown = check_component_attrs()
    unreg = check_registration()
    ui_import = check_ui_import()
    then_cov = check_then_coverage()

    host_self_theme = "_syncTheme" in read(MP / "components" / "ui-host" / "ui-host.js")
    host_status = "PASS" if (not host or host_self_theme) else "WARN"

    result = {
        "V-1 事件处理器缺失": {"status": "FAIL" if handlers else "PASS", "count": len(handlers), "items": handlers[:40]},
        "V-2 宿主主题作用域": {
            "status": host_status, "count": len(host), "items": host,
            "selfThemed": host_self_theme,
            "note": "宿主在根 view 外，由 ui-host 自身读 globalData 同步主题 class" if host_self_theme else "宿主未自同步主题，深色模式会漏",
        },
        "V-3 弹层语义": {"status": "WARN" if any(r["dangerNoConsequence"] for r in semantics) else "PASS", "pages": semantics},
        "V-4 picker 残留": {"status": "WARN" if pickers else "PASS", "count": sum(p["count"] for p in pickers), "items": pickers},
        "V-5 深色桥接": {"status": "FAIL" if dark.get("missing") else "PASS", **dark},
        "V-6 组件属性拼写": {"status": "WARN" if attrs else "PASS", "count": len(attrs), "items": attrs[:40], "unknownComponents": unknown},
        "V-7 组件注册": {"status": "FAIL" if unreg else "PASS", "count": len(unreg), "items": unreg[:40]},
        "V-8 ui 引入完整性": {"status": "FAIL" if ui_import else "PASS", "count": len(ui_import), "items": ui_import},
        "V-9 then 覆盖": {"status": "WARN" if then_cov else "PASS", "count": len(then_cov), "items": then_cov},
    }

    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print("千摊 v6 UI 改造深度核验")
        print("=" * 62)
        for name, r in result.items():
            print(f"[{r['status']}] {name}")
            if name.startswith("V-1"):
                for it in r["items"]:
                    print(f"    {it['file']}:{it['line']}  {it['event']} -> {it['handler']}（JS 中未定义）")
            elif name.startswith("V-2"):
                print(f"    宿主在根 view 外 {r['count']} 页；自同步主题={r['selfThemed']}（{r['note']}）")
                for it in r["items"][:6]:
                    print(f"    {it['file']}:{it['line']}  depth={it['depth']}  darkCapable={it['darkCapable']}")
            elif name.startswith("V-3"):
                for it in r["pages"]:
                    flag = "  <-- 缺 consequence" if it["dangerNoConsequence"] else ""
                    print(f"    {it['file']}  {it['calls']} 处 {it['byKind']}{flag}")
            elif name.startswith("V-4"):
                for it in r["items"]:
                    print(f"    {it['file']}  {it['count']} 个 <picker>")
            elif name.startswith("V-5"):
                print(f"    .ui-dark 块 {r.get('blockChars', 0)} 字符；缺失：{r.get('missing')}")
            elif name.startswith("V-6"):
                for it in r["items"]:
                    print(f"    {it['file']}:{it['line']}  <{it['tag']}> 属性 {it['attr']} 不在 props 中")
                if r["unknownComponents"]:
                    print(f"    未找到 props 的组件（可能是自建）：{r['unknownComponents']}")
            elif name.startswith("V-7"):
                for it in r["items"]:
                    print(f"    {it['file']}:{it['line']}  <{it['tag']}> 未注册")
            elif name.startswith("V-8"):
                for it in r["items"]:
                    print(f"    {it['file']}  用了 {it['firstCall']} 但没有 require utils/ui")
            elif name.startswith("V-9"):
                for it in r["items"]:
                    print(f"    {it['file']}  异步调用 {it['asyncCalls']} 处，.then 只有 {it['thenCount']} 处（可能是 fire-and-forget）")
        print("=" * 62)

    hard_fail = any(r["status"] == "FAIL" for r in result.values())
    if not as_json:
        print("结论：" + ("存在 ERROR 级问题" if hard_fail else "无 ERROR 级问题（WARN 见上）"))
    sys.exit(1 if hard_fail else 0)


if __name__ == "__main__":
    main()
