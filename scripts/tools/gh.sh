#!/usr/bin/env bash
# Git Bash 下的 gh wrapper（retro #2）。
# 1. gh 不在 PATH：用完整路径调用。
# 2. MSYS 路径转换吞掉 git show rev:path 的冒号：为本次调用禁用转换。
# 只转发参数，不解析、不写状态、不发起额外请求。
set -u

GH_BIN="/c/Program Files/GitHub CLI/gh.exe"
if [ ! -x "$GH_BIN" ]; then
  echo "gh not found at: $GH_BIN" >&2
  exit 127
fi

MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' exec "$GH_BIN" "$@"
