#!/bin/sh
# 容器入口：确保内置样例源码存在（确定性内容），再启动 gunicorn。
set -e

echo "[entrypoint] 生成/刷新内置样例源码目录"
python /app/packager/make_sample_src.py

echo "[entrypoint] 启动 gunicorn（单进程：实验状态保存在进程内存中）"
exec gunicorn --bind 0.0.0.0:8000 \
  --workers 1 \
  --threads 4 \
  --timeout 120 \
  --chdir /app \
  --access-logfile - \
  --error-logfile - \
  "web.app:app"
