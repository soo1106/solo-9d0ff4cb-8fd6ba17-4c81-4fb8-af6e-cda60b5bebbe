#!/usr/bin/env python3
"""端到端测试：直接驱动 Experiment 引擎，并用 Flask test client 验证 HTTP 层。

覆盖：
  T1 初始化打两份原始 ZIP；输入非法被拒绝
  T2 试跑候选按子集大小升序、同一配置只跑一次、追加试跑沿用历史
  T3 组合改动场景：任何单变量/部分组合都失败，仅三变量组合成功并"已证最少"
  T4 单差异变量场景：1 个变量即成功并立即"已证最少"
  T5 原始包已一致：零改动，直接已证最少
  T6 match=True 的试跑 ZIP 与基准 ZIP 在磁盘上确实逐字节相同
  T7 HTTP 层：initialize / run / state / 下载 ZIP / 下载失败 404
  T8 写盘故障：失败组合留待下次追加补跑、补跑与首跑共用次数、已比对组合不重跑
  T9 补跑跑出改动更少的成功组合时，结论切换到该组合并重新判定已证最少
  T10 HTTP 层续跑：写盘故障经 API 复现，排除故障后追加补跑成功
"""
import itertools
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from packager import zip_packager  # noqa: E402
from web import app as app_module  # noqa: E402
from web.app import app  # noqa: E402
from web.experiment import Experiment, VAR_NAMES  # noqa: E402

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "packager", "sample-src")

BASE = {
    "PACK_COMPRESS": "1", "PACK_COMPRESS_LEVEL": "6", "PACK_TIMESTAMP": "1700000000",
    "PACK_SORT": "name", "PACK_OWNER": "1000:1000", "PACK_LOG_LEVEL": "INFO",
}
passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise AssertionError(msg)
    passed += 1
    print(f"  ✓ {msg}")


def new_experiment():
    work = tempfile.mkdtemp(prefix="e2e-")
    return Experiment(src_dir=SRC, work_dir=work), work


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


# ---------------------------------------------------------------- T1 初始化与非法输入
print("T1 初始化 / 非法输入")
exp, work = new_experiment()
try:
    st = exp.initialize(BASE, dict(BASE, PACK_COMPRESS="0"), budget=0)
    check(st["initialized"] and st["budget_used"] == 0, "初始化成功，试跑数为 0")
    check(st["baseline"]["ok"] and st["repro"]["ok"], "两份原始 ZIP 均打包成功")
    check(st["baseline"]["sha256"] != st["repro"]["sha256"], "原始 ZIP 字节不同")
    check(len(st["runs"]) == 2, "只有两次原始打包记录")

    try:
        bad = dict(BASE, PACK_COMPRESS_LEVEL="99")
        exp.initialize(bad, dict(BASE), budget=0)
        check(False, "非法级别应被拒绝")
    except ValueError:
        check(True, "非法变量值被拒绝")
    try:
        exp.initialize({k: BASE[k] for k in VAR_NAMES[:-1]}, BASE, budget=0)
        check(False, "缺填变量应被拒绝")
    except ValueError:
        check(True, "未填齐六个变量被拒绝")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T2 升序枚举/去重/追加
print("T2 候选升序枚举、去重、追加沿用历史")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_COMPRESS="0", PACK_COMPRESS_LEVEL="9",
                 PACK_SORT="reverse", PACK_OWNER="33:33")
    st = exp.initialize(BASE, repro, budget=0)
    diff = st["diff_vars"]
    check(len(diff) == 4, f"差异变量为 4 个: {diff}")
    expected_total = sum(1 for r in range(1, 5)
                         for _ in itertools.combinations(diff, r))
    check(st["candidates_total"] == expected_total == 15, "候选总数 = 2^4-1 = 15")

    st = exp.add_and_run(3)
    check(st["budget_used"] == 3 and len([r for r in st["runs"] if r["kind"] == "trial"]) == 3,
          "首轮跑 3 次")
    first_subsets = [tuple(r["subset"]) for r in st["runs"] if r["kind"] == "trial"]
    check(all(len(s) == 1 for s in first_subsets), "前三个候选都是单变量子集")
    check(first_subsets == list(itertools.combinations(diff, 1))[:3],
          "单变量顺序与组合枚举一致（取预算内前 3 个）")
    st = exp.add_and_run(2)
    check(st["budget_used"] == 5, "追加 2 次后累计 5 次")
    trials = [tuple(r["subset"]) for r in st["runs"] if r["kind"] == "trial"]
    check(len(trials) == len(set(trials)), "同一配置没有重复执行")
    check(all(len(s) >= 1 for s in trials[3:]), "追加轮从上次断点继续")

    # 一次性把剩余候选跑完
    st = exp.add_and_run(100)
    check(st["candidates_pending"] == 0, "候选全部耗尽")
    trials = [tuple(r["subset"]) for r in st["runs"] if r["kind"] == "trial"]
    check(len(trials) == 15 and len(set(trials)) == 15, "共 15 次试跑且全部唯一")
    sizes = [len(s) for s in trials]
    check(sizes == sorted(sizes), "试跑顺序严格按子集大小升序")
    check(st["success"] is not None and st["proven_minimal"] is True,
          "全部跑完后得到成功配置且标记已证最少")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T3 组合改动（仅三变量组合成功）
print("T3 组合改动：单改/双改全失败，三变量组合才成功")
exp, work = new_experiment()
try:
    # COMPRESS、TIMESTAMP、LOG_LEVEL 相同；LEVEL/SORT/OWNER 三项不同
    repro = dict(BASE, PACK_COMPRESS_LEVEL="9", PACK_SORT="reverse", PACK_OWNER="33:33")
    st = exp.initialize(BASE, repro, budget=0)
    check(st["diff_vars"] == ["PACK_COMPRESS_LEVEL", "PACK_SORT", "PACK_OWNER"],
          "差异变量恰为 3 个")
    st = exp.add_and_run(6)  # 3 个单变量 + 3 个双变量
    check(st["success"] is None, "全部更小改法（共 6 个）都失败")
    check(st["proven_minimal"] is False, "尚未成功，不能标已证最少")
    check(st["budget_used"] == 6 and st["candidates_pending"] == 1, "只剩三变量全集候选")
    st = exp.add_and_run(1)
    check(st["success"] is not None, "三变量组合试跑成功")
    check(st["success"]["subset"] == ["PACK_COMPRESS_LEVEL", "PACK_SORT", "PACK_OWNER"],
          "成功配置就是三个差异变量的组合")
    check(st["proven_minimal"] is True, "所有更小改法均失败 → 已证最少")
    # 逐字节核对磁盘文件
    base_bytes = read(st["baseline"] and exp.baseline_run.zip_path)
    suc_bytes = read(exp.success_run.zip_path)
    check(base_bytes == suc_bytes, "成功试跑 ZIP 与基准 ZIP 逐字节相同")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T4 单差异变量
print("T4 仅一个变量不同：一次试跑即成功并已证最少")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_SORT="reverse")
    st = exp.initialize(BASE, repro, budget=1)
    check(st["candidates_total"] == 1 and st["budget_used"] == 1, "唯一候选被跑完")
    check(st["success"] is not None and st["success"]["subset"] == ["PACK_SORT"],
          "单变量改法成功")
    check(st["proven_minimal"] is True, "不存在更小的非空改法 → 立即已证最少")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T5 原始包已一致
print("T5 原始 ZIP 已一致：零改动即已证最少")
exp, work = new_experiment()
try:
    st = exp.initialize(BASE, dict(BASE, PACK_LOG_LEVEL="DEBUG"), budget=5)
    check(st["baseline"]["sha256"] == st["repro"]["sha256"], "日志级别不同但 ZIP 字节相同")
    check(st["proven_minimal"] is True and st["budget_used"] == 0,
          "零改动已证最少，且不消耗试跑次数")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T6 所有 match 记录与磁盘一致
print("T6 试跑结论与磁盘字节严格一致")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_COMPRESS="0", PACK_TIMESTAMP="1672531200")
    st = exp.initialize(BASE, repro, budget=3)
    base_bytes = read(exp.baseline_run.zip_path)
    for run in exp.runs:
        if run.kind != "trial":
            continue
        disk_equal = read(run.zip_path) == base_bytes
        check(disk_equal == bool(run.match_baseline),
              f"{run.run_id} 结论 {run.match_baseline} 与磁盘比对一致")
        if not run.match_baseline:
            check(run.first_diff is not None, "不一致时给出首个差异偏移")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T7 HTTP 层
print("T7 HTTP API 与 ZIP 下载")
client = app.test_client()
try:
    r = client.post("/api/initialize", json={"baseline": BASE,
                    "repro": dict(BASE, PACK_SORT="reverse"), "budget": 1})
    check(r.status_code == 200 and r.json["proven_minimal"] is True, "POST initialize 成功")
    r = client.post("/api/initialize", json={"baseline": {}, "repro": {}, "budget": 1})
    check(r.status_code == 400, "缺填变量返回 400")
    r = client.post("/api/run", json={"extra_budget": 0})
    check(r.status_code == 200, "POST run 追加 0 次也正常")
    r = client.post("/api/run", json={"extra_budget": "abc"})
    check(r.status_code == 400, "非法追加次数返回 400")
    r = client.get("/api/state")
    check(r.status_code == 200 and r.json["initialized"], "GET state 返回当前状态")
    success_id = r.json["success"]["run_id"]
    r = client.get(f"/api/runs/{success_id}/zip")
    check(r.status_code == 200 and r.mimetype == "application/zip", "成功 ZIP 可下载")
    with open(app_module.experiment.work_dir + f"/{success_id}.zip", "rb") as fh:
        check(r.data == fh.read(), "下载内容与磁盘 ZIP 一致")
    r = client.get("/api/runs/nope/zip")
    check(r.status_code == 404, "未知 run id 返回 404")
    r = client.get("/")
    check(r.status_code == 200 and "最少环境变量" in r.get_data(as_text=True), "首页正常渲染")
finally:
    pass

# -------------------------------------------------- 写盘故障模拟工具（T8/T9/T10 共用）
_real_build_zip = zip_packager.build_zip
_fault = {"remaining": 0}  # 接下来多少次"试跑"打包写盘失败


def _flaky_build_zip(src, out, cfg, log):
    """模拟写盘故障：仅对试跑产物（trial-*.zip）按计数注入 OSError。"""
    if _fault["remaining"] > 0 and os.path.basename(out).startswith("trial"):
        _fault["remaining"] -= 1
        raise OSError(28, "No space left on device")
    return _real_build_zip(src, out, cfg, log)


zip_packager.build_zip = _flaky_build_zip

# ---------------------------------------------------------------- T8 写盘故障与补跑
print("T8 写盘故障：失败组合留待补跑、共用次数、已比对组合不重跑")
exp, work = new_experiment()
try:
    # PACK_SORT 影响字节、PACK_LOG_LEVEL 不影响字节：
    # {SORT} 与 {SORT,LOG_LEVEL} 会对齐成功，{LOG_LEVEL} 必然不一致
    repro = dict(BASE, PACK_SORT="reverse", PACK_LOG_LEVEL="DEBUG")
    st = exp.initialize(BASE, repro, budget=0)
    check(st["candidates_total"] == 3, "两个差异变量共 3 个候选")

    _fault["remaining"] = 1  # 首次试跑 {PACK_SORT} 写盘失败
    st = exp.add_and_run(2)
    trials = [r for r in st["runs"] if r["kind"] == "trial"]
    check([t["subset"] for t in trials] == [["PACK_SORT"], ["PACK_LOG_LEVEL"]],
          "写盘失败后本轮剩余次数照常试其他组合")
    check(trials[0]["ok"] is False and "打包失败" in trials[0]["error"],
          "首组试跑写盘失败并记录错误")
    check(trials[1]["ok"] is True and trials[1]["match_baseline"] is False,
          "第二组完成比对且不一致")
    check(st["budget_used"] == 2, "写盘失败的尝试也计入试跑次数")
    check(st["success"] is None, "尚无成功配置")
    check(st["candidates_pending"] == 2 and st["retry_pending"] == 1,
          "待比对 = 未跑 1 组 + 写盘失败待补跑 1 组")
    check(st["retry_subsets"] == [["PACK_SORT"]], "待补跑组合正是写盘失败的那组")

    _fault["remaining"] = 1  # 故障未排除：补跑仍失败，组合继续留待下次
    st = exp.add_and_run(1)
    check(st["budget_used"] == 3 and st["retry_pending"] == 1,
          "故障未排除时补跑仍失败并计次数，组合留待下次追加")
    trials = [r for r in st["runs"] if r["kind"] == "trial"]
    check(len([t for t in trials if t["subset"] == ["PACK_SORT"]]) == 2,
          "失败组合被补跑一次（仍失败）")

    # 故障排除后追加：补跑成功，且本轮不再重跑已完成比对的组合
    st = exp.add_and_run(2)
    check(st["success"] is not None and st["success"]["subset"] == ["PACK_SORT"],
          "排除故障后补跑成功，单变量组合即对齐")
    check(st["proven_minimal"] is True, "没有更小的非空改法 → 已证最少")
    check(st["budget_used"] == 4, "补跑与首跑共用次数：共 4 次打包尝试")
    check(st["retry_pending"] == 0, "无待补跑组合")
    trials = [r for r in st["runs"] if r["kind"] == "trial"]
    check(len([t for t in trials if t["subset"] == ["PACK_LOG_LEVEL"]]) == 1,
          "已完成比对的组合沿用原结果，没有重跑")
    check(len([t for t in trials if t["subset"] == ["PACK_SORT"]]) == 3,
          "失败组合的历次尝试都保留在明细中")
    check(read(exp.success_run.zip_path) == read(exp.baseline_run.zip_path),
          "补跑成功的 ZIP 与基准 ZIP 逐字节相同")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T9 成功组合切换
print("T9 补跑找到改动更少的成功组合：结论与展示 ZIP 随之切换")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_SORT="reverse", PACK_LOG_LEVEL="DEBUG")
    exp.initialize(BASE, repro, budget=0)
    _fault["remaining"] = 1  # {PACK_SORT} 写盘失败
    st = exp.add_and_run(3)
    check(st["success"] is not None and
          st["success"]["subset"] == ["PACK_SORT", "PACK_LOG_LEVEL"],
          "双变量组合先成功")
    check(st["proven_minimal"] is False,
          "更小的 {PACK_SORT} 写盘失败未比对 → 不能标已证最少")
    check(st["retry_pending"] == 1, "仍有一组待补跑")

    st = exp.add_and_run(1)  # 故障已排除
    check(st["success"]["subset"] == ["PACK_SORT"],
          "补跑跑出单变量成功组合，结论切换到该组合")
    check(st["proven_minimal"] is True, "切换后立即满足已证最少")
    check(st["budget_used"] == 4, "补跑计入共用次数")
    check(read(exp.success_run.zip_path) == read(exp.baseline_run.zip_path),
          "切换后的成功 ZIP 与基准 ZIP 逐字节相同")
    t3 = next(r for r in st["runs"] if r["run_id"] == "trial-003")
    check(t3["ok"] and t3["match_baseline"], "原双变量成功记录保留在明细中")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- T10 HTTP 层续跑
print("T10 HTTP 层：写盘故障后经 API 追加补跑")
client = app.test_client()
try:
    _fault["remaining"] = 1
    r = client.post("/api/initialize", json={
        "baseline": BASE,
        "repro": dict(BASE, PACK_SORT="reverse", PACK_LOG_LEVEL="DEBUG"),
        "budget": 2})
    check(r.status_code == 200, "initialize 成功（含写盘失败的试跑）")
    check(r.json["success"] is None and r.json["retry_pending"] == 1
          and r.json["candidates_pending"] == 2,
          "API 状态暴露待补跑组合与待比对数")
    failed_id = next(t["run_id"] for t in r.json["runs"]
                     if t["kind"] == "trial" and not t["ok"])
    r = client.get(f"/api/runs/{failed_id}/zip")
    check(r.status_code == 404, "写盘失败的试跑没有 ZIP 可下载")

    r = client.post("/api/run", json={"extra_budget": 2})  # 故障已排除
    check(r.status_code == 200 and r.json["success"]["subset"] == ["PACK_SORT"],
          "追加后自动补跑失败组合并成功")
    check(r.json["proven_minimal"] is True and r.json["retry_pending"] == 0,
          "补跑后已证最少且无待补跑")
    suc_id = r.json["success"]["run_id"]
    r_suc = client.get(f"/api/runs/{suc_id}/zip")
    r_base = client.get("/api/runs/baseline/zip")
    check(r_suc.status_code == 200 and r_suc.data == r_base.data,
          "下载的成功 ZIP 与基准 ZIP 逐字节一致")
    r = client.get("/api/state")
    check(r.json["success"]["subset"] == ["PACK_SORT"], "轮询状态同样反映切换后的结论")
finally:
    _fault["remaining"] = 0
    zip_packager.build_zip = _real_build_zip

print(f"\n全部通过：{passed} 项断言")
