param(
    [string]$PotPlayerDir = ""
)

$ErrorActionPreference = "Stop"
if (-not $PotPlayerDir) {
    $candidates = @(
        "C:\Program Files\DAUM\PotPlayer",
        "C:\Program Files (x86)\DAUM\PotPlayer",
        "D:\Program Files\DAUM\PotPlayer",
        "D:\DAUM\PotPlayer",
        "E:\Program Files\DAUM\PotPlayer",
        "F:\Program Files\DAUM\PotPlayer",
        "C:\Program Files\PotPlayer",
        "D:\PotPlayer"
    )
    foreach ($c in $candidates) {
        if (Test-Path (Join-Path $c "Extension\Subtitle")) {
            $PotPlayerDir = $c
            break
        }
    }
    if (-not $PotPlayerDir) {
        $PotPlayerDir = "C:\Program Files\DAUM\PotPlayer"
    }
}
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$translateSrc = Join-Path $scriptDir "plugins\SubtitleTranslate - DeepLX.as"
$searchSrc = Join-Path $scriptDir "plugins\SubtitleSearch - MultiSource.as"
$translateDst = Join-Path $PotPlayerDir "Extension\Subtitle\Translate"
$searchDst = Join-Path $PotPlayerDir "Extension\Subtitle\Search"

if (-not (Test-Path $translateDst) -or -not (Test-Path $searchDst)) {
    Write-Error "未找到 PotPlayer 字幕扩展目录: $PotPlayerDir\Extension\Subtitle"
    exit 1
}

try {
    Copy-Item -LiteralPath $translateSrc -Destination $translateDst -Force
    Copy-Item -LiteralPath $searchSrc -Destination $searchDst -Force
    Write-Host "插件安装成功！请重启 PotPlayer 使其生效。" -ForegroundColor Green
} catch [System.UnauthorizedAccessException] {
    Write-Host "需要管理员权限写入 Program Files，正在请求 UAC 提权..." -ForegroundColor Yellow
    $cmd = "Copy-Item -LiteralPath '$translateSrc' -Destination '$translateDst' -Force; Copy-Item -LiteralPath '$searchSrc' -Destination '$searchDst' -Force"
    Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile", "-Command", $cmd
    Write-Host "已完成提权安装！请重启 PotPlayer 使其生效。" -ForegroundColor Green
}
