[CmdletBinding()]
param([ValidateRange(1,65535)][int]$LoopbackPort)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$address = '192.168.8.180'
$port = 5500
if ($LoopbackPort) {
    $address = '127.0.0.1'
    $port = $LoopbackPort
    Write-Host '仅本机协议测试，不连接板卡。'
}

function Invoke-BoardExchange {
    param([string]$Command, [string]$Expected)
    if ($stream.DataAvailable) { throw '发送前收到了额外数据。' }
    $bytes = [Text.Encoding]::ASCII.GetBytes($Command + [char]10)
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $stream.Write($bytes, 0, $bytes.Length)
    $reply = ''
    while ($true) {
        $remaining = 500 - $clock.ElapsedMilliseconds
        if ($remaining -le 0) { throw "$Command 应答超时。" }
        $stream.ReadTimeout = $remaining
        $byte = $stream.ReadByte()
        if ($byte -eq 10) { break }
        if ($byte -lt 32 -or $byte -gt 126 -or $reply.Length -ge 128) {
            throw "$Command 连接中断或应答格式错误。"
        }
        $reply += [char]$byte
    }
    if ($clock.ElapsedMilliseconds -ge 500 -or $stream.DataAvailable -or $reply -cne $Expected) {
        throw "$Command 应答不符或迟到。期望 $Expected ，收到 $reply 。"
    }
    Write-Host "$Command  ->  $reply"
}

Write-Host "八选一空载测试    8TO1 0.1.0    $address  TCP $port"
Write-Host '请先停机、断开标签和测量仪器，确认接线符合八选一板且独占连接。'
Write-Host '  1  仅核对固件身份和空闲状态'
Write-Host '  2  空载依次选通第 1 至 8 路'
Write-Host '  3  空载只选通一路'
$choice = Read-Host '确认空载后输入 1、2 或 3，直接回车取消'
$slots = @()
switch -Exact ($choice) {
    '1' { }
    '2' { $slots = 1..8 }
    '3' {
        $slotNumber = Read-Host '输入槽位 1 至 8'
        if ($slotNumber -notmatch '^[1-8]$') { Write-Host '槽位无效，未连接。'; exit 2 }
        $slots = @([int]$slotNumber)
    }
    default { Write-Host '已取消，未连接。'; exit 0 }
}

$client = [Net.Sockets.TcpClient]::new()
$needsOff = $false
try {
    $connection = $client.ConnectAsync([Net.IPAddress]::Parse($address), $port)
    if (-not $connection.Wait(2000)) { throw '连接超时，请检查网线和网段。' }
    $stream = $client.GetStream()
    $stream.WriteTimeout = 300
    Invoke-BoardExchange 'HELLO' 'HELLO 8TO1 0.1.0'
    Invoke-BoardExchange 'VERSION' 'VERSION 8TO1 0.1.0'
    Invoke-BoardExchange 'STATUS' 'STATUS IDLE 0 0 0'
    $sequence = 0
    foreach ($slot in $slots) {
        $sequence++
        $target = "$sequence $slot 0"
        $needsOff = $true
        Invoke-BoardExchange "SELECT $target" "READY $target"
        Start-Sleep -Milliseconds 250
        Invoke-BoardExchange 'STATUS' "STATUS READY $target"
        Invoke-BoardExchange 'OFF' 'OFF'
        Invoke-BoardExchange 'STATUS' 'STATUS IDLE 0 0 0'
        $needsOff = $false
    }
    Write-Host '通信核对通过。已检查选路数' $slots.Count '。请另行核对实物波形与通路。' -ForegroundColor Green
} catch {
    Write-Host ('停止  ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
} finally {
    if ($needsOff) {
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes('OFF' + [char]10)
            $stream.Write($bytes, 0, $bytes.Length)
        } catch { Write-Host '发送 OFF 失败。' }
        Write-Host '关断状态未确认，停止接入负载并由硬件人员检查。' -ForegroundColor Yellow
    }
    $client.Dispose()
}
