"""Flask 应用：最少环境变量对齐实验台。

路由：
  GET  /                 单页界面
  POST /api/initialize   填两台机器变量 + 试跑次数，打两份原始 ZIP 并建实验
  POST /api/run          追加试跑次数并执行（沿用原输入与历史结果）
  GET  /api/state        当前实验状态（页面轮询/渲染用）
  GET  /api/runs/<id>/zip  下载某次打包产出的 ZIP
"""
from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request, send_file

from .experiment import VAR_NAMES, Experiment

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(BASE_DIR, "packager", "sample-src")
WORK_DIR = os.environ.get("EXPERIMENT_WORKDIR", os.path.join(BASE_DIR, "workdata"))

app = Flask(__name__)
experiment = Experiment(src_dir=SRC_DIR, work_dir=WORK_DIR)


@app.get("/")
def index():
    return render_template("index.html", state=experiment.state(), var_names=VAR_NAMES)


@app.post("/api/initialize")
def api_initialize():
    payload = request.get_json(silent=True) or {}
    baseline = payload.get("baseline") or {}
    repro = payload.get("repro") or {}
    try:
        budget = int(payload.get("budget", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "试跑次数必须是非负整数"}), 400
    try:
        state = experiment.initialize(baseline, repro, budget)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(state)


@app.post("/api/run")
def api_run():
    payload = request.get_json(silent=True) or {}
    try:
        extra = int(payload.get("extra_budget", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "追加次数必须是非负整数"}), 400
    try:
        state = experiment.add_and_run(extra)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(state)


@app.get("/api/state")
def api_state():
    return jsonify(experiment.state())


@app.get("/api/runs/<run_id>/zip")
def api_run_zip(run_id: str):
    run = next((r for r in experiment.runs if r.run_id == run_id), None)
    if run is None or not run.ok or not os.path.isfile(run.zip_path):
        return jsonify({"error": "ZIP 不存在（该次打包失败或 ID 无效）"}), 404
    return send_file(
        run.zip_path,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{run.run_id}.zip",
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
