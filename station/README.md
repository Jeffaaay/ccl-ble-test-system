# CCL 三机联调 0.4.20

## 现场电脑

一号机保存「蓝牙与电压联测」后进入[一号机产线工作台](docs/M1-WebSocket.md)，配置八片共用的 V 和 dBm 限值。新建配置的 PLC 和第九路独立复核（射频口默认 RF2.4）默认用普通 TCP 文本，端口分别为 8766、8767。复核源 IPv4 留空时只开启 PLC 端口。喷码默认关闭。PLC 首测缺测槽回 1，启用喷码时按原槽位发送跳过指令。八槽全部缺测时回 11111111，整批不喷码。PLC 仍需确认原八位。

二号机在设备设置选择每槽 2 码，保存后进入[二号机产线工作台](docs/M2-WebSocket.md)。新建配置默认用普通 TCP 文本，PLC 端口 8000、扫码端口 8001。扫码默认逗号分隔，仅预览，不入队。正式模式每行一件，支持 NoRead、单码和双码。缺码、重码、单路无效或电检越限均按槽判 NG（1）。软件不自动识别缺电池。八路回包完整且全无效时回八个 1 并提示核查。仪表报文异常或通信故障时保持 HOLD。二号机发送八位结果后自动结束本批，PLC 无需回复 ACK。未收齐结果时停止放行，核对原批，勿重复发 1。处理完上批并关闭服务后，可在「扫码队列」清空所有待测项，历史记录和 CSV 保留。

两个工作台默认不监听。普通 TCP 只用于可信隔离网络，保存前须填写对应的 PLC 或扫码端源 IPv4。各接口可独立切换到 WebSocket，PLC 还可选普通 TCP 二进制。升级不切换已有设置，旧配置缺少协议字段的接口沿用 WebSocket。外部触发真实测量需本机授权。

总包主入口为「启动测试.cmd」，直接进入设备设置与现场测试。「调试工具.cmd」保留以下旧菜单。全设备诊断与现场批次分开存档，参见[现场先看](docs/现场先看.txt)。

在 [windows](../windows/) 找到 `CCL-Field-v0.4.20-Windows-x64.zip`，完整解压到新目录，保留 `_internal`。旧设置和历史结果保留在原处。启动 `CCL-Field.exe`，选 0 做离线自检。一号机先核对[八选一实板并空载测试](../tools/flash8/先看这里.txt)。三机操作步骤见[现场先看](docs/现场先看.txt)和[技术说明](docs/技术说明.txt)。

| 菜单 | 用途 | 注意 |
|---|---|---|
| 1 | JS320 独立采集 | 一台即可，先用已核实的直连接线 |
| 2、3 | 一号机切换板通信、选通与测量 | 连接会全关，核对实物、固件及接线后才能用 |
| 4、5 | CMP180 单片、一号机联测 | 允许复位专用仪器才可执行，当前逐片测三频道 |
| 6 | HP3561-12H 八路电压和内阻 | 须确认现场端口支持 ASCII SCPI |
| 7 | CMW100 手工录入 | 自动采集用菜单 9 选三号机，须核对 [CMW100 控制电脑的接口](docs/CMW100.md) |
| 8 | 三机离线网页 | 仅模拟，数据与实测记录分开 |
| 9 | 三机现场网页 | 一次选择本机，可测一号机射频、电压或联测，二号机[电检及补码](docs/HP3561.md)，三号机射频和扫码 |
| 10 | 本机现场记录 | 按批号或条码查询 |
| 11 | 八选一板首次配置 | 新配置下核对固件和空闲状态，绑定 P6 的一台 JS320 |

`8TO1 0.1.0` 用一台 JS320 依次测 1–8 路，跳过空槽。仅旧双输出板使用 `2EN 0.1.1`，每台仪器只测接线对应的组，A 组 1–4，B 组 5–8。两种固件不能混刷。联调程序不会烧录板卡或贴标。一、二号机产线工作台可以向已连接的 PLC 网关回复结果。通信检查会关闭选通。单片复核和第九路比对见[一号机复核](docs/M1复核.md)。

## 从源码运行

下列命令在本目录执行。建议 Windows x64 和 Python 3.12。使用现场仪器前，先复制 settings.example.json 为 settings.json 并核准参数。请保留现有的 settings.json。初次离线自检无需填配置。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B -X utf8 field.py --self-test
.\.venv\Scripts\python.exe -B -X utf8 -m unittest discover -s tests
.\.venv\Scripts\python.exe -B -X utf8 field.py
```

调试子命令可用 `field.py m1 --help`、`field.py cmp --help`、`field.py hp --help`、`field.py cmw --help`、`field.py js --help`。每台机器的测试记录均应在本地保存，请勿上传现场配置、样品和结果文件。

## 模拟整线

`python -B -X utf8 -m ccl ui --open` 打开本地仿真台。仿真台的 PLC、产品、夹具、仪器和喷码流程均使用模拟数据，不会触发实机。参阅 [PLC 模拟握手](docs/PLC.md)、[射频判定](docs/CMP180.md)、[压降算法](docs/Pulse.md)。

## 构建 Windows 包

构建机使用上述依赖和 PyInstaller 6.22.3。在同一虚拟环境运行 `python -B -X utf8 package_field.py`。打包只采用空白模板，在 dist 下生成独立 ZIP 并在解压副本上检查离线功能。现有现场配置不参与打包。
