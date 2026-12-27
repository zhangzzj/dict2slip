# 一言成单 Dict2Slip · 本地开发启动（Windows）
# 无 GPU 时的链路自测：.\start.ps1 -Mock
# 已在本机或远程跑起 SGLang 时：.\start.ps1 -BaseUrl http://127.0.0.1:30000
param(
    [switch]$Mock,
    [string]$BaseUrl = "http://127.0.0.1:30000",
    [string]$Model = "qwen4-35b",
    [int]$Port = 8000
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"

if ($Mock) {
    Write-Host "[mock] 规则替身模式 http://127.0.0.1:$Port （仅供开发自测）"
    python -m d2s.server --mock --port $Port
} else {
    Write-Host "[model] 直连 SGLang $BaseUrl ，应用端口 $Port"
    python -m d2s.server --port $Port --base-url $BaseUrl --model $Model
}
