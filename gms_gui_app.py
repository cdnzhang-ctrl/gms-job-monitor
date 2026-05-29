#!/usr/bin/env python3
from __future__ import annotations

import json
import queue
import subprocess
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk

PROJECT_DIR = Path(__file__).resolve().parent
PY_BIN = PROJECT_DIR / ".venv" / "bin" / "python"
MAIN_SCRIPT = PROJECT_DIR / "gms_job_monitor.py"
STATE_DIR = PROJECT_DIR / "state"
STATE_FILE = STATE_DIR / "workday_storage_state.json"
SCAN_RESULTS_FILE = STATE_DIR / "latest_scan_results.json"
LOG_FILE = STATE_DIR / "monitor.log"
BASE_URL = "https://www.myworkday.com/georgetown/d/home.html"


class GMSApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("GMS Job Monitor")
        self.root.geometry("1180x760")

        self.output_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.running = False
        self.current_jobs: list[dict] = []

        self._build_ui()
        self.refresh_status()
        self.load_scan_results()
        self.root.after(200, self._drain_queue)

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill=tk.X)

        self.status_var = tk.StringVar(value="登录状态: 未知")
        self.scan_var = tk.StringVar(value="扫描状态: 未知")

        ttk.Label(top, textvariable=self.status_var, font=("SF Pro Text", 12, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(top, textvariable=self.scan_var, font=("SF Pro Text", 11)).grid(row=1, column=0, sticky="w", pady=(4, 0))

        btns = ttk.Frame(top)
        btns.grid(row=0, column=1, rowspan=2, sticky="e")

        self.btn_login = ttk.Button(btns, text="仅登录", command=self.only_login)
        self.btn_scan = ttk.Button(btns, text="仅扫描", command=self.only_scan)
        self.btn_both = ttk.Button(btns, text="登录+扫描", command=self.login_and_scan)
        self.btn_logs = ttk.Button(btns, text="查看最近日志", command=self.show_recent_logs)
        self.btn_refresh = ttk.Button(btns, text="刷新状态", command=self.refresh_everything)

        self.btn_login.grid(row=0, column=0, padx=4)
        self.btn_scan.grid(row=0, column=1, padx=4)
        self.btn_both.grid(row=0, column=2, padx=4)
        self.btn_logs.grid(row=0, column=3, padx=4)
        self.btn_refresh.grid(row=0, column=4, padx=4)

        main = ttk.Panedwindow(self.root, orient=tk.VERTICAL)
        main.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        result_wrap = ttk.Frame(main)
        main.add(result_wrap, weight=3)

        columns = ("title", "jrid", "posting_date", "is_new")
        self.tree = ttk.Treeview(result_wrap, columns=columns, show="headings", height=16)
        self.tree.heading("title", text="Job Title")
        self.tree.heading("jrid", text="JR ID")
        self.tree.heading("posting_date", text="Posting Date")
        self.tree.heading("is_new", text="New")
        self.tree.column("title", width=580)
        self.tree.column("jrid", width=120, anchor="center")
        self.tree.column("posting_date", width=140, anchor="center")
        self.tree.column("is_new", width=80, anchor="center")
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_select_row)

        desc_wrap = ttk.Frame(result_wrap)
        desc_wrap.pack(fill=tk.BOTH, expand=False, pady=(8, 0))
        self.show_desc = tk.BooleanVar(value=True)
        self.desc_toggle = ttk.Checkbutton(desc_wrap, text="显示 Job Description", variable=self.show_desc, command=self.toggle_description)
        self.desc_toggle.pack(anchor="w")

        self.desc_text = tk.Text(desc_wrap, height=7, wrap=tk.WORD)
        self.desc_text.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        log_wrap = ttk.LabelFrame(main, text="运行输出", padding=8)
        main.add(log_wrap, weight=2)
        self.log_text = tk.Text(log_wrap, height=14, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def refresh_status(self) -> None:
        if STATE_FILE.exists():
            t = datetime.fromtimestamp(STATE_FILE.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            self.status_var.set(f"登录状态: 已保存会话（最后更新 {t}，可能过期）")
        else:
            self.status_var.set("登录状态: 未登录（未找到会话文件）")

        if SCAN_RESULTS_FILE.exists():
            try:
                payload = json.loads(SCAN_RESULTS_FILE.read_text(encoding="utf-8"))
                ts = payload.get("generated_at", "N/A")
                status = payload.get("status", "unknown")
                total = payload.get("total_jobs", 0)
                new_count = payload.get("new_jobs", 0)
                self.scan_var.set(f"扫描状态: {status} | 时间: {ts} | 总数: {total} | 新增: {new_count}")
            except Exception:
                self.scan_var.set("扫描状态: 结果文件损坏")
        else:
            self.scan_var.set("扫描状态: 暂无扫描结果")

    def load_scan_results(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.current_jobs = []
        if not SCAN_RESULTS_FILE.exists():
            return
        try:
            payload = json.loads(SCAN_RESULTS_FILE.read_text(encoding="utf-8"))
            self.current_jobs = payload.get("jobs", [])
            for idx, job in enumerate(self.current_jobs):
                self.tree.insert(
                    "",
                    tk.END,
                    iid=str(idx),
                    values=(
                        job.get("title", ""),
                        job.get("jrid", "") or "N/A",
                        job.get("posting_date", "") or "N/A",
                        "Yes" if job.get("is_new") else "No",
                    ),
                )
        except Exception as exc:
            self.append_log(f"加载扫描结果失败: {exc}\n")

    def on_select_row(self, _: object) -> None:
        if not self.show_desc.get():
            return
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.current_jobs):
            return
        job = self.current_jobs[idx]
        description = job.get("description", "") or "N/A"
        self.desc_text.delete("1.0", tk.END)
        self.desc_text.insert(tk.END, description)

    def toggle_description(self) -> None:
        if self.show_desc.get():
            self.desc_text.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
            self.on_select_row(None)
        else:
            self.desc_text.pack_forget()

    def set_running(self, running: bool) -> None:
        self.running = running
        state = tk.DISABLED if running else tk.NORMAL
        for btn in (self.btn_login, self.btn_scan, self.btn_both, self.btn_logs, self.btn_refresh):
            btn.configure(state=state)

    def refresh_everything(self) -> None:
        self.refresh_status()
        self.load_scan_results()

    def append_log(self, text: str) -> None:
        self.log_text.insert(tk.END, text)
        self.log_text.see(tk.END)

    def only_login(self) -> None:
        self._run_commands([
            [str(PY_BIN), str(MAIN_SCRIPT), "login", "--base-url", BASE_URL],
        ])

    def only_scan(self) -> None:
        self._run_commands([
            [str(PY_BIN), str(MAIN_SCRIPT), "run", "--base-url", BASE_URL, "--notify", "none", "--verbose"],
        ])

    def login_and_scan(self) -> None:
        self._run_commands([
            [str(PY_BIN), str(MAIN_SCRIPT), "login", "--base-url", BASE_URL],
            [str(PY_BIN), str(MAIN_SCRIPT), "run", "--base-url", BASE_URL, "--notify", "email", "--verbose"],
        ])

    def show_recent_logs(self) -> None:
        if not LOG_FILE.exists():
            self.append_log("日志不存在。\n")
            return
        lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        tail = "\n".join(lines[-120:])
        self.append_log("\n===== Recent monitor.log =====\n")
        self.append_log(tail + "\n")

    def _run_commands(self, command_list: list[list[str]]) -> None:
        if self.running:
            return
        if not PY_BIN.exists():
            self.append_log(f"未找到虚拟环境 Python: {PY_BIN}\n")
            return
        self.set_running(True)

        def worker() -> None:
            try:
                for cmd in command_list:
                    self.output_queue.put(("log", f"\n$ {' '.join(cmd)}\n"))
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(PROJECT_DIR),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1,
                    )
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        self.output_queue.put(("log", line))
                    code = proc.wait()
                    self.output_queue.put(("log", f"[exit code: {code}]\n"))
                    if code != 0:
                        break
            except Exception as exc:
                self.output_queue.put(("log", f"执行失败: {exc}\n"))
            finally:
                self.output_queue.put(("done", ""))

        threading.Thread(target=worker, daemon=True).start()

    def _drain_queue(self) -> None:
        while True:
            try:
                kind, payload = self.output_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.append_log(payload)
            elif kind == "done":
                self.set_running(False)
                self.refresh_everything()
        self.root.after(200, self._drain_queue)


def main() -> None:
    root = tk.Tk()
    style = ttk.Style(root)
    if "aqua" in style.theme_names():
        style.theme_use("aqua")
    app = GMSApp(root)
    app.append_log("GMS GUI ready.\n")
    root.mainloop()


if __name__ == "__main__":
    main()
