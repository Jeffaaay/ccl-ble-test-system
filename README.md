# CCL 蓝牙标签测试 · 三机联调

**[Windows x64 联调包 v0.2.1](https://github.com/Jeffaaay/ccl-ble-test-system/raw/refs/heads/main/windows/CCL-Field-v0.2.1-Windows-x64.zip)** · [现场说明](station/docs/现场先看.txt) · [源码与测试](station/)

已在本仓库 main 分支、工作区干净的电脑执行 `git pull --ff-only origin main`。首次使用可在空目录上一级执行 `git clone https://github.com/Jeffaaay/ccl-ble-test-system.git`。如有本地修改、分支不同或同名目录冲突，先保留现状，在新目录克隆。

拉取后，`windows/` 里已有可运行程序的 ZIP。解压到新目录后双击 `CCL-Field.exe`，选 0 做离线自检。只下载或更新无需启动硬件。旧目录的程序、配置和结果不会自动迁移。不要把现场设置和数据推回仓库。

一号机客户端可识别 A01 和 2EN。下方烧录工具仅用于 A01。**不要把 A01 固件烧到两使能的板子上。** 本次联调更新无需烧录。

## JS320 独立电压测试

请重新下载 v0.1.1，解压到新文件夹。已修复有效采样率为 1 MHz、采样编号步长为 16 时误报 0 点的问题。

**[下载 JS320 测试包 · Windows 64 位](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/js320-v0.1.1/CCL-JS320-USB-Windows-x64.zip)**　[v0.1.1 发布说明](https://github.com/Jeffaaay/ccl-ble-test-system/releases/tag/js320-v0.1.1) · [操作说明与源码](tools/js320/)

现场直接下载上面的 ZIP，无需安装 Git 或 Python。只测 USB 采集时，不用接切换板、标签或 CMP180，也不用烧录。

1. 将 ZIP **全部解压**，保留 `_internal` 文件夹。
2. 沿用已验证的独立测试接线，用 USB 连上一台或两台 JS320。先关闭其他正在读仪器的软件。
3. 双击 **`Test-JS320.exe`**，核对显示的序列号和实际连接的仪器数量。
4. 将 `Results` 里新生成的 ZIP 私发给软件同事。即使显示 ERROR 也请回传。没生成文件时请发报错截图。

每台独立采集 200 ms，结果包含摘要、波形图和 CSV。采集完整只说明收到了连续的电压数据。八路切换和标签合格判定另行验证。

---

## 切换板空载测试

**只适用于四根独立使能线的 A01 板。** 同组正负开关共用一根使能线的板子请勿使用下方固件。走线未核实时请先暂停烧录。

## A01 · 四使能板专用

**[下载旧版 A01 四使能切换板专用包](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/v0.1.0/CCL-Switch-A01-v0.1.0-Quickstart-Windows.zip)**　[发布页与校验值](https://github.com/Jeffaaay/ccl-ble-test-system/releases/tag/v0.1.0)

下载和烧录不需要 GitHub 账号或编译器。选文件名带 **Quickstart** 的 ZIP，右键「全部解压」，先打开 **`START-HERE.html`** 看接线图。首测只用一块板，先让电脑收到回复，再看开关动作。**暂不接产品、电池、JS320、CMP180 或 PLC。**

## 1 · 先认板

适用 STM32F103C8T6、W5500、四根独立 EN 的 A01 板。EN 就是模拟开关的开关信号。A 组管第 1–4 路，B 组管第 5–8 路。每组都有一颗切正线的芯片和一颗切负线的芯片。

| 核对 A01 走线 | 正线开关的 EN | 负线开关的 EN |
|---|---|---|
| A 组 | U3 的 PA3（13 脚）→ U18 第 2 脚 | U3 的 PA4（14 脚）→ U19 第 2 脚 |
| B 组 | U3 的 PA8（29 脚）→ U20 第 2 脚 | U3 的 PB5（41 脚）→ U21 第 2 脚 |

四根独立线由程序成对控制。“共用 EN”指同组两颗开关的 EN 都由同一个 MCU 引脚控制。与测量正负极短接、两组共地无关。**无需改线，禁止把两个 MCU 输出脚短接。** 用实板对应网表核对，或让硬件人员完全断电后测通断。版本不明、已合并、引脚不符都先停下。烧录器读到的芯片型号无法判断走线。

## 2 · 准备电脑和供电

- Windows 安装 [STM32CubeProgrammer](https://www.st.com/en/development-tools/stm32cubeprog.html)、[ST-LINK 驱动](https://www.st.com/en/development-tools/stsw-link009.html) 和 [Python 3.10 或更高版本](https://www.python.org/downloads/windows/)。无需额外 Python 包。
- 板子断电，先找连接器的 **1 脚标识**。下表按原理图脚号列出，不能按照片左右猜。先确认样板标称电压与极性。CN3、P6、P8 全部留空。

| 板上位置 | 另一头接哪里 |
|---|---|
| CN1 第 1、2 脚 | 图示直流 **+12 V、GND**。用经确认的限流电源，禁止接 24 V |
| CN2 第 1 脚 | 板上 3.3 V → ST-LINK 的 **VTref / VAPP 参考输入**。探头上的 3.3 V 或 5 V 电源输出不能接这里 |
| CN2 第 2、3、4 脚 | 依次接 ST-LINK 的 **SWDIO、SWCLK、GND**。CN2 无 NRST |
| J1 | 电脑独立有线网口，普通网线直连，或经隔离的非供电交换机 |

第一次先只接 CN1 验证供电。硬件人员确认 CN2 第 1 脚对第 4 脚约 3.3 V，断电后再接 CN2。ST-LINK 通过 USB 接电脑。探头型号不同，按信号名核对其说明书。只有电源输出、找不到参考输入时先停下。

## 3 · 烧录

只接一只 ST-LINK 和一块板。接好后给板上电，关掉其他占用探头的软件。**写入会覆盖原固件，需要保留时先备份。** 双击 `Flash-A01.cmd`，核对版本和板型后输入 `A01-4EN` 回车。等显示绿色「成功」。若停止，先看[烧录排查](tools/flash/README.md)，不要强制清除保护或整片擦除。

## 4 · 网线连接和第一次回复

1. 断电后拔下烧录器，接好 J1 网线，重新上电。先检查四根 EN 上电保持低电平。
2. 在电脑按 Win+R，输入 `ncpa.cpl`，右键测试用的以太网 → 属性 → Internet 协议版本 4。记下原设置。独立网卡可设 `192.168.8.100`，掩码 `255.255.255.0`，网关和 DNS 留空。别改远程桌面正在使用的网卡。
3. 板子固定为 `192.168.8.180`，端口 TCP `5500`。板卡只接受一个客户端，协议不带认证，仅供隔离测试网。
4. 双击解压目录里的 **`bench\Test-A01.cmd`**，选 **1**。应看到以下两行。

```text
HELLO A01 0.1.0
STATUS IDLE 0 0 0
```

收到这两行，电脑和板子就能对话了。若超时，检查 J1 链路灯、网卡地址和端口是否被其他程序占用。出现 FAULT、意外选通或没有 OFF 时停止测试，隔离负载并核查实板。

## 5 · 空载试切换

保持 CN3、P6、P8 空着。每次重开菜单，只执行一项。硬件人员用逻辑分析仪对板上 GND 观察四根 EN。先确认默认全低，选通约 250 ms 后应回到低电平，普通万用表可能看不清。

| 菜单 | 选哪一路 | 应看到的回包或动作 |
|---|---|---|
| 2 | 只选 1 | `READY 1 1 0 → OFF`，仅 U18、U19 使能 |
| 3 | 只选 5 | `READY 1 0 5 → OFF`，仅 U20、U21 使能 |
| 4 | 同选 1 和 5 | `READY 1 1 5 → OFF`，两组使能后全关 |
| 5 | 连续四轮 | 1+5、2+6、3+7、4+8，每轮都有 OFF |

确认四轮时还要看地址线。两组各自的 A1/A0（PA1/PA0、PB1/PB0）在使能期间依次为 00、01、10、11。**READY 只说明程序完成选路。** 现场请保留终端输出和波形。空载正常后，再用已知信号核对 CN3 到 P6、P8 的实际通路和隔离，具体脚号见包内接线图。结束后恢复网卡设置。

## 需要源码时

```sh
git clone https://github.com/Jeffaaay/ccl-ble-test-system.git
cd ccl-ble-test-system
```

已有本仓库的同事可在本地 main 分支运行 `git pull --ff-only` 更新源码。需要直接运行的 EXE 或烧录用的 HEX，请按上面的测试项目选择下载包。GitHub 的 Code → Download ZIP 只包含源码。

[JS320 采集与测试](tools/js320/) · [固件构建及协议](firmware/stm32-switch/README.md) · [测试命令](tools/bench/README.md) · [ST-LINK/V2 引脚表](https://www.st.com/resource/en/user_manual/dm00026748-st-link-v2-in-circuit-debugger-programmer-for-stm8-and-stm32-stmicroelectronics.pdf#page=12) · [TMUX7308F 引脚与使能](https://www.ti.com/lit/ds/symlink/tmux7308f.pdf#page=3)

目前提供独立台架工具。切换板与 JS320 的联动、CMP180 射频、PLC 和喷码仍需整机联调。
