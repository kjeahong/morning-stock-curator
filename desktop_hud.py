# -*- coding: utf-8 -*-
"""
클라우드 및 로컬 겸용 HUD 모듈 (desktop_hud.py)
- 클라우드(Render/Linux) 환경에서는 GUI 에러 없이 안전하게 통과합니다.
- 로컬 Windows PC 실행 시에는 HTS 화면 위(상단중앙/정중앙/우측하단)에 최상단 속보 HUD 창을 띄웁니다.
"""
import os
import sys
import time
import webbrowser
import subprocess


def show_desktop_hud(title, source="속보", link=None, position="top-center", duration_sec=7):
    if sys.platform != 'win32' or os.environ.get('RENDER'):
        return
    try:
        script_path = os.path.abspath(__file__)
        args = [sys.executable, script_path, str(title), str(source), str(link or ''), str(position), str(duration_sec)]
        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        subprocess.Popen(args, creationflags=creationflags)
    except Exception:
        pass


def run_hud_window(title, source="속보", link=None, position="top-center", duration_sec=7):
    if sys.platform != 'win32' or os.environ.get('RENDER'):
        return
    try:
        import tkinter as tk
    except Exception:
        return

    try:
        root = tk.Tk()
        root.title("MorningStockCurator_Alert")
        root.overrideredirect(True)
        root.attributes('-topmost', True)

        w, h = 740, 108
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()

        if position == 'center':
            x = (sw - w) // 2
            y = (sh - h) // 2
        elif position == 'bottom-right':
            x = sw - w - 30
            y = sh - h - 60
        else:
            x = (sw - w) // 2
            y = 45

        root.geometry(f"{w}x{h}+{x}+{y}")
        root.configure(bg="#f59e0b")

        border_frame = tk.Frame(root, bg="#f59e0b", padx=2, pady=2)
        border_frame.pack(fill="both", expand=True)

        main_box = tk.Frame(border_frame, bg="#0f172a", padx=16, pady=10)
        main_box.pack(fill="both", expand=True)

        header = tk.Frame(main_box, bg="#0f172a")
        header.pack(fill="x")

        badge = tk.Label(header, text=" ⚡ 실시간 속보 ", bg="#dc2626", fg="#ffffff", font=("맑은 고딕", 10, "bold"), padx=4, pady=1)
        badge.pack(side="left", padx=(0, 8))

        src_tag = f"[{source}]" if source else "[증시속보]"
        src_lbl = tk.Label(header, text=src_tag, bg="#1e293b", fg="#fbbf24", font=("맑은 고딕", 10, "bold"), padx=6, pady=1)
        src_lbl.pack(side="left", padx=(0, 8))

        time_lbl = tk.Label(header, text=time.strftime("%H:%M:%S"), bg="#0f172a", fg="#94a3b8", font=("Consolas", 10))
        time_lbl.pack(side="left")

        guide_lbl = tk.Label(header, text="(클릭 시 기사 원문 열림)", bg="#0f172a", fg="#64748b", font=("맑은 고딕", 9))
        guide_lbl.pack(side="left", padx=(10, 0))

        def do_close(e=None):
            try:
                root.destroy()
            except Exception:
                pass

        btn_close = tk.Label(header, text=" ✕ 닫기 ", bg="#1e293b", fg="#cbd5e1", font=("맑은 고딕", 9, "bold"), cursor="hand2", padx=6, pady=1)
        btn_close.pack(side="right")
        btn_close.bind("<Button-1>", do_close)

        clean_title = (title or "실시간 증시 속보가 도착했습니다.").replace('\n', ' ').strip()
        display_title = clean_title if len(clean_title) <= 46 else clean_title[:44] + "..."

        title_lbl = tk.Label(
            main_box,
            text=display_title,
            bg="#0f172a",
            fg="#ffffff",
            font=("맑은 고딕", 14, "bold"),
            anchor="w",
            cursor="hand2"
        )
        title_lbl.pack(fill="x", pady=(6, 0))

        def on_click(e=None):
            if link and str(link).startswith('http'):
                webbrowser.open(link)
            else:
                webbrowser.open('http://localhost:5000')
            do_close()

        for w_item in (main_box, title_lbl, border_frame):
            w_item.bind("<Button-1>", on_click)

        close_timer = [root.after(int(float(duration_sec) * 1000), do_close)]

        def on_enter(e):
            if close_timer[0]:
                try:
                    root.after_cancel(close_timer[0])
                except Exception:
                    pass
                close_timer[0] = None

        def on_leave(e):
            if not close_timer[0]:
                close_timer[0] = root.after(3500, do_close)

        for w_item in (root, border_frame, main_box, title_lbl, header, badge, src_lbl, time_lbl, guide_lbl):
            w_item.bind("<Enter>", on_enter)
            w_item.bind("<Leave>", on_leave)

        root.mainloop()
    except Exception:
        pass


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        t_arg = sys.argv[1]
        s_arg = sys.argv[2] if len(sys.argv) > 2 else "속보"
        l_arg = sys.argv[3] if len(sys.argv) > 3 else ""
        p_arg = sys.argv[4] if len(sys.argv) > 4 else "top-center"
        d_arg = float(sys.argv[5]) if len(sys.argv) > 5 else 7.0
        run_hud_window(t_arg, s_arg, l_arg, p_arg, d_arg)
