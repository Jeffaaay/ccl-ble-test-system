# CCL 蓝牙标签测试 · 三机联调

**用 WorkBuddy 烧一号机**　先看[板型对照和可复制指令](windows/README.md)。当前入口为 `windows\Flash-M1-8TO1-PA3.cmd`。默认仅检查文件。二、三号机使用电脑程序即可。

| 下载 | 第一步 |
|---|---|
| [一号机八选一板固件 8TO1 v0.1.0 与烧录工具](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/field-v0.2.3/CCL-Switch-8TO1-v0.1.0-Quickstart-Windows.zip) | 核对实板，按包内《先看这里》空载烧录和逐路检查 |
| [三台机共用电脑程序 v0.2.3（Windows x64）](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/field-v0.2.3/CCL-Field-v0.2.3-Windows-x64.zip) | 每台电脑各解压一份，双击 `CCL-Field.exe`，选 0 离线自检 |

两个 ZIP 分别完整解压到新目录。保留旧配置和测试记录。更新电脑软件不会烧录板卡。现场接线、参数与操作见[现场先看](station/docs/现场先看.txt)。

## 一号机，一台 JS320 顺序测八路

1. **先核实板型。** 断电核对 U18 和 U19 共用 PA3 使能，PA0、PA1、PA2 接三根地址线。若接法不同或有飞线，先停下核实。旧板双输出 2EN 的固件不能用于此板。
2. **先空载。** 断开产品、仪器和外接测试信号，按[烧录说明](tools/flash8/先看这里.txt)运行 `Flash-8TO1.cmd`。完成后运行 `Test-8TO1.cmd`，选 1 应看到 `HELLO 8TO1 0.1.0` 和 `STATUS IDLE 0 0 0`。再选 2 空载逐路检查。
3. **再接 JS320。** 请硬件人员确认 R187 实装和测量负端接地兼容，断电按现场说明接 P6。新电脑包选 11 核对板卡并绑定一台 JS320。选 3 用可区分的已知信号核对第 1、5 路，交换信号复测，再逐路核对全部八路。仅收到选通回复无法证明实际通路正确。
4. **最后联测。** 核准现场射频参数及复位权限后选 4 单测 CMP180，通过后选 5 联测。先测一片，再核对不同槽位的蓝牙 ID。

## 三台机各自试机

选 8 可打开离线模拟网页。**实机用 9**，按提示选择当前机号，先核准配方、接线与设备独占条件。选 10 按批号或条码查本机记录。

| 机号 | 现场网页功能 | 需要核对 |
|---|---|---|
| 1 | CMP180 单测、切换板与 JS320 电压、两项联测 | 通道映射、射频和压降配方、[单片复核](station/docs/M1复核.md) |
| 2 | HP3561-12H 八路电压和内阻、扫码及补码 | [仪表通信和槽位](station/docs/HP3561.md)，菜单 6 可独立调试 |
| 3 | CMW100 射频测量与扫码绑定 | [控制电脑的 SCPI 服务和接收路径](station/docs/CMW100.md)，菜单 7 可手工记录 |

HOLD 需人工核对。PLC、喷码和贴标仅预览，不向机构下发动作指令。现场配方、测试记录和设备信息留在本机。

## 用 Git 更新

已有本仓库的电脑先确认在 `main`、工作区干净且 `origin` 指向本项目，再执行 `git pull --ff-only origin main`。首次下载执行 `git clone https://github.com/Jeffaaay/ccl-ble-test-system.git`。已有本地改动时请保留原目录，另选新目录克隆。

在 [windows](windows/) 找到上面两份 ZIP，按需解压。用 `Get-FileHash .\windows\*.zip` 核对 [SHA256SUMS](windows/SHA256SUMS)。不要直接从源码目录调用烧录脚本。

[联调程序源码与测试](station/) · [STM32 固件与通信协议](firmware/stm32-switch/) · [JS320 采集工具](tools/js320/)
