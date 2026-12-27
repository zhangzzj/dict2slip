#!/usr/bin/env bash
# 一键同步：先把 main 推到 GitHub（主仓），再推到 GitCode（镜像），最后校验两端 hash 一致。
# 用法：./sync-mirror.sh
set -e

git push origin main
git push gitcode main

a=$(git ls-remote origin refs/heads/main | cut -f1)
b=$(git ls-remote gitcode refs/heads/main | cut -f1)

echo "GitHub : $a"
echo "GitCode: $b"

if [ "$a" = "$b" ]; then
  echo "SYNC OK"
else
  echo "SYNC MISMATCH — 两端不一致，请检查上面的推送输出" >&2
  exit 1
fi
