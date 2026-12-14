"""连接确认弹窗与信任/黑名单管理窗口。"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from .discovery import DiscoveredPhone
from .trust import ALLOW, BLOCK, CANCEL, TrustGate, short_id

FONT = "Microsoft YaHei UI"


class ConfirmPhoneDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, phone: DiscoveredPhone, respond: Callable[[str], None]) -> None:
        super().__init__(master)
        self._respond = respond
        self._answered = False
        self.title("有手机请求连接 — 无线ADB")
        self.resizable(False, False)
        self.configure(bg="#FFFFFF")
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", lambda: self.answer(CANCEL))

        box = tk.Frame(self, bg="#FFFFFF", padx=24, pady=18)
        box.pack(fill="both", expand=True)
        tk.Label(box, text="是否允许连接这台手机？", font=(FONT, 13, "bold"), fg="#0F172A", bg="#FFFFFF").pack(anchor="w")

        info = tk.Frame(box, bg="#F8FAFC", padx=14, pady=10)
        info.pack(fill="x", pady=12)
        rows = [("型号", phone.model or "未知（手机未运行「无线ADB」App）"), ("地址", phone.ip)]
        if phone.source == "beacon" and phone.device_id:
            rows.append(("手机编号", short_id(phone.device_id)))
        for i, (k, v) in enumerate(rows):
            tk.Label(info, text=k, font=(FONT, 9), fg="#64748B", bg="#F8FAFC").grid(row=i, column=0, sticky="w", padx=(0, 16), pady=2)
            tk.Label(info, text=v, font=(FONT, 10, "bold"), fg="#0F172A", bg="#F8FAFC").grid(row=i, column=1, sticky="w", pady=2)

        tk.Label(box, text="请核对是不是你自己的手机。允许后会记住，下次自动连接。", font=(FONT, 8), fg="#64748B", bg="#FFFFFF").pack(anchor="w")
        btns = tk.Frame(box, bg="#FFFFFF")
        btns.pack(fill="x", pady=(14, 0))
        ttk.Button(btns, text="拉黑", command=lambda: self.answer(BLOCK)).pack(side="left", padx=(0, 60))
        ttk.Button(btns, text="允许连接", command=lambda: self.answer(ALLOW)).pack(side="right")
        ttk.Button(btns, text="取消", command=lambda: self.answer(CANCEL)).pack(side="right", padx=(0, 8))

    def answer(self, choice: str) -> None:
        if self._answered:
            return
        self._answered = True
        self._respond(choice)
        self.destroy()


class TrustListDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, gate: TrustGate, on_blocked: Callable[[str, str], None]) -> None:
        super().__init__(master)
        self.gate = gate
        self.on_blocked = on_blocked
        self.title("信任与黑名单 — 无线ADB")
        self.configure(bg="#FFFFFF")
        self.transient(master)
        box = tk.Frame(self, bg="#FFFFFF", padx=18, pady=14)
        box.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(box, columns=("state", "label"), show="headings", height=8)
        self.tree.heading("state", text="状态")
        self.tree.heading("label", text="设备")
        self.tree.column("state", width=90, anchor="center")
        self.tree.column("label", width=330)
        self.tree.pack(fill="both", expand=True)
        btns = tk.Frame(box, bg="#FFFFFF")
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="移除（下次重新询问）", command=self._forget).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="拉黑", command=self._block).pack(side="left")
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side="right")
        self._reload()

    def _reload(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for state, table in (("✅ 信任", self.gate.trusted), ("⛔ 拉黑", self.gate.blocked)):
            for key, label in list(table.items()):
                if not key.startswith("session:"):
                    self.tree.insert("", "end", iid=key, values=(state, label))

    def _forget(self) -> None:
        for key in self.tree.selection():
            self.gate.forget(key)
        self._reload()

    def _block(self) -> None:
        for key in self.tree.selection():
            label = self.tree.item(key, "values")[1]
            self.gate.forget(key)
            self.gate.decide(key, label, BLOCK)
            self.on_blocked(key, label)
        self._reload()
