# CCL 三机联调 0.2.3

## 现场电脑

在 [windows](../windows/) 找到 `CCL-Field-v0.2.3-Windows-x64.zip`，完整解压到新目录，保留 `_internal`。旧设置和历史结果保留在原处。启动 `CCL-Field.exe`，选 0 做离线自检。一号机先核对[八选一实板并空载测试](../tools/flash8/先看这里.txt)。三机操作步骤见[现场先看](docs/现场先看.txt)和[技术说明](docs/技术说明.txt)。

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

`8TO1 0.1.0` 用一台 JS320 依次测 1–8 路，跳过空槽。仅旧双输出板使用 `2EN 0.1.1`，每台仪器只测接线对应的组，A 组 1–4，B 组 5–8。两种固件不能混刷。联调程序不会烧录板卡，也不会发送 PLC、喷码或贴标指令。通信检查会关闭选通。单片复核和第九路比对见[一号机复核](docs/M1复核.md)。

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
