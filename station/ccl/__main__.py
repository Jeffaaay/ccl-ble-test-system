import argparse
import json
import sys
import webbrowser
from pathlib import Path

from .model import DEFAULT_PROFILE, SCENARIOS, read_profile
from .station import Station
from .transport import SimulationPLC
from .web import Console

ROOT = Path(__file__).resolve().parents[1]


def main():
    cli = argparse.ArgumentParser(description="CCL 本地仿真，不连接生产仪器")
    cli.add_argument("action", choices=("demo", "ui", "plc", "isolate", "report"), nargs="?", default="demo")
    cli.add_argument("--machine", type=int, choices=[1, 2, 3])
    cli.add_argument("--data", type=Path)
    cli.add_argument("--config", type=Path, default=DEFAULT_PROFILE)
    cli.add_argument("--case", choices=SCENARIOS, default="normal")
    cli.add_argument("--mask", type=lambda x: int(x, 0), default=255)
    cli.add_argument("--cycle", type=int)
    cli.add_argument("--port", type=int)
    cli.add_argument("--open", action="store_true")
    args = cli.parse_args()
    if args.action in ("plc", "isolate", "report") and args.machine is None:
        cli.error("请指定 --machine")
    if args.action in ("report", "isolate") and args.cycle is None:
        cli.error("请指定 --cycle")
    if args.action in ("report", "isolate") and not args.data:
        cli.error("请指定目标库目录 --data data/demo 或 --data data/plc")
    if args.action == "ui" and args.machine is not None:
        cli.error("本地演示界面包含三台机，不需要指定 --machine")
    if args.case in ("wrong_code", "no_ack") and args.machine != 1:
        cli.error("仅一号机可用，请加 --machine 1")
    config = read_profile(args.config)
    data = args.data or ROOT / "data" / ("plc" if args.action == "plc" else "demo")
    numbers = [args.machine] if args.machine else (1, 2, 3)
    stations = {n: Station(data, n, config) for n in numbers}
    if args.action == "ui":
        with Console(stations, args.port or 0) as server:
            url = f"http://{server.address}/"
            print(f"CCL 仿真台 {url}    Ctrl+C 退出", flush=True)
            if args.open:
                webbrowser.open(url)
            server.serve_forever()
        return
    for n, s in stations.items():
        if args.action == "plc":
            port = args.port if args.port is not None else 16300 + n
            with SimulationPLC(s, port, args.case) as server:
                print(f"模拟机 {n}    TCP {server.server_address}    {data}", flush=True)
                server.serve_forever()
        elif args.action == "demo":
            rows = s.history()
            cycle = args.cycle if args.cycle is not None else (rows[0]["cycle"] + 1 if rows else 1)
            report = s.simulate(cycle, args.mask, args.case)
            print(f"SIM | M{n} | #{cycle} | {report['scenario']} | {report['state']}")
            for p in report["slots"]:
                print(f" {p['slot']:02d}  {p['status']:4}  {p['code'] or '-':20}  {p['reason']}")
            print(report["result"]["hex"])
        else:
            print(f"目标库 {s.path.resolve()}", file=sys.stderr)
            if args.action == "isolate":
                s.isolate(args.cycle)
            print(json.dumps(s.report(args.cycle), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, KeyError) as exc:
        raise SystemExit(f"CCL: {exc}") from exc
