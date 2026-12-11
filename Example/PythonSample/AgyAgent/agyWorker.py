"""持久 agy stream-json Worker 进程封装（纯线程/Popen，兼容 GPP 内嵌 Python 子解释器）。"""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any

kAgentDir = Path(__file__).resolve().parent
kAgentConfigDir = kAgentDir / ".agents" / "agents"
kDefaultAgentName = "gpp-translator"


class UserStopRequestedError(Exception):
    """用户在 GPP GUI / CLI 中主动请求停止翻译。"""


def atomicWriteText(targetPath: Path, content: str) -> None:
    targetPath.parent.mkdir(parents=True, exist_ok=True)
    tmpPath = targetPath.with_suffix(targetPath.suffix + ".tmp")
    tmpPath.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmpPath, targetPath)


def writeTranslatorAgentDefinition(
    systemPrompt: str,
    mcpServerName: str = "",
    agentName: str = kDefaultAgentName,
    mode: str = "agent",
) -> Path:
    """在 AgyAgent/.agents/agents/ 下生成纯净翻译 Agent（tools: [] 剥离 60 个编码工具）。"""
    kAgentConfigDir.mkdir(parents=True, exist_ok=True)
    agentPath = kAgentConfigDir / f"{agentName}.md"
    if mode == "agent":
        mcpNote = (
            f"\n\n注：本项目全部翻译工具均由专属 MCP 服务器 `{mcpServerName}` 提供，"
            "若环境中同时存在其他项目的 MCP 服务器，请只调用上述专属服务器上的工具；"
            "多并发时请在调用 `commit_translations` 及文件读写工具时传入当前文件名 `file`。"
            "调用 `commit_translations` 返回 `ok: true` 后简短回复「已提交」即可结束本轮。\n"
        )
    elif mode == "batch_tool":
        mcpNote = (
            f"\n\n注：当前为普通批次结构化输出模式，请忽略正文中输出 jsonline/TSV 代码块的要求，"
            f"直接调用专属 MCP 服务器 `{mcpServerName}` 的 `submit_translations` 工具提交当前批次全部译文"
            "（包含当前文件名 `file` 与完整 `translations` 列表，每项为 `{id, dst}`，不得漏句）。"
            "调用 `submit_translations` 返回 `ok: true` 后简短回复「已提交」即可结束本轮。\n"
        )
    else:
        mcpNote = "\n"

    content = (
        "---\n"
        f"name: {agentName}\n"
        "description: Pure GalTranslPP visual novel translator.\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "tools: []\n"
        "---\n"
        f"{systemPrompt.strip()}{mcpNote}"
    )
    atomicWriteText(agentPath, content)
    return agentPath


def removeTranslatorAgentDefinition(agentPath: Path) -> None:
    try:
        if agentPath.is_file():
            agentPath.unlink()
    except OSError:
        pass


def isQuotaExhaustedError(errText: str) -> bool:
    lower = errText.lower()
    keywords = (
        "quota",
        "resource_exhausted",
        "usage limit",
        "rate limit exceeded",
        "limit reached",
        "insufficient credits",
    )
    return any(key in lower for key in keywords)


def isContentSafetyError(errText: str) -> bool:
    lower = errText.lower()
    keywords = (
        "content safety",
        "safety filters",
        "prohibited use",
        "blocked by content",
        "sensitive words",
    )
    return any(key in lower for key in keywords)


class PersistentAgyWorker:
    """单条持久 `agy` stream-json 进程包装器：跨批次、跨文件不主动销毁，退出时清理整棵进程树。"""

    def __init__(
        self,
        workerId: int,
        agyPath: str,
        modelName: str,
        effort: str,
        agentName: str = kDefaultAgentName,
        enableManualCompact: bool = False,
    ) -> None:
        self.workerId = workerId
        self.agyPath = agyPath
        self.modelName = modelName
        self.effort = effort
        self.agentName = agentName
        self.enableManualCompact = enableManualCompact
        self.proc: subprocess.Popen[bytes] | None = None
        self.lineQueue: queue.Queue[bytes | None] = queue.Queue()
        self.stderrLines: deque[str] = deque(maxlen=40)
        self.readerThread: threading.Thread | None = None
        self.stderrThread: threading.Thread | None = None
        self.conversationId = ""
        self.lastContextTokens = 0
        self.prevTotalUsage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
        }
        self.lastTurnDeltaUsage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
        }
        self.lastTurnCheckpoints: list[int] = []

    def isAlive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def getRecentStderr(self) -> str:
        return " | ".join(list(self.stderrLines))[-400:]

    def ensureStarted(self) -> None:
        if self.isAlive():
            return
        cmd = [
            self.agyPath,
            "-p",
            "",
            "--agent",
            self.agentName,
            "--model",
            self.modelName,
            "--dangerously-skip-permissions",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        if not self.enableManualCompact:
            cmd.append("--disable-slash-commands")
        if self.effort:
            cmd.extend(["--effort", self.effort])

        self.lastContextTokens = 0
        self.prevTotalUsage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        self.lastTurnDeltaUsage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        self.lastTurnCheckpoints = []
        self.stderrLines.clear()

        self.lineQueue = queue.Queue()
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(kAgentDir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdoutPipe = self.proc.stdout
        stderrPipe = self.proc.stderr
        assert stdoutPipe is not None
        assert stderrPipe is not None

        def pumpStdout() -> None:
            try:
                for rawLine in stdoutPipe:
                    self.lineQueue.put(rawLine)
            except (OSError, ValueError):
                pass
            finally:
                self.lineQueue.put(None)

        def pumpStderr() -> None:
            try:
                for rawLine in stderrPipe:
                    text = rawLine.decode("utf-8", errors="replace").strip()
                    if text:
                        self.stderrLines.append(text)
            except (OSError, ValueError):
                pass

        self.readerThread = threading.Thread(
            target=pumpStdout,
            name=f"agyStdout-{self.workerId}",
            daemon=True,
        )
        self.readerThread.start()
        self.stderrThread = threading.Thread(
            target=pumpStderr,
            name=f"agyStderr-{self.workerId}",
            daemon=True,
        )
        self.stderrThread.start()

    def writeStdinLine(self, payloadBytes: bytes, timeoutSec: float) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        stdinPipe = self.proc.stdin
        writeError: list[Exception] = []

        def doWrite() -> None:
            try:
                stdinPipe.write(payloadBytes)
                stdinPipe.flush()
            except Exception as exc:
                writeError.append(exc)

        writer = threading.Thread(target=doWrite, name=f"agyStdin-{self.workerId}", daemon=True)
        writer.start()
        writer.join(timeout=min(15.0, max(3.0, timeoutSec)))
        if writer.is_alive():
            self.close()
            writer.join(timeout=2.0)
            raise TimeoutError(f"[Worker {self.workerId}] 写入 agy stdin 管道阻塞超时，已强制重启进程")
        if writeError:
            self.close()
            raise RuntimeError(f"[Worker {self.workerId}] 写入 agy stdin 失败: {writeError[0]}")

    def sendTurn(
        self,
        userContent: str,
        timeoutSec: float,
        shouldStopFn: Any = None,
    ) -> tuple[str, dict[str, Any]]:
        self.ensureStarted()
        assert self.proc is not None and self.proc.stdin is not None

        messageLine = json.dumps(
            {"event": "user", "message": {"content": userContent}},
            ensure_ascii=False,
        )
        self.writeStdinLine((messageLine + "\n").encode("utf-8"), timeoutSec=timeoutSec)

        self.lastTurnCheckpoints = []
        lastCheckpointOutTokens = 0
        deadline = time.monotonic() + timeoutSec
        while True:
            if shouldStopFn is not None and shouldStopFn():
                self.close()
                raise UserStopRequestedError("用户请求停止翻译")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise TimeoutError(f"[Worker {self.workerId}] 单轮等待超时 ({timeoutSec:.0f}s)")

            try:
                rawLine = self.lineQueue.get(timeout=min(0.5, remaining))
            except queue.Empty:
                continue

            if rawLine is None:
                stderrText = self.getRecentStderr()
                self.close()
                raise RuntimeError(f"[Worker {self.workerId}] agy 进程意外退出: {stderrText[:300]}")

            lineStr = rawLine.decode("utf-8", errors="replace").strip()
            if not lineStr:
                continue
            try:
                eventObj = json.loads(lineStr)
            except json.JSONDecodeError:
                continue

            eventType = eventObj.get("event")
            if eventType == "init":
                self.conversationId = str(eventObj.get("conversation_id", ""))
            elif eventType == "step_update":
                stepObj = eventObj.get("step_update")
                if isinstance(stepObj, dict) and stepObj.get("state") == "DONE":
                    stepType = str(stepObj.get("step_type", ""))
                    stepUsage = stepObj.get("usage")
                    if isinstance(stepUsage, dict):
                        stepIn = int(stepUsage.get("input_tokens", 0) or 0)
                        stepCache = int(stepUsage.get("cache_read_tokens", 0) or 0)
                        stepOut = int(stepUsage.get("output_tokens", 0) or 0)
                        stepCtx = stepIn + stepCache
                        if stepType == "checkpoint":
                            preCtx = self.lastContextTokens if self.lastContextTokens > 0 else stepCtx
                            self.lastTurnCheckpoints.append(preCtx)
                            lastCheckpointOutTokens = stepOut
                            self.lastContextTokens = stepOut
                        elif stepCtx > 0:
                            self.lastContextTokens = stepCtx
            elif eventType == "result":
                resultObj = eventObj.get("result", {})
                status = str(resultObj.get("status", ""))
                if status != "SUCCESS":
                    errMsg = str(resultObj.get("error", "未知错误"))
                    # 轮次返回 ERROR 时立即关闭该子进程，避免受污染/僵死会话阻塞下一次 stdin 写入
                    self.close()
                    raise RuntimeError(f"[Worker {self.workerId}] 轮次失败 ({status}): {errMsg}")
                usage = dict(resultObj.get("usage", {}))
                curIn = int(usage.get("input_tokens", 0) or 0)
                curOut = int(usage.get("output_tokens", 0) or 0)
                curCache = int(usage.get("cache_read_tokens", 0) or 0)
                self.lastTurnDeltaUsage = {
                    "input_tokens": max(0, curIn - self.prevTotalUsage["input_tokens"]),
                    "output_tokens": max(0, curOut - self.prevTotalUsage["output_tokens"]),
                    "cache_read_tokens": max(0, curCache - self.prevTotalUsage["cache_read_tokens"]),
                }
                self.prevTotalUsage = {
                    "input_tokens": curIn,
                    "output_tokens": curOut,
                    "cache_read_tokens": curCache,
                }
                if lastCheckpointOutTokens > 0 and self.lastContextTokens == lastCheckpointOutTokens:
                    usage["_checkpoint_summary_tokens"] = lastCheckpointOutTokens
                return str(resultObj.get("response", "")), usage

    def compactSession(self, timeoutSec: float, shouldStopFn: Any = None) -> int:
        """在当前持久会话中发送官方 `/compact` 触发原生 checkpoint 压缩，返回摘要输出 token 数。"""
        _, usage = self.sendTurn("/compact", timeoutSec=timeoutSec, shouldStopFn=shouldStopFn)
        return int(usage.get("_checkpoint_summary_tokens", self.lastTurnDeltaUsage.get("output_tokens", 0)))

    def close(self) -> None:
        proc = self.proc
        readerThread = self.readerThread
        stderrThread = self.stderrThread
        self.proc = None
        self.readerThread = None
        self.stderrThread = None

        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
                proc.wait(timeout=3.0)
            except Exception:
                if proc.pid is not None:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

        curThread = threading.current_thread()
        for workerThread in (readerThread, stderrThread):
            if workerThread is not None and workerThread is not curThread and workerThread.is_alive():
                workerThread.join(timeout=3.0)
