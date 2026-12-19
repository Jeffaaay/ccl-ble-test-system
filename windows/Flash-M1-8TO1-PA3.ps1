[CmdletBinding(DefaultParameterSetName='Check')]
param(
    [Parameter(ParameterSetName='Check')][switch]$CheckOnly,
    [Parameter(ParameterSetName='Write')][switch]$Flash
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$package = Join-Path $PSScriptRoot 'CCL-Switch-8TO1-v0.1.0-Quickstart-Windows.zip'
$expected = 'b0ce8c64331dd15e0a86fcfa5c8501babb8124522d232e88a5125401e1f336df'

try {
    Write-Host 'M1-8TO1-PA3  |  8TO1 0.1.0  |  P6  |  PA2 -> U18/U19 A2'
    if ($Flash -and [Console]::IsInputRedirected) {
        throw '烧录需要现场交互窗口，请勿通过管道发送确认文字。'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $handle = [IO.File]::Open($package, 'Open', 'Read', 'Read')
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $digest = [BitConverter]::ToString($sha.ComputeHash($handle)).Replace('-', '')
        } finally {
            $sha.Dispose()
        }
        if ($digest -ne $expected) {
            throw '八选一 ZIP 校验不符。请重新获取同一版本的完整仓库。'
        }
        # Never reuse a previously unpacked directory or look for other HEX files.
        $folder = Join-Path ([IO.Path]::GetTempPath()) ('CCL-M1-8TO1-' + [guid]::NewGuid().ToString('N'))
        New-Item -Path $folder -ItemType Directory -ErrorAction Stop | Out-Null
        [IO.Compression.ZipFile]::ExtractToDirectory($package, $folder)
    } finally {
        $handle.Dispose()
    }
    $script = Join-Path $folder 'Flash-8TO1.ps1'
    if ($Flash) {
        Write-Host '先核实 PA2 接两颗 A2，八路共用 P6。双输出 P6/P8 的旧板请停止。'
        Write-Host "空载测试工具  $folder\Test-8TO1.cmd"
        & $script
    } else {
        & $script -CheckOnly
    }
    exit $LASTEXITCODE
} catch {
    Write-Host ('停止  ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
