# STM32F103C8T6 · 八选一和双组切换板

烧录前按实板网表和完全断电后的通断测量核对板型。两种固件都使用相同的 MCU 和网口。握手显示已烧录的程序版本，不能证明实板走线。接线不符或不明时停止试机。

| 板型 | 识别要点 | 构建命令 | 镜像 |
|---|---|---|---|
| 8TO1 0.1.0 | U18 和 U19 共用 PA3，PA2 接两颗芯片的 A2，单台 JS320 走 P6 | `python -B build.py --board 8TO1` | `build-8to1/CCL-Switch-8TO1-v0.1.0.hex` |
| 2EN 0.1.1 | PA3、PA8 分别控制两对开关，P6 和 P8 分组输出 | `python -B build.py --board 2EN` | `build/CCL-Switch-2EN-PA3-PA8-v0.1.1.hex` |

## 构建

使用 Python 3.10+ 和 Arm GNU Toolchain（本机验证版本 14.2.Rel1）。构建和 ARM 仿真均须明确指定 `--board`。现场用[预编译包和 WorkBuddy 入口](../../windows/)，无需编译。首次下载 FreeRTOS-Kernel V11.2.0、STM32F1 HAL v1.1.10、CMSIS Device F1 v4.3.5 和 CMSIS 5.9.0。每次构建核对四个 ZIP 的 SHA256，已缓存可离线使用。两版独立目录各含 HEX、BIN、ELF、校验值、链接映射和依赖许可证。

## 8TO1 硬件对应

按 `4-1.pdf` 第 2 页和第 5 页（图框 Sheet 6）核对。该图只有一对测量输出。将双组板输出并线不会改变其地址译码，双组板不可直接烧此版。

| 功能 | 对应线路 |
|---|---|
| 地址 | PA0、PA1、PA2 对应 SEL0、SEL1、SEL2，分别接 U18、U19 的 A0、A1、A2（第 1、16、15 脚） |
| 共用使能 | PA3 接 EN_POS，同时接 U18 和 U19 的第 2 脚。PA4 标 EN_NEG，固件保持无上下拉输入 |
| 输入 | CN3 的 1、2 脚为 CH1 正负，依次排列到 15、16 脚为 CH8 正负 |
| 输出 | P6 第 1 脚为 MEAS+，第 3 脚为 MEAS−，第 2 脚图中未接。MEAS− 经 R187 标示的 0 Ω 接板地，核实装配和参考地后再接仪器 |
| 通信与烧录 | W5500 和 CN2 的引脚与下表一致。PA8、PB0 和 PB1 不参与选路 |

上电先将 PA3 拉低，地址清零。PA3 高时按 [TI TMUX7308F 数据手册表 9-1](https://www.ti.com/lit/ds/symlink/tmux7308f.pdf#page=38) 选通。示波器或逻辑分析仪观察 PA2、PA1、PA0，从第 1 路到第 8 路应依次看到 `000 001 010 011 100 101 110 111`。换地址时 PA3 必须为低。收到 OFF、超时或故障后 PA3 应回到低，地址可以保留上次值。先空载检查逻辑，再按通道分别验证正负两条模拟通路和未选路隔离。

## 2EN 硬件对应

| 项目 | 接线 |
|---|---|
| A 组 | CH1–4 → P6，A0/A1 为 PA0/PA1，PA3 同时连接 U18、U19 的第 2 脚 |
| B 组 | CH5–8 → P8，A0/A1 为 PB0/PB1，PA8 同时连接 U20、U21 的第 2 脚 |
| 停用脚 | PA4 和 PB5 保持无上下拉输入。不要把两个 MCU 输出脚短接 |
| W5500 | SPI2，PB13/14/15，片选 PB9，复位 PB6，INTn PB7。PB12 留给屏幕 |
| 调试 | CN2 的 SWDIO、SWCLK、地与参考电压。保留 SWD |

A2 由硬件接地。两组地址均从 0 到 3。固件用一次 GPIOA BSRR 写入同时控制两组使能。上电默认关闭依靠实板已有的使能下拉及软件尽早关断。先用示波器确认上电、换地址和关断后 PA3、PA8 均保持低电平，再检查各组的选通和隔离。

## 程序与失效处理

两版采用 HSI/2 × 12 得到标称 48 MHz，APB1 为 24 MHz、TIM2 为 48 MHz，SPI2 为 6 MHz。未启用 OLED、UART 或远程升级。

- SwitchTask 优先级 3，384 个栈字。只在此任务选通。先全关，再等约 1 ms，改地址，等约 1 ms，成对使能，等至少 201 个 100 µs 计数步后标记就绪。软件检查和调度会带来额外时间。开始到就绪若拖到约 50 ms 仍未完成，转故障。以上是首板起点。
- NetworkTask 优先级 2，768 个栈字，独占 SPI2。PB7 中断唤醒，最长约 5 ms 再查一次连接和收发状态，等待选路时约 1 ms。解析命令后用单项静态队列和切换任务交换结果。选路进行时仍接收 OFF，不在网络任务里等待 20 ms。
- 从接受合法选择、全部关闭时开始启动 TIM2 单次计时。总计约 1 秒，含切换和稳定等待。优先级 1 的超时中断用 BSRR 关闭所有使能并锁故障，不调用 RTOS。写入使能时仅短暂屏蔽中断并复查计时器及故障。正常通断状态由任务维护。任务间通信不畅时保持关闭并复位。
- 仅在网络循环仍有进展时由 SwitchTask 喂独立看门狗。连接断开或网线拔出在检测到后关断，远端静默丢线以 TIM2 兜底。软件保护有中断和硬件延迟。固件没有硬件急停或模拟量反馈功能。每次实测都要验证关断，不能把通信应答等同于通断证据。

## 电脑协议

板端固定 `192.168.8.180/24`，TCP 5500，单客户端。MAC 根据 MCU UID 派生。IP 在 `src/main.c` 配置，网关取同网段 .1。只在受控台架网使用，协议无认证。测试电脑使用不同的同网段地址。禁止把两块同 IP 样板接到同一网段。

ASCII，每条结尾 LF，输入也接受 CRLF。一次一问一答，不批量排队。核对握手与预期板型相符后才发送选路命令。

### 8TO1

`SELECT 序号 槽位 0` 仅接受槽位 1 至 8，末位必须为 0。例子从第 1 路切换至第 8 路。

| 请求 | 正常应答 |
|---|---|
| HELLO | HELLO 8TO1 0.1.0 |
| VERSION | VERSION 8TO1 0.1.0 |
| STATUS | STATUS IDLE 0 0 0 |
| SELECT 1 1 0 | READY 1 1 0 |
| STATUS | STATUS READY 1 1 0 |
| OFF | OFF |
| SELECT 2 8 0 | READY 2 8 0 |
| STATUS | STATUS READY 2 8 0 |
| OFF | OFF |

### 2EN

第二、三个数字是 A、B 槽位，0 代表本组关，双 0 用 OFF。

| 请求 | 正常应答 |
|---|---|
| HELLO | HELLO 2EN 0.1.1 |
| STATUS | STATUS IDLE 0 0 0 |
| SELECT 1 1 5 | READY 1 1 5 |
| STATUS | STATUS READY 1 1 5 |
| OFF | OFF |
| SELECT 2 0 6 | READY 2 0 6 |
| OFF | OFF |
| VERSION | VERSION 2EN 0.1.1 |
| RESET_FAULT | RESET_FAULT |

### 两版共用规则

新连接先全关，3 秒内握手。每个连接从序号 1 连续递增。正常测试必须先 OFF 再选下一路。可在等待 READY 时发 OFF 取消，遇到回包次序不确定就舍弃本轮并断开。已提交给网口的消息仍可能迟到。OFF 不清故障，RESET_FAULT 先关断再清故障，需显式发新请求才能选通。每次出错先确认全关，再新建连接。未完成的半行或待回包超过约 200 ms 将终止会话。

## 验证

在本目录执行以下命令。前两组为宿主 C 编译器示例，Windows 可用 MSVC 开发者命令行的 `cl /std:c11 /W4 /WX /Iinclude` 替代 cc 参数。

```sh
cc -std=c11 -Wall -Wextra -Werror -DCCL_BOARD_8TO1 -Iinclude tests/control_test.c src/control.c src/protocol.c -o build-8to1/control_test
./build-8to1/control_test
cc -std=c11 -Wall -Wextra -Werror -Iinclude tests/control_test.c src/control.c src/protocol.c -o build/control_test
./build/control_test
cc -std=c11 -Wall -Wextra -Werror -Iinclude tests/net5500_test.c src/net5500.c -o build/net5500_test
./build/net5500_test
python -m pip install unicorn==2.1.4 pyelftools==0.32
python -B tests/arm_smoke.py --board 8TO1
python -B tests/arm_smoke.py --board 2EN
python -B -m unittest discover -s ../../tools/bench
```

ARM 检查执行本次 ELF 中的 GPIO、状态机和超时处理函数，使用模拟寄存器、手动时间和中断，不覆盖真实 FreeRTOS 调度、W5500 电气通信、ST-LINK、探针或产品。台架需复核所有时序、通道隔离和供电。
