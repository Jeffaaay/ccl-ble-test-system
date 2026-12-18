[CmdletBinding()]
param([switch]$CheckOnly)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$filename = 'CCL-Switch-A01-v0.1.0.hex'
$image = Join-Path $PSScriptRoot $filename

function Test-A01Image {
    foreach ($file in @($image, "$image.sha256")) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "缺少 $file 。请完整解压发布包。"
        }
    }
    $line = ([string](Get-Content -LiteralPath "$image.sha256" -Raw -Encoding UTF8)).Trim()
    $pattern = '^([0-9a-fA-F]{64})(?:[ \t]+\*?' + [regex]::Escape($filename) + ')?$'
    if ($line -cnotmatch $pattern) { throw '校验文件格式错误或固件名不匹配。' }
    $expected = $Matches[1]
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $image).Hash -ne $expected) {
        throw '固件 SHA256 不匹配。请重新获取完整发布包。'
    }

    $inFlash = $false
    $hasStart = $false
    $finished = $false
    foreach ($row in (Get-Content -LiteralPath $image -Encoding ASCII)) {
        if ($finished -or $row -notmatch '^:([0-9A-F]{2})([0-9A-F]{4})([0-9A-F]{2})([0-9A-F]*)[0-9A-F]{2}$') {
            throw 'Intel HEX 格式不正确。'
        }
        $count = [Convert]::ToInt32($Matches[1], 16)
        $offset = [Convert]::ToInt32($Matches[2], 16)
        $kind = $Matches[3]
        $payload = $Matches[4]
        if ($payload.Length -ne 2 * $count) { throw 'HEX 记录长度不符。' }
        switch ($kind) {
            '04' {
                if ($offset -ne 0 -or $payload -ne '0800') { throw '固件超出 A01 主 Flash 范围。' }
                $inFlash = $true
            }
            '00' {
                if (-not $inFlash -or $offset + $count -gt 65536) { throw '写入地址超出 A01 主 Flash 范围。' }
                if ($offset -eq 0) {
                    if ($payload -notmatch '^00500020[0-9A-F][13579BDF][0-9A-F]{2}0008') {
                        throw '固件初始栈或复位向量与 A01 构建不符。'
                    }
                    $hasStart = $true
                }
            }
            '05' {
                if ($offset -ne 0 -or $payload -notmatch '^0800[0-9A-F]{4}$') { throw '启动地址异常。' }
            }
            '01' {
                if ($row -ne ':00000001FF') { throw 'HEX 结束记录错误。' }
                $finished = $true
            }
            default { throw "不支持的 HEX 记录类型 $kind 。" }
        }
    }
    if (-not ($hasStart -and $finished)) { throw '缺少启动向量或 HEX 结束记录。' }
    Write-Host "固件校验通过   $filename"
    Write-Host "SHA256         $expected"
    return $expected
}

function Find-CubeProgrammer {
    $path = $env:CCL_CUBEPROGRAMMER_CLI
    if (-not $path) {
        $path = Join-Path $env:ProgramFiles 'STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe'
    }
    if (-not ([IO.Path]::IsPathRooted($path)) -or [IO.Path]::GetFileName($path) -ne 'STM32_Programmer_CLI.exe' -or
        -not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw '找不到 STM32_Programmer_CLI.exe。请按 README.md 检查 STM32CubeProgrammer 安装路径。'
    }
    return $path
}

function Invoke-CubeProgrammer {
    param([string]$Step, [string[]]$Options)
    $lines = @(& $cli @Options 2>&1)
    $code = $LASTEXITCODE
    $output = ($lines -join [Environment]::NewLine) -replace ([char]27 + '\[[0-9;]*m'), ''
    if ($code -ne 0 -or $output -match '(?im)^\s*(?:fatal )?error\s*:') {
        Write-Host $output
        throw "$Step 失败，退出码 $code 。请核对上方原始输出，禁止直接解锁或全擦。"
    }
    return $output
}

function Get-SingleProbe {
    $listing = Invoke-CubeProgrammer '枚举 ST-LINK' @('-l')
    $probes = [regex]::Matches($listing, '(?im)^\s*ST-?LINK\s+Probe\s+\d+\s*:')
    $serials = [regex]::Matches($listing, '(?im)^\s*ST-?LINK\s+SN\s*:\s*([0-9A-F]{24})\s*$')
    if ($listing -notmatch 'STM32CubeProgrammer' -or $probes.Count -ne 1 -or $serials.Count -ne 1) {
        Write-Host $listing
        throw '请只连接一只 ST-LINK。未找到探头、连接多只或序列号无法识别时停止。'
    }
    return $serials[0].Groups[1].Value
}

try {
    $hash = Test-A01Image
    if ($CheckOnly) {
        Write-Host '仅离线检查文件，未启动烧录器。'
        exit 0
    }
    $cli = Find-CubeProgrammer
    Write-Host "工具           $cli"
    $sn = Get-SingleProbe
    Write-Host "ST-LINK        $sn"
    Write-Host '仅用于 A01，STM32F103C8T6，PA3 / PA4 / PA8 / PB5 四根独立 EN。' -ForegroundColor Yellow
    Write-Host '若已合并 EN、板型不明或需保留原程序，请立即退出。断开标签和仪表，停机后再操作。'
    $answer = Read-Host '确认板型、接线和覆盖原程序，输入 A01-4EN 并回车，其他输入取消'
    if ($answer -cne 'A01-4EN') { throw '已取消，未写入。' }

    if ((Get-SingleProbe) -ne $sn) { throw 'ST-LINK 已更换，未写入。' }
    $connect = @('-c', 'port=SWD', "sn=$sn")
    $target = Invoke-CubeProgrammer '读取目标芯片' ($connect + 'mode=HOTPLUG')
    if ($target -notmatch "(?im)^\s*ST-?LINK\s+SN\s*:\s*$sn\s*$" -or
        $target -notmatch '(?im)^\s*Device ID\s*:\s*0x0*410\s*$' -or
        $target -notmatch '(?im)^\s*Flash size\s*:\s*64\s*K(?:Bytes|B)\s*$') {
        Write-Host $target
        throw '目标不符或未识别。需要相同探头、Device ID 0x410 和 64 KB Flash。未写入。'
    }
    Write-Host '芯片检查通过。正在写入、校验、复位。请勿断电或拔线。'
    $lock = [IO.File]::Open($image, 'Open', 'Read', 'Read')
    try {
        if ((Get-FileHash -LiteralPath $image -Algorithm SHA256).Hash -ne $hash) {
            throw '确认后固件有变化，未写入。'
        }
        Set-Location -LiteralPath $PSScriptRoot
        $result = Invoke-CubeProgrammer '写入、校验或复位' ($connect + @('-w', $filename, '-v', '-rst'))
    } finally {
        $lock.Dispose()
    }
    Write-Host $result
    if ($result -notmatch '(?im)^\s*(?:Download|Data)\s+verified successfully[.!]?\s*$') {
        throw '未识别到写入校验成功信息。板上内容待复核，请勿接入设备。'
    }
    Write-Host '成功  A01 固件已通过写入校验。请按说明做空载测试。' -ForegroundColor Green
    exit 0
} catch {
    Write-Host ("停止  " + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
