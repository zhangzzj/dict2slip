# 一键同步：先把 main 推到 GitHub（主仓），再推到 GitCode（镜像），最后校验两端 hash 一致。
# 用法：.\sync-mirror.ps1
$ErrorActionPreference = "Stop"

git push origin main
git push gitcode main

$a = (git ls-remote origin refs/heads/main).Split("`t")[0]
$b = (git ls-remote gitcode refs/heads/main).Split("`t")[0]

Write-Output "GitHub : $a"
Write-Output "GitCode: $b"

if ($a -eq $b) {
    Write-Output "SYNC OK"
} else {
    Write-Output "SYNC MISMATCH — 两端不一致，请检查上面的推送输出"
    exit 1
}
