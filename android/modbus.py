# -*- coding: utf-8 -*-
"""LY5000D 安卓版通讯层：Modbus RTU over TCP（串口服务器/异地组网透传），只读。
从桌面版 meter.py 移植，保留 v9 的修正：逐字节重同步、轮询间清迟到帧。"""
import json, math, socket, struct, time

# 量：(显示名, 单位, 小数位)
QTY = {
    "Ua": ("A相电压", "V", 1), "Ub": ("B相电压", "V", 1), "Uc": ("C相电压", "V", 1),
    "Uab": ("AB线电压", "V", 1), "Ubc": ("BC线电压", "V", 1), "Uca": ("CA线电压", "V", 1),
    "Ia": ("A相电流", "A", 2), "Ib": ("B相电流", "A", 2), "Ic": ("C相电流", "A", 2),
    "In": ("零序电流", "A", 2),
    "P": ("总有功功率", "kW", 2), "Q": ("总无功功率", "kvar", 2), "S": ("总视在功率", "kVA", 2),
    "Pa": ("A相有功", "kW", 2), "Pb": ("B相有功", "kW", 2), "Pc": ("C相有功", "kW", 2),
    "Qa": ("A相无功", "kvar", 2), "Qb": ("B相无功", "kvar", 2), "Qc": ("C相无功", "kvar", 2),
    "Sa": ("A相视在", "kVA", 2), "Sb": ("B相视在", "kVA", 2), "Sc": ("C相视在", "kVA", 2),
    "PFa": ("A相功率因数", "", 3), "PFb": ("B相功率因数", "", 3), "PFc": ("C相功率因数", "", 3),
    "PF": ("总功率因数", "", 3), "F": ("频率", "Hz", 2),
    "EP": ("正向有功电能", "kWh", 1), "EPn": ("反向有功电能", "kWh", 1),
    "EQ": ("正向无功电能", "kvarh", 1), "EQn": ("反向无功电能", "kvarh", 1),
}
SIZE = {"u16": 1, "s16": 1, "u32": 2, "s32": 2, "f32": 2}

# LY5000D 说明书模板（与桌面版 templates.json 一致；通讯值为二次值，电流/功率乘 CT，电能不乘）
LY5000D = {
    "secondary": True, "e_secondary": False, "fc": 3, "order": "ABCD", "spans": [[0, 37]],
    "items": [
        {"key": "Ua", "addr": 0, "type": "u16", "scale": 0.1},
        {"key": "Ub", "addr": 1, "type": "u16", "scale": 0.1},
        {"key": "Uc", "addr": 2, "type": "u16", "scale": 0.1},
        {"key": "Ia", "addr": 3, "type": "u16", "scale": 0.001},
        {"key": "Ib", "addr": 4, "type": "u16", "scale": 0.001},
        {"key": "Ic", "addr": 5, "type": "u16", "scale": 0.001},
        {"key": "In", "addr": 6, "type": "u16", "scale": 0.001},
        {"key": "P", "addr": 7, "type": "s16", "scale": 0.001},
        {"key": "Pa", "addr": 8, "type": "s16", "scale": 0.001},
        {"key": "Pb", "addr": 9, "type": "s16", "scale": 0.001},
        {"key": "Pc", "addr": 10, "type": "s16", "scale": 0.001},
        {"key": "Q", "addr": 11, "type": "s16", "scale": 0.001},
        {"key": "Qa", "addr": 12, "type": "s16", "scale": 0.001},
        {"key": "Qb", "addr": 13, "type": "s16", "scale": 0.001},
        {"key": "Qc", "addr": 14, "type": "s16", "scale": 0.001},
        {"key": "S", "addr": 15, "type": "u16", "scale": 0.001},
        {"key": "Sa", "addr": 16, "type": "u16", "scale": 0.001},
        {"key": "Sb", "addr": 17, "type": "u16", "scale": 0.001},
        {"key": "Sc", "addr": 18, "type": "u16", "scale": 0.001},
        {"key": "PF", "addr": 19, "type": "s16", "scale": 0.001},
        {"key": "PFa", "addr": 20, "type": "s16", "scale": 0.001},
        {"key": "PFb", "addr": 21, "type": "s16", "scale": 0.001},
        {"key": "PFc", "addr": 22, "type": "s16", "scale": 0.001},
        {"key": "Uab", "addr": 23, "type": "u16", "scale": 0.1},
        {"key": "Ubc", "addr": 24, "type": "u16", "scale": 0.1},
        {"key": "Uca", "addr": 25, "type": "u16", "scale": 0.1},
        {"key": "F", "addr": 26, "type": "u16", "scale": 0.01},
        {"key": "EP", "addr": 29, "type": "u32", "scale": 0.01},
        {"key": "EQ", "addr": 31, "type": "u32", "scale": 0.01},
        {"key": "EPn", "addr": 33, "type": "u32", "scale": 0.01},
        {"key": "EQn", "addr": 35, "type": "u32", "scale": 0.01},
    ],
}
# 总览页要显示的量（顺序）
OVERVIEW_KEYS = ["P", "PF", "Ua", "Ub", "Uc", "Ia", "Ib", "Ic", "F", "EP"]


class ModbusError(Exception):
    """通讯失败（超时、CRC 错等）"""


class ModbusNoise(ModbusError):
    """收到数据但凑不成合法帧：干扰，或多块表地址重复同时应答"""


def crc16(data: bytes) -> bytes:
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return struct.pack("<H", c)


class TcpLink:
    """串口服务器 TCP Server 透传（RTU over TCP，不是 Modbus TCP）"""
    def __init__(self, host, port, connect_timeout=6):
        self.s = socket.create_connection((host, int(port)), timeout=connect_timeout)
        self.s.settimeout(0.05)

    def flush(self):
        self.s.setblocking(False)
        try:
            while self.s.recv(4096):
                pass
        except (BlockingIOError, InterruptedError):
            pass
        finally:
            self.s.settimeout(0.05)

    def send(self, d):
        self.s.sendall(d)

    def recv(self):
        try:
            d = self.s.recv(4096)
        except socket.timeout:
            return b""
        if not d:
            raise ConnectionError("串口服务器断开了连接")
        return d

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


class Master:
    def __init__(self, link, slave=1, timeout=8.0):
        self.link, self.slave, self.timeout = link, slave, timeout

    def read(self, addr, count, fc=3, slave=None):
        slave = self.slave if slave is None else slave
        req = struct.pack(">BBHH", slave, fc, addr, count)
        req += crc16(req)
        self.link.flush()
        self.link.send(req)
        buf, end = b"", time.monotonic() + self.timeout
        while time.monotonic() < end:
            buf += self.link.recv()
            for k in range(max(0, len(buf) - 4)):
                if buf[k] != slave:
                    continue
                if buf[k + 1] == fc and buf[k + 2] == count * 2:
                    f = buf[k:k + 5 + count * 2]
                    if len(f) == 5 + count * 2 and crc16(f[:-2]) == f[-2:]:
                        time.sleep(.01)
                        return list(struct.unpack(f">{count}H", f[3:-2]))
                elif buf[k + 1] == fc | 0x80:
                    f = buf[k:k + 5]
                    if crc16(f[:3]) == f[3:]:
                        raise ModbusError(f"电表拒绝请求，异常码 {f[2]}")
        time.sleep(min(1, self.timeout / 3))  # 等迟到应答流走
        if buf:
            raise ModbusNoise("校验错/地址重复")
        raise ModbusError("无应答")

    def drain(self, dt):
        """两块表轮询之间清掉链路上迟到的应答，避免错帧串到下一块表。"""
        if dt <= 0:
            return
        end = time.monotonic() + dt
        while time.monotonic() < end:
            try:
                if not self.link.recv():
                    continue
            except Exception:
                break
        try:
            self.link.flush()
        except Exception:
            pass


def decode(words, typ, order="ABCD"):
    if typ == "u16":
        return words[0]
    if typ == "s16":
        return struct.unpack(">h", struct.pack(">H", words[0]))[0]
    if order == "CDAB":
        words = words[::-1]
    raw = struct.pack(">HH", *words)
    return struct.unpack({"u32": ">I", "s32": ">i", "f32": ">f"}[typ], raw)[0]


def kind_of(key):
    return "" if key[0] == "F" or key.startswith("PF") else "E" if key[0] == "E" else "P" if key[0] in "PQS" else key[0]


def read_template(m, tpl=LY5000D, ct=1.0, pt=1.0):
    """读一块表，返回 {量: 值}。电流/功率乘 CT（二次值），电能不乘。"""
    items, fc, order = tpl["items"], tpl.get("fc", 3), tpl.get("order", "ABCD")
    regs = {}
    for a, n in tpl["spans"]:
        regs.update(zip(range(a, a + n), m.read(a, n, fc)))
    fac = {"U": pt, "I": ct, "P": pt * ct}
    out = {}
    for i in items:
        w = [regs.get(i["addr"] + k) for k in range(SIZE[i["type"]])]
        if None in w:
            continue
        v = decode(w, i["type"], order) * i.get("scale", 1)
        if not math.isfinite(v):
            continue
        kind = kind_of(i["key"])
        if tpl.get("secondary") and kind in fac:
            v *= fac[kind]
        out[i["key"]] = v
    return out
