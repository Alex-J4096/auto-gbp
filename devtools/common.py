"""Versioned recording format and configuration shared by developer tools."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import queue
import threading

import cv2

SCHEMA = 1
ROOT = Path(__file__).resolve().parents[1]


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2,
                                    allow_nan=False) + '\n', encoding='utf-8')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def json_line(stream, value):
    stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n')


def settings_from(config=None, overrides=(), values=None):
    # Importing these functions does not open windows, start threads or send input.
    from auto_gbp.launcher import load_config, to_argv
    from auto_gbp.live_preview import build_parser, parse_args
    if values is None:
        path = Path(config) if config else ROOT / 'config.toml'
        if config and not path.is_file():
            raise ValueError(f'配置不存在: {path}')
        values = load_config(path)
    parser = build_parser()
    parser.set_defaults(**values)
    args = parser.parse_args(list(overrides))
    clean = {k: v for k, v in vars(args).items() if k not in ('list', 'test_key')}
    # A saved send_keys=true must never activate any input from this toolchain.
    clean.update(send_keys=False, timing_jitter=False, judgment_monitor=False)
    checked, _ = parse_args(to_argv(clean))
    return {k: v for k, v in vars(checked).items() if k not in ('list', 'test_key')}


def runtime(values):
    from auto_gbp.live_preview import runtime_settings
    return runtime_settings(argparse.Namespace(**values))


def recording(path):
    path = Path(path).resolve()
    metadata = load(path / 'session.json')
    if metadata.get('schema_version') != SCHEMA:
        raise ValueError('不支持的录制版本')
    return path, metadata


def frames(path):
    previous = -1.
    previous_index = -1
    with (path / 'frames.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            stamp, index = row['t_ms'], row['index']
            if (not isinstance(stamp, (int, float)) or not math.isfinite(stamp)
                    or stamp < 0 or stamp <= previous or index <= previous_index):
                raise ValueError('帧时间和编号必须严格递增，时间须非负且有限')
            image_path = (path / row['file']).resolve()
            if not image_path.is_relative_to(path):
                raise ValueError('帧路径超出录制目录')
            previous, previous_index = stamp, index
            yield row, image_path


class RecordingWriter:
    """Bounded asynchronous PNG writer. Missing frames retain gaps in time/index."""
    def __init__(self, directory, metadata, capacity=32):
        if capacity < 1:
            raise ValueError('写盘队列容量必须为正')
        self.path = Path(directory)
        self.path.mkdir(parents=True, exist_ok=False)
        (self.path / 'frames').mkdir()
        self.metadata = dict(metadata, schema_version=SCHEMA, complete=False)
        dump(self.path / 'session.json', self.metadata)
        self.queue = queue.Queue(capacity)
        self.saved = self.dropped = self.submitted = 0
        self.error = None
        self.closed = False
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def submit(self, image, timestamp_ms, segment=0):
        if self.closed:
            raise RuntimeError('录制已经关闭')
        if self.error:
            raise RuntimeError('录制写盘失败') from self.error
        index = self.submitted
        self.submitted += 1
        row = dict(index=index, t_ms=timestamp_ms, segment=segment,
                   shape=list(image.shape), file=f'frames/{index:08d}.png')
        try:
            # The next capture may overwrite the canvas while the writer encodes.
            self.queue.put_nowait((row, image.copy()))
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def _write(self):
        try:
            with (self.path / 'frames.jsonl').open('w', encoding='utf-8') as stream:
                while True:
                    item = self.queue.get()
                    if item is None:
                        return
                    row, image = item
                    ok, encoded = cv2.imencode('.png', image,
                                               [cv2.IMWRITE_PNG_COMPRESSION, 1])
                    if not ok:
                        raise RuntimeError('PNG 编码失败')
                    encoded.tofile(str(self.path / row['file']))
                    json_line(stream, row)
                    stream.flush()
                    self.saved += 1
        except Exception as exc:
            self.error = exc

    def close(self, complete=True):
        if self.closed:
            return
        self.closed = True
        while self.thread.is_alive():
            try:
                self.queue.put(None, timeout=.1)
                break
            except queue.Full:
                pass
        self.thread.join()
        self.metadata.update(complete=bool(complete and not self.error),
                             saved_frames=self.saved, dropped_frames=self.dropped,
                             submitted_frames=self.submitted,
                             writer_error=str(self.error) if self.error else None)
        dump(self.path / 'session.json', self.metadata)
        if self.error:
            raise RuntimeError('录制写盘失败，session.json 已保留错误信息') from self.error


def finite_positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('必须为有限正数')
    return number
