# -*- coding: utf-8 -*-
"""LY5000D 电表通讯层：Modbus RTU（串口 / 串口服务器透传 / 模拟），除“修改电表地址”外全部只读。"""
import json, math, random, socket, struct, time
from pathlib import Path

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


ADDR_REG = 0x51      # 通信地址寄存器（说明书第 27 页）


class ModbusError(Exception):
    """通讯失败（超时、CRC 错等）"""


class ModbusNoise(ModbusError):
    """收到了数据但凑不成合法帧：参数不符、干扰，或多块表地址重复同时应答"""


class ModbusException(ModbusError):
    """从站有应答，但拒绝了请求（地址或功能码不支持）"""


def crc16(data: bytes) -> bytes:
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return struct.pack("<H", c)


def hexs(b: bytes) -> str:
    return b.hex(" ").upper()


# ---------------------------------------------------------------- 传输
class SerialLink:
    def __init__(self, port, baud=9600, parity="N", stop=1):
        import serial
        self.s = serial.Serial(port, baud, 8, parity, stop, timeout=0.05, write_timeout=1)

    def flush(self): self.s.reset_input_buffer()
    def send(self, d): self.s.write(d)
    def recv(self): return self.s.read(max(1, self.s.in_waiting))
    def close(self): self.s.close()


class TcpLink:
    """串口服务器 TCP Server 透传（RTU over TCP，不是 Modbus TCP）"""
    def __init__(self, host, port):
        self.s = socket.create_connection((host, int(port)), timeout=3)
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

    def send(self, d): self.s.sendall(d)

    def recv(self):
        try:
            d = self.s.recv(4096)
        except socket.timeout:
            return b""
        if not d:
            raise ConnectionError("串口服务器断开了连接")
        return d

    def close(self): self.s.close()


class SimLink:
    """模拟从站：按 LY5000D 说明书的地址回 RTU 帧，用来在没有电表时试界面。数据全是假的。"""
    CT = 50

    def __init__(self, slave=1):
        self.slaves = {slave} if isinstance(slave, int) else set(slave)
        self.buf, self.t0, self.ep, self.cur = b"", time.time(), 2469.12, 1

    def regs(self):
        t = time.time() - self.t0
        n = lambda a: random.uniform(-a, a)
        u = [229.5 + n(.6), 230.8 + n(.6), 228.9 + n(.6)]
        i = [2.4 + .5 * math.sin(t / 20) + n(.02), 2.2 + .4 * math.sin(t / 25) + n(.02), 2.5 + n(.02)]
        i = [x * (.8 + .2 * self.cur) for x in i]      # 各表电流不同，便于分辨
        pf = [.93 + n(.004), .92 + n(.004), .94 + n(.004)]
        s = [a * b for a, b in zip(u, i)]; p = [a * b for a, b in zip(s, pf)]
        q = [math.sqrt(a * a - b * b) for a, b in zip(s, p)]
        S = math.hypot(sum(p), sum(q)); self.ep += .001
        ul = [math.sqrt(a*a + b*b + a*b) for a, b in ((u[0], u[1]), (u[1], u[2]), (u[2], u[0]))]
        v = [x * 10 for x in u] + [x * 1000 for x in i] + [60] + [sum(p), *p, sum(q), *q, S, *s]
        v += [x * 1000 for x in (sum(p) / S, *pf)] + [x * 10 for x in ul] + [(50 + n(.02)) * 100] * 3
        r = {k: round(x) for k, x in enumerate(v)}
        for a, x in ((29, self.ep + 300 * (self.cur - 1)), (31, self.ep * .3), (33, 0), (35, 0)):
            x = round(x * 100); r[a], r[a + 1] = x >> 16, x & 0xFFFF
        r.update({0x51: self.cur, 0x52: 3, 0x53: 0, 0x59: 1, 0x5A: self.CT})
        return r

    def flush(self): self.buf = b""

    def send(self, d):
        sl, fc, a, n = struct.unpack(">BBHH", d[:6])
        if fc == 16 and sl in self.slaves and a == ADDR_REG:
            self.slaves.discard(sl); self.slaves.add(struct.unpack(">H", d[7:9])[0])
            self.buf = d[:6] + crc16(d[:6]); return
        if sl not in self.slaves:
            return
        self.cur = sl
        r = self.regs()
        if fc != 3:
            b = bytes([sl, fc | 0x80, 1])
        elif any(x not in r for x in range(a, a + n)):
            b = bytes([sl, fc | 0x80, 2])
        else:
            b = bytes([sl, fc, n * 2]) + b"".join(struct.pack(">H", r[x] & 0xFFFF) for x in range(a, a + n))
        self.buf = b + crc16(b)

    def recv(self):
        d, self.buf = self.buf, b""
        if not d: time.sleep(.02)
        return d

    def close(self): pass


# ---------------------------------------------------------------- 主站
class Master:
    def __init__(self, link, slave=1, timeout=0.6, log=None):
        self.link, self.slave, self.timeout, self.log = link, slave, timeout, log or (lambda *_: None)

    def read(self, addr, count, fc=3, slave=None):
        slave = self.slave if slave is None else slave
        req = struct.pack(">BBHH", slave, fc, addr, count)
        req += crc16(req)
        self.link.flush()
        self.log("TX", hexs(req))
        self.link.send(req)
        buf, end = b"", time.monotonic() + self.timeout
        while time.monotonic() < end:
            buf += self.link.recv()
            # 逐字节找帧头，容忍前面的杂字节或 485 回显
            for k in range(max(0, len(buf) - 4)):
                if buf[k] != slave: continue
                if buf[k+1] == fc and buf[k+2] == count * 2:
                    f = buf[k:k + 5 + count * 2]
                    if len(f) == 5 + count * 2 and crc16(f[:-2]) == f[-2:]:
                        self.log("RX", hexs(f))
                        time.sleep(.01)
                        return list(struct.unpack(f">{count}H", f[3:-2]))
                elif buf[k+1] == fc | 0x80:
                    f = buf[k:k + 5]
                    if crc16(f[:3]) == f[3:]:
                        self.log("RX", hexs(f))
                        raise ModbusException(f"电表拒绝请求，异常码 {f[2]}（地址 0x{addr:04X}）")
        if isinstance(self.link, TcpLink):   # 等迟到的应答流走，避免被当成下一条请求的回复
            time.sleep(min(1, self.timeout / 3))
        self.log("RX", (hexs(buf) + "  ← 帧不完整或 CRC 错") if buf else "超时，无应答")
        if buf: raise ModbusNoise("收到数据但校验不对：检查波特率/校验位/干扰，或有电表地址重复")
        raise ModbusError("电表无应答")

    def drain(self, dt):
        """两块表轮询之间清掉链路上迟到的应答。
        经 4G/异地组网透传时，上一块表回得慢，应答会在下一条请求发出后才到，
        被下一块表的读取当成杂帧（报“校验错/地址重复”）。这里等 dt 秒把迟到帧收完丢弃。"""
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


# ---------------------------------------------------------------- 模板与解码
def load_templates(path):
    return json.loads(Path(path).read_text("utf-8"))


def decode(words, typ, order="ABCD"):
    if typ == "u16": return words[0]
    if typ == "s16": return struct.unpack(">h", struct.pack(">H", words[0]))[0]
    if order == "CDAB": words = words[::-1]
    raw = struct.pack(">HH", *words)
    return struct.unpack({"u32": ">I", "s32": ">i", "f32": ">f"}[typ], raw)[0]


def blocks(items, limit=60):
    """把地址连续的寄存器并成一次读取；不跨空洞，免得电表报非法地址。"""
    out = []
    for a, n in sorted({(i["addr"], SIZE[i["type"]]) for i in items}):
        if out and a <= out[-1][0] + out[-1][1] and a + n - out[-1][0] <= limit:
            out[-1][1] = max(out[-1][1], a + n - out[-1][0])
        else:
            out.append([a, n])
    return out


def read_template(m, tpl, ct=1.0, pt=1.0, ratio="auto", e_ratio=False, order=None):
    """返回 {量: 值}。ratio: auto=按模板 / on=强制乘变比 / off=不乘"""
    items, fc, order = tpl["items"], tpl.get("fc", 3), order or tpl.get("order", "ABCD")
    regs = {}
    for a, n in tpl.get("spans") or blocks(items):   # spans: 手册确认中间无空洞的连续区，减少请求次数
        try:
            regs.update(zip(range(a, a + n), m.read(a, n, fc)))
        except ModbusException:
            for i in items:           # 整块被拒：逐个读，能读几个算几个
                if a <= i["addr"] < a + n:
                    try:
                        k = SIZE[i["type"]]
                        regs.update(zip(range(i["addr"], i["addr"] + k), m.read(i["addr"], k, fc)))
                    except ModbusException:
                        pass
    use = {"auto": tpl.get("secondary", False), "on": True, "off": False}[ratio]
    fac = {"U": pt, "I": ct, "P": pt * ct}
    out = {}
    for i in items:
        w = [regs.get(i["addr"] + k) for k in range(SIZE[i["type"]])]
        if None in w: continue
        v = decode(w, i["type"], order) * i.get("scale", 1)
        if not math.isfinite(v): continue
        kind = kind_of(i["key"])
        if use and kind in fac: v *= fac[kind]
        if kind == "E" and (e_ratio or tpl.get("e_secondary") and ratio != "off"): v *= pt * ct
        out[i["key"]] = v
    return out


def kind_of(key):
    return "" if key[0] == "F" or key.startswith("PF") else "E" if key[0] == "E" else "P" if key[0] in "PQS" else key[0]


def score(v):
    """合理性评分 0~100：靠电压范围、频率、线/相电压 √3 关系、P²+Q²=S² 判断模板对不对。"""
    u = [v[k] for k in ("Ua", "Ub", "Uc") if k in v]
    good = [x for x in u if 176 <= x <= 280]
    if not good or any(x < 0 or x > 300 for x in u): return 0
    pts, tot = 40 * len(good) / 3, 40
    ul = [v[k] for k in ("Uab", "Ubc", "Uca") if k in v]
    if len(ul) == 3 and len(u) == 3:
        tot += 25
        if sum(u) and abs(sum(ul) / sum(u) / math.sqrt(3) - 1) < .04: pts += 25
    if "F" in v:
        tot += 25
        if 49 <= v["F"] <= 51: pts += 25
    if all(k in v for k in "PQS"):
        tot += 10
        if abs(math.hypot(v["P"], v["Q"]) - abs(v["S"])) <= .05 * abs(v["S"]) + .02: pts += 10
    # 可核对的项越少，可信度上限越低
    return round(100 * pts / tot * min(1, .5 + tot / 200))


def detect(m, tpls, progress=lambda *_: None):
    """逐个模板试读，返回 [(分数, 模板名, 字序, 功能码, 数值)]，高分在前"""
    res, alive = [], False
    for name, t in tpls.items():
        if not t["items"]: continue
        has32 = any(i["type"] == "f32" for i in t["items"])
        for fc in (3, 4):
            for order in (("ABCD", "CDAB") if has32 else (t.get("order", "ABCD"),)):
                progress(f"试读：{name}  FC{fc:02d} {order}")
                try:
                    v = read_template(m, dict(t, fc=fc), order=order)
                    alive = True
                except ModbusException:
                    alive = True; continue
                except ModbusError:
                    continue
                sc = score(v)
                if sc: res.append((sc, name, order, fc, v))
            if res and res[-1][1] == name: break
    if not alive: raise ModbusError("所有试读都没有应答，先查接线、地址和波特率")
    return sorted(res, key=lambda r: -r[0])


def scan_regs(m, start, end, fc=3, progress=lambda *_: None, stop=lambda: False):
    out, a, silent, alive = {}, start, 0, False
    while a <= end and not stop():
        n = min(10, end - a + 1)
        progress(f"扫描 0x{a:04X} …")
        try:
            out.update(zip(range(a, a + n), m.read(a, n, fc))); alive = True
        except ModbusError as e:
            alive = alive or isinstance(e, ModbusException)
            if alive:       # 有的表对含空地址的块直接不应答，所以超时也逐个补读
                for x in range(a, a + n):
                    if stop(): break
                    try: out[x] = m.read(x, 1, fc)[0]
                    except ModbusError: pass
            else:
                silent += 1
                if silent >= 5: raise
        a += n
    return out


def write_addr_frame(slave, new):
    """10H 预置单个寄存器。寄存器写死为通信地址，避免误写密码、变比等其他参数"""
    f = struct.pack(">BBHHBH", slave, 16, ADDR_REG, 1, 2, new)
    return f + crc16(f)


def change_addr(m, old, new, progress=lambda *_: None):
    """修改电表地址，返回说明文字；任何一步检查不过就抛 ModbusError，且写指令最多只发一次"""
    if not (1 <= old <= 247 and 1 <= new <= 247 and old != new): raise ModbusError("地址应为 1～247，且新旧地址不能相同")
    progress(f"检查地址 {old} 的电表 …")
    for _ in range(3):      # 连读三次：同地址有多块表时容易在这里露出冲突
        try: v = m.read(ADDR_REG, 1, 3, slave=old)[0]
        except ModbusNoise: raise ModbusError(f"没有修改：地址 {old} 的应答校验不对，可能有多块表同为此地址。请只接一块表再改")
        except ModbusException: raise ModbusError("没有修改：电表不支持读取地址寄存器 0x51，请在面板上改")
        except ModbusError: raise ModbusError(f"没有修改：地址 {old} 无应答。要先能通讯才能用命令改地址，否则请在面板上改")
        if v != old: raise ModbusError(f"没有修改：寄存器 0x51 读到 {v}，与当前地址 {old} 不符，说明这块表的地址表和说明书不同。请在面板上改")
    progress(f"检查新地址 {new} 是否空闲 …")
    try: m.read(ADDR_REG, 1, 3, slave=new); used = True
    except (ModbusNoise, ModbusException): used = True
    except ModbusError: used = False
    if used: raise ModbusError(f"没有修改：地址 {new} 已有电表应答，请换一个地址")
    progress(f"写入新地址 {new} …")
    f = write_addr_frame(old, new)
    m.link.flush(); m.log("TX", hexs(f) + "  ← 修改地址"); m.link.send(f)
    buf, end = b"", time.monotonic() + m.timeout
    while time.monotonic() < end and len(buf) < 8: buf += m.link.recv()
    m.log("RX", hexs(buf) or "写入后无回执，下面用读取来核对")
    time.sleep(1)
    progress(f"核对新地址 {new} …")      # 以读回为准，不以回执为准
    for a in (new, new, old, new):
        try:
            v = m.read(ADDR_REG, 1, 3, slave=a)[0]
            if a == new and v == new: return f"修改成功：地址 {old} → {new}，已用新地址读回核对。"
            if a == old: raise ModbusException(f"电表仍在用地址 {old}，修改没有生效（可能需要面板授权或断电重启）。请在面板上改")
        except ModbusException: raise
        except ModbusError: pass
    raise ModbusError(f"写入已发出，但新旧地址都没有应答，结果不确定。请看电表面板上的地址 SN，或用“搜索电表地址”查找。不要重复写入")


def find_slaves(m, end=247, progress=lambda *_: None, stop=lambda: False):
    """逐个地址发只读请求。返回 (有合法应答的地址, 有杂乱应答的地址, 是否中途停止)"""
    old, m.timeout = m.timeout, min(m.timeout, 1.5)
    ok, noisy = [], []
    try:
        for a in range(1, end + 1):
            if stop(): return ok, noisy, True
            progress(f"正在搜索电表地址 {a}/{end} …　已找到：{'、'.join(map(str, ok)) or '无'}")
            try: m.read(0, 1, 3, slave=a); ok.append(a)
            except ModbusException: ok.append(a)
            except ModbusNoise: noisy.append(a)
            except ModbusError: pass
        return ok, noisy, False
    finally:
        m.timeout = old


def find_value(regs, target, tol=.01, ct=1.0):
    """用面板读数反查寄存器，返回 [(误差, 地址, 类型, 字序, 倍率, 是否乘CT, 值)]"""
    hits = []
    def test(a, typ, order, raw, scales):
        for s in scales:
            for c in ({1.0, ct} if ct != 1 else {1.0}):
                v = raw * s * c
                if math.isfinite(v) and v and abs(v - target) <= abs(target) * tol:
                    hits.append((abs(v / target - 1), a, typ, order, s, c != 1, v))
    for a, w in regs.items():
        test(a, "u16", "ABCD", w, (1, .1, .01, .001))
        if w > 32767: test(a, "s16", "ABCD", w - 65536, (1, .1, .01, .001))
        if a + 1 in regs:
            for o in ("ABCD", "CDAB"):
                pair = [w, regs[a + 1]]
                test(a, "f32", o, decode(pair, "f32", o), (1, .001))
                if 0 not in pair or pair[1 if o == "CDAB" else 0]:
                    test(a, "u32", o, decode(pair, "u32", o), (1, .1, .01, .001))
    return sorted(hits)[:200]
