"""Run the resident Maix-Speech keyword detector in a separate process.

The parent owns authorization, the wake gate and every other camera/audio
consumer. This process owns only the microphone and keyword decoder. It exits
when its stdin closes, so the parent cannot leave an orphan microphone owner
behind after a crash.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time


PREFIX = "SPIDERMAN-KWS1 "
_CODE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _safe_code(value):
    if not isinstance(value, str):
        return "worker_failed"
    code = value.strip().lower()
    if not code or len(code) > 40 or any(char not in _CODE_CHARS for char in code):
        return "worker_failed"
    return code


def _ok(result):
    return getattr(result, "value", result) in (None, 0)


def _emit(stream, kind, value=None):
    if kind == "score":
        if type(value) not in (int, float) or not math.isfinite(value):
            return
        line = f"{PREFIX}SCORE {float(value):.8f}\n"
    elif kind in ("ready", "released"):
        line = f"{PREFIX}{kind.upper()}\n"
    else:
        line = f"{PREFIX}FAILED {_safe_code(value)}\n"
    try:
        stream.write(line.encode("ascii"))
        stream.flush()
    except (AttributeError, OSError, ValueError):
        pass


def _die_with_parent():
    """Ask Linux to terminate this worker if its owning app disappears."""
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
            return
        if os.getppid() == 1:
            raise SystemExit(0)
    except (AttributeError, OSError):
        pass


def _move_fd_above_stdio(fd):
    """Keep the event pipe away from stdin/stdout/stderr before Popen."""
    if fd > 2:
        return fd
    try:
        import fcntl
        moved = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    except (AttributeError, ImportError, OSError):
        return fd
    os.close(fd)
    return moved


def serve(
    nn_module,
    config,
    command_stream,
    event_stream,
    *,
    stop_event=None,
    command_thread=True,
):
    """Serve one keyword-listener lifecycle using an injected MaixPy module."""
    stop = stop_event or threading.Event()
    speech = None
    decoder = None

    def commands():
        while not stop.is_set():
            try:
                line = command_stream.readline(80)
            except (OSError, ValueError):
                stop.set()
                return
            if not line:
                stop.set()
                return
            text = line.decode("ascii", "ignore") if isinstance(line, bytes) else line
            if text.strip().lower() == "stop":
                stop.set()
                return

    reader = None
    if command_thread:
        reader = threading.Thread(
            target=commands,
            name="edge-kws-command",
            daemon=True,
        )
        reader.start()

    result = 0
    try:
        Speech = getattr(nn_module, "Speech", None)
        device = getattr(
            getattr(nn_module, "SpeechDevice", None),
            "DEVICE_MIC",
            None,
        )
        decoder = getattr(
            getattr(nn_module, "SpeechDecoder", None),
            "DECODER_KWS",
            None,
        )
        if Speech is None or device is None or decoder is None:
            _emit(event_stream, "failed", "speech_api_unavailable")
            result = 2
        elif not stop.is_set():
            speech = Speech(config.kws_model)
            if not _ok(speech.init(device)):
                _emit(event_stream, "failed", "mic_init_failed")
                result = 2
            elif not stop.is_set():
                def score(data, length=None):
                    if stop.is_set() or not data:
                        return
                    _emit(event_stream, "score", data[0])

                if not _ok(
                    speech.kws(
                        (config.keyword,),
                        (config.decoder_gate,),
                        score,
                        True,
                    )
                ):
                    _emit(event_stream, "failed", "kws_config_failed")
                    result = 2
                elif not stop.is_set():
                    _emit(event_stream, "ready")
                    while not stop.is_set():
                        frames = speech.run(1)
                        if type(frames) is not int or frames < 1:
                            _emit(event_stream, "failed", "speech_run_failed")
                            result = 2
                            break
                        # Let commands and parent-death detection run between
                        # native frames.
                        stop.wait(0.005)
    except (AttributeError, TypeError):
        _emit(event_stream, "failed", "speech_api_unavailable")
        result = 2
    except Exception:
        _emit(event_stream, "failed", "speech_run_failed")
        result = 2
    finally:
        if speech is not None:
            released = True
            try:
                if not _ok(speech.dec_deinit(decoder)):
                    released = False
            except Exception:
                released = False
            try:
                deinit = getattr(speech, "deinit", None)
                if callable(deinit) and not _ok(deinit()):
                    released = False
            except Exception:
                released = False
            _emit(
                event_stream,
                "released" if released else "failed",
                None if released else "microphone_release_failed",
            )
            if not released:
                result = 3
    return result


def _arguments():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--model", required=True)
    parser.add_argument("--keyword", required=True)
    parser.add_argument("--decoder-gate", required=True, type=float)
    parser.add_argument("--event-fd", type=int)
    return parser.parse_args()


def main(nn_module=None, *, argv=None, command_stream=None, event_stream=None):
    _die_with_parent()
    args = _arguments() if argv is None else _arguments_from(argv)
    if event_stream is None and args.event_fd is not None:
        event_stream = os.fdopen(args.event_fd, "wb", buffering=0)
        try:
            null_fd = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null_fd, 1)
            os.dup2(null_fd, 2)
            if null_fd > 2:
                os.close(null_fd)
        except OSError:
            pass
    if not Path(args.model).is_file():
        _emit(event_stream or sys.stdout.buffer, "failed", "model_missing")
        return 2
    if nn_module is None:
        from maix import nn as nn_module
    config = type(
        "WorkerConfig",
        (),
        {
            "kws_model": args.model,
            "keyword": args.keyword,
            "decoder_gate": args.decoder_gate,
        },
    )()
    return serve(
        nn_module,
        config,
        command_stream or sys.stdin.buffer,
        event_stream or sys.stdout.buffer,
        stop_event=threading.Event(),
    )


def _arguments_from(argv):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--model", required=True)
    parser.add_argument("--keyword", required=True)
    parser.add_argument("--decoder-gate", required=True, type=float)
    parser.add_argument("--event-fd", type=int)
    return parser.parse_args(argv)


class KwsProcess:
    """Parent-side lifecycle wrapper for :mod:`kws_worker`."""

    def __init__(
        self,
        config,
        *,
        command=None,
        env=None,
        separate_event_fd=None,
    ):
        self.config = config
        self.separate_event_fd = (
            os.name == "posix"
            if separate_event_fd is None
            else bool(separate_event_fd)
        )
        self.command = list(command) if command is not None else [
            sys.executable,
            "-B",
            str(Path(__file__).with_name("kws_worker.py")),
            "--model",
            config.kws_model,
            "--keyword",
            config.keyword,
            "--decoder-gate",
            str(config.decoder_gate),
        ]
        self.env = env
        self.process = None
        self._event_stream = None
        self.last_release_error = ""
        self._messages = queue.SimpleQueue()
        self._reader = None

    def start(self):
        if self.process is not None:
            return self.process.poll() is None
        env = self.env
        if env is None:
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.upper().startswith(
                    ("FEISHU_", "MAP_", "MODELBEST_", "SPIDERMAN_")
                )
            }
            env["PYTHONUNBUFFERED"] = "1"
        read_fd = write_fd = None
        command = list(self.command)
        pass_fds = ()
        stdout = subprocess.PIPE
        if self.separate_event_fd:
            try:
                read_fd, write_fd = os.pipe()
            except OSError:
                self.separate_event_fd = False
            else:
                read_fd = _move_fd_above_stdio(read_fd)
                write_fd = _move_fd_above_stdio(write_fd)
                command += ["--event-fd", str(write_fd)]
                pass_fds = (write_fd,)
                stdout = subprocess.DEVNULL
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                cwd=str(Path(__file__).resolve().parent),
                env=env,
                bufsize=0,
                pass_fds=pass_fds,
            )
        except (OSError, ValueError):
            for fd in (read_fd, write_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self.process = None
            return False
        if write_fd is not None:
            os.close(write_fd)
        if read_fd is not None:
            self._event_stream = os.fdopen(read_fd, "rb", buffering=0)
        else:
            self._event_stream = self.process.stdout
        self._reader = threading.Thread(
            target=self._read,
            args=(self._event_stream,),
            name="edge-kws-output",
            daemon=True,
        )
        self._reader.start()
        return True

    def _read(self, stream):
        if stream is None:
            self._messages.put(("eof", None))
            return
        try:
            while True:
                raw = stream.readline(512)
                if not raw:
                    break
                if not raw.startswith(PREFIX.encode("ascii")):
                    continue
                text = raw[len(PREFIX):].decode("ascii", "ignore").strip()
                parts = text.split()
                if parts == ["READY"]:
                    self._messages.put(("ready", None))
                elif parts == ["RELEASED"]:
                    self._messages.put(("released", None))
                elif len(parts) == 2 and parts[0] == "SCORE":
                    try:
                        value = float(parts[1])
                    except ValueError:
                        continue
                    if math.isfinite(value):
                        self._messages.put(("score", value))
                elif len(parts) == 2 and parts[0] == "FAILED":
                    self._messages.put(("failed", _safe_code(parts[1])))
                else:
                    self._messages.put(("failed", "kws_protocol_error"))
        except (OSError, ValueError):
            pass
        self._messages.put(("eof", None))

    def receive(self, timeout):
        try:
            return self._messages.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self, timeout=None):
        process = self.process
        if process is None:
            return True
        self.last_release_error = ""
        timeout = 3.0 if timeout is None else timeout
        try:
            if process.stdin is not None:
                process.stdin.write(b"stop\n")
                process.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    return False
        streams = [process.stdin, self._event_stream]
        if self._event_stream is not process.stdout:
            streams.append(process.stdout)
        for stream in streams:
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        if self._reader is not None:
            self._reader.join(timeout=1.0)
            if self._reader.is_alive():
                return False
        # Native deinit failure is diagnostic. Once the child is terminated
        # and reaped, the operating system has closed every microphone and
        # decoder handle it owned, so process exit is the release evidence.
        if process.returncode == 3:
            self.last_release_error = "microphone_release_failed"
        self.process = None
        self._event_stream = None
        self._reader = None
        return process.poll() is not None


if __name__ == "__main__":
    raise SystemExit(main())
