"""M2 paired scans and an explicitly armed eight-slot inspection session."""

from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from ipaddress import IPv4Address
import math
import re
import socket
import threading
from time import monotonic, perf_counter
from uuid import uuid4

from . import m23_live, plc_tcp, scan_tcp
from .m2_socket import Gateway
from .m2_store import Store
from .model import Piece
from .station import dump
from .workflow import valid_code


SLOTS = list(range(1, 9))
LIMITS = ("v_min", "v_max", "r_min", "r_max")
# auto_production: once started, the workbench opens the service and authorises the PLC by itself.
# It stays off until enabled on this PC. Files and pages older than v0.4.22 do not carry the key,
# which means off. Such a file is kept as it is, so read the setting with automatic().
AUTO_DEFAULT = dict(auto_production=False)
DEFAULT = dict.fromkeys(LIMITS) | dict(order=SLOTS, host="127.0.0.1", port=8000, plc_protocol="tcp", plc_ip="",
                                       scan_port=8001, scan_protocol="tcp", scan_ip="", scan_format="csv",
                                       scan_preview=True, **AUTO_DEFAULT)
AUTO_PAUSED = "已在本机暂停自动生产"
AUTO_RETRY_S = 3.0
# While waiting for the PLC the meter is only checked for reachability, and not more often than this.
INSTRUMENT_RECHECK_S = 30.0


def reachable(host, port, timeout=1.0):
    """True when a TCP connection to the meter opens. Nothing is sent."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def validate(config, *, required=False):
    fields = {*LIMITS, "order", "host", "port"}
    if not isinstance(config, dict) or not fields <= config.keys() <= DEFAULT.keys():
        raise ValueError("请填写完整的双码联测设置")
    if type(config.get("auto_production", False)) is not bool:
        raise ValueError("请选择是否启用自动生产")
    plc_tcp.validate_plc(config)
    config = scan_tcp.validate(config)
    scan_port = config.get("scan_port", 8001 if scan_tcp.is_tcp(config) else 8765)
    if type(scan_port) is not int or not 1 <= scan_port <= 65535:
        raise ValueError("扫码端口应为 1 至 65535")
    if plc_tcp.is_tcp(config) or scan_tcp.is_tcp(config):
        if scan_port == config["port"]:
            raise ValueError("启用普通 TCP 时，PLC 和扫码服务必须使用不同端口")
        config = dict(config, scan_port=scan_port)
    host = config["host"]
    try:
        addr = IPv4Address(host if isinstance(host, str) else "")
    except ValueError:
        raise ValueError("请填写本机 IPv4 地址") from None
    if addr.is_multicast or addr.is_unspecified or addr.is_reserved:
        raise ValueError("请选择具体的本机网卡地址")
    if type(config["port"]) is not int or not 1 <= config["port"] <= 65535:
        raise ValueError("服务端口应为 1 至 65535")
    order = config["order"]
    if (not isinstance(order, list) or any(type(x) is not int for x in order)
            or sorted(order) != SLOTS):
        raise ValueError("扫码顺序应包含槽位 1–8 各一次")
    values = [config[key] for key in LIMITS]
    if required or any(x is not None for x in values):
        if (not all(type(x) in (int, float) and math.isfinite(x) for x in values)
                or not 0 <= values[0] < values[1] <= 20
                or not 0 <= values[2] < values[3] <= 31000):
            raise ValueError("请核实电压 0–20 V、内阻 0–31000 mΩ 的上下限，四项须同时填写")
    return config


def automatic(config):
    return config.get("auto_production", False) is True


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,96}", value):
        raise ValueError("事件编号需要 1–96 位英文、数字或 _ . : -")
    return value


def hold_all(reason):
    return [dict(slot=s, status="HOLD", reason=reason, code=None, volts=None, mohm=None) for s in SLOTS]


def decide(piece, limits, duplicate, error, *, diagnostic=""):
    """A damaged batch blocks all results. Otherwise evaluate each product independently."""
    volts = piece.values.get("volts")
    ohms = piece.values.get("ohms")
    mohm = float(Decimal(str(ohms)) * 1000) if ohms is not None else None
    failures = []
    if error:
        status, reason = "HOLD", error
        if diagnostic and diagnostic != error:
            reason += "，" + diagnostic
    else:
        if piece.values.get("battery_missing"):
            failures.append("现场确认缺电池")
        if diagnostic or not m23_live.valid_hp_reading(piece.values):
            failures.append(diagnostic or "无有效读数，请核查接触、极性和调零")
        else:
            bad = []
            if not limits["v_min"] <= volts <= limits["v_max"]:
                bad.append("电压")
            if not limits["r_min"] <= mohm < limits["r_max"]:
                bad.append("内阻")
            if bad:
                failures.append("、".join(bad) + "越限")
        count = piece.values["cells"].count("NA")
        if count:
            failures.append("两个码均未识别" if count == 2 else "仅识别一个码，码位未知")
        if duplicate:
            failures.append("二维码重复")
        status = "FAIL" if failures else "PASS"
        reason = "、".join(failures) or "电检合格"
    piece.decide({"PASS": "OK", "FAIL": "NG", "HOLD": "HOLD"}[status], reason)
    piece.values["electrical"] = piece.status
    return dict(slot=piece.slot, volts=volts, mohm=mohm, status=status, reason=reason,
                code={"PASS": 0, "FAIL": 1, "HOLD": None}[status])


def measure(panel, trigger_id, cycle, rows, limits, duplicates, stop):
    hp = panel.recipe
    channels = hp["channels"]
    args = m23_live._arguments(["hp", "--host", hp["host"], "--port", str(hp["port"]),
                                "--set-bus", "--confirm-scpi", "--cycle", str(cycle),
                                "--channels", ",".join(map(str, channels))])
    folder = panel.root / f"M2-{cycle}-HP_TCP-{uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    pieces = {}
    for row in rows:
        s = row["slot"]
        pieces[s] = Piece(s, code=row["qr1"], values=dict(channel=channels[s-1],
                          cells=[row["qr1"], row["qr2"]], scan_id=row["scan_id"]))
        if row.get("battery_missing"):
            pieces[s].values.update(battery_missing=True, missing_confirmed_at=row["missing_confirmed_at"])
    if list(pieces) != SLOTS or len(rows) != 8:
        raise ValueError("本批槽位不完整")
    report = dict(machine=2, cycle=cycle, source="HP_TCP", trigger_id=trigger_id,
                  started_utc=datetime.now(timezone.utc).isoformat(), cells_per_slot=2,
                  config=dict(host=hp["host"], port=hp["port"], channels=channels, limits=limits,
                              empty=[], set_bus=True, order=[r["slot"] for r in sorted(rows, key=lambda r: r["id"])]),
                  errors=[], mode="paired", freshness="unverified", hp_warning="")
    if rows[0].get("retest"):
        report["retest"] = True
    m23_live._save(folder / "codes.json", dict(cycle=cycle, cells_per_slot=2,
                     slots={s: p.values["cells"] for s, p in pieces.items()}))
    start = monotonic()
    channel_errors = {}
    try:
        channel_errors = m23_live.capture_hp_rows(args, folder, report, pieces, stop=stop, separate_diagnostics=True)
        if (stop.is_set() or report.get("hp_stage") != "received" or report.get("hp_lines") != 8
                or report.get("hp_preflight", {}).get("after", "").strip().upper() != "BUS"
                or not report.get("scan_sha256")):
            report["errors"].append("未确认本批完整触发和八路回包")
        if not report["errors"] and report["all_invalid"]:
            repeat = "，与上批完全重复" if report["freshness"] == "possible_repeat" else ""
            report["hp_warning"] = f"八路均无有效读数{repeat}，全部判 NG，请核对实物、仪表和接触"
    except (OSError, ValueError) as exc:
        report["errors"].append(str(exc) if isinstance(exc, ValueError) else "通信或保存失败，核查仪表和原始记录")
    err = report["errors"][0] if report["errors"] else ""
    if not err and report["freshness"] != "possible_repeat":
        report["freshness"] = "operator_verified_mapping"
    results = [decide(p, limits, p.slot in duplicates, err,
                      diagnostic=channel_errors.get(p.values["channel"], ""))
               for p in pieces.values()]
    report.update(slots=[asdict(p) for p in pieces.values()], elapsed_ms=round((monotonic()-start)*1000, 3))
    m23_live._save(folder / "report.json", report)
    return results, ("本批回包异常，已断开" if err else "本批收到八路，已断开"), report["hp_warning"]


def response(batch):
    reply = dict(ok=True, trigger_id=batch["trigger_id"], cycle=batch["cycle"], state=batch["state"])
    if batch["state"] == "DONE":
        rows = batch["rows"]
        if [r["slot"] for r in rows] != SLOTS:
            raise ValueError("八槽结果不完整")
        if any(r["status"] == "HOLD" for r in rows):
            reply.update(state="HOLD", hold=[r["slot"] for r in rows if r["status"] == "HOLD"])
        else:
            if not all((r["status"], r["code"]) in (("PASS", 0), ("FAIL", 1)) for r in rows):
                raise ValueError("请核对本批电检记录")
            reply.update(state="RESULT", results=[r["code"] for r in rows])
    return reply


class Line:
    """Desk's operation lock serializes admissions; HP reads run outside the lock."""

    def __init__(self, desk):
        self.desk = desk
        self.store = Store(desk.results / "Machine2_Inspection", deferred=True)
        self.path = desk.base / "m2-line.local.json"
        raw = self.path.read_bytes() if self.path.exists() else None
        self.config = validate(m23_live._json(raw)) if raw is not None else DEFAULT.copy()
        self.digest = sha256(raw or b"").digest()
        self.stamp = uuid4().hex
        self.armed = False
        self.retest_ids = None
        self.armed_at = 0.0
        # Automatic production. auto: running in this session. auto_hold: latched reason it stopped
        # (operator or fault). auto_fatal: only a restart clears it. auto_note: what it waits for now.
        self.auto = False
        self.auto_hold = self.auto_note = ""
        self.auto_fatal = False
        self.auto_retry_at = 0.0
        self.probe = reachable
        self.instrument = dict(ok=None, checked_at=0.0)
        self.gateway = None
        self.scanner = None
        self.plc_session = ""
        self.worker = None
        self.stop = threading.Event()
        self.meter = "按批连接，当前未连接"
        self.hp_warning = ""
        self.message = "未授权仪表触发"
        batch = self.store.active()
        if batch and batch["state"] == "BUSY":
            self.message = "上次批次中断，已锁定原八槽，请核对实物"
            self.store.finish(batch["trigger_id"], hold_all(self.message))
        elif batch:
            self.message = "上批尚未结束，请核对原八件和 PLC 记录后在本机复位"
        self.exit = threading.Event()
        self.publisher = threading.Thread(target=self._publish, name="M2-CSV", daemon=True)
        self.publisher.start()
        self.pilot = threading.Thread(target=self._pilot, name="M2-auto", daemon=True)
        self.pilot.start()

    def _publish(self):
        while not self.exit.wait(2):
            self.store.flush()

    def _pilot(self):
        while not self.exit.wait(.25):
            try:
                self.autopilot()
            except Exception as exc:
                print(f"M2 自动生产检查异常 {exc}", flush=True)

    def shutdown(self):
        self.exit.set()
        self.publisher.join()
        # The pilot never waits for the operation lock, so this cannot block behind a caller holding it.
        self.pilot.join()
        self.store.flush()

    def _auto_stop(self, reason=AUTO_PAUSED, fatal=False):
        if self.auto:
            self.auto_hold = self.auto_hold or reason
        self.auto_fatal = self.auto_fatal or fatal

    def autopilot(self):
        """One step of automatic production.

        Opens the service, then authorises the PLC, through the same checks as the two buttons.
        It never authorises while a batch is unfinished, never resets a batch, never arms a debug
        re-test, and does nothing once stopped on this PC or by a fault.
        """
        d = self.desk
        if not self.auto or not d.operation_lock.acquire(blocking=False):
            return
        try:
            if d.closing or d.line is not self or d.mode != "hp":
                return
            if not automatic(self.config):
                self.auto, self.auto_note = False, ""
                return
            if self.auto_hold or self.worker or d.panel.busy or (d.job and d.job.busy):
                return
            if self.armed:
                self._network()
                if self.armed:
                    self.auto_note = ""
                    return
            now = monotonic()
            if now < self.auto_retry_at:
                return
            try:
                self._auto_step(now)
            except ValueError as exc:
                self.auto_note, self.auto_retry_at = str(exc), now + AUTO_RETRY_S
            except (TypeError, KeyError, OSError, OverflowError):
                self.auto_note, self.auto_retry_at = "请核对设备与本机参数", now + AUTO_RETRY_S
        finally:
            d.operation_lock.release()

    def _ready(self):
        """What must hold before the PLC may be authorised, by hand or automatically."""
        self._current()
        if scan_tcp.preview(self.config):
            raise ValueError("扫码仅预览时禁止授权，请先核对报文并关闭预览")
        if self.desk.panel.width != 2:
            raise ValueError("请先在设备设置将每槽码数设为 2")
        validate(self.config, required=True)

    def _auto_step(self, now):
        self._ready()
        hp = self.desk.panel.recipe
        if not self.instrument["ok"] or now - self.instrument["checked_at"] >= INSTRUMENT_RECHECK_S:
            self.instrument = dict(ok=bool(self.probe(hp["host"], hp["port"])), checked_at=now)
        if not self.instrument["ok"]:
            raise ValueError(f"内阻仪 {hp['host']}:{hp['port']} 连不上，请检查仪表电源和网线")
        if self.gateway is None:
            self.listen()
        network = self._network()
        if not network["running"]:
            self.close()
            raise ValueError("监听已中断，请核对本机网卡和端口")
        pending = self.store.active()
        if pending:
            # A batch on hold, or a result that may not have reached the PLC: a person checks the parts first.
            raise ValueError(f"第 {pending['cycle']} 批尚未结束。请核对原八件和 PLC 记录，在本机复位后继续")
        if not network["plc"]:
            self.auto_note = ""
            self.message = "自动生产：服务已开启，等待 PLC 连接"
            return
        session = plc_tcp.authorization(self.config, dict(session=network.get("session", "")), network, None)
        self._grant(session, None)
        self.auto_note = ""
        self.message = "自动生产：已授权，等待 PLC 信号"

    def _grant(self, session, retest_ids):
        self.retest_ids = retest_ids
        self.plc_session = session
        self.armed_at = perf_counter()
        self.armed = True
        self.stamp = uuid4().hex

    def _disarm(self):
        self.armed = False
        self.retest_ids = None
        self.plc_session = ""
        self.stamp = uuid4().hex

    def _current(self):
        from .desk import revision
        raw = self.path.read_bytes() if self.path.exists() else b""
        if sha256(raw).digest() != self.digest or revision(self.desk.base) != self.desk.stamp:
            self._disarm()
            raise ValueError("配置文件已变化，停止服务并重新打开工作台")

    def _network(self):
        gw = self.gateway.state() if self.gateway else dict(running=False, scan=False, plc=False,
                host=self.config["host"], port=self.config["port"], scan_token="", plc_token="")
        if self.scanner:
            scan = self.scanner.state()
            gw.update(running=gw["running"] and scan["running"], host=self.config["host"],
                      port=self.config["port"], scan_port=self.config["scan_port"],
                      scan=scan["scan"], scan_token=scan["scan_token"], plc_token=gw.get("plc_token", ""),
                      scan_peer=scan.get("scan_peer", ""), scan_note=scan.get("scan_note", ""),
                      scan_sample=scan.get("scan_sample", ""))
        connection = gw.get("session", "") or (gw.get("plc_connection", "") if self.retest_ids else "")
        if self.armed and (not gw["running"] or self.plc_session != connection):
            if self.plc_session:
                self.message = "PLC 连接已中断或更换，请核对后重新授权"
            self._disarm()
        return gw

    def state(self):
        today = date.today().isoformat()
        stats = self.store.stats(today)
        gw = self._network()
        if self.gateway and not gw["running"]:
            self.close()
            self.message = "监听已中断，请核对接口后重新开启"
            gw = self._network()
        waiting, version = self.store.queue_snapshot()
        return dict(token=self.desk.panel.token, version=self.desk.version, today=today,
                    hp=self.desk.panel.recipe, meter=self.meter, config=self.config, stamp=self.stamp, gateway=gw,
                    armed=self.armed, retest_armed=self.retest_ids is not None, busy=self.worker is not None,
                    warning=self.store.warning, hp_warning=self.hp_warning,
                    message=self.message, waiting=waiting, queue_version=version, pending=self.store.pending(),
                    latest=self.store.latest(), stats=stats,
                    auto=dict(enabled=automatic(self.config), active=self.auto, hold=self.auto_hold,
                              fatal=self.auto_fatal, note=self.auto_note,
                              launched=getattr(self.desk, "produce", 0) == 2,
                              instrument=self.instrument["ok"]))

    def close(self):
        self._disarm()
        gateways = self.gateway, self.scanner
        self.gateway = self.scanner = None
        for gateway in gateways:
            if gateway:
                gateway.stop()

    def action(self, name, data):
        if data.get("confirmed") is not True:
            raise ValueError("请在本机确认操作")
        if self.worker is not None or self.desk.panel.busy:
            raise ValueError("正在测量，请等待结束")
        if name in ("save", "listen", "arm", "arm_retest", "clear_queue", "auto_start"):
            self._current()
            if data.get("stamp") != self.stamp:
                raise ValueError("参数已更新，请刷新后核对")
        if name in ("save", "listen", "scan", "clear_queue") and (self.gateway or self.scanner):
            raise ValueError("请先关闭双码接口")
        if name == "save":
            config = validate(data["config"])
            active = self.store.active()
            if active:
                plc_tcp.check_change(active.get("config", {}), config, active)
            tmp = self.path.with_suffix(".tmp")
            raw = dump(config).encode("utf8")
            tmp.write_bytes(raw)
            tmp.replace(self.path)
            self.config, self.digest, self.stamp = config, sha256(raw).digest(), uuid4().hex
            self.message = "已保存，后续批次使用新参数"
        elif name == "listen":
            self.listen()
        elif name == "close":
            self.close()
            self._auto_stop()
            self.message = AUTO_PAUSED + "，接口已关闭" if self.auto else "接口已关闭"
        elif name == "auto_start":
            if not automatic(self.config):
                raise ValueError("请先在「参数与接口」启用自动生产并保存")
            if self.auto_fatal:
                raise ValueError("记录存储异常后须退出并重启工作台，核对后再启动自动生产")
            self._ready()
            self.auto, self.auto_hold, self.auto_note, self.auto_retry_at = True, "", "", 0.0
            self.stamp = uuid4().hex
            self.message = "自动生产已启动，正在检查设备与接口"
        elif name in ("arm", "arm_retest"):
            if name == "arm_retest" and self.auto and not self.auto_hold:
                # Otherwise normal production would be authorised again by itself right after the re-test.
                raise ValueError("请先暂停自动生产，再授权单批调试复测")
            if scan_tcp.preview(self.config):
                raise ValueError("扫码仅预览时禁止授权，请先核对报文并关闭预览")
            gateway = self._network()
            if not gateway["running"]:
                raise ValueError("请先开启服务")
            if self.armed:
                raise ValueError("请先撤销现有触发授权")
            if self.desk.panel.width != 2:
                raise ValueError("请先在设备设置将每槽码数设为 2")
            validate(self.config, required=True)
            active = self.store.active()
            if active:
                raise ValueError("请先核对上批实物和 PLC 记录并复位")
            session = plc_tcp.authorization(self.config, data, gateway, active)
            retest_ids = None
            if name == "arm_retest":
                session = session or gateway.get("plc_connection")
                if not session or data.get("session") != session:
                    raise ValueError("请连接并核对当前 PLC，再授权复测")
                count, version = self.store.queue_snapshot()
                if count < 8 or data.get("queue_version") != version:
                    raise ValueError("队列已变化或不足八件，请核对队首八件再复测")
                retest_ids = [row["scan_id"] for row in self.store.pending()]
                self.message = "仅复测队首八件，跳过历史查重。PLC 将收到真实判定，请隔离测试件"
            else:
                self.message = "已授权 PLC 触发，仪表仅在本批触发时连接"
            self._grant(session, retest_ids)
        elif name in ("disarm", "auto_stop"):
            self._disarm()
            self._auto_stop()
            self.message = AUTO_PAUSED + "，已撤销触发授权" if self.auto else "已撤销触发授权"
        elif name == "scan":
            self.scan({k: data[k] for k in ("scan_id", "qr1", "qr2")})
        elif name == "clear_queue":
            if self.armed or (self.desk.job and self.desk.job.busy):
                raise ValueError("请先撤销触发授权并等待测量结束")
            count = self.store.clear_queue(data.get("queue_version"))
            self.stamp = uuid4().hex
            self.message = f"已清空 {count} 组待测扫码，历史记录已保留"
        elif name == "ack":
            if self.armed:
                raise ValueError("请先撤销触发授权")
            key = identifier(data["trigger_id"])
            batch = self.store.active()
            if not batch or batch["trigger_id"] != key or batch["state"] != "DONE":
                raise ValueError("请核对待复位批次")
            self.store.ack(key)
            self.message = "已在本机核对复位，原始记录保留"
        else:
            raise ValueError("未知联测操作")

    def listen(self):
        validate(self.config)
        active = self.store.active()
        if active:
            plc_tcp.check_change(active.get("config", {}), self.config, active)
        scanner = None
        if scan_tcp.is_tcp(self.config):
            scanner = scan_tcp.ScanGateway(self.receive, self.config)
        elif plc_tcp.is_tcp(self.config):
            scanner = Gateway(lambda role, obj: self.receive(scanner, role, obj), roles=("scan",))
        if plc_tcp.is_tcp(self.config):
            gw = plc_tcp.TcpGateway(self.receive, self.config, deliver=self.deliver)
        else:
            roles = ("plc",) if scanner else ("scan", "plc")
            gw = Gateway(lambda role, obj: self.receive(gw, role, obj), roles=roles, deliver=self.deliver)
        try:
            gw.start(self.config["host"], self.config["port"])
            if scanner:
                scanner.start(self.config["host"], self.config["scan_port"])
        except (OSError, RuntimeError) as exc:
            gw.stop()
            if scanner:
                scanner.stop()
            raise ValueError("监听失败，请核对本机网卡地址及端口占用") from exc
        self.gateway = gw
        self.scanner = scanner
        self.stamp = uuid4().hex
        self.message = ("扫码仅预览，不入队，不可授权触发" if scan_tcp.preview(self.config)
                        else "扫码服务已开启，未授权触发")

    def scan(self, obj, *, tcp=False):
        implicit = tcp and set(obj) == {"qr1", "qr2"}
        if not implicit and set(obj) != {"scan_id", "qr1", "qr2"}:
            raise ValueError("每件请发送 scan_id、qr1、qr2")
        key = "pair." + uuid4().hex if implicit else identifier(obj["scan_id"])
        qr1, qr2 = obj["qr1"], obj["qr2"]
        if not all(valid_code(code) and len(code) <= 256 for code in (qr1, qr2)):
            raise ValueError("每个二维码须为 1–256 位可打印文本，未识别填 NA")
        qr1, qr2 = (scan_tcp.normalize(code) for code in (qr1, qr2))
        if tcp and scan_tcp.preview(self.config):
            return dict(preview=True)
        # Unnumbered lines advance the FIFO even on a duplicate. Explicit events are idempotent.
        row = self.store.scan(key, qr1, qr2)
        return dict(ok=True, scan_id=key, id=row["id"])

    def receive(self, gw, role, obj, *, session=None, received=0.0):
        d = self.desk
        with d.operation_lock:
            expected = self.scanner if self.scanner and role == "scan" else self.gateway
            if d.closing or gw is None or gw is not expected or d.mode != "hp" or d.line is not self:
                raise ValueError("本轮接口已关闭")
            if role == "scan":
                return self.scan(obj, tcp=scan_tcp.is_tcp(self.config))
            if role != "plc":
                raise ValueError("未知接口")
            if self.retest_ids and session is None:
                self._network()
                if not self.armed:
                    raise ValueError("复测连接已变化，请重新授权")
            if session is not None:
                gateway = self._network()
                if not gateway["running"] or session != gateway.get("session"):
                    return dict(state="LOCK")
                if not self.armed and set(obj) == {"trigger_id", "ack"}:
                    previous = self.store.batch(obj["trigger_id"])
                    if previous and previous.get("retest") and previous["state"] == "ACK":
                        return self.ack(obj["trigger_id"], obj["ack"], previous)
                if not self.armed or session != self.plc_session or received <= self.armed_at:
                    return dict(state="LOCK")
                if self.worker or d.panel.busy or (d.job and d.job.busy):
                    return dict(state="BUSY")
                self._current()
                if set(obj) == {"trigger"}:
                    obj = dict(obj, trigger_id="single." + uuid4().hex)
                elif "ack" not in obj and identifier(obj.get("trigger_id")).startswith("single."):
                    raise ValueError("请更换触发号前缀")
            key = identifier(obj.get("trigger_id"))
            old = self.store.batch(key)
            if set(obj) == {"trigger_id", "ack"}:
                return self.ack(key, obj["ack"], old)
            if (set(obj) - {"trigger_id", "trigger", "scan_ids"} or type(obj.get("trigger")) is not int
                    or obj["trigger"] != 1):
                raise ValueError("请发送 trigger_id 和数字 trigger=1")
            if "scan_ids" in obj:
                rows = sorted(old["rows"], key=lambda r: r["id"]) if old else self.store.pending()
                if len(rows) != 8 or obj["scan_ids"] != [row["scan_id"] for row in rows]:
                    raise ValueError("扫码事件顺序与原批次或队首八件不符，未触发")
            if old:
                reply = response(old)
                if reply["state"] == "RESULT":
                    raise ValueError("上批发送状态不明，请核对原八件和 PLC 记录后在本机复位")
                return reply
            self._current()
            if not self.armed or d.panel.busy or self.worker or (d.job and d.job.busy):
                raise ValueError("未授权或设备忙")
            if self.store.active():
                raise ValueError("请先核对上批记录并复位")
            if self.store.waiting() < 8:
                raise ValueError("不足八件，未触发")
            try:
                worker = self.start(key)
            except (OSError, ValueError):
                if self.retest_ids:
                    self._disarm()
                    self.message = "未能锁定复测批，已撤销授权，请核对队首和批次状态"
                raise
        worker.join()
        with d.operation_lock:
            return response(self.store.batch(key))

    def deliver(self, gateway, reply, send):
        with self.desk.operation_lock:
            if gateway is not self.gateway or self.desk.closing:
                return
            try:
                batch = self.store.active()
                allowed = self.armed and batch is not None and response(batch) == reply
            except Exception as exc:
                allowed = False
                print(f"M2 {reply['cycle']} 核对发送记录失败 {exc}", flush=True)
            try:
                if not send(allowed):
                    self._disarm()
                    self.message = "发送中断，请核对原八件和 PLC 记录后在本机复位"
                    return
            except Exception:
                self._disarm()
                self.message = "发送中断，请核对原八件和 PLC 记录后在本机复位"
                raise
            try:
                batch = self.store.ack(reply["trigger_id"])
            except Exception as exc:
                self._disarm()
                self.message = "结果已发出，保存批次状态失败，请核对原八件和 PLC 记录"
                self._auto_stop(self.message, fatal=True)
                print(f"M2 {reply['cycle']} 保存发送状态失败 {exc}", flush=True)
                return
            self.message = "八位结果已发出，本批已结束"
            if batch.get("retest"):
                self._disarm()
                self.message = "单批复测结果已发出，已撤销授权。正式检测仍查历史重码"

    def ack(self, key, ack, batch):
        if (not batch or batch["state"] != "ACK" or not isinstance(ack, list)
                or len(ack) != 8 or not all(type(n) is int and n in (0, 1) for n in ack)
                or [r["code"] for r in batch["rows"]] != ack):
            raise ValueError("旧版回执与已结束批次不符，请核对记录")
        return dict(ok=True, trigger_id=key, cycle=batch["cycle"], state="ACK")

    def start(self, key):
        panel = self.desk.panel
        latest = self.store.latest()
        cycle = max(panel.next_cycle, latest["cycle"] + 1 if latest else 1)
        while (panel.results / "batches" / f"M2-{cycle}").exists():
            cycle += 1
        if cycle > 0x7fffffff:
            raise ValueError("批号超限")
        (panel.results / "batches" / f"M2-{cycle}").mkdir(parents=True)
        limits = {k: self.config[k] for k in LIMITS}
        rows = self.store.reserve(key, cycle, limits, self.config["order"],
                                  plc_protocol=self.config.get("plc_protocol", "ws"),
                                  plc_ip=self.config.get("plc_ip", ""), retest_ids=self.retest_ids)
        panel.next_cycle = cycle + 1
        self.message = f"第 {cycle} 批测量中，请勿手动触发"
        self.stop.clear()
        worker = self.worker = threading.Thread(target=self.collect, args=(key, cycle, rows, limits),
                                                name="M2-inspection", daemon=False)
        try:
            worker.start()
        except RuntimeError:
            self.worker = None
            self._disarm()
            self._auto_stop("未能启动采集线程，自动生产已停止")
            self.store.finish(key, hold_all("未能启动采集，请人工核对"))
            raise
        return worker

    def collect(self, key, cycle, rows, limits):
        try:
            results, meter, hp_warning = measure(self.desk.panel, key, cycle, rows, limits,
                                                 self.store.duplicated(key), self.stop)
        except (Exception, SystemExit) as exc:
            print(f"M2 {cycle} 采集失败 {exc}", flush=True)
            results = hold_all("采集或保存异常，请核查本批记录")
            meter = "本批采集异常，请核对"
            hp_warning = ""
        with self.desk.operation_lock:
            self.meter = meter
            self.hp_warning = ""
            try:
                if self.stop.is_set():
                    results = hold_all("采集中断，请核对实物和仪表")
                batch = self.store.finish(key, results)
                if response(batch)["state"] == "HOLD":
                    self._disarm()
                    self.message = "有待核项，已撤销授权。本批无放行结果，请核对后人工复位"
                else:
                    self.hp_warning = hp_warning
                    self.message = "测量完成，正在发送八位结果"
            except Exception as exc:
                self._disarm()
                self.message = "保存失败，停止触发。请检查存储并重启工作台核对"
                self._auto_stop(self.message, fatal=True)
                print(f"M2 {cycle} 保存失败 {exc}", flush=True)
            finally:
                self.worker = None
