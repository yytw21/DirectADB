"""Wi-Fi Direct 扫码免密连接二维码生成与弹窗展示。"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Optional

import qrcode
from PIL import Image, ImageTk


def build_wifi_qr_payload(ssid: str, password: str) -> str:
    def esc(val: str) -> str:
        return val.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace(":", "\\:")

    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"


def render_qr_photo(payload: str, size: int = 280) -> ImageTk.PhotoImage:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0F172A", back_color="#FFFFFF").convert("RGB")
    img = img.resize((size, size), Image.Resampling.NEAREST)
    return ImageTk.PhotoImage(img)


class WifiQrDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, ssid: str, password: str, note: str = "") -> None:
        super().__init__(master)
        self.title("扫码免密连接 — 无线ADB")
        self.resizable(False, False)
        self.configure(bg="#FFFFFF")
        self.transient(master)

        payload = build_wifi_qr_payload(ssid, password)
        self._photo: Optional[ImageTk.PhotoImage] = render_qr_photo(payload, size=270)

        box = tk.Frame(self, bg="#FFFFFF", padx=22, pady=18)
        box.pack(fill="both", expand=True)

        tk.Label(
            box,
            text="📱 手机扫码免密连接并发通道",
            font=("Microsoft YaHei UI", 12, "bold"),
            fg="#0F172A",
            bg="#FFFFFF",
        ).pack()

        tk.Label(
            box,
            text="用手机「无线ADB」里的「📷 扫码免密连接」或系统相机/WLAN 扫一扫",
            font=("Microsoft YaHei UI", 8),
            fg="#64748B",
            bg="#FFFFFF",
        ).pack(pady=(4, 12))

        qr_holder = tk.Frame(box, bg="#FFFFFF", highlightthickness=1, highlightbackground="#E2E8F0", padx=6, pady=6)
        qr_holder.pack()
        tk.Label(qr_holder, image=self._photo, bg="#FFFFFF").pack()

        info = tk.Frame(box, bg="#F8FAFC", padx=12, pady=8)
        info.pack(fill="x", pady=(12, 8))
        tk.Label(
            info,
            text=f"热点名 (SSID):  {ssid}",
            font=("Consolas", 10, "bold"),
            fg="#0F172A",
            bg="#F8FAFC",
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            info,
            text=f"密码 (PASS):   {password}",
            font=("Consolas", 10, "bold"),
            fg="#0E74CC",
            bg="#F8FAFC",
            anchor="w",
        ).pack(fill="x", pady=(2, 0))
        if note:
            tk.Label(
                info,
                text=note,
                font=("Microsoft YaHei UI", 8),
                fg="#0B6E4F",
                bg="#F8FAFC",
                anchor="w",
            ).pack(fill="x", pady=(4, 0))

        btns = ttk.Frame(box)
        btns.pack(fill="x", pady=(4, 0))
        ttk.Button(btns, text="复制密码", command=lambda: self._copy(password)).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side="right")

    def _copy(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)


class CloudTunnelQrDialog(tk.Toplevel):
    """跨网加密隧道专属二维码与一键复制弹窗。"""

    def __init__(self, master: tk.Misc, wss_url: str) -> None:
        super().__init__(master)
        self.title("跨网加密隧道 — 无线ADB")
        self.resizable(False, False)
        self.configure(bg="#FFFFFF")
        self.transient(master)

        # 二维码编码标准 https://.../open?token=... 链接（手机相机 100% 秒识别并自动唤起「无线ADB」App）
        qr_open_url = wss_url.replace("wss://", "https://", 1).replace("/ws?", "/open?", 1)
        self._photo: Optional[ImageTk.PhotoImage] = render_qr_photo(qr_open_url, size=260)

        box = tk.Frame(self, bg="#FFFFFF", padx=22, pady=18)
        box.pack(fill="both", expand=True)

        tk.Label(
            box,
            text="🌍 跨网加密隧道已就绪（手机 5G / 任意 Wi-Fi 直连）",
            font=("Microsoft YaHei UI", 11, "bold"),
            fg="#0F172A",
            bg="#FFFFFF",
        ).pack()

        tk.Label(
            box,
            text="复制下方隧道地址发到手机，或用手机相机扫码复制后粘贴到手机「无线ADB」的跨网地址框",
            font=("Microsoft YaHei UI", 8),
            fg="#64748B",
            bg="#FFFFFF",
        ).pack(pady=(4, 12))

        qr_holder = tk.Frame(box, bg="#FFFFFF", highlightthickness=1, highlightbackground="#E2E8F0", padx=6, pady=6)
        qr_holder.pack()
        tk.Label(qr_holder, image=self._photo, bg="#FFFFFF").pack()

        addr_frame = tk.Frame(box, bg="#F8FAFC", padx=10, pady=8)
        addr_frame.pack(fill="x", pady=(12, 10))
        entry = ttk.Entry(addr_frame, width=54)
        entry.insert(0, wss_url)
        entry.configure(state="readonly")
        entry.pack(fill="x")

        btns = ttk.Frame(box)
        btns.pack(fill="x")
        ttk.Button(btns, text="📋 一键复制隧道地址", command=lambda: self._copy(wss_url)).pack(side="left")
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side="right")

    def _copy(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
