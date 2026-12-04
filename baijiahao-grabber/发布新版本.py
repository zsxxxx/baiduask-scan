#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
版本号管理：把版本 +0.0.1，写回主程序，提交本次所有改动并打 git tag。

用法：
    python 发布新版本.py "本次改动说明"

规则：
    - V-0.0.1 为初始化版本号
    - 每次提交 +0.0.1（补丁位加 1），例如 V-0.0.1 → V-0.0.2 → V-0.0.3
    - 每个版本对应一个 git tag：V-0.0.1、V-0.0.2、...
    - commit message 格式：「V-x.y.z 改动说明」（版本号在开头，用户明确要求）
    - 典型流程：改完代码 → 运行本脚本 → 自动递增 + 提交 + 打 tag
    - git 仓库根目录默认为本脚本上级目录，可用环境变量 BJH_REPO 覆盖
"""

import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("BJH_REPO") or os.path.dirname(HERE)
MAIN = os.path.join(HERE, "baijiahao-grabber.py")
VERSION_RE = re.compile(r'^VERSION\s*=\s*["\'](\d+)\.(\d+)\.(\d+)["\']', re.M)


def git(*args, check=True):
    r = subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"git 命令失败：{' '.join(args)}\n{(r.stderr or r.stdout).strip()}")
    return (r.stdout or "").strip()


def read_version():
    text = open(MAIN, encoding="utf-8").read()
    m = VERSION_RE.search(text)
    if not m:
        raise SystemExit(f"无法在 {MAIN} 中找到 VERSION 定义")
    return text, m


def main():
    if len(sys.argv) < 2 or not sys.argv[1].strip():
        raise SystemExit('用法：python 发布新版本.py "本次改动说明"')

    text, m = read_version()
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    new_ver = f"{major}.{minor}.{patch + 1}"
    new_tag = f"V-{new_ver}"

    if git("tag", "-l", new_tag):
        raise SystemExit(f"标签 {new_tag} 已存在，不重复发布")

    # 更新主程序里的 VERSION
    new_text = VERSION_RE.sub(f'VERSION = "{new_ver}"', text, count=1)
    with open(MAIN, "w", encoding="utf-8", newline="") as f:
        f.write(new_text)

    # 用户明确要求（2026-12-04）：commit message 版本号放开头，
    # 格式「V-x.y.z 改动说明」，与截图里「V-0.0.1 初始化版本」一致。
    msg = f"{new_tag} {sys.argv[1].strip()}"
    try:
        # 把本次改动（含版本号更新）一并提交；被 .gitignore 忽略的文件不会进入提交
        git("add", "-A")
        if not git("diff", "--cached", "--name-only"):
            raise SystemExit("没有任何改动可提交，已回滚版本号")
        git("commit", "-m", msg)
        git("tag", new_tag)
    except SystemExit:
        with open(MAIN, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        raise
    except Exception:
        with open(MAIN, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        raise

    print(f"已发布 {new_tag}")
    print(f"  说明: {msg}")
    print(f"  commit: {git('rev-parse', '--short', 'HEAD')}")
    print(f"  tag:    {new_tag}")


if __name__ == "__main__":
    main()
