# -*- coding: utf-8 -*-
"""LY5000D 三相多功能电力仪表上位机"""
import csv, json, queue, sys, time
from collections import deque
from datetime import datetime
from pathlib import Path

import pyqtgraph as pg
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import *

import meter as M

BASE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
TPL_FILE, CFG_FILE, DATA_DIR = BASE / "templates.json", BASE / "config.json", BASE / "data"
PHASE = ["#f2c94c", "#4cc38a", "#ef6b6b"]       # 国标相色：A黄 B绿 C红
QSS = """
* { font-family: "Microsoft YaHei UI","Microsoft YaHei","Noto Sans CJK SC"; font-size: 13px; color: #dfe5ec; }
QWidget { background: #161b22; }
QFrame#card { background: #1f2630; border-radius: 8px; }
QFrame#card QLabel { background: transparent; }
QLabel#dim { color: #93a0b0; }
QLabel#banner { background: #7a4b00; padding: 6px 10px; border-radius: 6px; font-weight: 600; }
QPushButton { background: #2c3643; border: 1px solid #3b4757; border-radius: 5px; padding: 6px 12px; }
QPushButton:hover { background: #364254; } QPushButton:disabled { color: #66707d; background: #20262f; }
QPushButton#go { background: #1f6feb; border-color: #1f6feb; font-weight: 600; }
QLineEdit,QComboBox,QSpinBox,QDoubleSpinBox,QPlainTextEdit,QTableWidget { background: #0f1319; border: 1px solid #333e4c; border-radius: 4px; padding: 4px; selection-background-color: #1f6feb; }
QComboBox QAbstractItemView { background: #0f1319; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #6b7889; border-radius: 3px; background: #0f1319; } QCheckBox::indicator:checked { background: #1f6feb; }
QHeaderView::section { background: #232b36; border: 0; padding: 5px; }
QTabBar::tab { background: #1a2029; padding: 8px 18px; } QTabBar::tab:selected { background: #2c3643; }
QTabWidget::pane { border: 0; }
"""


class Worker(QThread):
    """独占链路的通讯线程；界面只往队列里投任务。"""
    values = pyqtSignal(int, dict); mstatus = pyqtSignal(int, str, str); status = pyqtSignal(str, str); log = pyqtSignal(str, str)
    ratios = pyqtSignal(int, int, int); detected = pyqtSignal(list); found = pyqtSignal(tuple); changed = pyqtSignal(int, int, str); scanned = pyqtSignal(dict); progress = pyqtSignal(str); failed = pyqtSignal(str)

    def __init__(self, cfg):
        super().__init__()
        self.cfg, self.q, self.alive, self.abort = cfg, queue.Queue(), True, False

    def open(self):
        c = self.cfg
        if c["mode"] == 0: link = M.SerialLink(c["port"], c["baud"], c["parity"], c["stop"])
        elif c["mode"] == 1: link = M.TcpLink(c["host"], c["tcp"])
        else: link = M.SimLink([x["addr"] for x in c["meters"]])
        return M.Master(link, 1, c["timeout"], self.log.emit)

    def poll(self, m, i, mt, c):
        """读一块表。一块表不通不影响其他表。"""
        m.slave, tpl = mt["addr"], c["tpl"]
        try:
            rr = tpl.get("ratio_regs")
            if rr and i not in self.got:      # 变比以电表内部设置为准，这样换算结果和面板一致
                try:
                    pt, ct = (m.read(a, 1, tpl.get("fc", 3))[0] for a in rr)
                    if 1 <= pt <= 5000 and 1 <= ct <= 5000:
                        self.ratios.emit(i, pt, ct); mt = {**mt, "pt": float(pt), "ct": float(ct)}
                except M.ModbusException: pass
                self.got.add(i)
            v = M.read_template(m, tpl, mt["ct"], mt["pt"], c["ratio"], c["e_ratio"])
            self.fails[i] = 0
            if v: self.values.emit(i, v)
            else: self.mstatus.emit(i, "bad", "模板地址被拒绝")
        except M.ModbusError as e:
            n = self.fails[i] = self.fails.get(i, 0) + 1
            if n >= 3: self.retry[i] = time.monotonic() + 30   # 连续不通的表 30 秒才试一次，免得拖慢其他表
            self.mstatus.emit(i, "bad", "校验错/地址重复" if isinstance(e, M.ModbusNoise) else "无应答")

    def run(self):
        m, nxt = None, 0
        while self.alive:
            try:
                if m is None:
                    m = self.open(); self.got, self.fails, self.retry = set(), {}, {}
                    self.status.emit("ok", "链路已打开，等待电表应答")
                try: job, arg, addr = self.q.get(timeout=.1)
                except queue.Empty: job = None
                if job:
                    self.abort = False; m.slave = addr
                    halted = lambda: self.abort or not self.alive
                    try:
                        if job == "detect": self.detected.emit(M.detect(m, arg, self.progress.emit))
                        if job == "slave": self.found.emit(M.find_slaves(m, arg, self.progress.emit, halted))
                        if job == "setaddr": self.changed.emit(*arg, M.change_addr(m, *arg, self.progress.emit)); self.retry, self.fails = {}, {}
                        if job == "scan": self.scanned.emit(M.scan_regs(m, *arg, self.progress.emit, halted))
                    except M.ModbusError as e: self.failed.emit(str(e))
                c = self.cfg
                if not c["tpl"]["items"] and time.monotonic() >= nxt:
                    nxt = time.monotonic() + 1
                    if not job: self.status.emit("bad", "当前模板是空的，没有在采集。请把“寄存器模板”改成“LY5000D 说明书”")
                elif time.monotonic() >= nxt and c["tpl"]["items"]:
                    nxt = time.monotonic() + c["period"]
                    polled = False
                    for i, mt in enumerate(c["meters"]):
                        if not self.alive or not self.q.empty(): break
                        if mt["on"] and time.monotonic() >= self.retry.get(i, 0):
                            if polled: m.drain(c.get("gap", 0))   # 清掉上一块表迟到的应答，避免错帧
                            self.poll(m, i, mt, self.cfg); polled = True
            except Exception as e:          # 串口拔出、网络断开等：重连
                self.status.emit("bad", f"链路异常：{e}；3 秒后重连")
                if m:
                    try: m.link.close()
                    except Exception: pass
                m = None
                for _ in range(30):
                    if not self.alive: break
                    time.sleep(.1)
        if m: m.link.close()


class Card(QFrame):
    def __init__(self, key, color=None, big=False):
        super().__init__(objectName="card")
        name, unit, self.dec = M.QTY[key]
        l = QVBoxLayout(self); l.setContentsMargins(14, 10, 14, 10); l.setSpacing(2)
        t = QLabel(name); t.setObjectName("dim")
        row = QHBoxLayout(); self.v = QLabel("—"); f = QFont(); self.v.setFont(f)
        self.v.setStyleSheet(f"font-size:{34 if big else 24}px;font-weight:600;color:{color or '#ffffff'}")
        u = QLabel(unit); u.setObjectName("dim")
        row.addWidget(self.v); row.addStretch(); row.addWidget(u, 0, Qt.AlignmentFlag.AlignBottom)
        l.addWidget(t); l.addLayout(row)

    def set(self, x): self.v.setText("—" if x is None else f"{x:,.{self.dec}f}")


class Main(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LY5000D 三相多功能电力仪表监控"); self.resize(1220, 800)
        self.tpls = M.load_templates(TPL_FILE)
        self.w, self.regs = None, {}; self.reset_data(0)
        self.csv = None
        root = QWidget(); self.setCentralWidget(root); h = QHBoxLayout(root); h.setSpacing(12)
        sc = QScrollArea(widgetResizable=True); sc.setFrameShape(QFrame.Shape.NoFrame); sc.setFixedWidth(312); sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff); sc.setWidget(self.side()); h.addWidget(sc); r = QVBoxLayout(); h.addLayout(r, 1)
        self.banner = QLabel("模拟数据：以下数值由软件生成，不是电表读数", objectName="banner"); self.banner.hide()
        r.addWidget(self.banner)
        self.st = QLabel("● 未连接", wordWrap=True); self.st.setMinimumHeight(26); r.addWidget(self.st)
        hb = QHBoxLayout(); r.addLayout(hb); self.sel = QComboBox(); self.sel.setMinimumWidth(220)
        hb.addWidget(QLabel("查看电表")); hb.addWidget(self.sel); self.upd = QLabel("", objectName="dim"); hb.addWidget(self.upd, 1)
        self.tabs = QTabWidget(); r.addWidget(self.tabs); self.tabs.addTab(self.page_over(), "总览")
        self.tabs.addTab(self.page_live(), "实时数据"); self.tabs.addTab(self.page_all(), "分相明细"); self.tabs.addTab(self.page_curve(), "曲线")
        self.tabs.addTab(self.page_find(), "寄存器查找"); self.tabs.addTab(self.page_log(), "通讯报文")
        self.sel.currentIndexChanged.connect(self.refresh); self.tabs.currentChanged.connect(self.refresh)
        self.mode.setCurrentIndex(1); self.load_cfg(); self.meters_changed(); self.mode_changed(); self.set_busy(False)
        self.tm = QTimer(self, timeout=self.tick); self.tm.start(1000)

    # ---------- 左侧设置
    def side(self):
        box = QWidget(); box.setFixedWidth(290); v = QVBoxLayout(box); v.setContentsMargins(0, 0, 0, 0)
        f = QFormLayout(); v.addLayout(f); self.form = f
        self.mode = QComboBox(); self.mode.addItems(["USB转485（串口）", "TCP透传（G805P/串口服务器）", "模拟（无电表试用）"])
        self.mode.currentIndexChanged.connect(self.mode_changed); self.mode.currentIndexChanged.connect(self.mode_defaults); f.addRow("连接方式", self.mode)
        self.port = QComboBox(); self.port.setEditable(True); b = QPushButton("刷新", clicked=self.ports)
        pr = QWidget(); ph = QHBoxLayout(pr); ph.setContentsMargins(0, 0, 0, 0); ph.addWidget(self.port, 1); ph.addWidget(b); self.portrow = pr
        f.addRow("串口号", pr)
        self.baud = QComboBox(); self.baud.addItems(["1200", "2400", "4800", "9600", "19200"]); self.baud.setCurrentText("9600"); f.addRow("波特率", self.baud)
        self.par = QComboBox(); self.par.addItems(["8N1", "8E1", "8O1", "8N2"]); f.addRow("数据格式", self.par)
        self.host = QLineEdit("192.168.0.1"); f.addRow("IP 地址", self.host)
        self.tcp = QSpinBox(maximum=65535, value=20108); f.addRow("TCP 端口", self.tcp)
        self.tmo = QDoubleSpinBox(minimum=.2, maximum=20, value=.6, suffix=" 秒", decimals=1); self.tmo.setToolTip("有线 0.6 秒够用；经 4G/异地组网建议 6～8 秒，太短会出现“校验错/地址重复”"); f.addRow("应答超时", self.tmo)
        self.period = QDoubleSpinBox(minimum=.5, maximum=60, value=1, suffix=" 秒", decimals=1); f.addRow("刷新周期", self.period)
        self.mt = QTableWidget(0, 4); self.mt.setHorizontalHeaderLabels(["电表", "地址", "CT", "PT"]); self.mt.verticalHeader().hide()
        self.mt.setFixedHeight(196); [self.mt.setColumnWidth(k, x) for k, x in enumerate((120, 50, 58, 50))]
        self.mt.setToolTip("勾选=采集；双击可改名称、地址、变比。同一条 485 总线上地址不能重复")
        for k in range(4): self.add_meter(f"{k + 1}号表", k + 1)
        self.mt.itemChanged.connect(self.meters_changed); f.addRow(self.mt)
        mb = QWidget(); mh = QHBoxLayout(mb); mh.setContentsMargins(0, 0, 0, 0); self.madd = QPushButton("增加电表", clicked=lambda: self.add_meter())
        self.mdel = QPushButton("删除选中", clicked=self.del_meter); mh.addWidget(self.madd); mh.addWidget(self.mdel); f.addRow(mb)
        self.rinfo = QLabel("连接后自动读取各表内设的变比", wordWrap=True, objectName="dim"); f.addRow(self.rinfo)
        self.ratio = QComboBox(); self.ratio.addItems(["按模板", "强制乘变比", "不乘变比"]); f.addRow("电流/功率", self.ratio)
        self.eratio = QCheckBox("其他模板电能也乘变比"); f.addRow("", self.eratio)
        self.tpl = QComboBox(); self.tpl.addItems(self.tpls); self.tpl.currentTextChanged.connect(self.tpl_changed); f.addRow("寄存器模板", self.tpl)
        self.note = QLabel(wordWrap=True, objectName="dim"); v.addWidget(self.note)
        self.go = QPushButton("连接", objectName="go", clicked=self.toggle); v.addWidget(self.go)
        self.auto = QPushButton("自动识别模板", clicked=self.do_detect); v.addWidget(self.auto)
        self.rec = QPushButton("开始记录 CSV", clicked=self.toggle_csv); v.addWidget(self.rec)
        v.addStretch()
        self.find = QPushButton("搜索电表地址", clicked=self.do_find_slave); v.addWidget(self.find)
        self.chg = QPushButton("修改电表地址…", clicked=self.do_change); v.addWidget(self.chg)
        self.period.valueChanged.connect(self.push)
        self.ratio.currentIndexChanged.connect(self.push); self.eratio.toggled.connect(self.push)
        self.ports(); self.tpl_changed(); return box

    def ports(self):
        from serial.tools import list_ports
        cur = self.port.currentText(); self.port.clear()
        for p in list_ports.comports(): self.port.addItem(f"{p.device}  {p.description}", p.device)
        if cur: self.port.setCurrentText(cur)

    def mode_changed(self, *_):
        m = self.mode.currentIndex()
        for x in (self.portrow, self.baud, self.par): self.form.setRowVisible(x, m == 0)
        for x in (self.host, self.tcp): self.form.setRowVisible(x, m == 1)

    def mode_defaults(self, m):
        # 4G 链路延迟大且按流量计费：切到 TCP 时放宽超时、放慢刷新
        self.tmo.setValue(6 if m == 1 else .6); self.period.setValue(5 if m == 1 else 1)

    def tpl_changed(self, *_):
        t = self.tpls.get(self.tpl.currentText())
        if t: self.note.setText(t["note"])
        if hasattr(self, "cards"): self.reset_data(self.mt.rowCount()); self.refresh()
        self.push()

    # ---------- 电表列表
    def reset_data(self, n):
        self.vals, self.last, self.mst = [{} for _ in range(n)], [0] * n, [("", "未采集")] * n
        self.hists = [{k: deque(maxlen=7200) for k in ["t", *M.QTY]} for _ in range(n)]

    def add_meter(self, name=None, addr=None, ct=50, pt=1, on=True):
        n = self.mt.rowCount(); b = self.mt.blockSignals(True)
        if addr is None: addr = max([x["addr"] for x in self.meters()] or [0]) + 1
        self.mt.insertRow(n); it = QTableWidgetItem(name or f"{n + 1}号表"); it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked); self.mt.setItem(n, 0, it)
        for k, x in enumerate((addr, ct, pt), 1): self.mt.setItem(n, k, QTableWidgetItem(f"{x:g}"))
        self.mt.blockSignals(b)
        if hasattr(self, "sel"): self.meters_changed()

    def del_meter(self):
        i = self.mt.currentRow()
        if i < 0 or self.mt.rowCount() == 1: return QMessageBox.information(self, "提示", "请先选中要删除的电表（至少保留一块）。")
        self.mt.removeRow(i); self.meters_changed()

    def meters(self):
        out = []
        for r in range(self.mt.rowCount()):
            def num(k, d):
                try: return float(self.mt.item(r, k).text())
                except (ValueError, AttributeError): return d
            out.append(dict(name=self.mt.item(r, 0).text().strip() or f"{r + 1}号表", on=self.mt.item(r, 0).checkState() == Qt.CheckState.Checked,
                            addr=int(num(1, 0)), ct=num(2, 0), pt=num(3, 0)))
        return out

    def check_meters(self):
        ms = [x for x in self.meters() if x["on"]]; ad = [x["addr"] for x in ms]
        if not ms: return "请至少勾选一块电表。"
        for x in ms:
            if not 1 <= x["addr"] <= 247: return f"{x['name']} 的地址不对，应为 1～247。"
            if x["ct"] < 1 or x["pt"] < 1: return f"{x['name']} 的 CT/PT 变比不对，应不小于 1。"
        dup = sorted({a for a in ad if ad.count(a) > 1})
        if dup: return f"地址 {'、'.join(map(str, dup))} 重复。同一条 485 总线上每块表的地址必须不同，\n请先在电表面板上改成 1、2、3、4，再填到这里。"

    def cur(self): return max(0, self.sel.currentIndex())

    def meters_changed(self, *_):
        if not hasattr(self, "cards"): return
        ms, c = self.meters(), self.cur()
        if len(ms) != len(self.vals): self.reset_data(len(ms))
        self.sel.blockSignals(True); self.sel.clear(); self.sel.addItems([f"{x['name']}（地址 {x['addr']}）" for x in ms]); self.sel.setCurrentIndex(min(c, len(ms) - 1)); self.sel.blockSignals(False)
        self.ov.setColumnCount(len(ms)); self.ov.setHorizontalHeaderLabels([x["name"] for x in ms]); self.refresh(); self.push()

    def cfg(self):
        p = self.par.currentText()
        return dict(mode=self.mode.currentIndex(), port=self.port.currentText().split("  ")[0].strip(), baud=int(self.baud.currentText()),
            parity=p[1], stop=int(p[2]), host=self.host.text().strip(), tcp=self.tcp.value(), meters=self.meters(), timeout=self.tmo.value(),
            gap=0.25 if self.mode.currentIndex() == 1 else 0.0,   # TCP透传时两块表之间清迟到帧的间隔
            period=self.period.value(), ratio=["auto", "on", "off"][self.ratio.currentIndex()],
            e_ratio=self.eratio.isChecked(), tpl=self.tpls[self.tpl.currentText()])

    def push(self, *_):
        if getattr(self, "w", None):
            # 运行中可改勾选、名称、变比；地址要断开后才能改
            old = self.w.cfg["meters"]; ms = [{**x, "addr": old[i]["addr"], "ct": max(1, x["ct"]), "pt": max(1, x["pt"])} for i, x in enumerate(self.meters())]
            self.w.cfg = {**self.w.cfg, "meters": ms}
            self.w.cfg = {**self.w.cfg, **{k: v for k, v in self.cfg().items() if k in ("period", "ratio", "e_ratio", "tpl")}}

    # ---------- 页面
    OV = ["P", "Q", "S", "PF", "Ua", "Ub", "Uc", "Ia", "Ib", "Ic", "F", "EP", "EPn", "EQ"]

    def page_over(self):
        t = self.ov = QTableWidget(len(self.OV) + 2, 4)
        t.setVerticalHeaderLabels(["状态", "最后更新", *[f"{M.QTY[k][0]} {M.QTY[k][1]}".strip() for k in self.OV]])
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        t.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch); t.cellDoubleClicked.connect(lambda r, c: (self.sel.setCurrentIndex(c), self.tabs.setCurrentIndex(1)))
        t.setToolTip("双击某一列，查看该表的实时数据"); return t

    def ov_col(self, i):
        on = self.meters()[i]["on"]; k, s = self.mst[i] if on else ("", "未启用"); last = self.last[i]
        old = last and (not self.w or time.time() - last > self.stale_after())
        col = {"run": "#4cc38a", "bad": "#ef6b6b"}.get(k, "#93a0b0")
        rows = [(s, col), (f"{datetime.fromtimestamp(last):%H:%M:%S}" + ("（旧值）" if old else "") if last else "—", "#ef6b6b" if old else "#93a0b0")]
        rows += [(f"{self.vals[i][q]:,.{M.QTY[q][2]}f}" if q in self.vals[i] else "—", "#66707d" if old else "#ffffff") for q in self.OV]
        for r, (x, c) in enumerate(rows):
            it = self.ov.item(r, i)
            if not it: it = QTableWidgetItem(); it.setTextAlignment(Qt.AlignmentFlag.AlignCenter); self.ov.setItem(r, i, it)
            it.setText(x); it.setForeground(QColor(c))

    def stale_after(self): return max(10, 3 * self.period.value())

    def refresh(self, *_):
        if not hasattr(self, "cards") or not self.vals: return
        for i in range(min(len(self.vals), self.ov.columnCount())): self.ov_col(i)
        i = self.cur(); v = self.vals[i]
        for k, c in self.cards.items(): c.set(v.get(k))
        for k, c in self.cells.items(): c.setText(f"{v[k]:,.{M.QTY[k][2]}f}" if k in v else "—")
        if self.tabs.currentIndex() == 3:
            t = list(self.hists[i]["t"]); [l.setData(t, list(self.hists[i][k])) for k, l in self.lines.items()]
        self.tick()

    def page_live(self):
        w = QWidget(); g = QGridLayout(w); g.setSpacing(10); self.cards = {}
        rows = [["P", "Q", "S"], ["Ua", "Ub", "Uc"], ["Uab", "Ubc", "Uca"], ["Ia", "Ib", "Ic"], ["PF", "F", "In"], ["EP", "EQ", "EPn"]]
        for r, ks in enumerate(rows):
            for c, k in enumerate(ks):
                col = PHASE[c] if k in ("Ua", "Ub", "Uc", "Ia", "Ib", "Ic") else None
                self.cards[k] = Card(k, col, r == 0); g.addWidget(self.cards[k], r, c)
        g.setRowStretch(len(rows), 1)
        return w

    def page_all(self):
        rows = [("相电压 V", "Ua Ub Uc"), ("线电压 V（AB / BC / CA）", "Uab Ubc Uca"), ("电流 A（合计列为零线）", "Ia Ib Ic In"), ("有功功率 kW", "Pa Pb Pc P"),
                ("无功功率 kvar", "Qa Qb Qc Q"), ("视在功率 kVA", "Sa Sb Sc S"), ("功率因数", "PFa PFb PFc PF"), ("频率 Hz", "- - - F"),
                ("正向有功电能 kWh", "- - - EP"), ("反向有功电能 kWh", "- - - EPn"), ("正向无功电能 kvarh", "- - - EQ"), ("反向无功电能 kvarh", "- - - EQn")]
        t = QTableWidget(len(rows), 5); t.setHorizontalHeaderLabels(["项目", "A相", "B相", "C相", "合计"]); t.verticalHeader().hide()
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch); t.verticalHeader().setDefaultSectionSize(40)
        self.cells = {}
        for r, (n, ks) in enumerate(rows):
            t.setItem(r, 0, QTableWidgetItem(n))
            for c, k in enumerate(ks.split(), 1):
                it = QTableWidgetItem("" if k == "-" else "—"); it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter); t.setItem(r, c, it)
                if k != "-": self.cells[k] = it
        return t

    def page_curve(self):
        w = QWidget(); v = QVBoxLayout(w); pg.setConfigOptions(antialias=True, background="#161b22", foreground="#93a0b0")
        self.lines = {}
        for title, ks, cols in (("相电压 V", ["Ua", "Ub", "Uc"], PHASE), ("电流 A", ["Ia", "Ib", "Ic"], PHASE), ("功率 kW / kvar", ["P", "Q"], ["#5aa9ff", "#c792ea"])):
            p = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()}); p.setTitle(title, color="#dfe5ec", size="10pt"); p.showGrid(y=True, alpha=.15); p.addLegend(offset=(-10, 5))
            for k, c in zip(ks, cols): self.lines[k] = p.plot(pen=pg.mkPen(c, width=2), name=M.QTY[k][0], connect="finite")
            v.addWidget(p)
        return w

    def page_find(self):
        w = QWidget(); v = QVBoxLayout(w)
        v.addWidget(QLabel("自动识别不出来时用这里：先扫描寄存器，再填电表面板上正显示的数值反查地址，选中结果后写入“自定义”模板。", wordWrap=True))
        h = QHBoxLayout(); v.addLayout(h)
        self.a0, self.a1 = QLineEdit("0x0000"), QLineEdit("0x0200"); self.fc = QComboBox(); self.fc.addItems(["03 保持寄存器", "04 输入寄存器"])
        self.bscan = QPushButton("扫描", clicked=self.do_scan); self.bstop = QPushButton("停止", clicked=self.stop_scan); self.bexp = QPushButton("导出扫描结果", clicked=self.export)
        for x in (QLabel("起始"), self.a0, QLabel("结束"), self.a1, self.fc, self.bscan, self.bstop, self.bexp): h.addWidget(x)
        h = QHBoxLayout(); v.addLayout(h)
        self.key = QComboBox(); [self.key.addItem(f"{n} {u}".strip(), k) for k, (n, u, _) in M.QTY.items()]
        self.pv = QLineEdit(placeholderText="面板读数，如 229.6"); self.tol = QDoubleSpinBox(minimum=.1, maximum=10, value=1, suffix=" %", decimals=1)
        self.bfind = QPushButton("反查", clicked=self.do_find); self.bset = QPushButton("选中行写入自定义模板", clicked=self.assign)
        for x in (self.key, self.pv, QLabel("允差"), self.tol, self.bfind, self.bset): h.addWidget(x)
        self.tb = QTableWidget(0, 7); self.tb.setHorizontalHeaderLabels(["地址", "十六进制", "类型", "字序", "倍率", "乘CT", "换算值"])
        self.tb.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch); self.tb.verticalHeader().hide()
        self.tb.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.tb.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        v.addWidget(self.tb); self.fs = QLabel("尚未扫描", objectName="dim"); v.addWidget(self.fs); return w

    def page_log(self):
        w = QWidget(); v = QVBoxLayout(w); self.lg = QPlainTextEdit(readOnly=True); self.lg.setMaximumBlockCount(2000)
        v.addWidget(self.lg); v.addWidget(QPushButton("清空", clicked=self.lg.clear), 0, Qt.AlignmentFlag.AlignLeft); return w

    # ---------- 动作
    def set_busy(self, b):
        on = self.w is not None
        for x in (self.auto, self.bscan): x.setEnabled(on and not b)
        self.chg.setEnabled(on and not b); self.find.setEnabled(on); self.find.setText("停止搜索" if b and getattr(self, "finding", False) else "搜索电表地址")
        self.bstop.setEnabled(b); self.rec.setEnabled(on)
        bs = self.mt.blockSignals(True)
        for k in range(self.mt.rowCount()):      # 连接后锁定地址
            it = self.mt.item(k, 1); it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable if on else it.flags() | Qt.ItemFlag.ItemIsEditable)
        self.mt.blockSignals(bs)
        for x in (self.mode, self.portrow, self.baud, self.par, self.host, self.tcp, self.tmo, self.madd, self.mdel): x.setEnabled(not on)

    def toggle(self):
        if self.w: return self.disconnect_()
        c = self.cfg()
        if c["mode"] == 0 and not c["port"]: return QMessageBox.warning(self, "提示", "没有选择串口。插上 USB 转 485 后点“刷新”。")
        err = self.check_meters()
        if err: return QMessageBox.warning(self, "电表列表", err)
        self.reset_data(len(c["meters"])); self.mst = [("", "等待应答")] * len(c["meters"]); w = self.w = Worker(c)
        w.values.connect(self.on_values); w.status.connect(self.on_status); w.mstatus.connect(self.on_mstatus); w.log.connect(lambda d, s: self.lg.appendPlainText(f"{datetime.now():%H:%M:%S.%f}"[:-3] + f"  {d}  {s}"))
        w.detected.connect(self.on_detect); w.scanned.connect(self.on_scan); w.ratios.connect(self.on_ratio); w.found.connect(self.on_found); w.changed.connect(self.on_changed); w.progress.connect(self.fs.setText); w.progress.connect(lambda s: self.st.setText("● " + s)); w.failed.connect(self.on_fail)
        w.start(); self.go.setText("断开"); self.banner.setVisible(c["mode"] == 2); self.set_busy(False); self.save_cfg(); self.refresh()

    def disconnect_(self):
        self.finding = False
        if self.csv: self.toggle_csv()
        w, self.w = self.w, None; w.alive = False; w.blockSignals(True); w.wait(8000)
        self.go.setText("连接"); self.st.setText("● 未连接"); self.st.setStyleSheet(""); self.mst = [("", "未连接")] * len(self.vals); self.set_busy(False); self.refresh()

    def on_status(self, k, s): self.st.setText("● " + s); self.st.setStyleSheet("color:" + {"ok": "#f2c94c", "run": "#4cc38a", "bad": "#ef6b6b"}[k])

    def summary(self):
        if not self.w or getattr(self, "finding", False) or not self.auto.isEnabled(): return
        ms = self.meters(); on = [i for i in range(len(ms)) if ms[i]["on"]]; ok = [i for i in on if self.mst[i][0] == "run"]; bad = [i for i in on if self.mst[i][0] == "bad"]
        txt = f"{len(on)} 块电表，{len(ok)} 块正常" + ("；" + "，".join(f"{ms[i]['name']} {self.mst[i][1]}" for i in bad) if bad else "")
        self.on_status("run" if ok and not bad else "ok" if ok or not bad else "bad", txt)

    def on_mstatus(self, i, k, s): self.mst[i] = (k, s); self.ov_col(i); self.summary()

    def on_ratio(self, i, pt, ct):
        b = self.mt.blockSignals(True); self.mt.item(i, 2).setText(str(ct)); self.mt.item(i, 3).setText(str(pt)); self.mt.blockSignals(b); self.push()
        bad = [x["name"] for x in self.meters() if x["on"] and (x["ct"] != 50 or x["pt"] != 1)]
        self.rinfo.setText("CT、PT 已按电表内设更新" + (f"。{'、'.join(bad)} 不是 50/1，请核对现场互感器" if bad else ""))
        self.rinfo.setStyleSheet("color:#f2c94c" if bad else "")

    def on_values(self, i, v):
        self.last[i] = now = time.time(); self.vals[i] = v; self.mst[i] = ("run", "正常"); h = self.hists[i]; h["t"].append(now)
        for k in M.QTY: h[k].append(v.get(k, float("nan")))
        if i == self.cur(): self.refresh()
        else: self.ov_col(i)
        self.summary()
        if self.csv:
            x = self.meters()[i]; f, wr = self.csv
            wr.writerow([f"{datetime.now():%Y-%m-%d %H:%M:%S}", x["name"], x["addr"], *[f"{v[k]:.4f}" if k in v else "" for k in M.QTY]]); f.flush()

    def tick(self):
        if not self.vals: return
        for i in range(min(len(self.vals), self.ov.columnCount())): self.ov_col(i)
        last = self.last[self.cur()]
        if not last: self.upd.setText("尚无数据"); self.upd.setStyleSheet(""); return
        age = time.time() - last; stale = age > self.stale_after()
        self.upd.setText(f"最后更新 {datetime.fromtimestamp(last):%Y-%m-%d %H:%M:%S}" + (f"（已 {age:.0f} 秒没有新数据，当前为旧值）" if stale else ""))
        self.upd.setStyleSheet("color:#ef6b6b" if stale else "")

    def do_detect(self): self.set_busy(True); self.fs.setText("识别中…"); self.st.setText("● 正在自动识别…"); self.w.q.put(("detect", self.tpls, self.addr()))

    def addr(self): return self.meters()[self.cur()]["addr"]

    def do_find_slave(self):
        if getattr(self, "finding", False): self.stop_scan(); return
        n, ok = QInputDialog.getInt(self, "搜索电表地址", "从地址 1 搜索到（远程时每个空地址约 2 秒）：", 10, 1, 247)
        if ok: self.finding = True; self.set_busy(True); self.w.q.put(("slave", n, 1))

    def do_change(self):
        d = QDialog(self); d.setWindowTitle("修改电表地址"); v = QVBoxLayout(d); f = QFormLayout()
        a = QSpinBox(minimum=1, maximum=247, value=self.addr()); b = QSpinBox(minimum=1, maximum=247, value=min(247, self.addr() + 1))
        f.addRow("当前地址", a); f.addRow("新地址", b)
        t = QLabel("这会写入电表内部参数。如果有几块表地址相同，它们会被一起改掉，\n所以每次只能让一块“当前地址”的表接在总线上。", objectName="banner"); v.addWidget(t); v.addLayout(f)
        ck = QCheckBox(); v.addWidget(ck); h = QHBoxLayout(); v.addLayout(h); h.addStretch()
        ok, no = QPushButton("写入新地址", objectName="go", clicked=d.accept), QPushButton("取消", clicked=d.reject); h.addWidget(ok); h.addWidget(no); ok.setEnabled(False); no.setDefault(True)
        def upd(*_): ck.setChecked(False); ck.setText(f"我确认总线上只有一块地址为 {a.value()} 的电表")
        a.valueChanged.connect(upd); upd(); ck.toggled.connect(lambda x: ok.setEnabled(x))
        self.dlg = (d, a, b, ck, ok)
        if d.exec() != QDialog.DialogCode.Accepted: return
        self.set_busy(True); self.w.q.put(("setaddr", (a.value(), b.value()), a.value()))

    def on_changed(self, old, new, text):
        self.set_busy(False); ms = self.meters(); ads = [x["addr"] for x in ms]
        if new not in ads and old in ads:       # 列表里没有新地址时，把原来那一行改过来
            i = ads.index(old); self.w.cfg["meters"][i]["addr"] = new; self.mt.item(i, 1).setText(str(new)); text += f"\n列表中“{ms[i]['name']}”的地址已同步为 {new}。"
        self.save_cfg(); QMessageBox.information(self, "修改电表地址", text + "\n请在这块表上贴上地址标签。")

    def on_found(self, res):
        self.finding = False; self.set_busy(False); ok, noisy, stopped = res; self.summary()
        dup = f"\n\n地址 {'、'.join(map(str, noisy))} 有数据但校验不对，很可能是多块表用了同一个地址，或波特率/数据格式不符。" if noisy else ""
        if not ok:
            return QMessageBox.information(self, "搜索电表地址", ("搜索已停止。" if stopped else "搜索范围内没有电表正常应答。") + (dup or "\n请查 485 接线（先对调 A/B）、电表波特率和数据格式。"))
        if QMessageBox.question(self, "搜索电表地址", f"找到 {len(ok)} 块：地址 {'、'.join(map(str, ok))}。{dup}\n\n按顺序填入电表列表并重新连接？") != QMessageBox.StandardButton.Yes: return
        self.disconnect_()
        while self.mt.rowCount() < len(ok): self.add_meter()
        b = self.mt.blockSignals(True)
        for k in range(self.mt.rowCount()):
            self.mt.item(k, 0).setCheckState(Qt.CheckState.Checked if k < len(ok) else Qt.CheckState.Unchecked)
            if k < len(ok): self.mt.item(k, 1).setText(str(ok[k]))
        self.mt.blockSignals(b); self.meters_changed(); self.toggle()

    def on_detect(self, res):
        self.set_busy(False); self.fs.setText("识别结束")
        if not res: return QMessageBox.information(self, "自动识别", "电表有应答，但内置模板都对不上。\n请到“寄存器查找”页扫描后，用面板读数反查。")
        sc, name, order, fc, v = res[0]
        s = "　".join(f"{M.QTY[k][0]} {v[k]:.1f}" for k in ("Ua", "Ub", "Uc", "F") if k in v)
        more = "\n其他候选：" + "、".join(f"{r[1]}（{r[0]}）" for r in res[1:4]) if len(res) > 1 else ""
        if QMessageBox.question(self, "自动识别", f"最像：{name}（可信度 {sc}/100）\n{s}{more}\n\n采用这个模板？采用后请逐项核对电表面板。") == QMessageBox.StandardButton.Yes:
            self.tpls[name].update(order=order, fc=fc); self.save_tpl(); self.tpl.setCurrentText(name); self.push()

    def on_fail(self, s): self.finding = False; self.set_busy(False); self.fs.setText(s); QMessageBox.warning(self, "通讯失败", s)

    def do_scan(self):
        try: a, b = int(self.a0.text(), 0), int(self.a1.text(), 0); assert 0 <= a <= b <= 65535
        except (ValueError, AssertionError): return QMessageBox.warning(self, "提示", "地址格式不对，示例：0x0064 或 100")
        self.set_busy(True); self.w.q.put(("scan", (a, b, 3 + self.fc.currentIndex()), self.addr()))

    def stop_scan(self):
        if self.w: self.w.abort = True

    def on_scan(self, r): self.set_busy(False); self.regs = r; self.scan_fc = 3 + self.fc.currentIndex(); self.fs.setText(f"读到 {len(r)} 个寄存器，其中非零 {sum(1 for x in r.values() if x)} 个")

    def do_find(self):
        if not self.regs: return QMessageBox.information(self, "提示", "请先扫描。")
        try: t = float(self.pv.text()); assert t
        except (ValueError, AssertionError): return QMessageBox.warning(self, "提示", "请输入非零的面板读数。")
        key = self.key.currentData(); kind = M.kind_of(key)
        self.hits = M.find_value(self.regs, t, self.tol.value() / 100, self.meters()[self.cur()]["ct"] if kind in "IPE" and kind else 1)
        self.hitkey = key; self.tb.setRowCount(len(self.hits))
        for i, (_, a, ty, o, s, c, v) in enumerate(self.hits):
            for j, x in enumerate((a, f"0x{a:04X}", ty, o if M.SIZE[ty] == 2 else "", s, "是" if c else "", f"{v:.3f}")): self.tb.setItem(i, j, QTableWidgetItem(str(x)))
        self.fs.setText(f"{M.QTY[key][0]}：{len(self.hits)} 个候选。候选多时换个时刻再扫一次，排除巧合。")

    def assign(self):
        i = self.tb.currentRow()
        if i < 0: return QMessageBox.information(self, "提示", "请先选中一行反查结果。")
        _, a, ty, o, s, c, _v = self.hits[i]; t = self.tpls["自定义"]; two = M.SIZE[ty] == 2
        others = [x for x in t["items"] if x["key"] != self.hitkey]
        if others and t["fc"] != self.scan_fc: return QMessageBox.warning(self, "提示", "自定义模板里已有项用的是另一种功能码，不能混用。")
        if two and any(M.SIZE[x["type"]] == 2 for x in others) and t["order"] != o: return QMessageBox.warning(self, "提示", "这行的字序和模板里已有的 32 位量不同，多半是巧合，请换一行。")
        if two: t["order"] = o
        t["fc"] = self.scan_fc; t["items"] = others + [{"key": self.hitkey, "addr": a, "type": ty, "scale": s * (self.meters()[self.cur()]["ct"] if c else 1)}]
        self.save_tpl(); self.tpl.setCurrentText("自定义"); self.push(); self.fs.setText(f"已把 {M.QTY[self.hitkey][0]} 写入自定义模板（0x{a:04X}）")

    def export(self):
        if not self.regs: return
        DATA_DIR.mkdir(exist_ok=True); p = DATA_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_寄存器扫描.csv"
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f); w.writerow(["地址", "十六进制", "无符号16位", "有符号16位", "浮点ABCD", "浮点CDAB"])
            for a, x in sorted(self.regs.items()):
                pr = [x, self.regs[a + 1]] if a + 1 in self.regs else None
                w.writerow([a, f"0x{a:04X}", x, M.decode([x], "s16"), *([f"{M.decode(pr, 'f32', o):.6g}" for o in ("ABCD", "CDAB")] if pr else ["", ""])])
        self.fs.setText(f"已导出：{p}")

    def toggle_csv(self):
        if self.csv: self.csv[0].close(); self.csv = None; self.rec.setText("开始记录 CSV"); return
        DATA_DIR.mkdir(exist_ok=True); sim = "模拟_" if self.mode.currentIndex() == 2 else ""
        f = open(DATA_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{sim}LY5000D记录.csv", "w", newline="", encoding="utf-8-sig"); w = csv.writer(f)
        w.writerow(["时间", "电表", "地址", *[f"{n}({u})" if u else n for n, u, _ in M.QTY.values()]]); self.csv = (f, w); self.rec.setText("停止记录 CSV")

    # ---------- 配置
    def save_tpl(self): TPL_FILE.write_text(json.dumps(self.tpls, ensure_ascii=False, indent=1), "utf-8")

    def save_cfg(self):
        c = self.cfg(); c.pop("tpl"); c["tplname"] = self.tpl.currentText(); c["fmt"] = self.par.currentText()
        CFG_FILE.write_text(json.dumps(c, ensure_ascii=False, indent=1), "utf-8")

    def load_cfg(self):
        try: c = json.loads(CFG_FILE.read_text("utf-8"))
        except (OSError, ValueError): return
        self.mode.setCurrentIndex(c["mode"]); self.port.setCurrentText(c["port"]); self.baud.setCurrentText(str(c["baud"])); self.par.setCurrentText(c["fmt"])
        self.host.setText(c["host"]); self.tcp.setValue(c["tcp"]); self.tmo.setValue(c.get("timeout", .6)); self.period.setValue(c["period"])
        if c.get("meters"):
            b = self.mt.blockSignals(True); self.mt.setRowCount(0); self.mt.blockSignals(b)
            for x in c["meters"]: self.add_meter(x["name"], x["addr"], x["ct"], x["pt"], x["on"])
        self.ratio.setCurrentIndex(["auto", "on", "off"].index(c["ratio"])); self.eratio.setChecked(c["e_ratio"]); self.tpl.setCurrentText(c["tplname"] if self.tpls.get(c["tplname"], {}).get("items") else next(iter(self.tpls)))

    def closeEvent(self, e):
        if self.w: self.disconnect_()
        self.save_cfg(); e.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv); app.setStyleSheet(QSS); m = Main(); m.show(); sys.exit(app.exec())
