import os
import re
import time
import queue
import shutil
import threading
import subprocess
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox

# ================= 基础配置 =================
SAVE_DIR = os.path.join(os.getcwd(), "screenshots")
ADB_TIMEOUT_SEC = 25.0  # 超长图抓帧超时时间（秒）
LAYOUT_WAIT_SEC = 0.8   # 直接截图时修改分辨率后的等待排版时间（秒）
# ===========================================


def resolve_adb_cmd():
    """自动查找 adb 路径，兼容 Mac M1 Homebrew 与 Android SDK 默认路径"""
    candidates = [
        shutil.which("adb"),
        "/opt/homebrew/bin/adb",
        "/usr/local/bin/adb",
        os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return "adb"


class AdbPhonePreviewApp:
    def __init__(self, root):
        self.root = root
        self.root.title("ADB 长截图工具条 (Mac)")
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)

        self.adb_cmd = resolve_adb_cmd()
        self.ui_queue = queue.Queue()
        self.is_busy = False
        self.is_overridden = False  # 记录当前手机是否处于拉高预览状态

        os.makedirs(SAVE_DIR, exist_ok=True)
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(50, self._poll_ui_queue)

    def _build_ui(self):
        frame = ttk.Frame(self.root, padding=10)
        frame.grid(row=0, column=0, sticky="nsew")

        # 第一行：高度输入与快捷加减
        row1 = ttk.Frame(frame)
        row1.grid(row=0, column=0, sticky="w", pady=(0, 8))

        ttk.Label(row1, text="目标高度(px):").pack(side="left")
        self.height_var = tk.StringVar(value="6000")
        ttk.Entry(row1, textvariable=self.height_var, width=7).pack(side="left", padx=(4, 4))
        ttk.Button(row1, text="-1000", width=5, command=lambda: self.adjust_height(-1000)).pack(side="left", padx=2)
        ttk.Button(row1, text="+1000", width=5, command=lambda: self.adjust_height(1000)).pack(side="left", padx=2)

        # 第二行：核心操作按钮
        row2 = ttk.Frame(frame)
        row2.grid(row=1, column=0, sticky="w", pady=(0, 8))

        self.preview_btn = ttk.Button(row2, text="手机预览", command=self.on_preview)
        self.preview_btn.pack(side="left", padx=(0, 6))

        self.shot_btn = ttk.Button(row2, text="截图并恢复", command=self.on_screenshot)
        self.shot_btn.pack(side="left", padx=(0, 6))

        self.reset_btn = ttk.Button(row2, text="恢复分辨率", command=self.on_reset)
        self.reset_btn.pack(side="left", padx=(0, 6))

        ttk.Button(row2, text="打开目录", command=self.open_save_dir).pack(side="left")

        # 第三行：状态提示
        self.status_var = tk.StringVar(value="就绪：输入高度点「手机预览」，看手机确认后点「截图并恢复」")
        self.status_label = ttk.Label(frame, textvariable=self.status_var, foreground="#0066cc")
        self.status_label.grid(row=2, column=0, sticky="w")

    def _poll_ui_queue(self):
        try:
            while True:
                msg = self.ui_queue.get_nowait()
                kind = msg[0]
                if kind == "status":
                    _, text, color = msg
                    self.status_var.set(text)
                    self.status_label.config(foreground=color)
                elif kind == "busy":
                    self._apply_busy(msg[1])
        except queue.Empty:
            pass
        finally:
            self.root.after(50, self._poll_ui_queue)

    def _apply_busy(self, busy):
        self.is_busy = busy
        state = "disabled" if busy else "normal"
        self.preview_btn.config(state=state)
        self.shot_btn.config(state=state)
        self.reset_btn.config(state=state)

    def post_status(self, text, color="#0066cc"):
        self.ui_queue.put(("status", text, color))

    def adjust_height(self, delta):
        try:
            val = int(self.height_var.get().strip())
        except ValueError:
            val = 6000
        self.height_var.set(str(max(1000, min(15000, val + delta))))

    def _parse_height(self):
        try:
            h = int(self.height_var.get().strip())
            if h < 500 or h > 20000:
                raise ValueError
            return h
        except ValueError:
            messagebox.showwarning("参数错误", "请输入 500 到 20000 之间的整数高度（建议 4000–8000）。")
            return None

    def _run_adb(self, args, binary=False):
        proc = subprocess.run(
            [self.adb_cmd] + args,
            capture_output=True,
            timeout=ADB_TIMEOUT_SEC,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="ignore").strip()
            raise RuntimeError(err or f"ADB 执行失败（退出码 {proc.returncode}）")
        return proc.stdout if binary else proc.stdout.decode("utf-8", errors="ignore")

    def _get_wm_sizes(self):
        """返回 (物理宽, 物理高, 当前覆盖高或None)"""
        out = self._run_adb(["shell", "wm", "size"])
        m_phys = re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if not m_phys:
            raise RuntimeError(f"无法读取分辨率，请确认手机已连接。输出: {out.strip()}")
        phys_w, phys_h = int(m_phys.group(1)), int(m_phys.group(2))

        m_over = re.search(r"Override size:\s*(\d+)x(\d+)", out)
        over_h = int(m_over.group(2)) if m_over else None
        return phys_w, phys_h, over_h

    def on_preview(self):
        if self.is_busy:
            return
        target_h = self._parse_height()
        if target_h is None:
            return

        self._apply_busy(True)
        threading.Thread(target=self._preview_worker, args=(target_h,), daemon=True).start()

    def _preview_worker(self, target_h):
        try:
            phys_w, _, _ = self._get_wm_sizes()
            self.post_status(f"正在切换手机分辨率为 {phys_w}x{target_h}...")
            self._run_adb(["shell", "wm", "size", f"{phys_w}x{target_h}"])
            self.is_overridden = True
            self.post_status(
                f"预览中 ({phys_w}x{target_h})：请直接查看手机，满意点「截图并恢复」",
                "#008800",
            )
        except Exception as e:
            self.post_status(f"预览失败: {e}", "#cc0000")
        finally:
            self.ui_queue.put(("busy", False))

    def on_screenshot(self):
        if self.is_busy:
            return
        target_h = self._parse_height()
        if target_h is None:
            return

        self._apply_busy(True)
        threading.Thread(target=self._screenshot_worker, args=(target_h,), daemon=True).start()

    def _screenshot_worker(self, target_h):
        try:
            phys_w, phys_h, over_h = self._get_wm_sizes()

            # 如果还没预览，或修改了输入框高度没重新点预览，则先应用新高度
            if over_h != target_h and target_h != phys_h:
                self.post_status(f"正在调整为 {phys_w}x{target_h} 并准备截图...")
                self._run_adb(["shell", "wm", "size", f"{phys_w}x{target_h}"])
                self.is_overridden = True
                time.sleep(LAYOUT_WAIT_SEC)

            self.post_status("正在抓取无损长图...")
            raw = self._run_adb(["exec-out", "screencap", "-p"], binary=True)
            if not raw.startswith(b"\x89PNG"):
                raise RuntimeError("未获取到有效 PNG 数据（可能超出手机最大高度，请调小数值）")

            filename = f"long_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            path = os.path.join(SAVE_DIR, filename)
            with open(path, "wb") as f:
                f.write(raw)

            size_mb = len(raw) / (1024 * 1024)
            self.post_status(f"已保存: {filename} ({size_mb:.2f} MB)，已恢复手机分辨率", "#008800")
        except Exception as e:
            self.post_status(f"截图失败: {e}", "#cc0000")
        finally:
            try:
                self._run_adb(["shell", "wm", "size", "reset"])
                self.is_overridden = False
            except Exception:
                pass
            self.ui_queue.put(("busy", False))

    def on_reset(self):
        if self.is_busy:
            return
        self._apply_busy(True)

        def _worker():
            try:
                self._run_adb(["shell", "wm", "size", "reset"])
                self.is_overridden = False
                self.post_status("已恢复手机默认分辨率", "#008800")
            except Exception as e:
                self.post_status(f"恢复失败: {e}", "#cc0000")
            finally:
                self.ui_queue.put(("busy", False))

        threading.Thread(target=_worker, daemon=True).start()

    def open_save_dir(self):
        subprocess.Popen(["open", SAVE_DIR])

    def on_close(self):
        # 关闭窗口时若仍处于预览状态，自动把手机分辨率还原
        if self.is_overridden:
            try:
                subprocess.run([self.adb_cmd, "shell", "wm", "size", "reset"], timeout=3)
            except Exception:
                pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = AdbPhonePreviewApp(root)
    root.mainloop()