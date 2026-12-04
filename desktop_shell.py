# -*- coding: utf-8 -*-
"""知衡原生桌面壳（WebView2 / pywebview）。

特性：
  - 复用 webapp 的 /chat，不重写聊天逻辑
  - 深色 / 暖色主题、紧凑缩放
  - 系统托盘：显示 / 隐藏 / 退出
  - 可选开机自启（HKCU Run，用户级，不写系统级）
  - WebView2/pywebview 不可用时回退 Edge --app 或默认浏览器

用法：
  python desktop_shell.py                 # 启动窗口
  python desktop_shell.py --theme warm --compact
  python desktop_shell.py --install-autostart
  python desktop_shell.py --remove-autostart
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import secrets
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
HOST = "127.0.0.1"
DEFAULT_PORT = 8753
APP_NAME = "ZhihengDesktop"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _health_payload(port):
    with urllib.request.urlopen("http://%s:%d/api/health" % (HOST, port), timeout=1.5) as r:
        if r.status != 200:
            raise RuntimeError("本机服务健康检查失败")
        return json.loads(r.read().decode("utf-8"))


def _healthy(port):
    try:
        _health_payload(port)
        return True
    except Exception:
        return False


def _fallback_state_path():
    user = os.environ.get("USERNAME") or os.environ.get("USER") or "default"
    suffix = hashlib.sha256(user.encode("utf-8")).hexdigest()[:12]
    return pathlib.Path(tempfile.gettempdir()) / ("zhiheng-desktop-fallback-%s.json" % suffix)


def _process_is_running(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name == "nt":
            # Windows 的 os.kill(pid, 0) 并非 POSIX 式探测，不能用它检查存活。
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                # ERROR_INVALID_PARAMETER 表示 PID 不存在；拒绝访问时保守视为存活。
                return ctypes.get_last_error() != 87
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return exit_code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        # 无法判断进程状态时按“仍可能存活”处理，避免误删所有权记录。
        return True
    except (TypeError, ValueError):
        return False


def _write_fallback_state(port, instance, control_token, pid):
    path = _fallback_state_path()
    payload = {"port": int(port), "instance": str(instance),
               "control_token": str(control_token), "pid": int(pid)}
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(str(temp), str(path))


def stop_fallback_server():
    """只停止能用实例标记与本地控制令牌双重验证的后备服务。"""
    path = _fallback_state_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        port = int(state["port"])
        instance = str(state["instance"])
        token = str(state["control_token"])
        pid = int(state["pid"])
        if not instance or not token or pid <= 0:
            raise ValueError("invalid fallback state")
    except FileNotFoundError:
        return False
    except (json.JSONDecodeError, ValueError, TypeError, KeyError):
        try:
            path.unlink()
        except OSError:
            pass
        return False
    except OSError:
        return False

    if not _process_is_running(pid):
        _clear_fallback_state(instance)
        return False
    try:
        health = _health_payload(port)
    except Exception:
        # 健康检查暂时不可用不能证明服务已退出，必须保留所有权记录。
        return False
    if health.get("desktop_instance") != instance:
        _clear_fallback_state(instance)
        return False

    request = urllib.request.Request(
        "http://%s:%d/api/desktop/shutdown" % (HOST, port),
        data=b"{}",
        headers={"Content-Type": "application/json", "X-Zhiheng-Control": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            if response.status != 200:
                return False
    except Exception:
        return False
    for _ in range(20):
        if not _process_is_running(pid):
            _clear_fallback_state(instance)
            return True
        try:
            health = _health_payload(port)
        except Exception:
            # 关闭过程中的短暂探测失败不是退出证明。
            time.sleep(0.25)
            continue
        if health.get("desktop_instance") != instance:
            _clear_fallback_state(instance)
            return True
        time.sleep(0.25)
    return False


def _clear_fallback_state(instance=None):
    path = _fallback_state_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if instance is not None and state.get("instance") != instance:
            return
        path.unlink()
    except (OSError, ValueError, TypeError):
        pass


def _edge_path():
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if not base:
            continue
        p = pathlib.Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.is_file():
            return str(p)
    return ""


def _open_external(port):
    url = "http://%s:%d/chat" % (HOST, port)
    edge = _edge_path()
    if edge:
        os.spawnl(os.P_NOWAIT, edge, edge, "--app=" + url)
        return
    webbrowser.open(url)


def _autostart_command():
    pyw = pathlib.Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.is_file() else pathlib.Path(sys.executable)
    return '"%s" "%s" --autostart' % (exe, pathlib.Path(__file__).resolve())


def install_autostart():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, _autostart_command())
    return _autostart_command()


def remove_autostart():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, APP_NAME)
    except FileNotFoundError:
        pass
    return True


def _tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(38, 70, 83, 255))
    d.text((22, 18), "知", fill=(235, 242, 245, 255))
    return img


class Shell:
    def __init__(self, port, theme="dark", compact=False, tray=True, attach=False):
        self.port = int(port)
        self.theme = theme if theme in ("dark", "warm") else "dark"
        self.compact = bool(compact)
        self.use_tray = bool(tray)
        self.window = None
        self.icon = None
        self.server_process = None
        self._stopped = False
        self.attach = bool(attach)
        self.nonce = ""
        self._fallback_instance = ""
        self._fallback_control_token = ""

    def _reuse_fallback_server(self):
        path = _fallback_state_path()
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            port = int(state["port"])
            instance = str(state["instance"])
            control_token = str(state["control_token"])
            pid = int(state["pid"])
            if not instance or not control_token or pid <= 0:
                raise ValueError("missing fallback identity")
        except FileNotFoundError:
            return False
        except (json.JSONDecodeError, ValueError, TypeError, KeyError):
            try:
                path.unlink()
            except OSError:
                pass
            return False
        except OSError:
            # 状态文件暂时不可读时不清理，也不启动第二个服务覆盖记录。
            return None

        if not _process_is_running(pid):
            _clear_fallback_state(instance)
            return False
        try:
            health = _health_payload(port)
        except Exception:
            # 暂时健康检查失败不能证明身份不匹配或进程退出。
            return None
        if health.get("desktop_instance") != instance:
            _clear_fallback_state(instance)
            return False

        self.port = port
        self._fallback_instance = instance
        self._fallback_control_token = control_token
        # 复用只依据本程序实例标记；不生成新 nonce，也不改变服务端原有确认策略。
        return True

    def ensure_server(self, fallback=False):
        if _healthy(self.port):
            if self.attach:
                return False
            # 默认不复用已经有服务的端口：那条路径没有壳持有的 nonce/原生确认。
            for p in range(self.port + 1, self.port + 10):
                if not _healthy(p):
                    self.port = p
                    break
            else:
                raise RuntimeError("附近没有可用端口，无法启用带外确认")
        # nonce 只由本机桌面壳生成；浏览器降级复用时保留服务端原有 nonce。
        self.nonce = secrets.token_urlsafe(32)
        os.environ["PAI_UI_NONCE"] = self.nonce
        os.environ["PAI_NATIVE_CONFIRM"] = "1"
        os.environ["PAI_REQUIRE_NATIVE_CONFIRM"] = "1"
        # 所有由桌面壳启动的服务都带独立身份与关闭令牌；只有浏览器
        # 降级模式才把所有权记录持久化，以便桌面壳退出后复用。
        self._fallback_instance = secrets.token_urlsafe(24)
        self._fallback_control_token = secrets.token_urlsafe(32)
        os.environ["PAI_DESKTOP_INSTANCE"] = self._fallback_instance
        os.environ["PAI_DESKTOP_CONTROL_TOKEN"] = self._fallback_control_token

        # 通过 webapp.py 的正式入口启动子进程，而不是直接调用 webapp.start()。
        # 这样桌面壳与 start.bat 共享同一套模型、网络策略、已保存 Provider、
        # 长任务和后台服务装配流程。子进程独立于桌面壳，浏览器降级时也能常驻。
        command = [
            sys.executable, str(ROOT / "webapp.py"),
            "--port", str(self.port), "--no-browser",
        ]
        creationflags = 0
        if os.name == "nt":
            creationflags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        self.server_process = subprocess.Popen(
            command, cwd=str(ROOT), env=os.environ.copy(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
            creationflags=creationflags,
        )
        for _ in range(60):
            if _healthy(self.port):
                if fallback:
                    _write_fallback_state(self.port, self._fallback_instance,
                                          self._fallback_control_token,
                                          self.server_process.pid)
                return True
            code = self.server_process.poll()
            if code is not None:
                self._stop_server()
                raise RuntimeError("本机服务启动失败（webapp.py 退出码 %s）" % code)
            time.sleep(0.25)
        self._stop_server()
        raise RuntimeError("本机服务没有在端口 %d 起来" % self.port)

    def _stop_server(self):
        process = self.server_process
        self.server_process = None
        if process is None:
            return

        # 优先走 webapp 的授权关闭接口，让服务线程执行 finally 清理数据库、
        # 任务库和 HTTP 资源。TerminateProcess 只作为超时/异常时的最后兜底。
        if process.poll() is None and self._fallback_control_token:
            request = urllib.request.Request(
                "http://%s:%d/api/desktop/shutdown" % (HOST, self.port),
                data=b"{}",
                headers={"Content-Type": "application/json",
                         "X-Zhiheng-Control": self._fallback_control_token},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=3) as response:
                    if response.status == 200:
                        process.wait(timeout=5)
            except Exception:
                pass

        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception:
                    pass

        # 只有确认子进程退出后才删除其所有权记录；无法确认时保留记录。
        if process.poll() is not None:
            if self._fallback_instance:
                _clear_fallback_state(self._fallback_instance)
            self._fallback_instance = ""
            self._fallback_control_token = ""

    def _apply_theme(self):
        if not self.window:
            return
        js = (
            "try{window.__DSH_NONCE__=%r;localStorage.setItem('luwu_theme',%r);"
            "document.documentElement.dataset.theme=%r;"
            "document.body.style.zoom=%r;}catch(e){}"
            % (self.nonce, self.theme, self.theme, "0.9" if self.compact else "1")
        )
        try:
            self.window.evaluate_js(js)
        except Exception:
            pass

    def start_tray(self):
        if not self.use_tray:
            return
        try:
            import pystray

            def show(icon, item):
                self.window.show()

            def hide(icon, item):
                self.window.hide()

            def quit_(icon, item):
                self._stopped = True
                try:
                    self.window.destroy()
                except Exception:
                    pass
                icon.stop()

            self.icon = pystray.Icon(
                "zhiheng", _tray_image(), "知衡",
                menu=pystray.Menu(
                    pystray.MenuItem("显示", show, default=True),
                    pystray.MenuItem("隐藏", hide),
                    pystray.MenuItem("退出", quit_),
                ))
            self.icon.run_detached()
        except Exception:
            self.icon = None

    def run(self):
        try:
            import webview
        except Exception:
            reuse = self._reuse_fallback_server()
            if reuse is None:
                # 保留现有所有权记录；探测恢复前不启动新服务覆盖它。
                return 1
            if not reuse:
                self.ensure_server(fallback=True)
            _open_external(self.port)
            return 0
        self.ensure_server()
        try:
            self.window = webview.create_window(
                "知衡", "http://%s:%d/chat" % (HOST, self.port),
                width=1280, height=860, min_size=(960, 640),
                background_color="#0b1118" if self.theme == "dark" else "#f3eee4",
                confirm_close=True,
            )
            try:
                self.window.events.loaded += self._apply_theme
            except Exception:
                pass
            self.start_tray()
            webview.start(debug=False)
        finally:
            if self.icon is not None:
                try:
                    self.icon.stop()
                except Exception:
                    pass
            self._stop_server()
        return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="知衡原生桌面壳（WebView2/pywebview）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--theme", choices=["dark", "warm"], default="dark")
    ap.add_argument("--compact", action="store_true", help="页面缩到 90%%")
    ap.add_argument("--no-tray", action="store_true")
    ap.add_argument("--attach", action="store_true", help="复用已有 8753（不启用壳 nonce/原生确认）")
    ap.add_argument("--autostart", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--stop-fallback", action="store_true",
                    help="停止本程序启动的浏览器后备服务")
    ap.add_argument("--install-autostart", action="store_true")
    ap.add_argument("--remove-autostart", action="store_true")
    ns = ap.parse_args(argv)
    if ns.stop_fallback:
        stopped = stop_fallback_server()
        print("浏览器后备服务已停止" if stopped else "没有可验证的后备服务可停止")
        return 0 if stopped else 1
    if ns.install_autostart:
        print("已安装开机自启：", install_autostart())
        return 0
    if ns.remove_autostart:
        remove_autostart()
        print("已移除开机自启")
        return 0
    return Shell(ns.port, ns.theme, ns.compact, not ns.no_tray, attach=ns.attach).run()


if __name__ == "__main__":
    raise SystemExit(main())
