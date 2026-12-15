"""Bounded, non-blocking terminal logging for time-sensitive producers."""
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path


KEY_LOG_PREFIXES = (
    '[send-down]', '[send-up]', '[dry-run]', '[touch-sent]',
    '[hold-transfer]', '[skip-held]', '[tail-plan]',
    '[judgment]', '[judgment-monitor]', '[session]', '[touch-skip]', '[touch-error]',
    '[control]', '[delay]',
)


class AsyncLog:
    def __init__(self, sink=None, capacity=2048):
        stream = sys.stdout
        self.sink = sink or (lambda message: print(message, file=stream, flush=True))
        self.queue = queue.Queue(maxsize=capacity)
        self.stopping = threading.Event()
        self.dropped = 0
        self.origin = time.perf_counter()
        self.wall_origin = datetime.now().astimezone().isoformat(timespec='milliseconds')
        self.key_messages = []
        self.key_lock = threading.Lock()
        self.export_lock = threading.Lock()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def __call__(self, message, *, event_time=None, **_):
        # Stamp at the producer, never when the terminal worker drains the queue.
        stamp = time.perf_counter() if event_time is None else event_time
        message = f'{message} t_ms={(stamp - self.origin) * 1000:.3f}'
        try:
            self.queue.put_nowait(message)
        except queue.Full:
            self.dropped += 1

    def run(self):
        while not self.stopping.is_set() or not self.queue.empty():
            try:
                message = self.queue.get(timeout=.02)
            except queue.Empty:
                continue
            try:
                self.sink(message)
                if message.startswith(KEY_LOG_PREFIXES):
                    with self.key_lock:
                        self.key_messages.append(message)
            except Exception:
                self.dropped += 1

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=.5)

    def key_snapshot(self):
        with self.key_lock:
            return tuple(self.key_messages)

    def export_keys(self):
        """Freeze emitted key logs now; show the save dialog off the capture thread."""
        if not self.export_lock.acquire(blocking=False):
            return
        try:
            snapshot = self.key_snapshot()
            if not snapshot:
                self('[key-export] 暂无 key 日志；真实输入请开启 key-log。')
                self.export_lock.release()
                return
            threading.Thread(target=self._save_keys, args=(snapshot,), daemon=True).start()
        except Exception:
            self.export_lock.release()
            raise

    def _save_keys(self, snapshot):
        root = None
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes('-topmost', True)
            destination = filedialog.asksaveasfilename(
                parent=root, title='导出 key 日志', defaultextension='.log',
                initialfile=datetime.now().strftime('key-log-%Y%m%d-%H%M%S.log'),
                filetypes=[('日志文件', '*.log'), ('文本文件', '*.txt')])
            if destination:
                Path(destination).write_text('\n'.join(snapshot) + '\n', encoding='utf-8')
                self(f'[key-export] 已保存 {len(snapshot)} 条 key 日志：{destination}')
        except Exception as exc:
            self(f'[key-export] 导出失败：{exc}')
        finally:
            try:
                if root is not None:
                    root.destroy()
            finally:
                self.export_lock.release()
