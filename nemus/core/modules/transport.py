"""Транспорт модуля: единый контракт «ядро → воркер».

``in_process`` — вызов обработчика в текущем процессе (тесты и лёгкие
адаптеры). ``StdioJsonRpcTransport`` — отдельный процесс, общение построчным
JSON-RPC 2.0 через stdin/stdout. На Windows процесс запускается в Job Object
с ``KILL_ON_JOB_CLOSE``, чтобы не оставался сиротой при падении приложения.
"""

from __future__ import annotations

import abc
import json
import os
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from nemus.core.tools.base import ToolResult
from nemus.utils.logger import logger

#: (имя события, данные) — вызывается из потока-читателя stdout
EventSink = Callable[[str, dict[str, Any]], None]
#: строка лога воркера
LogSink = Callable[[str], None]
#: запрос от воркера к ядру (например, агентский процесс просит инструмент)
RequestHandler = Callable[[str, dict[str, Any]], Any]

#: что можно передать дочернему процессу из окружения ядра.
#: Всё остальное (API-ключи, токены, NEMUS_*, SSH/Git-креды) не наследуется:
#: модуль получает только явный ``runtime.env`` из манифеста.
SAFE_ENV_KEYS = frozenset(
    {
        # Windows: без этих переменных не стартуют python/node и сеть
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "PROGRAMW6432",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "OS",
        # POSIX/локаль
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "TZ",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        # TLS: сертификаты, но не прокси с логином/паролем
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "NODE_PATH",
        "NODE_OPTIONS",
        # Python-воркеру нужен только режим ввода-вывода
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONUNBUFFERED",
    }
)


def build_worker_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Окружение воркера: безопасный allowlist + явные значения модуля.

    Намеренно не наследуем ``HTTP_PROXY``/``HTTPS_PROXY``: в URL прокси
    часто лежат логин и пароль. Если модулю нужен прокси, он указывает его
    сам в ``runtime.env``.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in SAFE_ENV_KEYS
    }
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()})
    return env


class Transport(abc.ABC):
    """Способ выполнить инструмент в среде модуля."""

    def start(self) -> None:  # noqa: B027 — no-op по умолчанию, не абстрактный
        """Подготавливает соединение (для in-process — no-op)."""

    def stop(self) -> None:  # noqa: B027 — no-op по умолчанию, не абстрактный
        """Закрывает соединение; не должен бросать исключения наружу."""

    def healthy(self) -> bool:
        return True

    @abc.abstractmethod
    def invoke(
        self, tool: str, args: dict[str, Any], timeout: float
    ) -> ToolResult:
        """Выполняет инструмент и возвращает результат для модели."""


def as_tool_result(value: Any) -> ToolResult:
    """Приводит ответ воркера к ``ToolResult`` без доверия его типу."""
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, dict):
        content = value.get("content", "")
        ok = bool(value.get("ok", True))
        data = value.get("data")
        images = value.get("images") or []
        if not isinstance(content, str):
            content = str(content)
        if not isinstance(images, list):
            images = []
        return ToolResult(ok, content, data, [str(item) for item in images])
    if isinstance(value, str):
        return ToolResult.success(value)
    return ToolResult.failure(
        f"Модуль вернул неожиданный ответ: {type(value).__name__}"
    )


class InProcessTransport(Transport):
    """Вызов обработчика в текущем процессе (тесты и лёгкие адаптеры)."""

    def __init__(self, handler: Callable[[str, dict[str, Any]], Any]) -> None:
        self._handler = handler
        self._started = False

    def start(self) -> None:
        self._started = True

    def stop(self) -> None:
        self._started = False

    def healthy(self) -> bool:
        return self._started

    def invoke(
        self, tool: str, args: dict[str, Any], timeout: float
    ) -> ToolResult:
        # Таймаут здесь не прерывает синхронный вызов: in-process не может
        # безопасно убить чужой поток. Процессный транспорт соблюдает его.
        return as_tool_result(self._handler(tool, args))


class ModuleRpcError(RuntimeError):
    """Воркер ответил JSON-RPC-ошибкой."""

    def __init__(self, message: str, code: Any = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Any = None


class _WindowsJob:
    """Job Object с KILL_ON_JOB_CLOSE: процесс не переживёт приложение."""

    def __init__(self) -> None:
        self._handle: Any = None
        self._ctypes: Any = None
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class _Basic(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _IoCounters(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _Extended(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _Basic),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle, 9, ctypes.byref(info), ctypes.sizeof(info)
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._handle = handle
            self._ctypes = ctypes
        except Exception:  # noqa: BLE001
            logger.debug("Модуль: Job Object недоступен", exc_info=True)

    def assign(self, proc: subprocess.Popen) -> None:
        if self._handle is None:
            return
        try:
            ctypes = self._ctypes
            handle = ctypes.c_void_p(int(proc._handle))  # type: ignore[attr-defined]
            kernel32 = ctypes.windll.kernel32
            if not kernel32.AssignProcessToJobObject(self._handle, handle):
                logger.debug("Модуль: не удалось назначить Job Object процессу")
        except Exception:  # noqa: BLE001
            logger.debug("Модуль: ошибка назначения Job Object", exc_info=True)

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._ctypes.windll.kernel32.CloseHandle(self._handle)
        except Exception:  # noqa: BLE001
            pass
        self._handle = None


class StdioJsonRpcTransport(Transport):
    """Процессный транспорт: построчный JSON-RPC 2.0 через stdin/stdout."""

    def __init__(
        self,
        *,
        module_id: str,
        command: list[str],
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        request_timeout: float = 30.0,
        startup_timeout: float = 20.0,
        shutdown_timeout: float = 10.0,
        max_frame_bytes: int = 1_000_000,
        initialize: dict[str, Any] | None = None,
        on_event: EventSink | None = None,
        on_log: LogSink | None = None,
        on_exit: Callable[[], None] | None = None,
        on_request: RequestHandler | None = None,
    ) -> None:
        self.module_id = module_id
        self.command = [str(item) for item in command]
        self.cwd = str(cwd) if cwd else None
        self.env = dict(env or {})
        self.request_timeout = request_timeout
        self.startup_timeout = startup_timeout
        self.shutdown_timeout = shutdown_timeout
        self.max_frame_bytes = max(1024, int(max_frame_bytes))
        self.initialize = dict(initialize or {})
        self.on_event = on_event
        self.on_log = on_log
        self.on_exit = on_exit
        self.on_request = on_request

        self._proc: subprocess.Popen | None = None
        self._job = _WindowsJob()
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._lifecycle = threading.RLock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 1
        self._exited = threading.Event()
        self._threads: list[threading.Thread] = []
        self._stderr_tail: deque[str] = deque(maxlen=20)

    # ------------------------------------------------------------- lifecycle
    @property
    def pid(self) -> int | None:
        proc = self._proc
        return proc.pid if proc is not None else None

    def healthy(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def start(self) -> None:
        with self._lifecycle:
            if self._proc is not None:
                return
            self._exited.clear()
            self._stderr_tail.clear()
            full_env = build_worker_env(self.env)
            creationflags = (
                subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
                if sys.platform == "win32"
                else 0
            )
            try:
                self._proc = subprocess.Popen(
                    self.command,
                    cwd=self.cwd,
                    env=full_env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creationflags,
                )
            except OSError as exc:
                where = f" в {self.cwd}" if self.cwd else ""
                raise RuntimeError(
                    f"не удалось запустить {' '.join(self.command)}{where}: {exc}"
                ) from exc
            self._job.assign(self._proc)
            self._threads = [
                threading.Thread(
                    target=self._read_stdout,
                    name=f"module-{self.module_id}-out",
                    daemon=True,
                ),
                threading.Thread(
                    target=self._read_stderr,
                    name=f"module-{self.module_id}-err",
                    daemon=True,
                ),
            ]
            for thread in self._threads:
                thread.start()

        try:
            self._request(
                "initialize", self.initialize, timeout=self.startup_timeout
            )
        except Exception as exc:  # noqa: BLE001
            tail = "\n".join(self._stderr_tail)
            self.stop()
            detail = f": {tail}" if tail else ""
            raise RuntimeError(f"initialize не удался: {exc}{detail}") from exc

    def stop(self) -> None:
        with self._lifecycle:
            proc = self._proc
            if proc is None:
                return
            if proc.poll() is None:
                try:
                    self._request(
                        "shutdown", {}, timeout=min(2.0, self.shutdown_timeout)
                    )
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=self.shutdown_timeout)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            pass
            self._job.close()
            self._proc = None
            self._exited.set()
            self._fail_pending("транспорт остановлен")
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=1.0)
        self._threads = []

    # ---------------------------------------------------------------- invoke
    def invoke(
        self, tool: str, args: dict[str, Any], timeout: float
    ) -> ToolResult:
        try:
            result = self._request(
                "invoke",
                {"tool": tool, "args": args},
                timeout=timeout or self.request_timeout,
            )
        except TimeoutError as exc:
            return ToolResult.failure(f"{tool}: {exc}")
        except ModuleRpcError as exc:
            return ToolResult.failure(f"{tool}: {exc}")
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(f"{tool}: {exc}")
        return as_tool_result(result)

    def ping(self, timeout: float = 3.0) -> bool:
        try:
            self._request("ping", {}, timeout=timeout)
            return True
        except Exception:  # noqa: BLE001
            return False

    def notify(self, method: str, params: dict[str, Any]) -> None:
        """Уведомление воркеру без ожидания ответа (событие среды)."""
        self._write(
            {"jsonrpc": "2.0", "method": method, "params": params}
        )

    # ------------------------------------------------------------------ rpc
    def _request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        timeout = max(0.05, float(timeout))
        if not self.healthy():
            raise RuntimeError("процесс модуля не запущен")
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            pending = _Pending()
            self._pending[request_id] = pending
        try:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        except Exception:
            with self._lock:
                self._pending.pop(request_id, None)
            raise
        if not pending.event.wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise TimeoutError(f"таймаут {timeout:g} с на {method}")
        if pending.error is not None:
            error = pending.error
            if isinstance(error, dict):
                raise ModuleRpcError(
                    str(error.get("message") or error), error.get("code")
                )
            raise ModuleRpcError(str(error))
        return pending.result

    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("stdin модуля закрыт")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    # --------------------------------------------------------------- readers
    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                self._handle_line(line)
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: чтение stdout прервано", exc_info=True
            )
        finally:
            self._exited.set()
            self._fail_pending("процесс модуля завершился")
            if self.on_exit is not None:
                try:
                    self.on_exit()
                except Exception:  # noqa: BLE001
                    logger.exception(
                        f"Модуль {self.module_id}: ошибка on_exit"
                    )

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = proc.stderr.readline()
                if not line:
                    break
                text = line.strip()
                if text:
                    self._stderr_tail.append(text[:2000])
                    logger.debug(f"Модуль {self.module_id}: {text}")
                    if self.on_log is not None:
                        try:
                            self.on_log(text)
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: чтение stderr прервано", exc_info=True
            )

    def _handle_line(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        if len(text) > self.max_frame_bytes:
            logger.warning(
                f"Модуль {self.module_id}: кадр {len(text)} байт превышает "
                f"лимит {self.max_frame_bytes} — пропуск"
            )
            return
        try:
            message = json.loads(text)
        except ValueError:
            logger.warning(
                f"Модуль {self.module_id}: не JSON в stdout: {text[:200]}"
            )
            return
        if not isinstance(message, dict):
            return
        if "id" in message and ("result" in message or "error" in message):
            self._resolve(message)
            return
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if method is not None and "id" in message:
            # воркер сам вызывает ядро: выполняем в отдельном потоке, чтобы
            # долгий инструмент не останавливал чтение stdout
            self._spawn_request(message.get("id"), str(method), params)
            return
        if method == "event":
            name = str(params.get("name") or "")
            data = params.get("data")
            if name and self.on_event is not None:
                try:
                    self.on_event(name, data if isinstance(data, dict) else {})
                except Exception:  # noqa: BLE001
                    logger.exception(
                        f"Модуль {self.module_id}: обработчик события упал"
                    )
        elif method == "log":
            text_value = params.get("text") or params.get("line") or ""
            if self.on_log is not None and text_value:
                try:
                    self.on_log(str(text_value))
                except Exception:  # noqa: BLE001
                    pass
        elif method == "status":
            if self.on_event is not None:
                try:
                    self.on_event("status", params)
                except Exception:  # noqa: BLE001
                    pass
        else:
            logger.debug(
                f"Модуль {self.module_id}: неизвестное сообщение {method!r}"
            )

    def _spawn_request(
        self, request_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        if self.on_request is None:
            self._answer_error(
                request_id, -32601, f"метод {method!r} не поддерживается"
            )
            return

        def work() -> None:
            try:
                result = self.on_request(method, params)
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    f"Модуль {self.module_id}: запрос {method!r} упал"
                )
                self._answer_error(request_id, -32603, str(exc)[:500])
                return
            self._answer(request_id, result)

        threading.Thread(
            target=work,
            name=f"module-{self.module_id}-request",
            daemon=True,
        ).start()

    def _answer(self, request_id: Any, result: Any) -> None:
        try:
            self._write(
                {"jsonrpc": "2.0", "id": request_id, "result": result}
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: не удалось ответить на запрос",
                exc_info=True,
            )

    def _answer_error(self, request_id: Any, code: int, message: str) -> None:
        try:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": code, "message": message},
                }
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: не удалось отправить ошибку",
                exc_info=True,
            )

    def _resolve(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        if not isinstance(request_id, int):
            logger.debug(
                f"Модуль {self.module_id}: ответ с нечисловым id "
                f"{request_id!r} пропущен"
            )
            return
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            logger.debug(
                f"Модуль {self.module_id}: ответ на id {request_id} без запроса"
            )
            return
        if "error" in message:
            pending.error = message.get("error")
        else:
            pending.result = message.get("result")
        pending.event.set()

    def _fail_pending(self, reason: str) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.error = reason
            item.event.set()


__all__ = [
    "EventSink",
    "InProcessTransport",
    "LogSink",
    "ModuleRpcError",
    "RequestHandler",
    "SAFE_ENV_KEYS",
    "StdioJsonRpcTransport",
    "build_worker_env",
    "Transport",
    "as_tool_result",
]
