"""实验引擎：管理一次"最少环境变量对齐"实验的全部状态与试跑调度。

核心规则（对应需求）：
1. 最多六个环境变量，每台机器各填一份初始值；先各打一次原始 ZIP。
2. 每轮试跑取一个候选子集（基准机变量值覆盖复现机对应值），重新打包并逐字节对照基准 ZIP。
3. 候选按 |子集| 升序枚举；每次打包尝试（含写盘失败）都计一次试跑次数；
   已完成逐字节比对的组合只跑一次，追加试跑沿用其结果，不重跑。
4. 写盘失败（未完成字节比对）的组合不算"已验证"：本轮剩余次数照常推进其他组合，
   失败组合留到下次追加时优先补跑；补跑与首次试跑共用同一次数上限。
5. 成功配置 = 已完成比对且一致的组合中改动最少的一个；补跑跑出更小的成功组合时，
   结论与页面展示随之切换。仅当所有比它更小的子集都已完成比对且不一致，
   才标记为"已证最少"；写盘失败的组合会阻止该标记，直到补跑出结果。
"""
from __future__ import annotations

import hashlib
import itertools
import os
import threading
from dataclasses import dataclass, field

from packager import zip_packager

# 六个内置变量的展示元数据
VARIABLES: list[dict[str, str]] = [
    {"name": "PACK_COMPRESS", "label": "压缩开关 (0=STORE, 1=DEFLATE)"},
    {"name": "PACK_COMPRESS_LEVEL", "label": "压缩级别 1..9（开关=1 时生效）"},
    {"name": "PACK_TIMESTAMP", "label": "固定打包时间 UNIX 秒"},
    {"name": "PACK_SORT", "label": "条目排序 (name / reverse)"},
    {"name": "PACK_OWNER", "label": "属主 uid:gid"},
    {"name": "PACK_LOG_LEVEL", "label": "日志级别 (DEBUG/INFO/WARN/ERROR)"},
]
VAR_NAMES = [v["name"] for v in VARIABLES]


@dataclass
class Run:
    """单次打包动作的记录（基线原始包、复现原始包或某一轮试跑）。"""

    run_id: str
    kind: str  # baseline | repro | trial
    subset: list[str] = field(default_factory=list)
    values: dict[str, str] = field(default_factory=dict)
    ok: bool = False
    error: str = ""
    sha256: str = ""
    size: int = 0
    match_baseline: bool | None = None  # 仅 trial 有
    first_diff: int | None = None
    zip_path: str = ""
    logs: list[str] = field(default_factory=list)


class Experiment:
    def __init__(self, src_dir: str, work_dir: str):
        self.src_dir = src_dir
        self.work_dir = work_dir
        os.makedirs(self.work_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.initialized = False
        self.baseline_values: dict[str, str] = {}
        self.repro_values: dict[str, str] = {}
        self.runs: list[Run] = []
        self.candidates: list[tuple[str, ...]] = []  # 按大小升序的全部候选子集
        self.cursor = 0  # 下一个待跑候选在 candidates 中的下标
        self.budget_used = 0
        self.budget_limit = 0
        self.baseline_run: Run | None = None
        self.repro_run: Run | None = None
        self.success_run: Run | None = None
        self.proven_minimal = False

    # ------------------------------------------------------------------ 内部工具
    def _run_pack(self, run_id: str, kind: str, env_values: dict[str, str],
                  subset: list[str] | None = None) -> Run:
        """调用样例打包器完成一次打包，并逐字节对照基准 ZIP。"""
        run = Run(run_id=run_id, kind=kind, subset=subset or [], values=dict(env_values))
        out = os.path.join(self.work_dir, f"{run_id}.zip")
        logs: list[str] = []

        def log(level: int, msg: str) -> None:
            logs.append(msg)

        try:
            cfg = zip_packager.parse_env(dict(env_values))
            zip_packager.build_zip(self.src_dir, out, cfg, log)
        except zip_packager.PackagerError as exc:
            run.error = f"变量非法: {exc}"
        except OSError as exc:
            run.error = f"打包失败: {exc}"
        else:
            run.ok = True
            run.zip_path = out
            run.size = os.path.getsize(out)
            with open(out, "rb") as fh:
                data = fh.read()
            run.sha256 = hashlib.sha256(data).hexdigest()
            if kind == "trial" and self.baseline_run is not None:
                with open(self.baseline_run.zip_path, "rb") as fh:
                    base_data = fh.read()
                if data == base_data:
                    run.match_baseline = True
                else:
                    run.match_baseline = False
                    run.first_diff = next(
                        i for i, (a, b) in enumerate(itertools.zip_longest(base_data, data))
                        if a != b
                    )
        run.logs = logs
        self.runs.append(run)
        return run

    def _failed_subsets(self) -> list[list[str]]:
        """最新一次试跑写盘失败、尚未完成逐字节比对的组合（按候选顺序，即改动数升序）。

        只有 ok=False（打包没出产物）的组合才需要补跑；ok=True 的组合无论比对
        结果如何都已完成验证，沿用原结果，不再重跑。
        """
        latest: dict[tuple[str, ...], Run] = {}
        for r in self.runs:
            if r.kind == "trial":
                latest[tuple(r.subset)] = r  # runs 按执行顺序追加，后者覆盖前者
        return [list(combo) for combo in self.candidates
                if combo in latest and not latest[combo].ok]

    def _all_smaller_subsets_failed(self, k: int) -> bool:
        """所有大小 < k 的候选是否都已完成逐字节比对且与基准不一致。

        写盘失败（ok=False）的组合不算"已比对"——它还欠一次补跑，
        在补跑出结果之前不能标记"已证最少"。同一组合可能有多条记录
        （失败后补跑），只看最新一条。
        """
        latest: dict[tuple[str, ...], Run] = {}
        for r in self.runs:
            if r.kind == "trial":
                latest[tuple(r.subset)] = r
        diff_vars = [n for n in VAR_NAMES
                     if self.baseline_values[n] != self.repro_values[n]]
        for size in range(1, k):
            for combo in itertools.combinations(diff_vars, size):
                run = latest.get(combo)
                if run is None or not run.ok:
                    return False  # 未跑或写盘失败：尚未完成比对
                if run.match_baseline:
                    return False  # 更小的组合已经成功
        return True

    def _refresh_conclusion(self) -> None:
        """根据全部历史试跑重算成功配置与"已证最少"。

        成功配置 = 已完成逐字节比对且一致的组合中改动最少的一个（并列取先跑到的）。
        补跑跑出改动更少的成功组合时，结论随之切换到该组合。
        """
        best: Run | None = None
        for r in self.runs:
            if r.kind == "trial" and r.ok and r.match_baseline:
                if best is None or len(r.subset) < len(best.subset):
                    best = r
        self.success_run = best
        if best is not None:
            self.proven_minimal = self._all_smaller_subsets_failed(len(best.subset))

    # ------------------------------------------------------------------ 对外操作
    def initialize(self, baseline: dict[str, str], repro: dict[str, str],
                   budget: int) -> dict:
        """新建实验：校验输入，打两份原始 ZIP，按大小升序生成全部候选子集。"""
        with self.lock:
            if not isinstance(budget, int) or budget < 0:
                raise ValueError("试跑次数必须是非负整数")
            for label, table in (("基准机", baseline), ("复现机", repro)):
                missing = [n for n in VAR_NAMES if not str(table.get(n, "")).strip()]
                if missing:
                    raise ValueError(f"{label}有变量未填写: {', '.join(missing)}")
                # 提前做一次变量合法性校验，避免实验建在非法输入上
                try:
                    zip_packager.parse_env({n: str(table[n]) for n in VAR_NAMES})
                except zip_packager.PackagerError as exc:
                    raise ValueError(f"{label}变量值非法: {exc}") from None

            # 重置全部状态（新建实验）
            self.runs.clear()
            self.baseline_values = {n: str(baseline[n]).strip() for n in VAR_NAMES}
            self.repro_values = {n: str(repro[n]).strip() for n in VAR_NAMES}
            self.success_run = None
            self.proven_minimal = False
            self.budget_used = 0
            self.budget_limit = budget
            self.cursor = 0

            self.baseline_run = self._run_pack("baseline", "baseline", self.baseline_values)
            self.repro_run = self._run_pack("repro", "repro", self.repro_values)
            if not self.baseline_run.ok or not self.repro_run.ok:
                raise ValueError(
                    f"原始 ZIP 打包失败: "
                    f"{self.baseline_run.error or self.repro_run.error}"
                )

            # 候选子集只包含"两台机器值确实不同"的变量——值相同的变量无需对齐
            diff_vars = [n for n in VAR_NAMES
                         if self.baseline_values[n] != self.repro_values[n]]
            self.candidates = [
                combo
                for size in range(1, len(diff_vars) + 1)
                for combo in itertools.combinations(diff_vars, size)
            ]

            # 原始包已经一致：零改动即可对齐，无需试跑
            if self.baseline_run.sha256 == self.repro_run.sha256:
                self.proven_minimal = True

            self.initialized = True
            # 初始试跑次数随建实验立即执行（次数为 0 时只保留原始 ZIP）
            if self.budget_limit > 0 and not self.proven_minimal:
                self.add_and_run(0)
            return self.state()

    def add_and_run(self, extra_budget: int) -> dict:
        """追加试跑次数并立即执行，直到次数用完、候选耗尽或得到结论。

        每轮开始时把此前写盘失败的组合快照到补跑队列最前面（它们按候选顺序
        排列，改动数不大于任何未跑组合，先补跑不破坏升序枚举）；本轮内新失败
        的组合留到下次追加——写盘故障通常不会在一次调用内自愈，立即重试只会
        白耗次数。补跑与首次试跑共用同一次数上限，每次打包尝试都计一次。
        """
        with self.lock:
            if not self.initialized:
                raise ValueError("实验尚未初始化")
            if not isinstance(extra_budget, int) or extra_budget < 0:
                raise ValueError("追加次数必须是非负整数")
            self.budget_limit += extra_budget

            retry = self._failed_subsets()
            while self.budget_used < self.budget_limit:
                # 已找到成功配置且已证最少后，无需继续
                if self.success_run is not None and self.proven_minimal:
                    break
                if retry:
                    subset = retry.pop(0)  # 补跑：上次写盘失败的组合
                elif self.cursor < len(self.candidates):
                    subset = list(self.candidates[self.cursor])  # 首跑：新候选
                    self.cursor += 1
                else:
                    break

                merged = dict(self.repro_values)
                for name in subset:
                    merged[name] = self.baseline_values[name]
                self._run_pack(
                    f"trial-{self.budget_used + 1:03d}", "trial", merged, subset
                )
                self.budget_used += 1
                self._refresh_conclusion()
            return self.state()

    # ------------------------------------------------------------------ 序列化
    def state(self) -> dict:
        with self.lock:
            diff_vars = [n for n in VAR_NAMES
                         if self.baseline_values.get(n) != self.repro_values.get(n)]
            failed = self._failed_subsets()
            return {
                "initialized": self.initialized,
                "variables": VARIABLES,
                "baseline_values": dict(self.baseline_values),
                "repro_values": dict(self.repro_values),
                "diff_vars": diff_vars,
                "candidates_total": len(self.candidates),
                # 待比对 = 尚未跑过的候选 + 写盘失败待补跑的组合
                "candidates_pending": len(self.candidates) - self.cursor + len(failed),
                "retry_pending": len(failed),
                "retry_subsets": failed,
                "budget_used": self.budget_used,
                "budget_limit": self.budget_limit,
                "proven_minimal": self.proven_minimal,
                "baseline": self._run_dict(self.baseline_run),
                "repro": self._run_dict(self.repro_run),
                "success": self._run_dict(self.success_run),
                "runs": [self._run_dict(r) for r in self.runs],
            }

    @staticmethod
    def _run_dict(run: Run | None) -> dict | None:
        if run is None:
            return None
        return {
            "run_id": run.run_id,
            "kind": run.kind,
            "subset": list(run.subset),
            "values": run.values,
            "ok": run.ok,
            "error": run.error,
            "sha256": run.sha256,
            "size": run.size,
            "match_baseline": run.match_baseline,
            "first_diff": run.first_diff,
            "logs": run.logs,
        }
