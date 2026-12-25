"""M2 scanner transport. Each physical piece occupies one UTF-8 line, even on a missed read."""

from ipaddress import IPv4Address

from .line_tcp import LineGateway
from .m2_socket import _decode


SEPARATORS = {"csv": ",", "pipe": "|", "tab": "\t"}


def is_tcp(config):
    return config.get("scan_protocol") == "tcp"


def preview(config):
    return is_tcp(config) and config.get("scan_preview", True)


def validate(config):
    if config.get("scan_protocol", "ws") not in ("ws", "tcp"):
        raise ValueError("请选择扫码传输模式")
    if config.get("scan_format", "csv") not in (*SEPARATORS, "json"):
        raise ValueError("请选择支持的双码格式")
    if type(config.get("scan_preview", True)) is not bool:
        raise ValueError("请确认是否仅预览扫码报文")
    ip = config.get("scan_ip", "")
    if not isinstance(ip, str):
        raise ValueError("请填写扫码枪客户端 IPv4 地址")
    if not is_tcp(config):
        return config
    try:
        addr = IPv4Address(ip)
        if addr.is_multicast or addr.is_unspecified or addr.is_reserved:
            raise ValueError
    except ValueError:
        raise ValueError("请填写允许接入的扫码枪客户端 IPv4 地址") from None
    return dict(config, scan_format=config.get("scan_format", "csv"), scan_preview=preview(config))


def normalize(code):
    return "NA" if code.casefold() in ("na", "noread") else code


def _parse(raw, fmt):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("请核对扫码枪的 UTF-8 编码") from None
    if fmt == "json":
        try:
            obj = _decode(text)
        except (ValueError, RecursionError):
            raise ValueError("请检查双码 JSON 的字段和格式") from None
        if set(obj) != {"scan_id", "qr1", "qr2"}:
            raise ValueError("JSON 需要 scan_id、qr1 和 qr2")
        return obj
    if text.startswith(("{", "[", "GET ", "POST ", "HTTP/")):
        raise ValueError("请核对扫码格式，当前接收分隔文本")
    if fmt == "csv":
        text = text.replace("，", ",")
    fields = text.split(SEPARATORS[fmt])
    if len(fields) == 1:
        if any(sep in text for sep in SEPARATORS.values()):
            raise ValueError("请核对扫码格式及分隔符")
        return dict(qr1=text, qr2="NA")
    if len(fields) not in (2, 3):
        raise ValueError("每行请发送 NoRead、单码、双码或事件号加双码")
    if fmt == "csv":
        fields[1:] = [part.lstrip(" ") for part in fields[1:]]
    obj = dict(qr1=fields[-2], qr2=fields[-1])
    if len(fields) == 3:
        obj["scan_id"] = fields[0]
    return obj


class ScanGateway(LineGateway):
    role = "scan"
    label = "扫码"
    waiting = "扫码端已连接，等待扫码"
    multiple = True

    def __init__(self, handle, config):
        super().__init__(handle, config["scan_ip"])
        self._preview = preview(config)
        self._format = config["scan_format"]

    def _line(self, client, raw, ending, received):
        self._report("正在核对扫码数据", raw + ending)
        try:
            obj = _parse(raw, self._format)
            result = self._handle(self, "scan", obj)
        except OSError:
            raise ValueError("扫码保存失败，请检查记录库和磁盘") from None
        except ValueError as exc:
            if not self._preview:
                raise
            self._report("PREVIEW · 未入队 · " + str(exc))
        else:
            missing = sum(normalize(obj[key]) == "NA" for key in ("qr1", "qr2"))
            kind = ("双码", "单码，缺码判 NG", "NoRead，缺码判 NG")[missing]
            if not self._preview:
                self._report(f"OK · 已保存扫码记录 {result['id']} · {kind}")
                client.sendall(b"OK\r\n")
                return
            self._report(f"PREVIEW · {kind}，未入队")
        client.sendall(b"PREVIEW\r\n")
