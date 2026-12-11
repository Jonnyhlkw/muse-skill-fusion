#!/usr/bin/env python3
"""merge_gate.py — 合并升级法 v3 机器门（v2 五门 + v3 十门）（stdlib only，自研重写）。

借机制来源（只借思想，不 vendor 代码）：
- symbols/contract：接口契约快照差分（借 Pact 消费方契约思想：接口变了先问消费方）
- impact：变更影响分析（借 target-determinator / Nx affected 的反向依赖选测思想）
- paired：配对统计判定（借 GrowthBook 序贯检验思想：预登记判定规则+置信区间，不肉眼判）
- mutation-spot：变异抽检（借 Stryker/mutmut 思想：测「测试本身」能不能抓坏改动）

子命令：
  symbols <before> <after> [--allow-removed a,b]   顶层符号差分（锚点吞块拦截）
  contract <before_dir> <after_dir> [--callers DIR] 接口契约快照差分+调用方定位
  impact <repo_dir> <changed_file...>               影响面选测清单
  paired <csv> [--better lower|higher]              配对统计判定
  mutation-spot <file.py> --test-cmd CMD [--max N]  变异抽检（测测试强度）

退出码：0 通过 / 1 拦截（硬破坏）/ 2 警告或证据不足。
"""
import argparse
import ast
import csv
import json
import math
import random
import re
import subprocess
import sys
import tempfile
import shutil
from pathlib import Path


# ---------- 符号与契约快照 ----------

def py_symbols(path: Path):
    """顶层符号：函数(name->签名)、类、赋值常量名。解析失败返回 None。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return None
    funcs, classes, consts = {}, set(), set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            params = [a.arg for a in args.posonlyargs + args.args]
            n_default = len(args.defaults)
            required = params[: len(params) - n_default] if n_default else list(params)
            kwonly = [a.arg for a in args.kwonlyargs]
            funcs[node.name] = {
                "params": params,
                "required": required,
                "kwonly": kwonly,
                "vararg": args.vararg.arg if args.vararg else None,
                "kwarg": args.kwarg.arg if args.kwarg else None,
            }
        elif isinstance(node, ast.ClassDef):
            classes.add(node.name)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = sub.args
                    params = [a.arg for a in args.posonlyargs + args.args]
                    n_default = len(args.defaults)
                    required = params[: len(params) - n_default] if n_default else list(params)
                    funcs[f"{node.name}.{sub.name}"] = {
                        "params": params, "required": required,
                        "kwonly": [a.arg for a in args.kwonlyargs],
                        "vararg": args.vararg.arg if args.vararg else None,
                        "kwarg": args.kwarg.arg if args.kwarg else None,
                    }
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    consts.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            consts.add(node.target.id)
    return {"funcs": funcs, "classes": classes, "consts": consts}


def cli_flags(path: Path):
    text = path.read_text(encoding="utf-8", errors="replace")
    return set(re.findall(r'add_argument\(\s*["\'](--[a-zA-Z0-9_-]+)["\']', text))


def snapshot(root: Path):
    """目录级接口快照：{相对路径: {funcs, classes, consts, flags}}。"""
    snap = {}
    files = [root] if root.is_file() else sorted(root.rglob("*.py"))
    for f in files:
        if "__pycache__" in f.parts:
            continue
        sym = py_symbols(f)
        if sym is None:
            continue
        rel = str(f.relative_to(root)) if root.is_dir() else f.name
        snap[rel] = {**sym, "flags": cli_flags(f)}
    return snap


def cmd_symbols(args):
    before = snapshot(Path(args.before))
    after = snapshot(Path(args.after))
    allow = set(filter(None, (args.allow_removed or "").split(",")))
    problems, notes = [], []
    for rel, b in before.items():
        a = after.get(rel)
        if a is None:
            problems.append(f"文件消失: {rel}")
            continue
        for kind in ("funcs", "classes", "consts"):
            removed = set(b[kind]) - set(a[kind])
            for name in sorted(removed):
                if name in allow:
                    notes.append(f"已豁免移除: {rel}:{name}")
                else:
                    problems.append(f"符号被移除: {rel}:{name} ({kind})")
        for name, sig in b["funcs"].items():
            if name in a["funcs"] and a["funcs"][name] != sig:
                notes.append(f"签名变化: {rel}:{name} {sig['params']} -> {a['funcs'][name]['params']}")
    for rel in after:
        if rel not in before:
            notes.append(f"新增文件: {rel}")
    for p in problems:
        print(f"BLOCK {p}")
    for n in notes:
        print(f"NOTE  {n}")
    if problems:
        print(f"symbols: {len(problems)} 处未豁免移除（疑似锚点吞块/误删），拦截")
        return 1
    print("symbols: 无未豁免移除")
    return 0


def _breaking(old, new):
    """签名破坏判定：删参数、新增必填参数、删 vararg/kwarg 兜底。"""
    reasons = []
    removed_params = [p for p in old["params"] if p not in new["params"]]
    if removed_params:
        reasons.append(f"删除参数 {removed_params}")
    new_required = [p for p in new["required"] if p not in old["params"]]
    if new_required:
        reasons.append(f"新增必填参数 {new_required}")
    if old["vararg"] and not new["vararg"]:
        reasons.append("删除 *args 兜底")
    if old["kwarg"] and not new["kwarg"]:
        reasons.append("删除 **kwargs 兜底")
    removed_kw = [p for p in old["kwonly"] if p not in new["kwonly"]]
    if removed_kw:
        reasons.append(f"删除 keyword-only 参数 {removed_kw}")
    return reasons


def find_callers(root: Path, names):
    hits = []
    for f in sorted(root.rglob("*.py")):
        if "__pycache__" in f.parts:
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            for name in names:
                short = name.split(".")[-1]
                if re.search(rf"\b{re.escape(short)}\s*\(", line) and f"def {short}" not in line:
                    hits.append(f"{f}:{i}: {line.strip()[:100]}")
                    break
    return hits


def cmd_contract(args):
    before = snapshot(Path(args.before))
    after = snapshot(Path(args.after))
    breaking, changed = [], []
    for rel, b in before.items():
        a = after.get(rel)
        if a is None:
            breaking.append((rel, "<file>", ["整个文件被移除"]))
            continue
        for name, sig in b["funcs"].items():
            if name not in a["funcs"]:
                breaking.append((rel, name, ["函数被移除"]))
            else:
                r = _breaking(sig, a["funcs"][name])
                if r:
                    breaking.append((rel, name, r))
                elif sig != a["funcs"][name]:
                    changed.append((rel, name))
        for flag in sorted(b["flags"] - a["flags"]):
            breaking.append((rel, flag, ["CLI 旗标被移除"]))
    for rel, name, reasons in breaking:
        print(f"BREAKING {rel}:{name} — {'; '.join(reasons)}")
    for rel, name in changed:
        print(f"COMPATIBLE-CHANGE {rel}:{name}（签名变化但向后兼容）")
    if breaking and args.callers:
        names = [n for _, n, _ in breaking if not n.startswith("--")]
        hits = find_callers(Path(args.callers), names)
        print(f"调用方定位（{len(hits)} 处）：")
        for h in hits[:30]:
            print(f"  {h}")
    if breaking:
        print(f"contract: {len(breaking)} 处硬破坏，拦截（须改适配层或书面豁免）")
        return 1
    print("contract: 无硬破坏")
    return 0


# ---------- 影响面选测 ----------

def cmd_impact(args):
    root = Path(args.repo)
    changed_symbols = set()
    changed_files = []
    for cf in args.changed:
        p = Path(cf)
        changed_files.append(p)
        sym = py_symbols(p) if p.suffix == ".py" else None
        if sym:
            changed_symbols |= set(sym["funcs"]) | sym["classes"] | sym["consts"]
    affected, tests = [], []
    for f in sorted(root.rglob("*.py")):
        if "__pycache__" in f.parts or f in changed_files:
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        refs = [s for s in changed_symbols
                if re.search(rf"\b{re.escape(s.split('.')[-1])}\b", text)]
        if refs:
            affected.append((str(f), sorted(set(refs))[:6]))
            if "test" in f.name or "smoke" in f.name or "accept" in f.name.lower():
                tests.append(str(f))
    print(f"变更符号 {len(changed_symbols)} 个；受影响文件 {len(affected)} 个：")
    for f, refs in affected:
        print(f"  {f}  <- {', '.join(refs)}")
    print("建议回归清单（必跑）：")
    for cf in changed_files:
        print(f"  - 变更文件自身冒烟: {cf}")
        if cf.suffix == ".py":
            text = cf.read_text(encoding="utf-8", errors="replace")
            subs = re.findall(r'add_parser\(\s*["\']([a-zA-Z0-9_-]+)["\']', text)
            if subs:
                print(f"  - 单文件工具：逐子命令直测（{len(subs)} 个）: {', '.join(subs)}")
    for f, _ in affected:
        print(f"  - 受影响文件冒烟/直测: {f}")
    if tests:
        print("命中测试文件：")
        for t in tests:
            print(f"  - {t}")
    if not affected:
        print("  （无跨文件引用，回归面=变更文件自身；仍须逐入口直测）")
    return 0


# ---------- 配对统计 ----------

def _binom_two_sided(k, n):
    """符号检验双侧 p 值（精确二项）。"""
    if n == 0:
        return 1.0
    def pmf(i):
        return math.comb(n, i) * (0.5 ** n)
    p_obs = pmf(k)
    return min(1.0, sum(pmf(i) for i in range(n + 1) if pmf(i) <= p_obs + 1e-12))


def _wilcoxon(diffs):
    """Wilcoxon 符号秩（正态近似，含并列校正），返回 (W, p双侧)。"""
    nz = [d for d in diffs if d != 0]
    n = len(nz)
    if n == 0:
        return 0.0, 1.0
    order = sorted(range(n), key=lambda i: abs(nz[i]))
    ranks = [0.0] * n
    i = 0
    tie_corr = 0.0
    while i < n:
        j = i
        while j + 1 < n and abs(nz[order[j + 1]]) == abs(nz[order[i]]):
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        t = j - i + 1
        if t > 1:
            tie_corr += t ** 3 - t
        i = j + 1
    w_pos = sum(r for r, d in zip(ranks, nz) if d > 0)
    w_neg = sum(r for r, d in zip(ranks, nz) if d < 0)
    w = min(w_pos, w_neg)
    mu = n * (n + 1) / 4
    var = n * (n + 1) * (2 * n + 1) / 24 - tie_corr / 48
    if var <= 0:
        return w, 1.0
    z = (w - mu) / math.sqrt(var)
    p = math.erfc(abs(z) / math.sqrt(2))
    return w, p


def _bootstrap_ci(diffs, seed=20261211, resamples=10000):
    rng = random.Random(seed)
    n = len(diffs)
    medians = []
    srt = sorted(diffs)
    def med(xs):
        m = len(xs)
        return xs[m // 2] if m % 2 else (xs[m // 2 - 1] + xs[m // 2]) / 2
    for _ in range(resamples):
        sample = sorted(diffs[rng.randrange(n)] for _ in range(n))
        medians.append(med(sample))
    medians.sort()
    lo = medians[int(0.025 * resamples)]
    hi = medians[int(0.975 * resamples)]
    return med(srt), lo, hi


def cmd_paired(args):
    rows = []
    with open(args.csv, newline="", encoding="utf-8") as f:
        for row in csv.reader(f):
            if not row or row[0].strip().lower() in ("old", "before", "baseline"):
                continue
            try:
                rows.append((float(row[0]), float(row[1])))
            except (ValueError, IndexError):
                continue
    if len(rows) < 3:
        print(f"paired: 样本 {len(rows)} 对 <3，证据不足（预登记要求 ≥8 对，3-7 对只报描述统计）")
        return 2
    # diff>0 表示新版更好（按 better 方向归一）
    if args.better == "lower":
        diffs = [o - n for o, n in rows]
    else:
        diffs = [n - o for o, n in rows]
    wins = sum(1 for d in diffs if d > 0)
    losses = sum(1 for d in diffs if d < 0)
    ties = len(diffs) - wins - losses
    p_sign = _binom_two_sided(wins, wins + losses)
    w, p_wil = _wilcoxon(diffs)
    med, lo, hi = _bootstrap_ci(diffs)
    print(f"n={len(rows)} 胜{wins} 负{losses} 平{ties}")
    print(f"符号检验 p={p_sign:.4f}；Wilcoxon W={w:.1f} p={p_wil:.4f}")
    print(f"中位差（正=新版更好）={med:.4g}，bootstrap 95% CI [{lo:.4g}, {hi:.4g}]")
    strict = (lo > 0) and (p_sign < 0.05)
    worse = (hi < 0) and (p_sign < 0.05)
    if len(rows) < 8:
        print("判定：样本 <8 对，证据不足，不许判严格更好（预登记口径）")
        return 2
    if strict:
        print("判定：严格更好（CI 不含 0 且符号检验 p<0.05）")
        return 0
    if worse:
        print("判定：严格更差，回滚")
        return 1
    print("判定：证据不足/平局（CI 含 0 或 p≥0.05），按平局处置")
    return 2


# ---------- 变异抽检 ----------

_OP_SWAPS = [
    (ast.Lt, ast.LtE), (ast.LtE, ast.Lt), (ast.Gt, ast.GtE), (ast.GtE, ast.Gt),
    (ast.Eq, ast.NotEq), (ast.NotEq, ast.Eq), (ast.Add, ast.Sub), (ast.Sub, ast.Add),
    (ast.Mult, ast.Div), (ast.And, ast.Or), (ast.Or, ast.And),
]


class _Mutator(ast.NodeTransformer):
    def __init__(self, target_index):
        self.target = target_index
        self.count = 0
        self.done = False

    def _maybe(self, node, make):
        if self.done:
            return node
        if self.count == self.target:
            self.done = True
            return make(node)
        self.count += 1
        return node

    def visit_Compare(self, node):
        self.generic_visit(node)
        def make(n):
            for i, op in enumerate(n.ops):
                for a, b in _OP_SWAPS:
                    if isinstance(op, a):
                        n.ops[i] = b()
                        return n
            return n
        return self._maybe(node, make)

    def visit_BinOp(self, node):
        self.generic_visit(node)
        def make(n):
            for a, b in _OP_SWAPS:
                if isinstance(n.op, a):
                    n.op = b()
                    return n
            return n
        return self._maybe(node, make)

    def visit_BoolOp(self, node):
        self.generic_visit(node)
        def make(n):
            for a, b in _OP_SWAPS:
                if isinstance(n.op, a):
                    n.op = b()
                    return n
            return n
        return self._maybe(node, make)

    def visit_Constant(self, node):
        if isinstance(node.value, bool):
            return self._maybe(node, lambda n: ast.Constant(value=not n.value))
        return node

    def visit_Return(self, node):
        self.generic_visit(node)
        if node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None):
            return self._maybe(node, lambda n: ast.Return(value=ast.Constant(value=None)))
        return node


def _count_mutants(tree):
    m = _Mutator(target_index=10 ** 9)
    m.visit(ast.parse(ast.unparse(tree)))
    return m.count


def cmd_mutation(args):
    src = Path(args.file)
    tree = ast.parse(src.read_text(encoding="utf-8"))
    total = _count_mutants(tree)
    n = min(total, args.max)
    print(f"可变异点 {total} 个，抽检 {n} 个")
    # 基线：原文件测试须先绿
    def run_test(workdir):
        try:
            r = subprocess.run(args.test_cmd, shell=True, cwd=workdir,
                               capture_output=True, text=True, timeout=args.timeout)
            return r.returncode == 0
        except subprocess.TimeoutExpired:
            return False
    killed = survived = 0
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        shutil.copy(src, td / src.name)
        for extra in (args.include or []):
            ep = Path(extra)
            if ep.is_file():
                shutil.copy(ep, td / ep.name)
        if not run_test(td):
            print("基线测试不绿，变异抽检无效（先修测试）")
            return 2
        for idx in range(n):
            mut = _Mutator(target_index=idx)
            new_tree = mut.visit(ast.parse(src.read_text(encoding="utf-8")))
            ast.fix_missing_locations(new_tree)
            (td / src.name).write_text(ast.unparse(new_tree), encoding="utf-8")
            ok = run_test(td)
            if ok:
                survived += 1
                print(f"  mutant#{idx}: 存活（测试没抓到）")
            else:
                killed += 1
                print(f"  mutant#{idx}: 被杀")
    score = killed / n if n else 0
    print(f"变异分数 {killed}/{n} = {score:.2f}（门槛 {args.threshold}）")
    return 0 if score >= args.threshold else 1


# ---------- v3 新增门（2026-12-11，借机制自研重写，stdlib only）----------
# diff-test/patch-check：差分测试（新旧同输入比输出）+ 蜕变关系-lite
# gen：属性用例生成器（借 Hypothesis 生成+边界池思想，自研不装件）
# minimize：失败最小化（借 ddmin 思想：分块删除+数值收缩）
# risk：变更风险评分（借 Google 变更风险思想：diff 特征→风险分→审查强度）
# flake：抖动治理（借大厂 flaky 识别实践：重跑方差，抖动证据拒绝入判定）
# semdiff：语义差分（借 AST 变更分类思想：重构/行为变更/接口变更）
# fuzz：接口模糊（结构化随机+变异，崩溃即报）
# judge-cal：盲评校准（Cohen's kappa 一致性，低一致性证据降级）
# sprt：序贯概率比检验（观测窗放量/回滚决策自动化）

import importlib.util
import signal
import time as _time


def _load_module(path: Path, tag: str):
    spec = importlib.util.spec_from_file_location(f"_mg_{tag}_{abs(hash(str(path)))%99999}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Worker:
    """子进程隔离执行器：逐例 JSON 应答，超时杀重启（信号打不断 C 层长循环，进程级超时才硬）。"""

    _RUNNER = r"""
import sys, json, importlib.util, importlib.machinery
def load(p, t):
    loader = importlib.machinery.SourceFileLoader(t, p)
    s = importlib.util.spec_from_loader(t, loader)
    m = importlib.util.module_from_spec(s); loader.exec_module(m); return m
mods = {}
for line in sys.stdin:
    req = json.loads(line)
    try:
        key = req["path"]
        if key not in mods:
            mods[key] = load(key, "w" + str(abs(hash(key)) % 99999))
        fn = getattr(mods[key], req["func"])
        r = fn(*req["args"])
        out = {"st": "ok", "v": repr(r)}
    except Exception as e:
        out = {"st": "exc", "v": type(e).__name__}
    sys.stdout.write(json.dumps(out) + "\n"); sys.stdout.flush()
"""

    def __init__(self, timeout=1.0):
        self.timeout = timeout
        self.proc = None
        self._spawn()

    def _spawn(self):
        self.proc = subprocess.Popen([sys.executable, "-u", "-c", self._RUNNER],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def call(self, path, func, args):
        import select as _sel
        req = json.dumps({"path": str(path), "func": func, "args": args})
        try:
            self.proc.stdin.write(req + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            self._spawn()
            return self.call(path, func, args)
        r, _, _ = _sel.select([self.proc.stdout], [], [], self.timeout)
        if not r:
            self.proc.kill()
            self.proc.wait()
            self._spawn()
            return ("exc", "Timeout")
        line = self.proc.stdout.readline()
        if not line:
            self._spawn()
            return ("exc", "WorkerDied")
        d = json.loads(line)
        return (d["st"], d["v"])

    def close(self):
        try:
            self.proc.kill()
        except Exception:
            pass


def _call(fn, args, timeout=0.5):
    """进程内调用（仅供 minimize 谓词等已确认安全的路径）；差分/模糊走 _Worker。"""
    def _h(signum, frame):
        raise _CallTimeout()
    old_h = signal.signal(signal.SIGALRM, _h)
    signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        r = fn(*args)
        return ("ok", repr(r))
    except _CallTimeout:
        return ("exc", "Timeout")
    except Exception as e:  # noqa: BLE001
        return ("exc", type(e).__name__)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_h)


class _CallTimeout(Exception):
    pass


# ----- 用例生成（边界池 + 随机，借 Hypothesis 思想）-----

_INT_POOL = [0, 1, -1, 2, -2, 3, 10, 100, -100, 2**31 - 1, -2**31, 999999937]
_STR_POOL = ["", "a", "0", " ", "hello", "中文", "a\u2028b", "x" * 300, "\n\t", "🚀", "None", "-1", "1e9"]
_LIST_POOL = [[], [0], [1], [1, 2], [3, 1, 2], [-1, 0, 1], [5] * 20, list(range(50))]


def _gen_value(rng, tname):
    if tname == "int":
        return rng.choice(_INT_POOL) if rng.random() < 0.7 else rng.randint(-10**6, 10**6)
    if tname == "str":
        return rng.choice(_STR_POOL) if rng.random() < 0.7 else "".join(rng.choice("ab01 \u2028") for _ in range(rng.randint(0, 12)))
    if tname == "list":
        return list(rng.choice(_LIST_POOL)) if rng.random() < 0.7 else [rng.randint(-5, 20) for _ in range(rng.randint(0, 8))]
    if tname == "float":
        return rng.choice([0.0, 1.5, -0.0, 1e308, 1e-308, float("inf")]) if rng.random() < 0.7 else rng.uniform(-100, 100)
    if tname == "bool":
        return rng.choice([True, False])
    return rng.choice([0, "", None, [], 1])


def _const_pool(path):
    """从 AST 提取整数常量，生成 c-1/c/c+1 边界池（边界值分析）。"""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    vals = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            for d in (-1, 0, 1):
                vals.add(node.value + d)
    return sorted(vals)


def _gen_cases(types, n, seed, consts_from=""):
    rng = random.Random(seed)
    cases = []
    # 先边界池笛卡尔（截断），再随机补齐——边界优先是 Hypothesis 生成面的核心
    int_pool = list(_INT_POOL)
    if consts_from:
        for c in _const_pool(consts_from):
            if c not in int_pool:
                int_pool.insert(0, c)
    pools = {"int": int_pool, "str": _STR_POOL, "list": _LIST_POOL,
             "float": [0.0, 1.5, -1.5, 1e308], "bool": [True, False]}
    if types:
        base = [pools.get(types[0], [0])[:14]]
        for t in types[1:]:
            base.append(pools.get(t, [0])[:4])
        import itertools as _it
        for combo in _it.product(*base):
            cases.append([list(c) if isinstance(c, list) else c for c in combo])
            if len(cases) >= n:
                break
    while len(cases) < n:
        cases.append([_gen_value(rng, t) for t in types] if types else [_gen_value(rng, "int")])
    return cases[:n]


def cmd_gen(args):
    types = [t.strip() for t in args.types.split(",") if t.strip()]
    cases = _gen_cases(types, args.n, args.seed, consts_from=args.consts_from)
    out = json.dumps(cases, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
        print(f"gen: {len(cases)} 例已写 {args.out}（types={types} seed={args.seed}）")
    else:
        print(out)
    return 0


# ----- 差分测试 / 补丁验证 -----

def _read_cases(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = []
    for c in data:
        if isinstance(c, dict):
            cases.append(c)
        else:
            cases.append({"args": c})
    return cases


def _run_diff(before_path, after_path, func, cases, dual_func=None):
    """返回 (不一致列表, 一致数)。dual_func 非空时比 after 的 func vs dual_func（双通道）。"""
    w = _Worker(timeout=1.0)
    mism = []
    ran = 0
    try:
        for i, c in enumerate(cases):
            a = c["args"]
            ra = w.call(after_path, func, a)
            rb = w.call(after_path, dual_func, a) if dual_func else w.call(before_path, func, a)
            ran += 1
            if ra != rb:
                mism.append({"idx": i, "args": a, "before": rb, "after": ra})
                if len(mism) >= 5:  # 早停：5 个不一致已足够判拦截
                    break
    finally:
        w.close()
    return mism, ran - len(mism)


_META_TRANSFORMS = {
    "double_first": lambda a: [a[0] * 2] + list(a[1:]),
    "negate_first": lambda a: [-a[0]] + list(a[1:]),
    "reverse_first": lambda a: [a[0][::-1]] + list(a[1:]),
    "append_zero": lambda a: [list(a[0]) + [0]] + list(a[1:]),
}


def _run_meta(after_path, func, cases):
    """蜕变关系检查：case 带 meta.transform + meta.expect(equal/greater/less/ne)。"""
    w = _Worker(timeout=1.0)
    bad = []
    checked = 0
    try:
        for i, c in enumerate(cases):
            meta = c.get("meta")
            if not meta:
                continue
            tr = _META_TRANSFORMS.get(meta.get("transform", ""))
            if tr is None:
                continue
            checked += 1
            r1 = w.call(after_path, func, c["args"])
            r2 = w.call(after_path, func, tr(c["args"]))
            exp = meta.get("expect", "equal")
            ok = False
            if r1[0] == "ok" and r2[0] == "ok":
                try:
                    v1, v2 = eval(r1[1]), eval(r2[1])  # noqa: S307 - 自产 repr 回读
                    ok = {"equal": v1 == v2, "ne": v1 != v2, "greater": v2 > v1, "less": v2 < v1}.get(exp, False)
                except Exception:
                    ok = r1 == r2 if exp == "equal" else r1 != r2
            else:
                ok = (r1 == r2) if exp == "equal" else (r1 != r2)
            if not ok:
                bad.append({"idx": i, "args": c["args"], "transform": meta["transform"], "expect": exp, "r1": r1, "r2": r2})
    finally:
        w.close()
    return bad, checked


def cmd_diff_test(args):
    if args.cases:
        cases = _read_cases(args.cases)
    else:
        types = [t.strip() for t in args.types.split(",") if t.strip()]
        cases = [{"args": c} for c in _gen_cases(types, args.gen, args.seed, consts_from=args.after)]
    mism, agree = _run_diff(args.before, args.after, args.func, cases, dual_func=args.dual or None)
    meta_bad, meta_n = _run_meta(args.after, args.func, cases)
    total_bad = len(mism) + len(meta_bad)
    print(f"diff-test: {len(cases)} 例，一致 {agree}，不一致 {len(mism)}；蜕变检查 {meta_n} 例，违反 {len(meta_bad)}")
    for m in mism[:10]:
        print(f"  不一致 #{m['idx']} args={m['args']!r} before={m['before']} after={m['after']}")
    for m in meta_bad[:5]:
        print(f"  蜕变违反 #{m['idx']} args={m['args']!r} {m['transform']} 期望 {m['expect']} r1={m['r1']} r2={m['r2']}")
    if total_bad:
        print("判定：拦截（新旧行为不一致/蜕变关系违反——语义假补丁嫌疑）")
        return 1
    print("判定：通过（差分一致）")
    return 0


def cmd_patch_check(args):
    """补丁验证：given 用例须在 after 上与 before 一致；留出生成集 after 须与 before 一致。
    过 given 败留出 = 过拟合补丁。"""
    given = _read_cases(args.given)
    g_mism, _ = _run_diff(args.before, args.after, args.func, given)
    types = [t.strip() for t in args.types.split(",") if t.strip()]
    held = [{"args": c} for c in _gen_cases(types, args.gen, args.seed, consts_from=args.after)]
    h_mism, _ = _run_diff(args.before, args.after, args.func, held)
    print(f"patch-check: given {len(given)} 例不一致 {len(g_mism)}；留出 {len(held)} 例不一致 {len(h_mism)}")
    if not g_mism and h_mism:
        for m in h_mism[:5]:
            print(f"  留出不一致 #{m['idx']} args={m['args']!r} before={m['before']} after={m['after']}")
        print("判定：拦截（过拟合补丁：过给定测试、败留出集）")
        return 1
    if g_mism:
        print("判定：拦截（连给定用例都与旧行为不一致，补丁改坏了既有行为）")
        return 1
    print("判定：通过（given+留出双一致）")
    return 0


# ----- 失败最小化（ddmin-lite）-----

def _shrink_value(v, pred):
    """对单个值做收缩：list/str 分块删除，int 向 0 二分。pred(v)->bool 失败仍成立。"""
    if isinstance(v, list):
        changed = True
        while changed and len(v) > 0:
            changed = False
            n = len(v)
            size = max(1, n // 2)
            while size >= 1:
                i = 0
                progressed = False
                while i < len(v):
                    cand = v[:i] + v[i + size:]
                    if pred(cand):
                        v = cand
                        progressed = True
                        changed = True
                    else:
                        i += size
                if not progressed:
                    size //= 2
                else:
                    size = max(1, len(v) // 2) if len(v) > 1 else 1
                    if size == 1 and not progressed:
                        break
                    if len(v) <= 1:
                        break
            break
        # 元素级收缩
        for i in range(len(v)):
            v[i] = _shrink_value(v[i], lambda x, i=i: pred(v[:i] + [x] + v[i + 1:]))
        return v
    if isinstance(v, str):
        if pred(""):
            return ""
        # 分块删除
        s = v
        size = max(1, len(s) // 2)
        while size >= 1 and len(s) > 1:
            i = 0
            progressed = False
            while i < len(s):
                cand = s[:i] + s[i + size:]
                if cand and pred(cand):
                    s = cand
                    progressed = True
                else:
                    i += size
            if not progressed:
                size //= 2
        return s
    if isinstance(v, int) and not isinstance(v, bool):
        if pred(0):
            return 0
        lo, hi = 0, v  # hi 失败，lo 不失败，向 lo 收缩
        while abs(hi - lo) > 1:
            mid = (lo + hi) // 2
            if pred(mid):
                hi = mid
            else:
                lo = mid
        return hi
    return v


def cmd_minimize(args):
    mod = _load_module(Path(args.file), "min")
    fn = getattr(mod, args.func)
    before_mod = _load_module(Path(args.before), "minb") if args.before else None
    fb = getattr(before_mod, args.func) if before_mod else None
    case = json.loads(args.case)
    calls = [0]

    def pred(arglist):
        calls[0] += 1
        if args.predicate == "crash":
            return _call(fn, arglist)[0] == "exc"
        if args.predicate == "diff":
            return _call(fn, arglist) != _call(fb, arglist)
        return False

    if not pred(case):
        print("minimize: 原始用例不触发失败，无可最小化")
        return 2
    cur = list(case)
    for i in range(len(cur)):
        cur[i] = _shrink_value(cur[i], lambda x, i=i: pred(cur[:i] + [x] + cur[i + 1:]))
    print(f"minimize: 原始 {case!r} → 最小 {cur!r}（谓词调用 {calls[0]} 次，谓词={args.predicate}）")
    print("判定：通过（已给出最小复现）")
    return 0


# ----- 变更风险评分 -----

def _func_bodies(path: Path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return {}
    out = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[node.name] = node
    return out


def _norm_dump(node, rename_locals=False):
    """AST 归一化转储：去掉位置信息；rename_locals 时把局部名按出现序映射为 v0,v1..."""
    if not rename_locals:
        return ast.dump(node, include_attributes=False)
    mapping = {}

    class Ren(ast.NodeTransformer):
        def visit_Name(self, n):
            if isinstance(n.ctx, ast.Store) or n.id in mapping:
                if n.id not in mapping:
                    mapping[n.id] = f"v{len(mapping)}"
                n.id = mapping[n.id]
            return n

        def visit_arg(self, n):
            if n.arg not in mapping:
                mapping[n.arg] = f"v{len(mapping)}"
            n.arg = mapping[n.arg]
            return n

    import copy as _copy
    return ast.dump(Ren().visit(_copy.deepcopy(node)), include_attributes=False)


def _classify_change(old_node, new_node):
    if old_node is None:
        return "新增"
    if new_node is None:
        return "删除"
    if _norm_dump(old_node) == _norm_dump(new_node):
        return "未变"
    # 签名变化？
    def sig(n):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return ast.dump(n.args, include_attributes=False)
        return ""
    if sig(old_node) != sig(new_node):
        return "接口变更"
    if _norm_dump(old_node, rename_locals=True) == _norm_dump(new_node, rename_locals=True):
        return "纯重构"
    return "行为变更"


def cmd_semdiff(args):
    old_b = _func_bodies(Path(args.before))
    new_b = _func_bodies(Path(args.after))
    names = sorted(set(old_b) | set(new_b))
    counts = {}
    behavior = []
    for n in names:
        c = _classify_change(old_b.get(n), new_b.get(n))
        counts[c] = counts.get(c, 0) + 1
        print(f"  {n}: {c}")
        if c == "行为变更":
            behavior.append(n)
    print(f"semdiff: {counts}")
    if behavior:
        print(f"判定：警告（{len(behavior)} 个函数行为变更 {behavior}——须附 diff-test 证据才许 keep）")
        return 2 if not args.strict else 1
    print("判定：通过（无行为变更，或仅重构/增删）")
    return 0


def cmd_risk(args):
    before, after = Path(args.before), Path(args.after)
    if before.is_dir() and after.is_dir():
        bf = {p.relative_to(before): p for p in before.rglob("*.py")}
        af = {p.relative_to(after): p for p in after.rglob("*.py")}
    else:  # 单文件对：异名也按同一逻辑文件配对（如 x.py.bak -> x.py）
        bf = {Path("mod.py"): before}
        af = {Path("mod.py"): after}
    files = sorted(set(bf) | set(af))
    lines_add = lines_del = 0
    cls_counts = {}
    test_files = 0
    for rel in files:
        old_t = bf[rel].read_text(encoding="utf-8", errors="replace").splitlines() if rel in bf else []
        new_t = af[rel].read_text(encoding="utf-8", errors="replace").splitlines() if rel in af else []
        import difflib as _dl
        sm = _dl.SequenceMatcher(None, old_t, new_t)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in ("replace", "insert"):
                lines_add += j2 - j1
            if tag in ("replace", "delete"):
                lines_del += i2 - i1
        if "test" in rel.name:
            test_files += 1
        if rel in bf and rel in af:
            ob, nb = _func_bodies(bf[rel]), _func_bodies(af[rel])
            for n in set(ob) | set(nb):
                c = _classify_change(ob.get(n), nb.get(n))
                cls_counts[c] = cls_counts.get(c, 0) + 1
    churn = lines_add + lines_del
    behavior = cls_counts.get("行为变更", 0)
    iface = cls_counts.get("接口变更", 0) + cls_counts.get("删除", 0)
    # 透明权重（借 Google 变更风险特征思想：规模/行为面/接口面/测试面）
    score = 0.0
    score += min(30, churn / 10)          # 变更规模
    score += min(30, behavior * 8)        # 行为变更面
    score += min(25, iface * 10)          # 接口/删除面
    score += min(15, len(files) * 2)      # 文件面
    if test_files == 0 and behavior > 0:
        score += 10                        # 有行为变更却无测试文件跟随
        score = max(score, 30)             # 地板：小 diff 行为变更正是最危险形态，至少中风险
    score = round(min(100, score), 1)
    tier = "高" if score >= 60 else ("中" if score >= 30 else "低")
    gates = {"低": "v2 五门 + diff-test 抽检", "中": "v2 五门 + diff-test 全量 + flake 筛证据",
             "高": "v2 五门 + diff-test + patch-check + fuzz + 对抗复核（doubt-driven）"}[tier]
    print(f"risk: 文件 {len(files)}，churn {churn} 行（+{lines_add}/-{lines_del}），分类 {cls_counts}，测试文件 {test_files}")
    print(f"risk: 风险分 {score}/100 → {tier}风险；建议审查强度：{gates}")
    return 1 if tier == "高" and args.strict else (2 if tier == "中" else 0)


# ----- 抖动治理 -----

def cmd_flake(args):
    codes = []
    t0 = _time.time()
    for i in range(args.runs):
        r = subprocess.run(args.cmd, shell=True, capture_output=True, text=True, timeout=args.timeout)
        codes.append(r.returncode)
        print(f"  run {i+1}: exit={r.returncode}")
    uniq = set(codes)
    passes = sum(1 for c in codes if c == 0)
    print(f"flake: {args.runs} 次重跑，通过 {passes}，exit 集合 {sorted(uniq)}，耗时 {_time.time()-t0:.1f}s")
    if len(uniq) > 1:
        print(f"判定：拦截（抖动测试：通过率 {passes}/{args.runs}——该证据拒绝进入判定，先治抖动或隔离）")
        return 1
    if passes == args.runs:
        print("判定：通过（稳定通过）")
        return 0
    print("判定：拦截（稳定失败——真回归，不是抖动）")
    return 1


# ----- 接口模糊 -----

class _Timeout(Exception):
    pass


def _alarm_handler(signum, frame):
    raise _Timeout()


def cmd_fuzz(args):
    types = [t.strip() for t in args.types.split(",") if t.strip()]
    allow = set(x.strip() for x in args.allow_exc.split(",") if x.strip())
    if args.cases:
        cases = [c["args"] for c in _read_cases(args.cases)]
    else:
        cases = _gen_cases(types, args.budget, args.seed, consts_from=args.file)
    rng = random.Random(args.seed + 1)
    extra = []
    for c in cases[: args.budget // 3]:
        cc = list(c)
        for j, v in enumerate(cc):
            if isinstance(v, str) and v:
                cc[j] = rng.choice([v[: len(v) // 2], v * 3, "\u2028" + v, v + "\x00\x01"])
            elif isinstance(v, list) and v:
                cc[j] = v * 5
            elif isinstance(v, int):
                cc[j] = v * 10**9
        extra.append(cc)
    cases = cases + extra
    bad = []
    w = _Worker(timeout=args.per_case_timeout)
    try:
        for i, c in enumerate(cases):
            st, v = w.call(args.file, args.func, c)
            if st == "exc" and v not in allow:
                bad.append((i, c, v))
                if len(bad) >= 20:
                    break
    finally:
        w.close()
    print(f"fuzz: {len(cases)} 例（预算 {args.budget}+变异 {len(extra)}），异常 {len(bad)}")
    for i, c, why in bad[:8]:
        print(f"  #{i} args={c!r} → {why}")
    if bad:
        print("判定：拦截（接口边界崩溃/超时——用 minimize 缩到最小复现后修）")
        return 1
    print("判定：通过（输入空间预算内无崩溃）")
    return 0


# ----- 盲评校准 -----

def cmd_judge_cal(args):
    rows = list(csv.DictReader(Path(args.csv).open(encoding="utf-8")))
    a = [r["judge_a"].strip() for r in rows]
    b = [r["judge_b"].strip() for r in rows]
    n = len(rows)
    if n == 0:
        print("judge-cal: 无数据")
        return 2
    po = sum(1 for x, y in zip(a, b) if x == y) / n
    labels = sorted(set(a) | set(b))
    pe = 0.0
    for lab in labels:
        pe += (a.count(lab) / n) * (b.count(lab) / n)
    kappa = (po - pe) / (1 - pe) if pe < 1 else 1.0
    msg = f"judge-cal: n={n}，原始一致率 {po:.3f}，Cohen's kappa={kappa:.3f}"
    if "gold" in rows[0]:
        g = [r["gold"].strip() for r in rows]
        acc_a = sum(1 for x, y in zip(a, g) if x == y) / n
        acc_b = sum(1 for x, y in zip(b, g) if x == y) / n
        msg += f"；校准集准确率 A={acc_a:.3f} B={acc_b:.3f}"
    print(msg)
    if kappa >= args.kappa_pass:
        print("判定：通过（盲评一致性达标，证据可用）")
        return 0
    if kappa >= 0.4:
        print("判定：警告（一致性中等——盲评证据降级，须加确定性断言或第三裁判）")
        return 2
    print("判定：拦截（一致性过低——盲评证据不可用，先校准裁判/改判定标准）")
    return 1


# ----- 序贯概率比检验（观测窗决策）-----

def cmd_sprt(args):
    rows = list(csv.DictReader(Path(args.csv).open(encoding="utf-8")))
    col = args.col
    fails = 0
    llr = 0.0
    upper = math.log((1 - args.beta) / args.alpha)
    lower = math.log(args.beta / (1 - args.alpha))
    decision = "继续观测"
    stop_at = None
    for i, r in enumerate(rows, 1):
        v = r[col].strip().lower()
        is_fail = v in ("fail", "0", "false", "no")
        if is_fail:
            fails += 1
            llr += math.log(args.p1 / args.p0)
        else:
            llr += math.log((1 - args.p1) / (1 - args.p0))
        if llr >= upper:
            decision, stop_at = "回滚（坏假设成立）", i
            break
        if llr <= lower:
            decision, stop_at = "放量（好假设成立）", i
            break
    print(f"sprt: 观测 {stop_at or len(rows)} 轮，失败 {fails}，LLR={llr:.3f}，界 [{lower:.3f}, {upper:.3f}]（p0={args.p0} p1={args.p1} α={args.alpha} β={args.beta}）")
    print(f"判定：{decision}" + (f"（第 {stop_at} 轮触发）" if stop_at else "（未触界）"))
    if decision.startswith("回滚"):
        return 1
    if decision.startswith("放量"):
        return 0
    return 2


def main():
    ap = argparse.ArgumentParser(description="合并升级法 v2 机器门")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("symbols"); p.add_argument("before"); p.add_argument("after")
    p.add_argument("--allow-removed", default=""); p.set_defaults(fn=cmd_symbols)
    p = sub.add_parser("contract"); p.add_argument("before"); p.add_argument("after")
    p.add_argument("--callers", default=""); p.set_defaults(fn=cmd_contract)
    p = sub.add_parser("impact"); p.add_argument("repo"); p.add_argument("changed", nargs="+")
    p.set_defaults(fn=cmd_impact)
    p = sub.add_parser("paired"); p.add_argument("csv"); p.add_argument("--better", choices=["lower", "higher"], default="lower")
    p.set_defaults(fn=cmd_paired)
    p = sub.add_parser("mutation-spot"); p.add_argument("file"); p.add_argument("--test-cmd", required=True)
    p.add_argument("--max", type=int, default=12); p.add_argument("--timeout", type=int, default=30)
    p.add_argument("--include", nargs="*", default=[], help="一并拷入演练目录的文件（如测试文件）")
    p.add_argument("--threshold", type=float, default=0.7); p.set_defaults(fn=cmd_mutation)

    p = sub.add_parser("diff-test"); p.add_argument("before", nargs="?", default=""); p.add_argument("after")
    p.add_argument("--func", required=True); p.add_argument("--cases", default=""); p.add_argument("--dual", default="")
    p.add_argument("--types", default="int"); p.add_argument("--gen", type=int, default=60); p.add_argument("--seed", type=int, default=20261211)
    p.set_defaults(fn=cmd_diff_test)
    p = sub.add_parser("patch-check"); p.add_argument("before"); p.add_argument("after")
    p.add_argument("--func", required=True); p.add_argument("--given", required=True)
    p.add_argument("--types", default="int"); p.add_argument("--gen", type=int, default=80); p.add_argument("--seed", type=int, default=20261211)
    p.set_defaults(fn=cmd_patch_check)
    p = sub.add_parser("gen"); p.add_argument("--types", default="int"); p.add_argument("--n", type=int, default=60)
    p.add_argument("--seed", type=int, default=20261211); p.add_argument("--out", default=""); p.add_argument("--consts-from", default=""); p.set_defaults(fn=cmd_gen)
    p = sub.add_parser("minimize"); p.add_argument("file"); p.add_argument("--func", required=True); p.add_argument("--case", required=True)
    p.add_argument("--predicate", choices=["crash", "diff"], default="crash"); p.add_argument("--before", default=""); p.set_defaults(fn=cmd_minimize)
    p = sub.add_parser("semdiff"); p.add_argument("before"); p.add_argument("after"); p.add_argument("--strict", action="store_true"); p.set_defaults(fn=cmd_semdiff)
    p = sub.add_parser("risk"); p.add_argument("before"); p.add_argument("after"); p.add_argument("--strict", action="store_true"); p.set_defaults(fn=cmd_risk)
    p = sub.add_parser("flake"); p.add_argument("--cmd", required=True); p.add_argument("--runs", type=int, default=5); p.add_argument("--timeout", type=int, default=60); p.set_defaults(fn=cmd_flake)
    p = sub.add_parser("fuzz"); p.add_argument("file"); p.add_argument("--func", required=True)
    p.add_argument("--types", default="int"); p.add_argument("--budget", type=int, default=200); p.add_argument("--seed", type=int, default=20261211)
    p.add_argument("--allow-exc", default=""); p.add_argument("--per-case-timeout", type=float, default=2.0); p.add_argument("--cases", default=""); p.set_defaults(fn=cmd_fuzz)
    p = sub.add_parser("judge-cal"); p.add_argument("csv"); p.add_argument("--kappa-pass", type=float, default=0.6); p.set_defaults(fn=cmd_judge_cal)
    p = sub.add_parser("sprt"); p.add_argument("csv"); p.add_argument("--col", default="outcome")
    p.add_argument("--p0", type=float, default=0.05); p.add_argument("--p1", type=float, default=0.3)
    p.add_argument("--alpha", type=float, default=0.05); p.add_argument("--beta", type=float, default=0.1); p.set_defaults(fn=cmd_sprt)
    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
