# CCL 蓝牙标签测试 · 三机联调

| 要做什么 | Windows 下载 | 第一步 |
|---|---|---|
| 测 JS320、切换板、CMP180、电池仪或记录 CMW100 读数 | [电脑联调程序 v0.2.2](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/field-v0.2.2/CCL-Field-v0.2.2-Windows-x64.zip) | 解压后双击 `CCL-Field.exe`，选 0 离线自检 |
| 给一号机的双使能切换板烧录程序 | [STM32 2EN 固件 v0.1.1 和烧录工具](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/field-v0.2.2/CCL-Switch-2EN-PA3-PA8-v0.1.1-Quickstart-Windows.zip) | 完整解压，先打开 `START-HERE.html` 核对实板 |

两份 ZIP 分开解压到新文件夹。保留原有配置、测试记录和 `_internal` 目录。**更新电脑程序不会改动板上的固件。** 单独测 JS320、CMP180 和电池仪无需烧录。

## 一号机怎么开始

1. **只测 JS320**。按[现场说明](station/docs/现场先看.txt)接好已核准的参考信号，选 1。每台应采到 200 ms、连续 200,000 点。单台可以先测。这一步不切换通道。
2. **核对板型**。请硬件人员核实 PA3 共控 U18 和 U19，PA8 共控 U20 和 U21，PA4 和 PB5 已与原使能线断开。四根独立使能线或接线不明时请停下。板上已装 `2EN 0.1.1` 就不用再烧。需要写入时先断开产品、仪器和外接测试信号，按[空载烧录说明](tools/flash/README.md)操作。
3. **检查网口**。确认已安装对应固件，按现场说明填写 `settings.json`，选 2。连接时会关闭两组开关。应收到 `HELLO 2EN 0.1.1` 和 `STATUS IDLE 0 0 0`。收不到回复先检查网口链路和 IP，版本不符时停止。
4. **测选通**。先完成[空载验证](tools/bench/README.md)，再用可区分的已知信号核对实际槽位。选 3 测电压。一台 JS320 只测接线对应的组，A 组 1–4，B 组 5–8。选 4 单测 CMP180，两项通过再选 5 做一号机联测。

二号机选 6 测 HP3561-12H 八路。三号机选 7 手动记录 CMW100 实测结果。当前程序不控制 PLC、喷码或贴标。现场配方、测试记录和设备信息请留在本机。

## 用 Git 更新

已有本仓库的电脑先确认在 `main`、工作区干净且 `origin` 指向本项目，再执行 `git pull --ff-only origin main`。首次下载执行 `git clone https://github.com/Jeffaaay/ccl-ble-test-system.git`。已有本地改动时请保留原目录，另选新目录克隆。

在 [windows](windows/) 找到上面两份 ZIP，按需解压。用 `Get-FileHash .\windows\*.zip` 核对 [SHA256SUMS](windows/SHA256SUMS)。不要直接从源码目录调用烧录脚本。

[联调程序源码与测试](station/) · [STM32 固件与通信协议](firmware/stm32-switch/) · [JS320 采集工具](tools/js320/)
