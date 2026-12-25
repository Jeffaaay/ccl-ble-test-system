# 一号机烧录与三台机的软件

现场转发只需 [CCL-Field.zip](https://github.com/Jeffaaay/ccl-ble-test-system/releases/latest/download/CCL-Field.zip)。解压后双击总包中的 `启动测试.cmd`。下面的命令适用于通过 Git 更新的仓库。

一号机八选一实板用 **M1-8TO1-PA3**。M1 指一号机，8TO1 指八选一，PA3 指使能脚。二、三号机用电脑程序，无需烧这块板。

| 实板 | 硬件人员断电核对 | 烧录文件与板卡回报 |
|---|---|---|
| **M1-8TO1-PA3**，本次使用 | PA2 接 U18、U19 的 A2，PA3 共控两颗 EN，八路共用 P6 | `CCL-Switch-8TO1-v0.1.0.hex` → `HELLO 8TO1 0.1.0` |
| 旧板 2EN，双四选一 | PA3、PA8 分组使能，1–4 路走 P6，5–8 路走 P8 | `CCL-Switch-2EN-PA3-PA8-v0.1.1.hex` → `HELLO 2EN 0.1.1`。仅留在历史包中 |

两版都有 PA3，都用 STM32F103C8T6。探头能识别芯片，握手能识别已写入的固件，实板走线要另行核对。如果改过飞线、接法不明或想保留原程序但尚未备份，请停在文件检查。

## 复制给现场 WorkBuddy

> 请把 https://github.com/Jeffaaay/ccl-ble-test-system 的 main 分支更新到本机。已有同一仓库、main 且工作区干净时用 `git pull --ff-only origin main`，否则保留旧文件，克隆到新目录。打开 windows/README.md，只按 M1-8TO1-PA3 办理。先在仓库根目录运行 `.\windows\Flash-M1-8TO1-PA3.cmd -CheckOnly`。文件检查通过后，等现场人员确认板型和空载条件，按下方命令打开可见的烧录窗口，由现场人员亲自确认覆盖。请报告烧录程序的退出码和写入校验结果。不要代输确认、解锁、全擦或换用其他固件。检查失败请停下并显示原始错误。

## 在仓库根目录执行

检查文件。此步骤不接触探头和板卡，可直接由 WorkBuddy 执行。看到 `HELLO 8TO1 0.1.0` 只表示压缩包里的固件身份正确。

```powershell
.\windows\Flash-M1-8TO1-PA3.cmd -CheckOnly
```

实板必须符合上表第一行。按[接线说明](../tools/flash8/先看这里.txt)停机、断开产品、JS320、射频仪和外部信号，核对供电和 SWD 接线。装好 STM32CubeProgrammer 和驱动，只接一个 ST-LINK、一块目标板。确认可以覆盖原固件后再执行。

```powershell
$process = Start-Process -FilePath .\windows\Flash-M1-8TO1-PA3.cmd -ArgumentList '-Flash' -PassThru -Wait
$process.ExitCode
```

在弹出的窗口中核对探头序列号和实板，由人输入屏幕提示的确认文字。写入会覆盖原程序。出现写入校验成功后保留截图，记下窗口显示的 `Test-8TO1.cmd` 路径，按键返回。未见成功、取消或返回码非 0 都应停下检查。

按[空载测试说明](../tools/flash8/先看这里.txt)断电拔探头、接测试网、再上电。打开上一步的 `Test-8TO1.cmd`，选 1 确认板上回报 `HELLO 8TO1 0.1.0` 和 `STATUS IDLE 0 0 0`，再选 2 跑八路。最后按[现场先看](../station/docs/现场先看.txt)核对 R187、接地与实际电压通路。

## 电脑软件

完整解压 `CCL-Field-v0.4.13-Windows-x64.zip`，各机运行 `CCL-Field.exe`。菜单 0 离线自检，9 现场网页，10 查记录，11 为一号机首次绑定八选一板和一台 JS320。电脑程序、固件各自有独立版本号。

只下载发布包、没有克隆仓库时，解压 `CCL-Switch-8TO1-v0.1.0-Quickstart-Windows.zip`，按包内说明使用 `Flash-8TO1.cmd`。两个入口使用同一份固件，选一个烧一次即可。
