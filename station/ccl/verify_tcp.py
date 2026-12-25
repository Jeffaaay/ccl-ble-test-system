"""RF2.4 verification over a dedicated, single-peer TCP text connection."""

from ipaddress import IPv4Address
import json
import re
from threading import Thread

from .line_tcp import LineGateway
from .m2_socket import _decode


def validate(config):
    if config["verify_protocol"] not in ("tcp", "ws"):
        raise ValueError("请选择复核传输模式")
    ip = config["verify_ip"]
    if not isinstance(ip, str):
        raise ValueError("请填写复核客户端 IPv4 地址或留空")
    if config["verify_protocol"] == "tcp" and ip:
        try:
            addr = IPv4Address(ip)
            if addr.is_multicast or addr.is_unspecified or addr.is_reserved:
                raise ValueError
        except ValueError:
            raise ValueError("请核对复核端来源 IPv4 地址，不启用时留空") from None


def _parse(raw):
    try:
        text = raw.decode("utf8")
    except UnicodeDecodeError:
        raise ValueError("复核报文须使用 UTF-8") from None
    if text.lstrip().startswith("{"):
        try:
            return _decode(text), True
        except (ValueError, RecursionError):
            raise ValueError("请核对复核 JSON 格式及字段") from None
    fields = text.split(",")
    if len(fields) != 4 or not all(re.fullmatch(r"[0-9]{1,10}", field) for field in fields[1:3]):
        raise ValueError("每行需要复核号、首测批号、原位置和实扫二维码，以英文逗号分隔")
    key, cycle, slot, qr = fields
    return dict(request_id=key, cycle=int(cycle), slot=int(slot), qr=qr), False


class VerifyGateway(LineGateway):
    role = "verify"
    label = "复核"
    waiting = "复核端已连接，等待复核请求"
    multiple = False

    def _line(self, client, raw, ending, received):
        obj, as_json = _parse(raw)
        with self._lock:
            if self._client is not client:
                return
            self._processing = client
            self._note = "已收到复核请求"
        Thread(target=self._reply, args=(client, obj, as_json, received),
               daemon=True, name="CCL-verify-request").start()

    def _reply(self, client, obj, as_json, received):
        def respond(reply):
            key, state = reply["request_id"], reply["state"]
            if key != obj["request_id"] or state not in ("MATCH", "MISMATCH", "HOLD", "LOCK", "BUSY"):
                raise ValueError("复核回复异常")
            text = json.dumps(reply, ensure_ascii=False, allow_nan=False) if as_json else f"{key},{state}"
            with self._lock:
                if self._client is not client:
                    return
                client.sendall(text.encode("utf8") + b"\r\n")
                self._processing = None
                self._note = f"{state} · 复核号 {key}"

        try:
            self._handle(self, "verify", obj, session=client, received=received, respond=respond)
        except Exception as exc:
            with self._lock:
                self._drop(client, exc)
