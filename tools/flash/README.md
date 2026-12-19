# CCL 2EN 切换板 · Windows 烧录指南

此工具只适用于旧板 2EN。八选一板请使用 [8TO1 专用固件及烧录工具](../flash8/先看这里.txt)。

**仅供停机后的空载双使能样板使用。** 先打开同目录的 **START-HERE.html**。目标为 STM32F103C8T6。请硬件人员用最终 PCB 网表或完全断电后的通断测量核对以下两组。

- PA3 同时连接 U18 和 U19 的第 2 脚，PA4 已断开原使能线。
- PA8 同时连接 U20 和 U21 的第 2 脚，PB5 已断开原使能线。

如果仍有四根独立使能线、引脚不同或接线未核实，请停止。芯片 ID 和容量无法识别实板接线。不要短接 MCU 输出。

## 现场操作

1. 将发布 ZIP 完整解压至新目录，如 `C:\CCL\2EN`。确认同一目录有 `Flash-2EN.cmd`、`Flash-2EN.ps1`、`CCL-Switch-2EN-PA3-PA8-v0.1.1.hex` 和 `CCL-Switch-2EN-PA3-PA8-v0.1.1.hex.sha256`。请使用可信发布包。校验值用于发现损坏。
2. 确认电脑装有 [ST 官方 STM32CubeProgrammer](https://www.st.com/en/development-tools/stm32cubeprog.html) 和 ST-LINK 驱动，关闭占用探头的 IDE 和烧录软件。只接一只 ST-LINK 和一块目标板。写入会覆盖原程序。需要保留原程序时先停下并按现场要求备份。
3. 断电，断开标签、测量仪器和其他外接负载。按板图将 **CN2** 的 SWDIO、SWCLK、GND 和目标电压参考接到探头的对应信号，确认方向和供电，再给目标板独立上电。请勿把板电源接入调试信号，不要同时从探头和板电源供电。CN2 没有 NRST，脚本使用软件复位。
4. 双击 **Flash-2EN.cmd**。核对屏幕上的版本、校验值和唯一探头序列号。确认实板满足上述条件后输入 **2EN-PA3-PA8** 并回车。直接回车即取消。操作中保持接线和供电不变。
5. 等待绿色「成功」。断电、拔下探头，按图连接独立测试网。确认上电默认全关后，用装有 Python 3.10 或更高版本的电脑打开 **bench\Test-2EN.cmd**，先选 1。应收到 `HELLO 2EN 0.1.1` 和 `STATUS IDLE 0 0 0`。
6. 继续空载核对选路和失联关断，确认使能信号、地址波形符合图示。完成已知电压逐槽验证后再接标签。写入校验本身无法证明接线、时序或测量精度。

## 遇到停止提示

- **校验失败**　重新获取完整发布包，保留原始校验文件。可在解压目录的 PowerShell 运行 `powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\Flash-2EN.ps1 -CheckOnly`，仅核对文件，不启动烧录器。
- **找不到工具**　默认使用 `%ProgramFiles%\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe`。若装在其他目录，可把环境变量 `CCL_CUBEPROGRAMMER_CLI` 设置为该程序的完整路径，再从同一环境启动脚本。系统策略阻止运行时请联系现场管理员。
- **探头或芯片识别失败**　检查驱动、SWD 接线、目标供电、探头数量及工具输出。脚本要求唯一的 24 位十六进制探头号、芯片 ID `0x410` 和 64 KB Flash。工具输出格式不兼容时也会停止。
- **写入或验证失败**　保存窗口输出，隔离样板。可能已部分写入，请不要直接接入设备。脚本按 [ST 命令行说明](https://dev.st.com/stm32cube-docs/prog/2.24.0/en/docs/markup/CubeProg_Command_Lines.html) 仅请求写入 HEX 覆盖的区域、校验与复位，无整片擦除、解除保护或修改选项字节命令，也不会自动重试。
