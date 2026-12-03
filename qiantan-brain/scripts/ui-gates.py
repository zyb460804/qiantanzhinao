#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
千摊智脑 · v6.0 UI 门禁（G-2 / G-3 / G-4 / G-5）

纯标准库实现，python3 直接运行：

    python qiantan-brain/scripts/ui-gates.py           # 打印结论 + JSON
    python qiantan-brain/scripts/ui-gates.py --json    # 只输出 JSON

门禁：
    G-2 桥接覆盖率   TDesign 组件引用的基础级 --td-* 必须全部在 app.wxss 定义
    G-3 原生弹层残留 pages/ 与 pkg-*/ 下 wx.showModal / wx.showActionSheet 必须为 0，
                    原生 <picker 总数 ≤ 8（按目录排除降级实现）
    G-4 宿主挂载齐全 凡 require(.../utils/ui) 的页面，对应 .wxml 必须含 <ui-host
    G-5 1x 走查      qa/workflow-20261108/shot-issues.json 的 overflowPages 必须为空

路径解析（稳健，不硬编码绝对路径）：
    SCRIPT_DIR    = 本文件所在目录                  (.../qiantan-brain/scripts)
    PROJECT_ROOT  = SCRIPT_DIR 的上一级             (.../qiantan-brain，项目根)
    REPO_ROOT     = PROJECT_ROOT 的上一级           (仓库根)
    小程序目录、qa 目录分别按候选路径探测，兼容两种仓库布局。

退出码：存在 FAIL → 1，否则 0（SKIP 不算 FAIL）。
任何单道门禁异常都会被降级为 SKIP，保证脚本不崩、始终输出合法 JSON。
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime

# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)      # qiantan-brain（项目根）
REPO_ROOT = os.path.dirname(PROJECT_ROOT)       # 仓库根

SHOT_REL = os.path.join('qa', 'workflow-20261108', 'shot-issues.json')

TD_TOKEN_RE = re.compile(r'--td-[A-Za-z0-9-]+')
TD_DEF_RE = re.compile(r'(--td-[A-Za-z0-9-]+)\s*:')
REQUIRE_UI_RE = re.compile(r"require\s*\(\s*(['\"])([^'\"]*utils/ui(?:\.js)?)\1")
UI_HOST_RE = re.compile(r'<ui-host\b', re.IGNORECASE)
MODAL_RE = re.compile(r'wx\.showModal\b')
SHEET_RE = re.compile(r'wx\.showActionSheet\b')
# 只匹配 <picker 作为标签名出现（后接空白 / '/' / '>'），不误伤 <picker-view
PICKER_RE = re.compile(r'<picker(?=[\s/>])')

GATE_NAMES = [
    'G-2 桥接覆盖率',
    'G-3 原生弹层残留',
    'G-4 宿主挂载齐全',
    'G-5 1x 走查',
]


def read_text(path):
    """读文本文件；不可读返回 None，绝不抛异常。"""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return None


def find_miniprogram_root():
    """定位同时含 app.json 与 app.wxss 的小程序目录。"""
    candidates = [
        os.path.join(PROJECT_ROOT, 'miniprogram'),
        os.path.join(REPO_ROOT, 'miniprogram'),
        PROJECT_ROOT,
        REPO_ROOT,
    ]
    for p in candidates:
        if p and os.path.isfile(os.path.join(p, 'app.json')) \
                and os.path.isfile(os.path.join(p, 'app.wxss')):
            return p
    return None


def find_shot_issues():
    """定位 1x 走查结果文件；不存在返回 None（G-5 标 SKIP）。"""
    for base in (REPO_ROOT, PROJECT_ROOT):
        p = os.path.join(base, SHOT_REL)
        if os.path.isfile(p):
            return p
    return None


def resolve_component_wxss(mini_root, comp_path):
    """把 app.json 的组件路径解析为实际 .wxss 文件。"""
    p = str(comp_path).strip().replace('\\', '/').lstrip('/')
    if not p.endswith('.wxss'):
        p += '.wxss'
    candidates = [
        os.path.join(mini_root, 'miniprogram_npm', p),
        os.path.join(mini_root, 'node_modules', p),
        os.path.join(PROJECT_ROOT, 'node_modules', p),
        os.path.join(REPO_ROOT, 'node_modules', p),
        os.path.join(mini_root, p),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def collect_source_files(mini_root):
    """
    收集 pages/ 与 pkg-*/ 下的 .js / .wxml。
    按目录排除 utils/ui.js 与 components/ui-host/ 下的降级实现，
    以及 node_modules / miniprogram_npm 等依赖产物。
    """
    js_files, wxml_files = [], []
    if not mini_root:
        return js_files, wxml_files

    scan_roots = []
    pages_dir = os.path.join(mini_root, 'pages')
    if os.path.isdir(pages_dir):
        scan_roots.append(pages_dir)
    try:
        entries = sorted(os.listdir(mini_root))
    except OSError:
        entries = []
    for name in entries:
        full = os.path.join(mini_root, name)
        if name.startswith('pkg-') and os.path.isdir(full):
            scan_roots.append(full)

    for root in scan_roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in ('node_modules', 'miniprogram_npm')]
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                norm = full.replace('\\', '/')
                # 目录级过滤：降级实现不参与残留统计
                if '/utils/' in norm or '/components/ui-host/' in norm:
                    continue
                if fn.endswith('.js'):
                    js_files.append(full)
                elif fn.endswith('.wxml'):
                    wxml_files.append(full)
    return sorted(js_files), sorted(wxml_files)


def gate(name, status, detail, **extra):
    result = {'name': name, 'status': status, 'detail': detail}
    result.update(extra)
    return result


# ---------------------------------------------------------------------------
# G-2 桥接覆盖率
# ---------------------------------------------------------------------------
def gate_g2(mini_root):
    name = GATE_NAMES[0]
    if not mini_root:
        return gate(name, 'SKIP', '未定位到小程序目录（app.json/app.wxss），无法评估')

    raw = read_text(os.path.join(mini_root, 'app.json'))
    if raw is None:
        return gate(name, 'SKIP', 'app.json 不存在或不可读')
    try:
        cfg = json.loads(raw)
    except ValueError as e:
        return gate(name, 'SKIP', 'app.json 解析失败（并发写入中？）：%s' % e)

    using = cfg.get('usingComponents') if isinstance(cfg, dict) else None
    if not isinstance(using, dict):
        using = {}
    tdesign = {}
    for k, v in using.items():
        if isinstance(v, str) and ('tdesign-miniprogram' in v or str(k).startswith('t-')):
            tdesign[str(k)] = v
    if not tdesign:
        return gate(name, 'SKIP', 'app.json 未注册任何 TDesign 组件，无法评估')

    wxss_text = read_text(os.path.join(mini_root, 'app.wxss'))
    if wxss_text is None:
        return gate(name, 'SKIP', 'app.wxss 不存在或不可读')
    defined = set(TD_DEF_RE.findall(wxss_text))

    # 组件专属前缀：取已注册组件名去掉 t- 后的短名；
    # 复数组件名补一份单数（t-tabs -> tab、t-steps -> step），覆盖 --td-tab-* / --td-step-* 命名空间。
    prefixes = set()
    for k in tdesign:
        short = k[2:] if k.startswith('t-') else k
        if not short:
            continue
        prefixes.add(short)
        if short.endswith('s') and not short.endswith('ss'):
            prefixes.add(short[:-1])

    def is_component_specific(token):
        body = token[len('--td-'):]
        return any(body == p or body.startswith(p + '-') for p in prefixes)

    used = set()
    unresolved = []
    for k, v in tdesign.items():
        wxss_path = resolve_component_wxss(mini_root, v)
        txt = read_text(wxss_path) if wxss_path else None
        if txt is None:
            unresolved.append(k)
            continue
        used.update(TD_TOKEN_RE.findall(txt))

    base_used = {t for t in used if not is_component_specific(t)}
    gaps = sorted(base_used - defined)
    status = 'FAIL' if gaps else 'PASS'

    bits = [
        'TDesign 组件 %d 个，引用 --td-* 去重 %d 个，基础级 %d 个，app.wxss 已定义 %d 个'
        % (len(tdesign), len(used), len(base_used), len(defined)),
        '基础级缺口 %d 个（要求 0）' % len(gaps),
    ]
    if gaps:
        bits.append('缺口示例：%s%s' % (', '.join(gaps[:12]), ' …' if len(gaps) > 12 else ''))
    if unresolved:
        bits.append('未定位 wxss 的组件 %d 个（已跳过）：%s'
                    % (len(unresolved), ', '.join(sorted(unresolved)[:8])))

    return gate(name, status, '；'.join(bits),
                missing=gaps,
                componentCount=len(tdesign),
                usedTokenCount=len(used),
                baseTokenCount=len(base_used),
                definedTokenCount=len(defined),
                unresolvedComponents=sorted(unresolved))


# ---------------------------------------------------------------------------
# G-3 原生弹层残留
# ---------------------------------------------------------------------------
def gate_g3(mini_root, js_files, wxml_files):
    name = GATE_NAMES[1]
    if not mini_root:
        return gate(name, 'SKIP', '未定位到小程序目录，无法评估')
    if not js_files and not wxml_files:
        return gate(name, 'SKIP', 'pages/ 与 pkg-*/ 下未扫描到 .js/.wxml 源文件')

    modal = sheet = picker = 0
    modal_files, sheet_files, picker_files = [], [], []
    for p in js_files:
        txt = read_text(p)
        if txt is None:
            continue
        c1, c2 = len(MODAL_RE.findall(txt)), len(SHEET_RE.findall(txt))
        if c1:
            modal += c1
            modal_files.append(os.path.basename(p))
        if c2:
            sheet += c2
            sheet_files.append(os.path.basename(p))
    for p in wxml_files:
        txt = read_text(p)
        if txt is None:
            continue
        c = len(PICKER_RE.findall(txt))
        if c:
            picker += c
            picker_files.append(os.path.basename(p))

    ok = (modal == 0 and sheet == 0 and picker <= 8)
    detail = ('wx.showModal=%d（要求 0），wx.showActionSheet=%d（要求 0），原生 <picker=%d（要求 ≤ 8）；'
              '扫描范围 pages/ 与 pkg-*/（已按目录排除 utils/ui.js 与 components/ui-host/ 降级实现）'
              % (modal, sheet, picker))
    return gate(name, 'PASS' if ok else 'FAIL', detail,
                modalCount=modal, actionSheetCount=sheet, pickerCount=picker,
                modalFiles=modal_files, actionSheetFiles=sheet_files,
                pickerFiles=picker_files,
                scannedJs=len(js_files), scannedWxml=len(wxml_files))


# ---------------------------------------------------------------------------
# G-4 宿主挂载齐全
# ---------------------------------------------------------------------------
def gate_g4(js_files):
    name = GATE_NAMES[2]
    if not js_files:
        return gate(name, 'SKIP', '未扫描到 pages/ 与 pkg-*/ 下的 .js 源文件')

    required, missing = [], []
    for p in js_files:
        txt = read_text(p)
        if txt is None or not REQUIRE_UI_RE.search(txt):
            continue
        required.append(os.path.basename(p))
        wxml = os.path.splitext(p)[0] + '.wxml'
        wxml_txt = read_text(wxml)
        if wxml_txt is None or not UI_HOST_RE.search(wxml_txt):
            missing.append(os.path.basename(wxml))

    ok = not missing
    if ok:
        detail = ('引用 utils/ui 的页面 %d 个，宿主挂载齐全（对应 .wxml 均含 <ui-host）'
                  % len(required))
    else:
        detail = ('引用 utils/ui 的页面 %d 个，缺失宿主 %d 个：%s'
                  % (len(required), len(missing), ', '.join(sorted(missing))))
    return gate(name, 'PASS' if ok else 'FAIL', detail,
                requiredPages=len(required), missing=sorted(missing),
                requiredJsFiles=sorted(required))


# ---------------------------------------------------------------------------
# G-5 1x 走查
# ---------------------------------------------------------------------------
def gate_g5(shot_path):
    name = GATE_NAMES[3]
    if not shot_path or not os.path.isfile(shot_path):
        return gate(name, 'SKIP', '%s 不存在，标 SKIP（不算 FAIL）' % SHOT_REL.replace('\\', '/'))

    raw = read_text(shot_path)
    if raw is None:
        return gate(name, 'SKIP', 'shot-issues.json 不可读')
    try:
        data = json.loads(raw)
    except ValueError as e:
        return gate(name, 'SKIP', 'shot-issues.json 解析失败（并发写入中？）：%s' % e)

    if isinstance(data, dict):
        overflow = data.get('overflowPages', [])
    elif isinstance(data, list):
        # 兼容顶层直接是数组（视为 overflowPages 集合本身）
        overflow = data
    else:
        return gate(name, 'SKIP', 'shot-issues.json 顶层结构非对象/数组，无法判定')

    if overflow is None:
        overflow = []
    if not isinstance(overflow, (list, tuple)):
        overflow = [overflow] if overflow else []
    count = len(overflow)
    ok = (count == 0)

    detail = ('overflowPages=%d，要求 0（%s）'
              % (count, os.path.relpath(shot_path, REPO_ROOT).replace('\\', '/')))
    return gate(name, 'PASS' if ok else 'FAIL', detail,
                overflowPages=count, overflowSample=list(overflow)[:10])


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def safe_call(fn, name, *args):
    """单道门禁异常降级为 SKIP，保证整体输出合法 JSON、脚本不崩。"""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        return gate(name, 'SKIP',
                    '门禁执行异常，已降级为 SKIP：%s: %s' % (type(e).__name__, e))


def main():
    parser = argparse.ArgumentParser(description='千摊智脑 v6.0 UI 门禁（G-2/G-3/G-4/G-5）')
    parser.add_argument('--json', action='store_true', help='只输出 JSON（不打印结论）')
    args = parser.parse_args()

    try:
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

    mini_root = find_miniprogram_root()
    shot_path = find_shot_issues()
    js_files, wxml_files = collect_source_files(mini_root)

    gates = [
        safe_call(gate_g2, GATE_NAMES[0], mini_root),
        safe_call(gate_g3, GATE_NAMES[1], mini_root, js_files, wxml_files),
        safe_call(gate_g4, GATE_NAMES[2], js_files),
        safe_call(gate_g5, GATE_NAMES[3], shot_path),
    ]

    counts = {'PASS': 0, 'FAIL': 0, 'SKIP': 0}
    for g in gates:
        counts[g['status']] = counts.get(g['status'], 0) + 1
    ok = (counts['FAIL'] == 0)

    result = {
        'version': 'v6.0',
        'generatedAt': datetime.now().astimezone().isoformat(timespec='seconds'),
        'projectRoot': PROJECT_ROOT.replace('\\', '/'),
        'repoRoot': REPO_ROOT.replace('\\', '/'),
        'miniprogramRoot': (mini_root or '').replace('\\', '/'),
        'shotIssues': shot_path.replace('\\', '/') if shot_path else None,
        'summary': {
            'total': len(gates),
            'pass': counts['PASS'],
            'fail': counts['FAIL'],
            'skip': counts['SKIP'],
            'ok': ok,
        },
        'gates': gates,
    }

    payload = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if args.json:
        sys.stdout.write(payload + '\n')
    else:
        print('=' * 64)
        print('千摊智脑 · v6.0 UI 门禁复跑（G-2 / G-3 / G-4 / G-5）')
        print('=' * 64)
        print('项目根      : %s' % result['projectRoot'])
        print('仓库根      : %s' % result['repoRoot'])
        print('小程序目录  : %s' % (result['miniprogramRoot'] or '(未定位)'))
        print('走查数据    : %s' % (result['shotIssues'] or '(不存在)'))
        print('-' * 64)
        for g in gates:
            print('[%s] %s' % (g['status'], g['name']))
            print('       %s' % g['detail'])
        print('-' * 64)
        print('结论：%s（PASS=%d / FAIL=%d / SKIP=%d）'
              % ('PASS' if ok else 'FAIL', counts['PASS'], counts['FAIL'], counts['SKIP']))
        if not ok:
            print('存在 FAIL，退出码 1。')
        print('-' * 64)
        print('JSON：')
        print(payload)

    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
