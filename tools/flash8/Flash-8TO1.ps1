[CmdletBinding()]
param([switch]$CheckOnly)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$filename = 'CCL-Switch-8TO1-v0.1.0.hex'
$image = Join-Path $PSScriptRoot $filename

function Get-ImageHash {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([IO.File]::ReadAllBytes($image))
        return [BitConverter]::ToString($bytes).Replace('-', '')
    } finally {
        $sha.Dispose()
    }
}

function Test-EightToOneImage {
    foreach ($file in @($image, "$image.sha256")) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "缺少 $file 。请完整解压发布包。"
        }
    }
    $line = ([string](Get-Content -LiteralPath "$image.sha256" -Raw -Encoding UTF8)).Trim()
    $pattern = '^([0-9a-fA-F]{64})(?:[ \t]+\*?' + [regex]::Escape($filename) + ')?$'
    if ($line -cnotmatch $pattern) { throw '校验文件格式错误或固件名不匹配。' }
    $expected = $Matches[1]
    if ((Get-ImageHash) -ne $expected) {
        throw '固件 SHA256 不匹配。请重新获取完整发布包。'
    }

    $flash = [byte[]]::new(65536)
    $written = [bool[]]::new($flash.Length)
    $inFlash = $false
    $hasStart = $false
    $finished = $false
    foreach ($row in (Get-Content -LiteralPath $image -Encoding ASCII)) {
        if ($finished -or $row.Length -gt 521 -or $row -notmatch '^:([0-9A-F]{2})([0-9A-F]{4})([0-9A-F]{2})([0-9A-F]*)[0-9A-F]{2}$') {
            throw 'Intel HEX 格式不正确。'
        }
        $count = [Convert]::ToInt32($Matches[1], 16)
        $offset = [Convert]::ToInt32($Matches[2], 16)
        $kind = $Matches[3]
        $payload = $Matches[4]
        if ($payload.Length -ne 2 * $count) { throw 'HEX 记录长度不符。' }
        $sum = $count + ($offset -shr 8) + ($offset -band 255) + [Convert]::ToByte($kind, 16)
        $sum += [Convert]::ToByte($row.Substring($row.Length - 2), 16)
        $bytes = [byte[]]::new($count)
        for ($i = 0; $i -lt $count; $i++) {
            $bytes[$i] = [Convert]::ToByte($payload.Substring(2 * $i, 2), 16)
            $sum += $bytes[$i]
        }
        if (($sum -band 255) -ne 0) { throw 'HEX 记录校验和错误。' }
        switch ($kind) {
            '04' {
                if ($offset -ne 0 -or $payload -ne '0800') { throw '固件超出 8TO1 主 Flash 范围。' }
                $inFlash = $true
            }
            '00' {
                if (-not $inFlash -or $offset + $count -gt 65536) { throw '写入地址超出 8TO1 主 Flash 范围。' }
                for ($i = 0; $i -lt $count; $i++) {
                    if ($written[$offset + $i]) { throw 'HEX 数据地址重叠。' }
                    $written[$offset + $i] = $true
                    $flash[$offset + $i] = $bytes[$i]
                }
                if ($offset -eq 0) {
                    if ($payload -notmatch '^00500020[0-9A-F][13579BDF][0-9A-F]{2}0008') {
                        throw '固件初始栈或复位向量与 8TO1 构建不符。'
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
    $text = [Text.Encoding]::ASCII.GetString($flash)
    $hello = [regex]::Matches($text, 'HELLO ')
    $version = [regex]::Matches($text, 'VERSION ')
    if ($hello.Count -ne 1 -or $text -cnotmatch 'HELLO 8TO1 0\.1\.0\n\x00' -or
        $version.Count -ne 1 -or $text -cnotmatch 'VERSION 8TO1 0\.1\.0\n\x00' -or $text -cmatch '(A01|2EN) [0-9]+\.') {
        throw '固件身份缺失、错误或混合。仅允许 HELLO 8TO1 0.1.0。请重新获取八选一发布包。'
    }
    Write-Host "固件校验通过   $filename"
    Write-Host '固件身份       HELLO 8TO1 0.1.0'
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
        throw '找不到 STM32_Programmer_CLI.exe。请检查 STM32CubeProgrammer 安装路径或设置 CCL_CUBEPROGRAMMER_CLI 为该程序的完整路径。'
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
    $hash = Test-EightToOneImage
    if ($CheckOnly) {
        Write-Host '仅离线检查文件，未启动烧录器。'
        exit 0
    }
    $cli = Find-CubeProgrammer
    Write-Host "工具           $cli"
    $sn = Get-SingleProbe
    Write-Host "ST-LINK        $sn"
    Write-Host '仅限八选一 STM32F103C8T6。PA0/1/2 对应 SEL0/1/2，PA3 同时接 U18、U19 的 2 脚，PA4 不接开关。' -ForegroundColor Yellow
    Write-Host '仅可用于 4-1.pdf 八选一原理图对应的实板。未核对或已飞线请停止。请停机并断开标签、仪器及负载。'
    $answer = Read-Host '确认板型、接线和覆盖原程序，输入 8TO1-PA3 并回车，其他输入取消'
    if ($answer -cne '8TO1-PA3') { throw '已取消，未写入。' }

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
        if ((Get-ImageHash) -ne $hash) {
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
    Write-Host '成功  8TO1 0.1.0 固件已通过写入校验。请按说明做空载测试。' -ForegroundColor Green
    exit 0
} catch {
    Write-Host ("停止  " + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
