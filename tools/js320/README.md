# 一号机 JS320 独立电压采集

**[下载 Windows 64 位测试包](https://github.com/Jeffaaay/ccl-ble-test-system/releases/download/js320-v0.1.1/CCL-JS320-USB-Windows-x64.zip)** · [发布记录](https://github.com/Jeffaaay/ccl-ble-test-system/releases/tag/js320-v0.1.1)

全部解压后双击 `Test-JS320.exe`。把 `Results` 里最新的 ZIP 私发给软件同事，里面有仪器序列号和原始波形，请勿上传到公开仓库。

现场按[操作说明](先看这里.txt)运行。程序只控制 JS320 的 USB 电压流，不连接切换板、PLC 或射频仪。两台同时接入时各录一份数据，按序列号区分，不根据 USB 顺序分配 A/B。每台的时间轴独立，不保证首点对齐。

## 开发与验证

Windows x64、Python 3.12，建议使用独立虚拟环境。以下命令在本目录运行，测试和打包都不访问硬件。

```powershell
python -m pip install numpy==2.5.5 pyjoulescope_driver==2.5.9 pyinstaller==6.22.3
python -B -m unittest discover -s . -v
python -B js320_test.py --self-test
python -B package_windows.py
```

双击打包后的 `Test-JS320.exe` 即可实测。开发时也可运行 `python js320_test.py`。要限定必须识别的两台，用实际序列号替换 `--serial UNIT1 --serial UNIT2` 的示例值。缺任意指定序列号会报错。指定 `--output` 可改变结果目录。模拟必须显式传入 `--self-test`，不会在实测失败时自动启用。退出码 0 表示采集或自检完整，1 表示采集异常，2 表示参数或保存失败。

采用 [Joulescope 官方驱动](https://docs.joulescope.com/en/software/joulescope_driver/getting_started.html) 的 restore 模式，读取原有电压流状态，退出时只关闭程序自行启动的流。按[采样数据格式](https://docs.joulescope.com/en/software/joulescope_driver/streaming_topics.html)检查电压通道、采样率、抽取倍数和连续编号。收到完整窗口后检查非有限值。原始文件记录每个采样点相对首点的微秒数和伏特值，允许 0 V。失败时不输出半截波形。

本程序供独立台架检查。后续八路联调还需要确认实物 A/B 接线、绑定仪器序列号、对齐选通后的有效采样窗口，验证每轮读到的是对应槽位的数据。
