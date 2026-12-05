from __future__ import annotations

import asyncio
import atexit
import ctypes
import queue
import threading
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, scrolledtext

from cert_manager import (
    CA_COMMON_NAME,
    ensure_ca_certificate,
    install_ca_to_user_store,
    is_ca_installed,
    uninstall_ca_from_user_store,
)
from mitm_server import CaptureResult, SelectiveMitmProxy, TARGET_HOST
from proxy_settings import (
    enable_system_proxy,
    force_disable_system_proxy,
    recover_if_dirty_on_startup,
    restore_system_proxy,
)

# 提升 Windows 高分屏文字清晰度
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass


class ProxyThread:
    """在独立后台线程运行 asyncio 代理事件循环，不阻塞 GUI"""

    def __init__(self, on_capture, on_log) -> None:
        self._on_capture = on_capture
        self._on_log = on_log
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._proxy: SelectiveMitmProxy | None = None
        self._ready_event = threading.Event()
        self._start_error: Exception | None = None
        self.port: int = 0

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and self._loop is not None

    def start(self, preferred_port: int = 18888) -> int:
        if self.is_running:
            return self.port
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self._ready_event.clear()
        self._start_error = None
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(preferred_port,),
            daemon=True,
            name="yysls-mitm-thread",
        )
        self._thread.start()
        self._ready_event.wait(timeout=10)
        if self._start_error is not None:
            raise self._start_error
        return self.port

    def _run_loop(self, preferred_port: int) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        proxy = SelectiveMitmProxy(on_capture=self._on_capture, on_log=self._on_log)
        self._proxy = proxy
        try:
            self.port = loop.run_until_complete(proxy.start(preferred_port))
        except Exception as exc:
            self._start_error = exc
            self._ready_event.set()
            loop.close()
            return
        self._ready_event.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(proxy.stop())
            except Exception:
                pass
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            try:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
            self._loop = None
            self._proxy = None

    def stop(self, wait: bool = True) -> None:
        loop = self._loop
        thread = self._thread
        self._loop = None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if wait and thread is not None and thread.is_alive():
            thread.join(timeout=3)
            if not thread.is_alive() and self._thread is thread:
                self._thread = None


class TokenHelperApp:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("燕云十六声 Token 获取助手")
        self.root.resizable(True, True)
        self.root.configure(bg="#F5F7FA")

        # 读取当前系统 DPI 缩放系数（Win10/Win11 100%=1.0, 125%=1.25, 150%=1.5...）
        try:
            self._dpi_scale = max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            self._dpi_scale = 1.0

        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._proxy_thread = ProxyThread(
            on_capture=lambda res: self._ui_queue.put(("capture", res)),
            on_log=lambda msg: self._ui_queue.put(("log", msg)),
        )
        self._proxy_active = False
        self._ca_ok = False
        self._last_capture: CaptureResult | None = None
        self._log_visible = False
        self._hint_timer_id: str | None = None
        self._timeout_timer_id: str | None = None
        self._timed_out = False
        self._last_wrap_width = 0
        self._compact_height = 0

        self._build_ui()
        self._register_cleanup()

        # 启动检查：若上次意外崩溃残留了代理设置，自动还原
        if recover_if_dirty_on_startup():
            self._append_log("检测到上次异常退出残留的系统代理，已自动为您恢复正常网络。")

        ensure_ca_certificate()
        self._refresh_all_states()
        self._fit_and_center_window()
        self.root.bind("<Configure>", self._on_window_resize)
        self._append_log(f"程序就绪：仅处理 {TARGET_HOST}，不影响其他网站和微信聊天。")

        self.root.after(120, self._poll_ui_queue)

    def _build_ui(self) -> None:
        self.f_title = ("Microsoft YaHei UI", 14, "bold")
        self.f_banner = ("Microsoft YaHei UI", 10, "bold")
        self.f_step_num = ("Microsoft YaHei UI", 11, "bold")
        self.f_step_title = ("Microsoft YaHei UI", 11, "bold")
        self.f_desc = ("Microsoft YaHei UI", 9)
        self.f_btn = ("Microsoft YaHei UI", 10, "bold")
        self.f_link = ("Microsoft YaHei UI", 9)
        self.f_mono = ("Consolas", 9)

        container = tk.Frame(self.root, bg="#F5F7FA", padx=20, pady=16)
        container.pack(fill="both", expand=True)

        # 顶部标题
        header = tk.Frame(container, bg="#F5F7FA")
        header.pack(fill="x", pady=(0, 10))
        tk.Label(
            header,
            text="燕云十六声 Token 获取助手",
            font=self.f_title,
            bg="#F5F7FA",
            fg="#111827",
        ).pack(side="left")
        tk.Label(
            header,
            text="按 1 → 2 → 3 依次点击即可",
            font=self.f_desc,
            bg="#F5F7FA",
            fg="#6B7280",
        ).pack(side="right", pady=(4, 0))

        # 顶部大指引横幅（实时告诉用户现在该做什么）
        self.banner_label = tk.Label(
            container,
            text="正在准备...",
            font=self.f_banner,
            bg="#EFF6FF",
            fg="#1D4ED8",
            anchor="w",
            justify="left",
            wraplength=int(500 * self._dpi_scale),
            padx=14,
            pady=10,
        )
        self.banner_label.pack(fill="x", pady=(0, 12))

        # ==================== 步骤 1 卡片 ====================
        self.card1 = tk.Frame(container, bg="#FFFFFF", highlightbackground="#E5E7EB", highlightthickness=1, padx=14, pady=12)
        self.card1.pack(fill="x", pady=(0, 10))

        c1_left = tk.Frame(self.card1, bg="#FFFFFF")
        c1_left.pack(side="left", fill="both", expand=True, padx=(0, 12))

        c1_top = tk.Frame(c1_left, bg="#FFFFFF")
        c1_top.pack(fill="x")
        self.step1_badge = tk.Label(c1_top, text=" 1 ", font=self.f_step_num, bg="#2563EB", fg="#FFFFFF", padx=4, pady=1)
        self.step1_badge.pack(side="left", padx=(0, 8))
        tk.Label(c1_top, text="安装证书（仅首次需要）", font=self.f_step_title, bg="#FFFFFF", fg="#111827").pack(side="left")

        self.step1_desc = tk.Label(
            c1_left,
            text="首次使用必须点一下，弹出安全窗口时点「是」即可。",
            font=self.f_desc,
            bg="#FFFFFF",
            fg="#6B7280",
            anchor="w",
            justify="left",
            wraplength=int(320 * self._dpi_scale),
        )
        self.step1_desc.pack(fill="x", pady=(6, 0))

        self.btn_step1 = tk.Button(
            self.card1,
            text="步骤 1：安装证书",
            font=self.f_btn,
            bg="#2563EB",
            fg="#FFFFFF",
            activebackground="#1D4ED8",
            activeforeground="#FFFFFF",
            relief="flat",
            width=15,
            pady=10,
            cursor="hand2",
            command=self._install_ca,
        )
        self.btn_step1.pack(side="right", anchor="center")

        # ==================== 步骤 2 卡片 ====================
        self.card2 = tk.Frame(container, bg="#FFFFFF", highlightbackground="#E5E7EB", highlightthickness=1, padx=14, pady=12)
        self.card2.pack(fill="x", pady=(0, 10))

        c2_left = tk.Frame(self.card2, bg="#FFFFFF")
        c2_left.pack(side="left", fill="both", expand=True, padx=(0, 12))

        c2_top = tk.Frame(c2_left, bg="#FFFFFF")
        c2_top.pack(fill="x")
        self.step2_badge = tk.Label(c2_top, text=" 2 ", font=self.f_step_num, bg="#9CA3AF", fg="#FFFFFF", padx=4, pady=1)
        self.step2_badge.pack(side="left", padx=(0, 8))
        tk.Label(c2_top, text="开始获取并打开小程序", font=self.f_step_title, bg="#FFFFFF", fg="#111827").pack(side="left")

        self.step2_desc = tk.Label(
            c2_left,
            text="点按钮后，去电脑微信打开「燕云十六声」小程序\n（如果已经开着，请关掉小程序再重新点开）。",
            font=self.f_desc,
            bg="#FFFFFF",
            fg="#6B7280",
            anchor="w",
            justify="left",
            wraplength=int(320 * self._dpi_scale),
        )
        self.step2_desc.pack(fill="x", pady=(6, 0))

        self.btn_step2 = tk.Button(
            self.card2,
            text="步骤 2：开始获取",
            font=self.f_btn,
            bg="#FB7299",
            fg="#FFFFFF",
            activebackground="#E05C82",
            activeforeground="#FFFFFF",
            relief="flat",
            width=15,
            pady=10,
            cursor="hand2",
            command=self._toggle_proxy,
        )
        self.btn_step2.pack(side="right", anchor="center")

        # ==================== 步骤 3 卡片 ====================
        self.card3 = tk.Frame(container, bg="#FFFFFF", highlightbackground="#E5E7EB", highlightthickness=1, padx=14, pady=12)
        self.card3.pack(fill="x", pady=(0, 12))

        c3_top_row = tk.Frame(self.card3, bg="#FFFFFF")
        c3_top_row.pack(fill="x")

        c3_left = tk.Frame(c3_top_row, bg="#FFFFFF")
        c3_left.pack(side="left", fill="both", expand=True, padx=(0, 12))

        c3_title_row = tk.Frame(c3_left, bg="#FFFFFF")
        c3_title_row.pack(fill="x")
        self.step3_badge = tk.Label(c3_title_row, text=" 3 ", font=self.f_step_num, bg="#9CA3AF", fg="#FFFFFF", padx=4, pady=1)
        self.step3_badge.pack(side="left", padx=(0, 8))
        tk.Label(c3_title_row, text="私聊机器人直接粘贴发送", font=self.f_step_title, bg="#FFFFFF", fg="#111827").pack(side="left")

        self.step3_desc = tk.Label(
            c3_left,
            text="获取成功后会自动复制完整「/绑定 ...」指令，直接私聊粘贴发送即可。",
            font=self.f_desc,
            bg="#FFFFFF",
            fg="#6B7280",
            anchor="w",
            justify="left",
            wraplength=int(320 * self._dpi_scale),
        )
        self.step3_desc.pack(fill="x", pady=(6, 0))

        self.btn_step3 = tk.Button(
            c3_top_row,
            text="步骤 3：复制指令",
            font=self.f_btn,
            bg="#E5E7EB",
            fg="#9CA3AF",
            activebackground="#16A34A",
            activeforeground="#FFFFFF",
            relief="flat",
            width=15,
            pady=10,
            state="disabled",
            command=self._copy_token,
        )
        self.btn_step3.pack(side="right", anchor="center")

        # Token 简明展示框
        self.token_preview = tk.Entry(
            self.card3,
            font=self.f_mono,
            bg="#F9FAFB",
            fg="#374151",
            readonlybackground="#F9FAFB",
            relief="flat",
            highlightbackground="#E5E7EB",
            highlightthickness=1,
            state="readonly",
        )
        self.token_preview.pack(fill="x", pady=(10, 0), ipady=5)

        # ==================== 底部极简辅助栏 ====================
        footer = tk.Frame(container, bg="#F5F7FA")
        footer.pack(fill="x", pady=(2, 0))

        tk.Button(
            footer,
            text="网络异常？点此恢复网络",
            font=self.f_link,
            bg="#F5F7FA",
            fg="#DC2626",
            activebackground="#F5F7FA",
            activeforeground="#B91C1C",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=self._emergency_restore_network,
        ).pack(side="left")

        tk.Label(footer, text="|", font=self.f_link, bg="#F5F7FA", fg="#D1D5DB").pack(side="left", padx=6)

        tk.Button(
            footer,
            text="用完卸载证书",
            font=self.f_link,
            bg="#F5F7FA",
            fg="#6B7280",
            activebackground="#F5F7FA",
            activeforeground="#111827",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=self._uninstall_ca,
        ).pack(side="left")

        self.log_toggle_btn = tk.Button(
            footer,
            text="查看日志 ▾",
            font=self.f_link,
            bg="#F5F7FA",
            fg="#6B7280",
            activebackground="#F5F7FA",
            activeforeground="#111827",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=self._toggle_log_panel,
        )
        self.log_toggle_btn.pack(side="right")

        # 默认折叠的日志面板
        self.log_frame = tk.Frame(container, bg="#F5F7FA")
        self.log_box = scrolledtext.ScrolledText(
            self.log_frame,
            height=8,
            font=self.f_mono,
            bg="#1F2937",
            fg="#E5E7EB",
            bd=0,
            padx=8,
            pady=6,
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True)

    def _update_wraplengths(self, window_width: int) -> None:
        if abs(window_width - self._last_wrap_width) < 8:
            return
        self._last_wrap_width = window_width
        pad_banner = int(76 * self._dpi_scale)
        btn_reserve = max(self.btn_step1.winfo_reqwidth(), self.btn_step2.winfo_reqwidth(), self.btn_step3.winfo_reqwidth())
        pad_desc = btn_reserve + int(96 * self._dpi_scale)
        banner_wrap = max(int(260 * self._dpi_scale), window_width - pad_banner)
        desc_wrap = max(int(200 * self._dpi_scale), window_width - pad_desc)
        self.banner_label.configure(wraplength=banner_wrap)
        self.step1_desc.configure(wraplength=desc_wrap)
        self.step2_desc.configure(wraplength=desc_wrap)
        self.step3_desc.configure(wraplength=desc_wrap)

    def _on_window_resize(self, event: tk.Event) -> None:
        if event.widget is self.root and event.width > 100:
            self._update_wraplengths(event.width)

    def _fit_and_center_window(self) -> None:
        """按当前 Win10/Win11 DPI 与控件实际高度自适应撑开窗口并居中，避免任何裁切"""
        self.root.update_idletasks()
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()

        target_w = max(int(600 * self._dpi_scale), self.root.winfo_reqwidth() + int(24 * self._dpi_scale))
        target_w = min(target_w, max(480, screen_w - 60))
        self._update_wraplengths(target_w)
        self.root.update_idletasks()

        target_h = max(int(480 * self._dpi_scale), self.root.winfo_reqheight() + int(24 * self._dpi_scale))
        target_h = min(target_h, max(420, screen_h - 80))
        self._compact_height = target_h

        min_w = min(target_w, int(520 * self._dpi_scale))
        min_h = min(target_h, int(440 * self._dpi_scale))
        self.root.minsize(min_w, min_h)

        x = max(0, (screen_w - target_w) // 2)
        y = max(0, (screen_h - target_h) // 2)
        self.root.geometry(f"{target_w}x{target_h}+{x}+{y}")

    def _toggle_log_panel(self) -> None:
        self._log_visible = not self._log_visible
        cur_w = max(self.root.winfo_width(), self.root.winfo_reqwidth())
        cur_h = max(self.root.winfo_height(), self.root.winfo_reqheight())
        x = self.root.winfo_x()
        y = self.root.winfo_y()
        extra_h = int(190 * self._dpi_scale)
        max_h = max(480, self.root.winfo_screenheight() - 80)

        if self._log_visible:
            self._compact_height = cur_h
            self.log_frame.pack(fill="both", expand=True, pady=(8, 0))
            self.log_toggle_btn.configure(text="收起日志 ▴")
            new_h = min(max_h, cur_h + extra_h)
            self.root.geometry(f"{cur_w}x{new_h}+{x}+{y}")
        else:
            self.log_frame.pack_forget()
            self.log_toggle_btn.configure(text="查看日志 ▾")
            self.root.update_idletasks()
            new_h = max(self._compact_height or 0, self.root.winfo_reqheight() + int(16 * self._dpi_scale))
            new_h = min(max_h, new_h)
            self.root.geometry(f"{cur_w}x{new_h}+{x}+{y}")

    def _register_cleanup(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        atexit.register(self._safe_cleanup_sync)

    def _safe_cleanup_sync(self) -> None:
        try:
            restore_system_proxy()
        except Exception:
            pass
        try:
            self._proxy_thread.stop(wait=False)
        except Exception:
            pass

    def _on_close(self) -> None:
        self._proxy_active = False
        try:
            restore_system_proxy()
        except Exception:
            pass
        try:
            self._proxy_thread.stop(wait=False)
        except Exception:
            pass
        self.root.destroy()

    def _append_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{ts}] {msg}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _refresh_all_states(self) -> None:
        """根据当前进度统一刷新 1/2/3 步骤的高亮与顶部引导提示"""
        self._ca_ok = is_ca_installed()
        has_token = bool(self._last_capture and self._last_capture.token)

        # ---- 步骤 1 样式 ----
        if self._ca_ok:
            self.step1_badge.configure(text=" ✓ ", bg="#16A34A", fg="#FFFFFF")
            self.step1_desc.configure(text="证书已安装好，以后都不用再点这一步。", fg="#15803D")
            self.btn_step1.configure(
                text="步骤 1：已安装 ✓",
                bg="#DCFCE7",
                fg="#15803D",
                activebackground="#BBF7D0",
                activeforeground="#15803D",
            )
            self.card1.configure(highlightbackground="#BBF7D0")
        else:
            self.step1_badge.configure(text=" 1 ", bg="#2563EB", fg="#FFFFFF")
            self.step1_desc.configure(text="首次使用必须点一下，弹出安全窗口时点「是」即可。", fg="#6B7280")
            self.btn_step1.configure(
                text="步骤 1：安装证书",
                bg="#2563EB",
                fg="#FFFFFF",
                activebackground="#1D4ED8",
                activeforeground="#FFFFFF",
            )
            self.card1.configure(highlightbackground="#93C5FD")

        # ---- 步骤 2 样式 ----
        if self._proxy_active:
            self.step2_badge.configure(text=" 2 ", bg="#EF4444", fg="#FFFFFF")
            self.step2_desc.configure(
                text="正在等待小程序数据...\n现在去电脑微信打开「燕云十六声」小程序即可！",
                fg="#B91C1C",
            )
            self.btn_step2.configure(
                text="停止获取",
                bg="#EF4444",
                fg="#FFFFFF",
                activebackground="#DC2626",
                activeforeground="#FFFFFF",
            )
            self.card2.configure(highlightbackground="#FCA5A5")
        else:
            active_step2 = self._ca_ok and not has_token
            self.step2_badge.configure(
                text=" ✓ " if has_token else " 2 ",
                bg="#16A34A" if has_token else ("#2563EB" if active_step2 else "#9CA3AF"),
                fg="#FFFFFF",
            )
            self.step2_desc.configure(
                text="点按钮后，去电脑微信打开「燕云十六声」小程序\n（如果已经开着，请关掉小程序再重新点开）。",
                fg="#6B7280",
            )
            self.btn_step2.configure(
                text="步骤 2：重新获取" if has_token else "步骤 2：开始获取",
                bg="#2563EB" if active_step2 else "#F3F4F6",
                fg="#FFFFFF" if active_step2 else "#374151",
                activebackground="#1D4ED8" if active_step2 else "#E5E7EB",
                activeforeground="#FFFFFF" if active_step2 else "#111827",
            )
            self.card2.configure(highlightbackground="#93C5FD" if active_step2 else "#E5E7EB")

        # ---- 步骤 3 样式 ----
        if has_token and self._last_capture is not None:
            res = self._last_capture
            info_parts = []
            if res.role_name:
                info_parts.append(f"角色：{res.role_name}")
            if res.expires_at:
                info_parts.append(f"有效至 {res.expires_at}")
            info_str = "  |  ".join(info_parts) if info_parts else f"获取时间：{res.captured_at}"
            self.step3_badge.configure(text=" ✓ ", bg="#16A34A", fg="#FFFFFF")
            self.step3_desc.configure(
                text=f"完整「/绑定」指令已自动复制！直接私聊机器人粘贴（Ctrl+V）发送即可。\n{info_str}",
                fg="#15803D",
            )
            self.btn_step3.configure(
                text="步骤 3：再次复制",
                bg="#16A34A",
                fg="#FFFFFF",
                activebackground="#15803D",
                activeforeground="#FFFFFF",
                state="normal",
                cursor="hand2",
            )
            self.card3.configure(highlightbackground="#86EFAC")
        else:
            self.step3_badge.configure(text=" 3 ", bg="#9CA3AF", fg="#FFFFFF")
            self.step3_desc.configure(
                text="获取成功后会自动复制完整「/绑定 ...」指令，直接私聊粘贴发送即可。",
                fg="#6B7280",
            )
            self.btn_step3.configure(
                text="步骤 3：复制指令",
                bg="#E5E7EB",
                fg="#9CA3AF",
                state="disabled",
                cursor="arrow",
            )
            self.card3.configure(highlightbackground="#E5E7EB")

        # ---- 顶部指引横幅 ----
        if not self._ca_ok:
            self.banner_label.configure(
                text="👉 第一步：请点击下方【步骤 1：安装证书】，在系统弹窗里点「是」。",
                bg="#EFF6FF",
                fg="#1D4ED8",
            )
        elif self._proxy_active:
            self.banner_label.configure(
                text="⏳ 正在获取中：请立即去电脑微信打开「燕云十六声」小程序（已打开请关闭重进）...",
                bg="#FEF3C7",
                fg="#B45309",
            )
        elif has_token:
            self.banner_label.configure(
                text="✅ 全部完成！完整绑定指令已自动复制，直接私聊机器人粘贴（Ctrl+V）发送即可。",
                bg="#DCFCE7",
                fg="#15803D",
            )
        elif self._timed_out:
            self.banner_label.configure(
                text="⏰ 等待超过 3 分钟已自动停止并恢复网络，准备好后再点「步骤 2」即可。",
                bg="#FEF3C7",
                fg="#B45309",
            )
        else:
            self.banner_label.configure(
                text="👉 下一步：请点击下方【步骤 2：开始获取】，然后去电脑微信打开小程序。",
                bg="#EFF6FF",
                fg="#1D4ED8",
            )

    def _install_ca(self) -> None:
        if is_ca_installed():
            self._refresh_all_states()
            messagebox.showinfo("提示", "证书已经安装好了，直接点击「步骤 2：开始获取」即可。")
            return

        self._append_log(f"正在安装证书（{CA_COMMON_NAME}），请在弹窗点击「是」...")
        self.root.update_idletasks()
        ok, msg = install_ca_to_user_store()
        self._append_log(msg)
        self._refresh_all_states()
        if ok:
            messagebox.showinfo("步骤 1 完成", "证书安装成功！\n\n接下来请点击「步骤 2：开始获取」。")
        else:
            messagebox.showwarning("未完成安装", f"{msg}\n\n请在弹出的安全警告窗口中点击「是」。")

    def _uninstall_ca(self) -> None:
        if not is_ca_installed():
            messagebox.showinfo("提示", "当前电脑没有安装本工具的证书，无需卸载。")
            return
        if not messagebox.askyesno("卸载证书", "确定要卸载本工具的证书吗？\n\n卸载后下次获取 Token 需要重新点「步骤 1」。"):
            return
        if self._proxy_active:
            self._stop_proxy(silent=True)
        ok, msg = uninstall_ca_from_user_store()
        self._append_log(msg)
        self._refresh_all_states()
        if ok:
            messagebox.showinfo("卸载完成", "证书已彻底清理。")
        else:
            messagebox.showwarning("卸载提示", msg)

    def _toggle_proxy(self) -> None:
        if self._proxy_active:
            self._stop_proxy()
        else:
            self._start_proxy()

    def _cancel_capture_timers(self) -> None:
        if self._hint_timer_id is not None:
            try:
                self.root.after_cancel(self._hint_timer_id)
            except Exception:
                pass
            self._hint_timer_id = None
        if self._timeout_timer_id is not None:
            try:
                self.root.after_cancel(self._timeout_timer_id)
            except Exception:
                pass
            self._timeout_timer_id = None

    def _on_capture_wait_hint(self) -> None:
        self._hint_timer_id = None
        if self._proxy_active:
            self.banner_label.configure(
                text="💡 还没收到数据？请关掉小程序再重新点开（如开了加速器/梯子请先暂时关闭）。",
                bg="#FEF3C7",
                fg="#B45309",
            )
            self._append_log("等待超过 20 秒仍未捕获，提示用户重启小程序或暂时关闭加速器/梯子。")

    def _on_capture_timeout(self) -> None:
        self._timeout_timer_id = None
        if self._proxy_active:
            self._timed_out = True
            self._append_log("等待超过 3 分钟未捕获，已自动停止并恢复正常网络。")
            self._stop_proxy(silent=True)

    def _start_proxy(self) -> None:
        self._ca_ok = is_ca_installed()
        if not self._ca_ok:
            ask = messagebox.askyesno(
                "需要先完成步骤 1",
                "检测到您还没安装证书，必须先完成「步骤 1」才能获取。\n\n是否现在为您安装证书？（弹窗点「是」即可）",
            )
            if ask:
                self._install_ca()
                if not is_ca_installed():
                    return
            else:
                return

        try:
            self._cancel_capture_timers()
            self._timed_out = False
            port = self._proxy_thread.start(18888)
            enable_system_proxy("127.0.0.1", port)
            self._proxy_active = True
            self._refresh_all_states()
            self._hint_timer_id = self.root.after(20_000, self._on_capture_wait_hint)
            self._timeout_timer_id = self.root.after(180_000, self._on_capture_timeout)
            self._append_log(f"已开启本地获取通道（127.0.0.1:{port}），等待微信打开燕云十六声小程序...")
        except Exception as exc:
            self._cancel_capture_timers()
            self._proxy_thread.stop()
            restore_system_proxy()
            self._proxy_active = False
            self._refresh_all_states()
            self._append_log(f"启动失败：{exc}")
            messagebox.showerror("启动失败", f"无法启动获取服务：{exc}")

    def _stop_proxy(self, silent: bool = False, wait: bool = False) -> None:
        self._cancel_capture_timers()
        self._proxy_active = False
        restore_system_proxy()
        self._refresh_all_states()
        if wait:
            self._proxy_thread.stop(wait=True)
        else:
            threading.Thread(target=self._proxy_thread.stop, args=(True,), daemon=True).start()
        if not silent:
            self._append_log("已停止获取并自动恢复正常网络。")

    def _emergency_restore_network(self) -> None:
        self._cancel_capture_timers()
        self._timed_out = False
        self._proxy_active = False
        force_disable_system_proxy()
        self._refresh_all_states()
        threading.Thread(target=self._proxy_thread.stop, args=(True,), daemon=True).start()
        self._append_log("已执行一键恢复网络：关闭系统代理，网络恢复直连。")
        messagebox.showinfo("网络已恢复", "已为您恢复正常网络连接！")

    def _format_bind_command(self, token: str) -> str:
        return f"/绑定 {token.strip()}"

    def _copy_token(self) -> None:
        if not self._last_capture or not self._last_capture.token:
            return
        cmd_text = self._format_bind_command(self._last_capture.token)
        self.root.clipboard_clear()
        self.root.clipboard_append(cmd_text)
        self.root.update()
        self._append_log("已再次复制完整绑定指令（/绑定 ...）到剪贴板。")
        self.btn_step3.configure(text="✓ 已复制！")
        self.root.after(1500, lambda: self._last_capture and self.btn_step3.configure(text="步骤 3：再次复制"))

    def _handle_capture(self, res: CaptureResult) -> None:
        # 如果已捕获相同 token 且已有角色名，不重复覆盖掉角色名
        if (
            self._last_capture is not None
            and self._last_capture.token == res.token
            and self._last_capture.role_name
            and not res.role_name
        ):
            return

        is_first_capture_for_token = self._last_capture is None or self._last_capture.token != res.token
        self._last_capture = res
        cmd_text = self._format_bind_command(res.token)

        # 更新预览框（展示完整 /绑定 指令）
        self.token_preview.configure(state="normal")
        self.token_preview.delete(0, "end")
        self.token_preview.insert(0, cmd_text)
        self.token_preview.configure(state="readonly")

        # 自动复制完整 /绑定 指令
        self.root.clipboard_clear()
        self.root.clipboard_append(cmd_text)
        self.root.update()
        if is_first_capture_for_token:
            self._append_log("捕获成功！已自动复制完整「/绑定 ...」指令到剪贴板。")
            self.root.bell()

        # 抓到后立即恢复系统网络并同步更新第 2、3 步 UI，代理线程放到后台异步关闭（不卡界面）
        if self._proxy_active:
            self._stop_proxy()
        else:
            self._refresh_all_states()

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "capture" and isinstance(payload, CaptureResult):
                    self._handle_capture(payload)
        except queue.Empty:
            pass
        self.root.after(120, self._poll_ui_queue)

    def run(self) -> None:
        self.root.mainloop()


def _acquire_single_instance_mutex() -> int | None:
    """创建 Windows 命名互斥锁，防止小白重复双击打开多个窗口冲突"""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, False, "Local\\YYSLSTokenHelper_SingleInstance_Mutex")
        if not handle:
            return None
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return 0
        return int(handle)
    except Exception:
        return None


if __name__ == "__main__":
    _mutex_handle = _acquire_single_instance_mutex()
    if _mutex_handle == 0:
        _tmp = tk.Tk()
        _tmp.withdraw()
        messagebox.showinfo("提示", "「燕云十六声 Token 获取助手」已经打开了，请在桌面或下方任务栏查看窗口。")
        _tmp.destroy()
    else:
        TokenHelperApp().run()
