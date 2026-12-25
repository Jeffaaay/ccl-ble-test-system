# CCL 蓝牙标签测试 · 三机联调

**v0.4.20 联调版 · [当前进展与验证范围](STATUS.md)**

一号机已把 CMP180 频偏波形校验扩展到联测和第九路复核。现场验证到 v0.4.19 的「仅验读码」，v0.4.20 已通过历史波形回放。八片两秒、双路并测、JS320 压降与 PLC 联动仍待验证。首次验证请保持 PLC 和喷码关闭。

**现场只下载一份 [CCL-Field.zip](https://github.com/Jeffaaay/ccl-ble-test-system/releases/latest/download/CCL-Field.zip)**。内含三台机共用的 Windows x64 电脑程序和一号机八选一固件。现场电脑不用安装 Git 或 Python。

1. 完整解压一次，打开 `CCL-Field`，先读《先看这里》。双击 `启动测试.cmd`，直接在本机网页配置、诊断或启动测试。「调试工具.cmd」保留原菜单。
2. 电脑程序、配置和历史记录都在 `Station`。更新时先停机备份，按总包内说明更新同一个目录。保留本机设置、查重库、`Results` 和 `data`。请只转发原始 ZIP。
3. 只有一号机使用 `M1-8TO1-PA3` 文件夹。更新电脑程序不会烧录。二、三号机直接使用电脑程序。

若已在用 Git，可按[板型对照和 WorkBuddy 指令](windows/README.md)操作。现场接线和参数见[现场先看](station/docs/现场先看.txt)。

## 一号机，一台 JS320 顺序测八路

1. **先核实板型。** 断电核对 U18 和 U19 共用 PA3 使能，PA0、PA1、PA2 接三根地址线。若接法不同或有飞线，先停下核实。旧板双输出 2EN 的固件不能用于此板。
2. **先空载。** 断开产品、仪器和外接测试信号，按[烧录说明](tools/flash8/先看这里.txt)运行 `Flash-8TO1.cmd`。完成后运行 `Test-8TO1.cmd`，选 1 应看到 `HELLO 8TO1 0.1.0` 和 `STATUS IDLE 0 0 0`。再选 2 空载逐路检查。
3. **再接 JS320。** 请硬件人员确认 R187 实装和测量负端接地兼容，断电按现场说明接 P6。新电脑包选 11 核对板卡并绑定一台 JS320。选 3 用可区分的已知信号核对第 1、5 路，交换信号复测，再逐路核对全部八路。仅收到选通回复无法证明实际通路正确。
4. **最后联测。** 核准现场射频参数及复位权限后选 4 单测 CMP180，通过后选 5 联测。先测一片，再核对不同槽位的蓝牙 ID。

## 三台机各自试机

现场可用「全设备诊断」检查各仪器，并在确认后实测和导出独立的诊断包。以下是可选的工程菜单。选 8 可打开离线模拟网页。选 9 打开传统实机入口，按提示选择当前机号，先核准配方、接线与设备独占条件。选 10 按批号或条码查本机记录。

| 机号 | 现场网页功能 | 需要核对 |
|---|---|---|
| 1 | CMP180 单测、JS320 单独测试、经切换板测电压、两项联测、[八路判定与第九路复核](station/docs/M1-WebSocket.md) | 通道映射、射频和压降配方、[单片复核](station/docs/M1复核.md) |
| 2 | HP3561-12H 八路电压和内阻、扫码及补码、[双码联测](station/docs/M2-WebSocket.md) | [仪表通信和槽位](station/docs/HP3561.md)，菜单 6 可独立调试 |
| 3 | CMW100 射频测量与扫码绑定 | [控制电脑的 SCPI 服务和接收路径](station/docs/CMW100.md)，菜单 7 可手工记录 |

HOLD 需人工核对。一号机支持独立的 PLC 和复核端口，喷码默认关闭，可按次授权。新建配置默认采用普通 TCP 文本。一号机 PLC 用 8766、第九路复核用 8767（复核源 IP 留空时不监听），二号机 PLC 用 8000、扫码用 8001（默认逗号分隔，仅预览）。各接口可独立选 WebSocket，PLC 还可选普通 TCP 二进制。升级保留已有配置。触发测量需本机授权。原 CCL1 和贴标仅预览。现场配方、测试记录和设备信息留在本机。

## 用 Git 更新

已有本仓库的电脑先确认在 `main`、工作区干净且 `origin` 指向本项目，再执行 `git pull --ff-only origin main`。首次下载执行 `git clone https://github.com/Jeffaaay/ccl-ble-test-system.git`。已有本地改动时请保留原目录，另选新目录克隆。

[windows](windows/) 保留两个独立构建输入和 [SHA256SUMS](windows/SHA256SUMS)，用于 Git 更新和单独调试。对外只分发总包。维护者更新两份输入中有变化的组件和校验值后，在仓库根目录执行下列命令。

```powershell
python -B tools/package_field_kit.py
python -B -m unittest discover -s tools/field_kit
```

测试通过后将 `dist/CCL-Field.zip` 作为对应提交的最新 GitHub Release 附件，保持文件名不变。确认下载校验值一致后替换同名转发包。请勿把使用过的现场目录或实际配置加入发布包。

[联调程序源码与测试](station/) · [STM32 固件与通信协议](firmware/stm32-switch/) · [JS320 采集工具](tools/js320/)
