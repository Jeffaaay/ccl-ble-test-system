# 三号机开发交接 · 成品射频

[三机进度](../STATUS.md) · [CMW100 配置与实测命令](../station/docs/CMW100.md) · [v0.4.21 发布包](https://github.com/Jeffaaay/ccl-ble-test-system/releases/tag/field-kit-v0.4.21)

**第一个交付目标是核对单口读数。** 固定一片已知样品、一个射频口和一个广播频道，确认 CCL 与原测量软件选用相同的功率字段和补偿方式。取走样品后再测，确认不会沿用上一次的功率。

当前程序测成品发射功率，并把成品二维码绑定到原槽位。已有离线测试，尚缺现场 K06 实测闭环。三号机用 CMW100，一号机用 CMP180。两者的端口、命令和判定参数分别配置。

## 没有仪器时先跑这两个例子

已有开发环境可直接进入 `station`。首次接手时，在装有 Git 和 Python 3.12 的 Windows 电脑上打开 PowerShell，选一个新目录，按下列步骤准备[源码环境](../station/README.md#从源码运行)。

```powershell
git clone https://github.com/Jeffaaay/ccl-ble-test-system.git
Set-Location ccl-ble-test-system
git switch -c m3-cmw100
Set-Location station
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

以下两个示例只向临时目录写入测试记录，不连接设备。所有编号、功率和上下限均为演示数据。

**1. 模拟手工记录。** 把演示码和 −22 dBm 输入槽 1，物理端口为 RF1。此时没有功率判限。

```powershell
$py = '.\.venv\Scripts\python.exe'
$demo = Join-Path ([IO.Path]::GetTempPath()) ("ccl-m3-" + [guid]::NewGuid())
@('DEMO-M3-01', '-22') | & $py -B -X utf8 field.py cmw --manual --cycle 101 --slot 1 --ports 1 --channel 37 --field nominal_power_dbm --out $demo
```

预期 `MANUAL`、`HOLD`、退出码 1。打开输出目录的 `report.json`，应有 `errors: []`、`raw_dbm: -22.0`，原因为“仅采集，未给功率配方”。若有错误，先排查再回放。

**2. 原批次回放。** 使用同一份读数和二维码，加入仅供演示的功率窗口与零修正。

```powershell
$batch = (Get-ChildItem -LiteralPath $demo -Directory -Filter 'M3-101-MANUAL-*').FullName
& $py -B -X utf8 field.py cmw --replay "$batch/readings.json" --qr-file "$batch/codes.json" --cycle 101 --slot 1 --ports 1 --channel 37 --field nominal_power_dbm --power -30 -10 --correction-db 0 --out $demo
```

预期 `REPLAY`、槽 1 为 `OK`、退出码 0。两次记录各有独立目录，`handoff.json` 的 `preview_only` 均为 `true`。三号机这一流程不会向 PLC 发送结果或驱动贴标机。

## 现场先确认控制电脑

先让仪器负责人在控制电脑上打开 R&S 软件，确认能识别 USB 连接的 CMW100 K06，并记录 BASE、GPRF、BLUETOOTH 版本、LE 发射测量许可和可用接口。未核实前保持自动读取关闭。

| 现场能提供什么 | 选择的入口 |
|---|---|
| 已验证的 ASCII SCPI TCP 服务 | 核对服务地址、端口、完整 `*IDN?`、实例和接收路径，使用「设备设置 → 三号机 → 成品射频」。[配置字段与单口命令](../station/docs/CMW100.md) |
| 只有 VISA、HiSLIP 或现有厂商程序 | 先记录资源串、驱动版本和已成功的查询。命令行有 `--adapter` 接口，具体适配程序需另行核实。网页内置读取器只接受 ASCII SCPI TCP |
| 尚未确认远控接口 | 用「调试工具.cmd → 7」手工录入原软件读数。保留来源，待自动采集可用后对照 |

## 上机验收顺序

| 步骤 | 通过条件与留存内容 |
|---|---|
| 单口 | 确认独占仪器后再启用读取。程序会中止该实例的旧测量并重新配置。核对仪器身份、接头、接收模块、频率和衰减。对照同一频道的标称或峰值功率，记录两边差值，容差由工艺确认 |
| 移走样品再测 | 新批次无有效信号时应待核，不能复用上一片的功率。若仍有读数，保留本次和上次原始应答，检查射频隔离和选路 |
| 两片换位 | 使用两个可区分的样品和各自二维码。交换位置后按新位置扫码，核对样品、槽号、物理口和二维码，缺码或重码应待核 |
| 八口 | 按有料槽顺序逐槽测一个指定频道。逐口核对路径补偿和功率限值，验证空槽、超时和异常回包，记录各槽耗时与整批耗时。仪器已有衰减补偿时，该口软件修正必须为零 |

现场用 `Results/m23` 下对应的批次目录核查。`slot-1.scpi.json` 保存槽 1 的内置 SCPI 交互，`report.json` 保存逐槽判定和错误，`handoff.json` 仅供预览。现场地址、设备身份、二维码、原始日志及本机配置留在现场。仓库里只放脱敏结论和模拟用例。

## 开发入口和回归检查

| 任务 | 入口 |
|---|---|
| 配置与选路 | [设备设置](../station/ccl/setup.html) 的 `third()`、[配置保存](../station/ccl/desk.py)、[测量配置模板](../station/config/cmw.example.json)、[槽位和判限模板](../station/config/stations.example.json) |
| 核对 SCPI 读数 | [cmw_live.py](../station/ccl/cmw_live.py) 的 `load_profile`、`measure`、`_capture`、`_power`。核对一次请求对应一次新读数，六字段中可靠性码应为 0 |
| 批次、扫码和回放 | [live_panel.py](../station/ccl/live_panel.py) 和 [m23_live.py](../station/ccl/m23_live.py) 的 `_power`、`_validate_reading`。这两处有共用逻辑，改动后同时回归二号机 |
| 外部适配器 | [m23_live.py](../station/ccl/m23_live.py) 的 `_adapter`。每次从标准输入读取 JSON 请求，标准输出返回一个 JSON 对象。回传相同的请求号、批号、槽位与端口，保留原始应答。见[适配器测试](../station/tests/test_m23_live.py) |

在同一 PowerShell 窗口、同一 `station` 目录运行。基线 `b16c22d` 本地通过 10、25、15 项，包含模拟回包、本机 TCP 回环以及二、三号机共用流程。实机验收需另记。

```powershell
& $py -B -X utf8 -m unittest discover -s tests -p test_cmw_live.py
& $py -B -X utf8 -m unittest discover -s tests -p test_m23_live.py
& $py -B -X utf8 -m unittest discover -s tests -p test_live_panel.py
```
