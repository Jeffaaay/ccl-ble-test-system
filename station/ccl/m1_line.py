"""One eight-position M1 inspection and a separately triggered identity check at the ninth RF port."""

from collections import Counter
from datetime import date
from hashlib import sha256
from ipaddress import IPv4Address
import math
import re
import socket
import threading
from time import monotonic, perf_counter
from uuid import uuid4

from . import m1_inspection as inspection, m23_live, plc_tcp, verify_tcp
from .inkjet import TCP_PORT
from .inkjet_live import Printer
from .m1_store import Store, all_unmeasured
from .m2_socket import Gateway
from .station import dump


SLOTS = list(range(1, 9))
PRINTER_DEFAULT = dict(printer_host="192.168.8.66", printer_port=TCP_PORT)
# verify_rf: the RF port of the ninth path. verify_notify: also tell the PLC each re-check result.
NINTH_DEFAULT = dict(verify_rf=inspection.VERIFY, verify_notify=False)
# auto_production: once started, the workbench opens the service and authorises the PLC by itself.
# auto_print: that authorisation also sends print jobs. Both stay off until enabled on this PC.
AUTO_DEFAULT = dict(auto_production=False, auto_print=False)
DEFAULT = dict(v_min=None, v_max=None, dbm_min=None, dbm_max=None, voltage_mode="",
               host="127.0.0.1", port=8766, verify_port=8767, order=SLOTS, plc_protocol="tcp", plc_ip="",
               verify_protocol="tcp", verify_ip="", **NINTH_DEFAULT, **PRINTER_DEFAULT, **AUTO_DEFAULT)
AUTO_PAUSED = "已在本机暂停自动生产"
AUTO_RETRY_S = 3.0
# While waiting for the PLC the CMP180 is only checked for reachability, and not more often than this.
INSTRUMENT_RECHECK_S = 30.0


def validate_config(config, *, required=True):
    if isinstance(config, dict):
        # Files and pages older than v0.4.20 carry no ninth-path settings: RF2.4, no PLC notice.
        # Files and pages older than v0.4.21 carry no automatic-production settings: both off.
        config = dict(plc_protocol="ws", plc_ip="", verify_protocol="ws", verify_ip="",
                      **NINTH_DEFAULT, **PRINTER_DEFAULT, **AUTO_DEFAULT) | config
    if not isinstance(config, dict) or config.keys() != DEFAULT.keys():
        raise ValueError("请填写完整的一号机参数")
    plc_tcp.validate_plc(config)
    verify_tcp.validate(config)
    inspection.verify_port(config["verify_rf"])
    if type(config["verify_notify"]) is not bool:
        raise ValueError("请选择复核结果是否通知 PLC")
    if type(config["auto_production"]) is not bool or type(config["auto_print"]) is not bool:
        raise ValueError("请选择是否启用自动生产")
    if config["auto_print"] and not config["auto_production"]:
        raise ValueError("自动发送喷码数据须先启用自动生产")
    host = config["host"]
    try:
        addr = IPv4Address(host if isinstance(host, str) else "")
    except ValueError:
        raise ValueError("请填写本机 IPv4 地址") from None
    if addr.is_multicast or addr.is_unspecified or addr.is_reserved:
        raise ValueError("请指定本机网卡地址")
    ports = config["port"], config["verify_port"]
    if any(type(n) is not int or not 1 <= n <= 65535 for n in ports) or ports[0] == ports[1]:
        raise ValueError("PLC 与复核端必须使用不同的端口，范围 1–65535")
    printer, port = config["printer_host"], config["printer_port"]
    try:
        ip = IPv4Address(printer if isinstance(printer, str) else "")
        if ip.is_unspecified or ip.is_reserved or ip.is_multicast:
            raise ValueError
    except ValueError:
        raise ValueError("请填写喷码机的 IPv4 地址") from None
    if type(port) is not int or not 1 <= port <= 65535 or (printer == host and port in ports):
        raise ValueError("请核对喷码机端口，不能指向本机 PLC 或复核接口")
    order = config["order"]
    if not isinstance(order, list) or not all(type(n) is int for n in order) or sorted(order) != SLOTS:
        raise ValueError("请先在设备设置核对八路射频与 JS320 接线")
    values = [config[k] for k in ("v_min", "v_max", "dbm_min", "dbm_max")]
    if required or any(x is not None for x in values) or config["voltage_mode"] != "":
        if config["voltage_mode"] not in ("baseline", "sleep", "minimum"):
            raise ValueError("请选择用于判限的电压读数")
        if not (all(type(n) in (int, float) and math.isfinite(n) for n in values)
                and 0 <= values[0] < values[1] and values[2] < values[3]):
            raise ValueError("请核对电压与射频功率的上下限，下限须小于上限")
    return config


def channel_order(cfg):
    reverse = {cfg["rf_ports"].get(str(i)): i for i in SLOTS}
    return [reverse.get(p) for p in inspection.PORTS]


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", value):
        raise ValueError("编号应为 1–96 位字母、数字或 _ . : -")
    return value


def hold_all(config, reason):
    return [dict(slot=i, port=port, channel=config["order"][i-1], tag_id="", volts=None, ohms=None,
                 power_dbm={}, status="HOLD", code=None, reason=reason)
            for i, port in enumerate(inspection.PORTS, 1)]


def measurement_results(rows, config):
    if ([r["slot"] for r in rows] != SLOTS or [r["port"] for r in rows] != list(inspection.PORTS)
            or [r["channel"] for r in rows] != config["order"]):
        raise ValueError("实测槽位或端口与接线表不符")
    rows = [dict(r) for r in rows]
    seen = [(set(r.get("observed_ids", ())) | {r["tag_id"].lower()}) - {"", "000000000000"} for r in rows]
    counts = Counter(tag for ids in seen for tag in ids)
    for row, ids in zip(rows, seen):
        if row.get("requires_review"):
            row.update(status="HOLD", code=None)
        elif any(counts[tag] > 1 for tag in ids):
            row.update(status="HOLD", code=None, reason="同批编号重复，请检查串读", requires_review=True)
        elif row["tag_id"] in ("", "000000000000") and (row["status"] != "HOLD" or not row["reason"]):
            row.update(status="HOLD", code=None, reason="未确认标签身份")
    if config.get("manual") is not False or any(r.get("requires_review") for r in rows):
        return rows
    for row in rows:
        if row["status"] == "HOLD":
            row.update(acquisition_ng=True, status="FAIL", code=1)
    return rows


def print_hold(rows):
    return [dict(r, status="HOLD", code=None, measured_status=r["status"],
                 reason=f"喷码未确认，原判 {r['status']}，{r['reason']}") for r in rows]


def response(batch):
    state, rows = batch["state"], batch["rows"]
    reply = dict(ok=True, trigger_id=batch["trigger_id"], cycle=batch["cycle"], state=state)
    if state == "DONE":
        if [row["slot"] for row in rows] != SLOTS:
            raise ValueError("原始八槽记录不全")
        hold = [row["slot"] for row in rows if row["status"] == "HOLD"]
        if hold:
            reply.update(state="HOLD", hold=hold)
        else:
            if not all(type(r["code"]) is int and (r["status"], r["code"]) in
                       (("PASS", 0), ("FAIL", 1)) for r in rows):
                raise ValueError("八槽结论未确认")
            reply.update(state="RESULT", results=[row["code"] for row in rows])
    return reply


def validate_check(obj):
    if set(obj) != {"request_id", "cycle", "slot", "qr"}:
        raise ValueError("请提供复核号、首测批号、原位置和实扫二维码")
    cycle, slot, qr = (obj[k] for k in ("cycle", "slot", "qr"))
    if (type(cycle) is not int or not 1 <= cycle <= 2147483647
            or type(slot) is not int or slot not in SLOTS or not isinstance(qr, str)
            or not 1 <= len(qr) <= 256 or not qr.isprintable() or qr.strip() != qr):
        raise ValueError("请核对批号、原位置和实扫内容，未识别填 NA")
    return identifier(obj["request_id"])


def verification_reply(record):
    reply = {k: record[k] for k in ("request_id", "cycle", "slot", "state", "reason", "tag_id", "qr")}
    return dict(ok=True, **reply)


def reachable(host, port, timeout=1.0):
    """True when a TCP connection to the instrument opens. Nothing is sent."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False


class Line:
    def __init__(self, desk):
        self.desk = desk
        self.path = desk.base / "m1-line.local.json"
        raw = self.path.read_bytes() if self.path.exists() else b""
        saved = m23_live._json(raw) if raw else {}
        self.config = validate_config(saved, required=False) if raw else DEFAULT.copy()
        self.printer_saved = PRINTER_DEFAULT.keys() <= saved.keys()
        self.digest = sha256(raw).digest()
        self.saved_order = self.config["order"] if raw else None
        self.config["order"] = channel_order(desk.panel.cfg)
        self.stamp = uuid4().hex
        self.store = Store(desk.results / "Machine1_Inspection", deferred=True)
        self.printer = Printer(self.store.root)
        self.print_session = ""
        self.print_stop = threading.Event()
        self.worker = self.gateway = self.checker = None
        self.stop = threading.Event()
        self.armed = False
        self.armed_at = 0.0
        self.plc_session = ""
        self.auto_connection = ""
        self.message = "待机，未授权触发"
        # Automatic production. auto: running in this session. auto_hold: latched reason it stopped
        # (operator or fault). auto_fatal: only a restart clears it. auto_note: what it waits for now.
        self.auto = False
        self.auto_hold = self.auto_note = ""
        self.auto_fatal = False
        self.auto_retry_at = 0.0
        self.probe = reachable
        self.instrument = dict(ok=None, checked_at=0.0)
        batch = self.store.active()
        if batch and batch["state"] == "BUSY":
            if batch["config"].get("print_enabled") and all(r["status"] in ("PASS","FAIL") for r in batch["rows"]):
                self.message = "上批喷码流程中断，核对实物和喷码队列，禁止重发"
                self.store.finish(batch["trigger_id"], print_hold(batch["rows"]), batch["folder"], batch["elapsed_ms"])
            else:
                self.message = "上批采集中断，需核对八个实物位置"
                self.store.finish(batch["trigger_id"], hold_all(batch["config"], self.message))
        elif batch:
            result = response(batch)
            if result["state"] == "RESULT" and batch["config"].get("manual"):
                self.store.ack(batch["trigger_id"], result["results"])
            else:
                self.message = "上批待核对或等待 PLC 确认"
        self.exit = threading.Event()
        self.publisher = threading.Thread(target=self._publish, daemon=True, name="M1-CSV")
        self.publisher.start()
        self.pilot = threading.Thread(target=self._pilot, daemon=True, name="M1-auto")
        self.pilot.start()

    def _publish(self):
        while not self.exit.wait(2):
            self.store.flush()

    def _pilot(self):
        while not self.exit.wait(.25):
            try:
                self.autopilot()
            except Exception as exc:
                print(f"M1 自动生产检查异常 {exc}", flush=True)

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
        It never authorises while a batch is unfinished or unconfirmed, never clears a hold, and
        does nothing once stopped on this PC or by a fault.
        """
        d = self.desk
        if not self.auto or not d.operation_lock.acquire(blocking=False):
            return
        try:
            if d.closing or d.line is not self or d.mode != "combined":
                return
            if not self.config["auto_production"]:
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

    def _auto_step(self, now):
        self._ready()
        self._printer_ready()
        cfg = self.desk.panel.cfg
        if not self.instrument["ok"] or now - self.instrument["checked_at"] >= INSTRUMENT_RECHECK_S:
            self.instrument = dict(ok=bool(self.probe(cfg["cmp_ip"], cfg["cmp_port"])), checked_at=now)
        if not self.instrument["ok"]:
            raise ValueError(f"CMP180 {cfg['cmp_ip']}:{cfg['cmp_port']} 连不上，请检查仪器电源和网线")
        if self.gateway is None:
            self.listen()
        network = self._network()
        if not network["running"]:
            self.close()
            raise ValueError("监听已中断，请核对本机网卡和端口")
        pending = self.store.active()
        if pending:
            # A result the PLC has not confirmed, or a batch on hold: a person checks the parts first.
            raise ValueError(f"第 {pending['cycle']} 批尚未确认。请核对原件未移动，在本机授权或复位后继续")
        if not (network["plc"] and network["connection"]):
            self.auto_note = ""
            self.message = "自动生产：服务已开启，等待 PLC 连接"
            return
        enable = self.config["auto_print"]
        if enable and not self.printer_saved:
            raise ValueError("自动发送喷码数据需已保存喷码机地址")
        session = plc_tcp.authorization(self.config, dict(session=network["session"]), network, None)
        self._grant(session, network, enable)
        self.auto_connection = network["connection"]
        self.auto_note = ""
        self.message = "自动生产：已授权，等待 PLC 信号" + ("，新批次发送喷码数据" if enable else "")

    def _grant(self, session, network, enable):
        self.plc_session = session
        self.print_session = network["connection"] if enable else ""
        self.print_stop.clear()
        self.armed_at = perf_counter()
        self.armed = True
        self.stamp = uuid4().hex

    def _disarm(self):
        self.print_stop.set()
        self.print_session = ""
        self.auto_connection = ""
        self.armed = False

    def _current(self):
        from .desk import revision
        raw = self.path.read_bytes() if self.path.exists() else b""
        if sha256(raw).digest() != self.digest or revision(self.desk.base) != self.desk.stamp:
            self._disarm()
            raise ValueError("本机配置已变化，关闭服务并重新打开工作台")

    def _ready(self):
        self._current()
        validate_config(self.config)
        if (self.config["order"] != channel_order(self.desk.panel.cfg)
                or self.config["auto_production"] and self.saved_order != self.config["order"]):
            raise ValueError("接线表有变化，请核对并重新保存一号机「参数与接口」")
        inspection.verify_port(self.config["verify_rf"], self.desk.panel.cfg)
        return inspection.validate(self.desk.panel.cfg, self.config)

    def _network(self):
        a = self.gateway.state() if self.gateway else {}
        b = self.checker.state() if self.checker else {}
        running = bool(a.get("running") and (not self.checker or b.get("running")))
        connection = a.get("session") or a.get("plc_connection", "")
        if (not running or self.plc_session != a.get("session", "")
                or self.auto_connection and connection != self.auto_connection
                or self.print_session and connection != self.print_session):
            if self.armed and (self.plc_session or self.print_session):
                self.message = "PLC 连接已中断或更换，请核对后重新授权"
            self._disarm()
        return dict(running=running, host=self.config["host"], port=self.config["port"],
                    connection=connection,
                    verify_port=self.config["verify_port"], plc=a.get("plc", False),
                    session=a.get("session", ""), peer=a.get("peer", ""), tcp_note=a.get("tcp_note", ""),
                    verify=b.get("verify", False), plc_token=a.get("plc_token", ""),
                    verify_token=b.get("verify_token", ""), verify_peer=b.get("verify_peer", ""),
                    verify_note=b.get("verify_note", ""))

    def state(self):
        today = date.today().isoformat()
        ready = ""
        try:
            self._ready()
        except (ValueError, TypeError, KeyError, OSError, OverflowError) as exc:
            ready = str(exc) if isinstance(exc, ValueError) else "请核对设备与本机参数"
        gateway = self._network()
        if self.gateway and not gateway["running"]:
            self.close()
            self.message = "监听已中断，请核对接口后重新开启"
        return dict(token=self.desk.panel.token, version=self.desk.version, today=today, config=self.config,
                    cfg=self.desk.panel.recipe, stamp=self.stamp, busy=self.worker is not None,
                    armed=self.armed, gateway=gateway, ready=ready, warning=self.store.warning,
                    print_enabled=bool(self.armed and self.print_session), printer=self.printer.state(),
                    printer_saved=self.printer_saved,
                    message=self.message, latest=self.store.latest(), pending=self.store.active(),
                    stats=self.store.stats(today), verification=self.store.last_verification(),
                    verify_ports=inspection.VERIFY_PORTS,
                    auto=dict(enabled=self.config["auto_production"], active=self.auto, hold=self.auto_hold,
                              fatal=self.auto_fatal, note=self.auto_note, print=self.config["auto_print"],
                              launched=bool(getattr(self.desk, "produce", False)),
                              instrument=self.instrument["ok"]))

    def close(self):
        self._disarm()
        self.plc_session = ""
        self.stamp = uuid4().hex
        gateways = self.gateway, self.checker
        self.gateway = self.checker = None
        for gw in gateways:
            if gw:
                gw.stop()

    def listen(self):
        validate_config(self.config, required=False)
        active = self.store.active()
        if active:
            plc_tcp.check_change(active["config"], self.config, active)
        if plc_tcp.is_tcp(self.config):
            plc = plc_tcp.TcpGateway(self.receive, self.config)
        else:
            plc = Gateway(lambda role, obj: self.receive(plc, role, obj), roles=("plc",), accept_one=True)
        if self.config["verify_protocol"] == "tcp":
            ip = self.config["verify_ip"]
            verify = verify_tcp.VerifyGateway(self.receive, ip) if ip else None
        else:
            verify = Gateway(lambda role, obj: self.receive(verify, role, obj), roles=("verify",))
        try:
            plc.start(self.config["host"], self.config["port"])
            if verify:
                verify.start(self.config["host"], self.config["verify_port"])
        except (OSError, RuntimeError, ValueError) as exc:
            plc.stop()
            if verify:
                verify.stop()
            raise ValueError("监听失败，请检查本机网卡及两个端口是否可用") from exc
        self.gateway, self.checker = plc, verify
        self.stamp = uuid4().hex
        self.message = "双端口已开启，等待本机授权" if verify else "仅 PLC 端口已开启，复核端未启用"

    def action(self, name, data):
        if data.get("confirmed") is not True:
            raise ValueError("请在本机确认操作")
        if name in ("disarm", "auto_stop"):
            self._disarm()
            self._auto_stop()
            self.stamp = uuid4().hex
            self.message = (AUTO_PAUSED + "，已撤销后续触发授权" if self.auto
                            else "已撤销后续触发授权")
            return
        if self.worker or self.desk.panel.busy:
            raise ValueError("仪器忙，请等待本次结束")
        if name == "close":
            self.close()
            self._auto_stop()
            self.message = AUTO_PAUSED + "，接口已关闭" if self.auto else "接口已关闭"
            return
        if name == "reset":
            if self.armed:
                raise ValueError("请先撤销触发授权")
            self._printer_ready()
            self.store.reset(identifier(data["trigger_id"]))
            self.message = "已核对复位，原待核记录保留"
            self.stamp = uuid4().hex
            return
        if self.stamp != data.get("stamp"):
            raise ValueError("界面已更新，请刷新后核对")
        self._current()
        if self.gateway and name in ("save", "listen", "manual", "verify", "printer_clear", "printer_resolve"):
            raise ValueError("请先关闭一号机接口")
        if name == "save":
            config = validate_config(data["config"], required=False)
            active = self.store.active()
            if active:
                plc_tcp.check_change(active["config"], config, active)
            if config["order"] != channel_order(self.desk.panel.cfg):
                raise ValueError("请按设备设置中的实际接线顺序核对")
            raw = dump(config).encode("utf8")
            tmp = self.path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(self.path)
            self.config, self.digest, self.stamp = config, sha256(raw).digest(), uuid4().hex
            self.saved_order = config["order"]
            self.printer_saved = True
            self.message = "已保存八片共用的判定参数"
        elif name == "listen":
            self.listen()
        elif name == "auto_start":
            if not self.config["auto_production"]:
                raise ValueError("请先在「参数与接口」启用自动生产并保存")
            if self.auto_fatal:
                raise ValueError("记录存储异常后须退出并重启工作台，核对后再启动自动生产")
            self._ready()
            self._printer_ready()
            self.auto, self.auto_hold, self.auto_note, self.auto_retry_at = True, "", "", 0.0
            self.stamp = uuid4().hex
            self.message = "自动生产已启动，正在检查设备与接口"
        elif name == "arm":
            self._ready()
            self._printer_ready()
            enable = data.get("print_enabled", False)
            if type(enable) is not bool or self.armed:
                raise ValueError("请先撤销原授权，重新核对喷码选项")
            active = self.store.active()
            if active:
                plc_tcp.check_change(active["config"], self.config, active)
            network = self._network()
            session = plc_tcp.authorization(self.config, data, network, active)
            if enable:
                self._confirm_printer(data)
                if not network["plc"] or not network["connection"] or data.get("printer_connection") != network["connection"]:
                    raise ValueError("启用喷码前请核对当前 PLC 连接")
            self._grant(session, network, enable)
            self.message = (f"已授权八路检测和独立 {self.config['verify_rf']} 复核" if self.checker
                            else "已授权八路检测，复核端未启用")
            if enable:
                self.message += "，本次新批次启用喷码"
        elif name == "printer_resolve":
            if self.armed:
                raise ValueError("请先撤销授权")
            self.printer.resolve(data.get("key"))
            self.stamp = uuid4().hex
            self.message = "已核对喷码队列，未重发，原记录保留"
        elif name == "printer_clear":
            self._printer_ready()
            self._confirm_printer(data)
            if self.armed or self.store.active() or data.get("confirm") != "清空喷码队列":
                raise ValueError("请核对上批并确认清空喷码队列")
            self.message = "正在请求清空喷码机队列"
            self._run(self._clear_printer, self.config["printer_host"], self.config["printer_port"])
        elif name == "manual":
            self.start_batch("manual." + uuid4().hex, manual=True)
        elif name == "verify":
            obj = dict(request_id="manual." + uuid4().hex, cycle=data["cycle"], slot=data["slot"], qr=data["qr"])
            validate_check(obj)
            self._start_check(obj, manual=True)
        else:
            raise ValueError("未知的一号机操作")

    def _confirm_printer(self, data):
        if (not self.printer_saved or type(data.get("printer_port")) is not int
                or any(data.get(k) != self.config[k] for k in PRINTER_DEFAULT)):
            raise ValueError("请先保存并确认喷码机 IP 与端口")

    def _printer_ready(self):
        if self.printer.state()["blocked"]:
            raise ValueError("有喷码任务待核对，关闭服务后先核对喷码队列")

    def _clear_printer(self, host, port):
        message = "清队列未确认，请核对喷码机，勿重复发送"
        try:
            self.printer.clear(host, port, self.stop)
            message = "喷码软件已接收清队列命令，请核对设备队列"
        except Exception as exc:
            print(f"M1 喷码机清队列异常 {exc}", flush=True)
        finally:
            with self.desk.operation_lock:
                self.message = message
                self.worker = None

    def _admit(self, manual):
        d = self.desk
        if not manual and (not self._network()["running"] or not self.armed):
            raise ValueError("请先在本机授权触发")
        if self.worker or d.panel.busy or (d.job and d.job.busy):
            raise ValueError("仪器忙，保持工件位置，稍后原号重试")
        self._printer_ready()
        self._current()

    def _verify_allowed(self, gw, client, received):
        return (gw is self.checker and gw.connected(client) and self._network()["running"]
                and self.armed and received > self.armed_at)

    def receive(self, gw, role, obj, *, session=None, received=0.0, respond=None):
        d = self.desk
        with d.operation_lock:
            if (d.closing or d.mode != "combined" or d.line is not self or gw is None
                    or gw is not {"plc": self.gateway, "verify": self.checker}.get(role)):
                raise ValueError("本轮接口已关闭")
            if role == "plc":
                if session is not None:
                    if (not self._network()["running"] or not self.armed or self.plc_session != session
                            or received <= self.armed_at):
                        return dict(state="LOCK")
                    if self.worker or d.panel.busy or (d.job and d.job.busy):
                        return dict(state="BUSY")
                    self._current()
                if "ack" in obj:
                    if set(obj) != {"trigger_id", "ack"}:
                        raise ValueError("请发触发号与八个确认值")
                    key = identifier(obj["trigger_id"])
                    batch = self.store.batch(key)
                    if not batch or batch["config"].get("manual"):
                        raise ValueError("未找到此 PLC 批次")
                    self.store.ack(key, obj["ack"])
                    if batch["state"] == "DONE":
                        self.message = f"PLC 已确认第 {batch['cycle']} 批的八个结果"
                    return dict(ok=True, trigger_id=key, cycle=batch["cycle"], state="ACK")
                if type(obj.get("trigger")) is not int or obj["trigger"] != 1:
                    raise ValueError("启动信号必须为数字 1")
                if set(obj) == {"trigger"}:
                    current = self.store.active()
                    if current and not current["trigger_id"].startswith("single."):
                        raise ValueError("请先处理上批，勿混用两种触发方式")
                    key = current["trigger_id"] if current else "single." + uuid4().hex
                elif set(obj) == {"trigger_id", "trigger"}:
                    key = identifier(obj["trigger_id"])
                    if key.startswith(("single.", "manual.")):
                        raise ValueError("触发号使用了保留前缀")
                else:
                    raise ValueError("请核对 PLC 触发字段")
                existing = self.store.batch(key)
                if existing:
                    return response(existing)
                worker = self.start_batch(key)
            else:
                key = validate_check(obj)
                if key.startswith("manual."):
                    raise ValueError("请勿使用保留前缀")
                if respond is not None:
                    if not self._verify_allowed(gw, session, received):
                        return respond(dict(request_id=key, state="LOCK"))
                    if self.worker or d.panel.busy or (d.job and d.job.busy):
                        return respond(dict(request_id=key, state="BUSY"))
                    self._current()
                worker = self._start_check(obj)
        if worker:
            worker.join()
        with d.operation_lock:
            if role == "verify":
                reply = verification_reply(self.store.verification(key))
                if respond is None:
                    return reply
                if not self._verify_allowed(gw, session, received):
                    return respond(dict(request_id=key, state="LOCK"))
                return respond(reply)
            return response(self.store.batch(key))

    def _run(self, target, *args):
        self.stop.clear()
        self.stamp = uuid4().hex
        worker = self.worker = threading.Thread(target=target, args=args, name="M1-measure", daemon=False)
        try:
            worker.start()
        except RuntimeError:
            self.worker = None
            self._disarm()
            self._auto_stop("未能启动采集线程，自动生产已停止")
            raise
        return worker

    def start_batch(self, key, manual=False):
        self._admit(manual)
        cfg = self._ready()
        if self.store.active():
            raise ValueError("请先核对上批或等待 PLC 确认")
        panel = self.desk.panel
        cycle = max(panel.next_cycle, self.store.max_cycle() + 1)
        while (panel.results / "batches" / f"M1-{cycle}").exists():
            cycle += 1
        if cycle > 2147483647:
            raise ValueError("批号已超限")
        saved = {k: cfg[k] for k in ("reference_ma", "resistance_max_ohm", "limits", "attenuation_db")}
        snapshot = dict(self.config, **saved, manual=manual, print_enabled=bool(self.print_session and not manual))
        self.store.begin(key, cycle, snapshot)
        panel.next_cycle = cycle + 1
        self.message = f"第 {cycle} 批采集中，请保持工件位置"
        try:
            return self._run(self.collect, key, cycle, snapshot)
        except RuntimeError as exc:
            self.store.finish(key, hold_all(snapshot, "未能启动采集"))
            raise ValueError("未能启动采集，请核对后复位") from exc

    def collect(self, key, cycle, config):
        folder, elapsed = "", None
        try:
            rows, folder, elapsed = inspection.measure(self.desk.panel, key, cycle, config, self.stop)
            rows = measurement_results(rows, config)
        except (TimeoutError, ConnectionError) as exc:
            rows = measurement_results(hold_all(config, f"采集失败，{type(exc).__name__} {exc}".strip()), config)
        except (Exception, SystemExit) as exc:
            print(f"M1 {cycle} 采集失败 {exc}", flush=True)
            rows = hold_all(config, "采集或保存异常，需核对仪表和原始记录")
        unmeasured = all_unmeasured(rows)
        should_print = (config["print_enabled"] and not unmeasured
                        and all(r["status"] in ("PASS", "FAIL") for r in rows))
        if should_print:
            try:
                with self.desk.operation_lock:
                    self._current()
                    if not self._network()["plc"] or not self.armed or not self.print_session or self.stop.is_set():
                        raise ValueError("本次喷码授权已失效")
                    batch = self.store.stage_print(key, rows, folder, elapsed)
                    self.message = f"第 {cycle} 批测量完成，等待八个喷码回执"
                # Keep the batch BUSY until all receipts are durable. Neither
                # an ACK nor a replay can issue another job while we wait.
                self.printer.send_batch(batch, config["printer_host"], config["printer_port"], self.print_stop)
            except (Exception, SystemExit) as exc:
                print(f"M1 {cycle} 喷码未确认 {exc}", flush=True)
                rows = print_hold(rows)
        with self.desk.operation_lock:
            try:
                if self.stop.is_set() and not should_print:
                    rows = hold_all(config, "本批中断，待核对实物")
                self.store.finish(key, rows, folder, elapsed)
                result = response(self.store.batch(key))
                if result["state"] == "HOLD":
                    self._disarm()
                    self.message = ("喷码未确认，已撤销授权。请先核对喷码队列及实物，禁止重发"
                                    if any("measured_status" in r for r in rows)
                                    else "有待核项，已撤销授权。整批暂停，请核对后复位")
                elif config["manual"]:
                    self.store.ack(key, result["results"])
                    self.message = "本机联测完成，未向 PLC 或喷码机发送数据"
                elif unmeasured:
                    self.message = "八槽均未测到有效数据，整批未喷码，结果 11111111，等待 PLC 确认"
                elif any(r.get("acquisition_ng") for r in rows):
                    self.message = ("未测到的槽位判 NG，已发送跳过指令，等待 PLC 确认" if should_print
                                    else "未测到的槽位判 NG，等待 PLC 确认")
                else:
                    self.message = "八路检测完成，等待 PLC 确认"
            except Exception as exc:
                self._disarm()
                self.message = "批次存储异常，请停止并重启工作台核对"
                self._auto_stop(self.message, fatal=True)
                print(f"M1 {cycle} 存储失败 {exc}", flush=True)
            finally:
                self.worker = None

    def _start_check(self, obj, manual=False):
        cycle, slot = obj["cycle"], obj["slot"]
        old = self.store.verification(obj["request_id"])
        if old:
            if any(obj[k] != old[k] for k in obj):
                raise ValueError("同一复核号的批次、位置或二维码已变化")
            return None
        self._admit(manual)
        batch = self.store.by_cycle(cycle)
        if not batch or batch["state"] != "ACK" or any(r["status"] == "HOLD" for r in batch["rows"]):
            raise ValueError("请提供已确认且无待核项的首测批次")
        row = batch["rows"][slot-1]
        if row["slot"] != slot or row["status"] != "PASS" or not row["tag_id"]:
            raise ValueError("该位置无合格首测记录，禁止复核放行")
        port = inspection.verify_port(self.config["verify_rf"], self.desk.panel.cfg)
        # Fixed when the request is admitted: the port, and whether the PLC is told the outcome.
        # A manual re-check runs with the service closed and never reaches the PLC.
        record = dict(obj, state="BUSY", tag_id="", expected=row["tag_id"], reason="正在复核", folder="",
                      port=port, notify=bool(self.config["verify_notify"]) and not manual)
        self.store.save_verification(record)
        self.message = f"{port} 复核第 {cycle} 批位置 {slot}"
        try:
            return self._run(self.check, record)
        except RuntimeError as exc:
            self.store.save_verification(dict(record, state="HOLD", reason="无法启动复核"))
            raise ValueError("复核未启动，请核对工作台") from exc

    def _notify_plc(self, record):
        """Tell the authorised PLC connection the outcome of one re-check. Never raises.

        Sent once, after the record is stored. The PLC must treat a missing notice as "do not
        release". The message format still has to be agreed with the PLC side (docs/M1-WebSocket.md).
        """
        try:
            gateway = self.gateway
            # _network() withdraws the authorisation when the PLC connection is gone or was replaced.
            if gateway is None or not self._network()["plc"] or not self.armed:
                return False
            if plc_tcp.is_tcp(self.config):
                wire = plc_tcp.verify_notice(record, self.config["plc_protocol"] == "tcp_binary")
                note = f"已通知复核结果 · 位置 {record['slot']} {record['state']}"
                return gateway.notify(self.plc_session, wire, note)
            return gateway.notify("plc", dict(verify=verification_reply(record)))
        except Exception as exc:
            print(f"M1 复核结果通知 PLC 失败 {exc}", flush=True)
            return False

    def check(self, record):
        port = record["port"]
        try:
            tag, folder = inspection.verify_id(self.desk.panel, record["request_id"], self.stop, port)
            record.update(tag_id=tag, folder=folder)
            if not tag or record["qr"] == "NA":
                record.update(state="HOLD", reason=f"{port} 身份未确认，请核对复核报告" if not tag else "未识别二维码")
            elif record["qr"] == tag == record["expected"]:
                record.update(state="MATCH", reason=f"首测、实扫与 {port} 编号一致")
            else:
                record.update(state="MISMATCH", reason=f"首测、实扫与 {port} 编号不一致")
        except (Exception, SystemExit) as exc:
            print(f"M1 {port} 复核失败 {exc}", flush=True)
            record.update(state="HOLD", reason=f"{port} 读取异常，请检查设备和原始记录")
        with self.desk.operation_lock:
            try:
                if self.stop.is_set():
                    record.update(state="HOLD", reason="复核中断，需核对实物")
                self.store.save_verification(record)
                self.message = record["reason"]
                if record["notify"]:
                    sent = self._notify_plc(record)
                    self.message += "，已通知 PLC" if sent else "，未能通知 PLC，按未放行处理"
            except Exception as exc:
                self.message = "复核存储失败，请先核对实物与存储"
                self._disarm()
                self._auto_stop(self.message, fatal=True)
                print(f"M1 {port} 存储失败 {exc}", flush=True)
            finally:
                self.worker = None
