# -*- coding: utf-8 -*-
"""LY5000D 电表监控 · 安卓版（轻量：总览 + 实时值）
经有人异地组网/串口服务器 TCP 透传读 4 块表。只读，不改电表。"""
import os, threading, time

from kivy.config import Config
Config.set("input", "mouse", "mouse,multitouch_on_demand")

from kivy.app import App
from kivy.clock import Clock, mainthread
from kivy.core.text import LabelBase
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.button import Button
from kivy.uix.textinput import TextInput
from kivy.uix.scrollview import ScrollView
from kivy.uix.popup import Popup

from modbus import TcpLink, Master, read_template, QTY, OVERVIEW_KEYS, ModbusError, ModbusNoise

# 四块表：名称、地址、CT 变比（PT 均为 1）
METERS = [("1号表", 1, 80), ("2号表", 2, 100), ("3号表", 3, 100), ("4号表", 4, 50)]
PERIOD = 5.0          # 轮询周期（秒）
TIMEOUT = 8.0         # 应答超时（秒）
GAP = 0.25            # 两块表之间清迟到帧的间隔（秒）
DEF_HOST, DEF_PORT = "10.77.54.2", "20108"   # 异地组网默认；现场直连可改 192.168.0.1

# 中文字体：安卓系统自带 CJK 字体，注册后 Kivy 才能显示中文
for _p in ("/system/fonts/NotoSansCJK-Regular.ttc", "/system/fonts/NotoSansSC-Regular.otf",
           "/system/fonts/DroidSansFallback.ttf", "/system/fonts/DroidSansFallbackFull.ttf"):
    if os.path.exists(_p):
        LabelBase.register(name="CJK", fn_regular=_p)
        from kivy.uix.label import Label as _L
        _L.font_name = "CJK"
        break

C_OK, C_BAD, C_STALE, C_BG = (.18, .70, .33, 1), (.88, .18, .18, 1), (.62, .62, .62, 1), (.09, .11, .14, 1)


def fmt(key, v):
    name, unit, dec = QTY[key]
    return f"{v:,.{dec}f}{(' ' + unit) if unit else ''}"


class MeterCard(BoxLayout):
    def __init__(self, name, addr, on_tap, **kw):
        super().__init__(orientation="vertical", size_hint_y=None, height=dp(150),
                         padding=dp(8), spacing=dp(2), **kw)
        self.addr = addr
        self.head = Label(text=f"{name}（地址 {addr}）", size_hint_y=None, height=dp(26),
                          halign="left", valign="middle", bold=True)
        self.head.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
        self.body = Label(text="未采集", size_hint_y=None, height=dp(96), halign="left",
                          valign="top", font_size="14sp")
        self.body.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
        btn = Button(text="详情 ▸", size_hint_y=None, height=dp(24), font_size="13sp",
                     on_release=lambda *_: on_tap(addr))
        self.add_widget(self.head); self.add_widget(self.body); self.add_widget(btn)

    def update(self, status, vals, stale):
        color = C_OK if status == "正常" and not stale else (C_STALE if stale and vals else C_BAD)
        self.head.color = color
        tag = status + ("（旧值）" if stale and vals else "")
        if not vals:
            self.body.text = f"[状态] {tag}"
            return
        rows = []
        for k in OVERVIEW_KEYS:
            if k in vals:
                rows.append(f"{QTY[k][0]}: {fmt(k, vals[k])}")
        # 两列排布
        half = (len(rows) + 1) // 2
        left, right = rows[:half], rows[half:]
        lines = [f"[状态] {tag}"]
        for i in range(half):
            l = left[i] if i < len(left) else ""
            r = right[i] if i < len(right) else ""
            lines.append(f"{l:<16}{r}")
        self.body.text = "\n".join(lines)


class Root(BoxLayout):
    def __init__(self, app, **kw):
        super().__init__(orientation="vertical", **kw)
        self.app = app
        # 顶部连接栏
        bar = GridLayout(cols=4, size_hint_y=None, height=dp(44), padding=dp(4), spacing=dp(4))
        self.host = TextInput(text=DEF_HOST, multiline=False, size_hint_x=.42, font_size="15sp")
        self.port = TextInput(text=DEF_PORT, multiline=False, size_hint_x=.22, font_size="15sp",
                              input_filter="int")
        self.btn = Button(text="连接", size_hint_x=.2, on_release=self.toggle)
        bar.add_widget(self.host); bar.add_widget(self.port); bar.add_widget(self.btn)
        bar.add_widget(Label(text="", size_hint_x=.16))
        self.add_widget(bar)
        self.status = Label(text="未连接", size_hint_y=None, height=dp(26), font_size="13sp",
                            color=C_STALE)
        self.status.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
        self.add_widget(self.status)
        # 卡片区
        sv = ScrollView()
        grid = GridLayout(cols=1, size_hint_y=None, spacing=dp(8), padding=dp(8))
        grid.bind(minimum_height=grid.setter("height"))
        self.cards = {}
        for name, addr, _ct in METERS:
            c = MeterCard(name, addr, self.show_detail)
            self.cards[addr] = c; grid.add_widget(c)
        sv.add_widget(grid); self.add_widget(sv)

    def toggle(self, *_):
        if self.app.running:
            self.app.stop_poll(); self.btn.text = "连接"
        else:
            self.app.start_poll(self.host.text.strip(), self.port.text.strip()); self.btn.text = "断开"

    @mainthread
    def set_status(self, s, color=None):
        self.status.text = s
        if color:
            self.status.color = color

    @mainthread
    def refresh(self, data):
        now = time.time()
        for addr, card in self.cards.items():
            d = data.get(addr, {})
            stale = (now - d.get("ts", 0)) > PERIOD * 2 if d.get("vals") else False
            card.update(d.get("status", "未采集"), d.get("vals"), stale)

    def show_detail(self, addr):
        d = self.app.data.get(addr, {})
        vals = d.get("vals")
        name = next(n for n, a, _ in METERS if a == addr)
        box = GridLayout(cols=1, size_hint_y=None, spacing=dp(2), padding=dp(6))
        box.bind(minimum_height=box.setter("height"))
        if not vals:
            box.add_widget(Label(text=f"{name}：{d.get('status','暂无数据')}", size_hint_y=None, height=dp(30)))
        else:
            for k in QTY:
                if k in vals:
                    lb = Label(text=f"{QTY[k][0]}:  {fmt(k, vals[k])}", size_hint_y=None,
                               height=dp(28), halign="left", valign="middle", font_size="15sp")
                    lb.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
                    box.add_widget(lb)
        sv = ScrollView(); sv.add_widget(box)
        Popup(title=f"{name}（地址 {addr}）实时数据", content=sv, size_hint=(.92, .88)).open()


class MeterApp(App):
    def build(self):
        self.title = "LY5000D 电表监控"
        self.running = False
        self.data = {}
        self._lock = threading.Lock()
        self.root_w = Root(self)
        Clock.schedule_interval(lambda *_: self.root_w.refresh(dict(self.data)), 1)
        return self.root_w

    def start_poll(self, host, port):
        self.host, self.port = host, int(port)
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def stop_poll(self):
        self.running = False
        self.root_w.set_status("已断开", C_STALE)

    def _set(self, addr, vals, status):
        d = self.data.setdefault(addr, {})
        if vals is not None:
            d["vals"] = vals; d["ts"] = time.time()
        d["status"] = status

    def _loop(self):
        while self.running:
            try:
                link = TcpLink(self.host, self.port, connect_timeout=6)
                m = Master(link, timeout=TIMEOUT)
            except Exception as e:
                self.root_w.set_status(f"连接失败：{e}，3 秒后重试", C_BAD)
                time.sleep(3); continue
            self.root_w.set_status(f"已连接 {self.host}:{self.port}", C_OK)
            try:
                while self.running:
                    polled = False
                    for name, addr, ct in METERS:
                        if not self.running:
                            break
                        if polled:
                            m.drain(GAP)
                        m.slave = addr
                        try:
                            vals = read_template(m, ct=ct, pt=1)
                            self._set(addr, vals, "正常")
                        except ModbusNoise:
                            self._set(addr, None, "校验错/地址重复")
                        except ModbusError:
                            self._set(addr, None, "无应答")
                        polled = True
                    for _ in range(int(PERIOD * 2)):
                        if not self.running:
                            break
                        time.sleep(0.5)
            except ConnectionError:
                self.root_w.set_status("连接断开，3 秒后重连…", C_BAD)
                time.sleep(3)
            except Exception as e:
                self.root_w.set_status(f"异常：{e}，重连中…", C_BAD)
                time.sleep(3)
            finally:
                link.close()

    def on_stop(self):
        self.running = False


if __name__ == "__main__":
    MeterApp().run()
