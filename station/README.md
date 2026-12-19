# CCL 三机联调 0.2.2

## 现场电脑

在 [windows](../windows/) 找到 `CCL-Field-v0.2.2-Windows-x64.zip`，完整解压到新目录，保留 `_internal`。旧设置和历史结果保留在原处。启动 `CCL-Field.exe`，选 0 仅做离线自检。切换板仅支持 `2EN 0.1.1`，请先核对[板卡接线](../tools/flash/README.md)。操作步骤见[现场先看](docs/现场先看.txt)和[技术说明](docs/技术说明.txt)。

| 菜单 | 用途 | 注意 |
|---|---|---|
| 1 | JS320 独立采集 | 一台即可，先用已核实的直连接线 |
| 2、3 | 一号机切换板通信、选通与测量 | 连接会全关，核对实物、固件及接线后才能用 |
| 4、5 | CMP180 单片、一号机联测 | 允许复位专用仪器才可执行，当前逐片测三频道 |
| 6 | HP3561-12H 八路电压和内阻 | 须确认现场端口支持 ASCII SCPI |
| 7 | CMW100 手工录入 | 命令行还支持回放和外部适配程序，未附实机驱动 |

只接一台 JS320 时仅测试其所在组。A 组对应槽位 1–4，B 组对应 5–8。联调程序不会替现场烧板，不会发送 PLC、喷码或贴标指令。通信检查会改变板卡选通状态。切换板固件须先单独核对。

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
