#!/usr/bin/env python3
"""可实际运行的样例打包器：把源码目录打成确定性 ZIP。

设计目标：同一份源码、同一组环境变量 -> 逐字节相同的 ZIP；
不同机器的环境差异会通过下列环境变量真实反映到 ZIP 字节上：

  PACK_COMPRESS        压缩开关：1=DEFLATE 压缩，0=STORE 仅存储
  PACK_COMPRESS_LEVEL  压缩级别 1..9（仅 PACK_COMPRESS=1 时生效）
  PACK_TIMESTAMP       固定写入 ZIP 的 UNIX 秒（所有条目共用）
  PACK_SORT            条目排序：name=文件名升序，reverse=文件名降序
  PACK_OWNER           属主 uid:gid，写入自定义 ZIP 扩展字段
  PACK_LOG_LEVEL       日志级别 DEBUG/INFO/WARN/ERROR（只影响 stdout，不影响 ZIP 字节）

用法：
  python -I zip_packager.py --src <源码目录> --out <输出zip>

退出码 0 成功；变量非法时退出码 2 并把错误打印到 stderr。
仅使用标准库，保证可在隔离模式 (-I) 下运行。
"""
from __future__ import annotations

import argparse
import os
import struct
import sys
import zipfile
from datetime import datetime

# 自定义 ZIP 扩展字段头 ID（两个 ASCII 字母 'D' 'X'），载荷为 uid,gid 两个 uint16
OWNER_FIELD_ID = 0x4458
ZIP_MIN_YEAR = 1980
ZIP_MAX_YEAR = 2107
LOG_ORDER = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}


class PackagerError(ValueError):
    """输入变量非法。"""


def _require_int(name: str, raw: str, low: int, high: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise PackagerError(f"{name} 必须是整数，收到: {raw!r}") from exc
    if not low <= value <= high:
        raise PackagerError(f"{name} 必须在 [{low}, {high}] 之间，收到: {value}")
    return value


def parse_env(env: dict[str, str]) -> dict[str, object]:
    """读取并校验六个环境变量，返回规范化后的配置。"""
    compress = str(env.get("PACK_COMPRESS", "1")).strip()
    if compress not in ("0", "1"):
        raise PackagerError(f"PACK_COMPRESS 只能是 0 或 1，收到: {compress!r}")

    level = _require_int("PACK_COMPRESS_LEVEL", env.get("PACK_COMPRESS_LEVEL", "6"), 1, 9)

    ts = _require_int(
        "PACK_TIMESTAMP",
        env.get("PACK_TIMESTAMP", "0"),
        _epoch_of_year(ZIP_MIN_YEAR),
        _epoch_of_year(ZIP_MAX_YEAR + 1) - 1,
    )

    sort_mode = str(env.get("PACK_SORT", "name")).strip()
    if sort_mode not in ("name", "reverse"):
        raise PackagerError(f"PACK_SORT 只能是 name 或 reverse，收到: {sort_mode!r}")

    owner = str(env.get("PACK_OWNER", "0:0")).strip()
    parts = owner.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise PackagerError(f"PACK_OWNER 必须形如 uid:gid，收到: {owner!r}")
    uid, gid = (int(p) for p in parts)
    if not (0 <= uid <= 0xFFFF and 0 <= gid <= 0xFFFF):
        raise PackagerError(f"PACK_OWNER 的 uid/gid 必须在 [0, 65535]，收到: {owner!r}")

    log_level = str(env.get("PACK_LOG_LEVEL", "INFO")).strip().upper()
    if log_level not in LOG_ORDER:
        raise PackagerError(
            f"PACK_LOG_LEVEL 只能是 {sorted(LOG_ORDER)}，收到: {log_level!r}"
        )

    return {
        "compress": int(compress),
        "level": level,
        "timestamp": ts,
        "sort": sort_mode,
        "uid": uid,
        "gid": gid,
        "log_level": log_level,
    }


def _epoch_of_year(year: int) -> int:
    return int(datetime(year, 1, 1).timestamp())


def _dos_date_time(ts: int) -> tuple[int, int, int, int, int, int]:
    """把 UNIX 秒转成 ZIP 的 DOS 日期时间元组（年份范围已由 parse_env 保证）。"""
    dt = datetime.fromtimestamp(ts)
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


def _iter_files(src_dir: str, sort_mode: str) -> list[str]:
    """列出源码目录下全部文件的相对路径（POSIX 风格），按规则排序。"""
    names: list[str] = []
    for root, dirs, files in os.walk(src_dir):
        dirs.sort()  # 目录遍历顺序也固定，避免文件系统枚举顺序影响结果
        for fname in files:
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, src_dir).replace(os.sep, "/")
            names.append(rel)
    names.sort(reverse=(sort_mode == "reverse"))
    return names


def build_zip(src_dir: str, out_path: str, cfg: dict[str, object], log) -> None:
    """按配置把 src_dir 打成确定性 ZIP 写入 out_path。"""
    if not os.path.isdir(src_dir):
        raise PackagerError(f"源码目录不存在: {src_dir}")

    compress_type = zipfile.ZIP_DEFLATED if cfg["compress"] == 1 else zipfile.ZIP_STORED
    date_time = _dos_date_time(int(cfg["timestamp"]))
    # 自定义扩展字段：头 ID + 2 字节长度 + uid/gid（小端 uint16）
    owner_extra = struct.pack(
        "<HHHH", OWNER_FIELD_ID, 4, int(cfg["uid"]), int(cfg["gid"])
    )
    # 固定的 UNIX 文件属性：普通文件 0644，不继承宿主机 umask/属主
    fixed_external_attr = (0o100644 & 0xFFFF) << 16

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    rel_names = _iter_files(src_dir, str(cfg["sort"]))
    log(20, f"共 {len(rel_names)} 个条目，压缩={'DEFLATE' if compress_type else 'STORE'}")

    with zipfile.ZipFile(out_path, mode="w", compression=compress_type, allowZip64=False) as zf:
        zf.comment = b""
        for rel in rel_names:
            log(10, f"写入 {rel}")
            with open(os.path.join(src_dir, rel), "rb") as fh:
                data = fh.read()
            info = zipfile.ZipInfo(filename=rel, date_time=date_time)
            info.compress_type = compress_type
            info.external_attr = fixed_external_attr
            info.create_system = 3  # UNIX，跨机器固定
            info.extra = owner_extra
            info.comment = b""
            if compress_type == zipfile.ZIP_DEFLATED:
                # 压缩级别仅在压缩开关打开时传入，开关关闭时该值完全不参与打包
                zf.writestr(info, data, compresslevel=int(cfg["level"]))
            else:
                zf.writestr(info, data)
    log(20, f"完成: {out_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="确定性样例 ZIP 打包器")
    parser.add_argument("--src", required=True, help="源码目录")
    parser.add_argument("--out", required=True, help="输出 ZIP 路径")
    args = parser.parse_args(argv)

    try:
        cfg = parse_env(dict(os.environ))
    except PackagerError as exc:
        print(f"[ERROR] 环境变量非法: {exc}", file=sys.stderr)
        return 2

    threshold = LOG_ORDER[str(cfg["log_level"])]

    def log(level: int, msg: str) -> None:
        if level >= threshold:
            name = next(k for k, v in LOG_ORDER.items() if v == level)
            print(f"[{name}] {msg}")

    try:
        build_zip(args.src, args.out, cfg, log)
    except (PackagerError, OSError) as exc:
        print(f"[ERROR] 打包失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
