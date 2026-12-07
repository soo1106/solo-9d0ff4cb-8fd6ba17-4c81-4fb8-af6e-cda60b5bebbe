#!/usr/bin/env python3
"""生成内置样例源码目录（确定性内容，不含任何随机数/时间戳）。

重复运行产出的文件内容完全一致，保证样例本身可复现。
"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(ROOT, "sample-src")

# 可压缩的重复文本：让不同压缩级别产出不同的字节
LONG_TEXT = (
    "# reproducible-build-demo\n"
    + ("the quick brown fox jumps over the lazy dog; deterministic line. " * 40 + "\n") * 120
)

FILES = {
    "README.md": (
        "# Reproducible ZIP Demo\n\n"
        "同一份源码在两台机器上打包，环境变量不同会导致 ZIP 字节不同。\n"
        "本目录由 scripts/make_sample_src.py 确定性生成。\n"
    ),
    "app/config.py": (
        'SETTINGS = {\n    "name": "demo",\n    "version": "1.0.0",\n'
        '    "features": ["zip", "repro", "env-align"],\n}\n'
    ),
    "app/main.py": (
        "def main() -> None:\n    print('hello reproducible build')\n\n"
        "if __name__ == '__main__':\n    main()\n"
    ),
    "data/notes.txt": LONG_TEXT,
    "data/table.csv": "id,name,score\n"
    + "".join(f"{i:04d},item-{i:04d},{(i * 7) % 100}\n" for i in range(400)),
}


def main() -> None:
    for rel, content in FILES.items():
        path = os.path.join(SAMPLE_DIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(content.encode("utf-8"))
    print(f"已生成样例源码: {SAMPLE_DIR}（{len(FILES)} 个文件）")


if __name__ == "__main__":
    main()
