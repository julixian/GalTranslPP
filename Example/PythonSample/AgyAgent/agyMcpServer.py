"""纯标准库多线程 Streamable HTTP MCP 服务端（零第三方依赖，兼容 GPP 内嵌 Python 3.12 子解释器）。"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
import socket
import subprocess
import threading
import time
from typing import Any

kMcpServerPrefix = "gpp-transagent"
kProtocolVersion = "2025-03-26"
kSlugInvalidPattern = re.compile(r"[^a-z0-9]+")

kToolCallHandler = Callable[[str, dict[str, Any]], dict[str, Any]]


def buildSafeRunTag(projectName: str, port: int) -> str:
    """为单次翻译运行生成 ASCII 安全的隔离标识，避免多项目并发时 MCP/Agent 互相覆盖。"""
    slug = kSlugInvalidPattern.sub("-", projectName.lower()).strip("-")
    if not slug:
        slug = "proj"
    slug = slug[:16].strip("-") or "proj"
    return f"{slug}-{port}"


def findFreeLocalPort() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def buildAgentObjectSchema(
    properties: dict[str, Any],
    requiredKeys: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": requiredKeys if requiredKeys is not None else list(properties.keys()),
        "additionalProperties": False,
    }


def buildTransAgentToolSchemas() -> list[dict[str, Any]]:
    """按 GalTranslPP NormalJsonTranslator.TransAgent.Session.cpp 构造 12 个原生工具声明。"""
    strSchema: dict[str, Any] = {"type": "string"}
    intSchema: dict[str, Any] = {"type": "integer"}
    strArrSchema: dict[str, Any] = {"type": "array", "items": strSchema}
    intArrSchema: dict[str, Any] = {"type": "array", "items": intSchema}
    pageProps: dict[str, Any] = {"offset": intSchema, "limit": intSchema}

    tools: list[dict[str, Any]] = [
        {
            "name": "list_files",
            "description": (
                "List source files. offset is the number of result records to skip; "
                "offset=0 starts from the first result. limit=0 uses the configured limit."
            ),
            "inputSchema": buildAgentObjectSchema({"spec": strSchema, **pageProps}, requiredKeys=[]),
        }
    ]

    for domain in ("source", "cache", "dictionary", "terms"):
        readProps = {**pageProps, "file": strSchema, "ids": intArrSchema, "fields": strArrSchema}
        tools.append(
            {
                "name": f"read_{domain}",
                "description": (
                    f"Read {domain} records. file='' selects the current file "
                    "(pass exact filename under multi-worker; ignored for dictionary/terms). "
                    "ids=[] selects all. fields=[] returns all columns."
                ),
                "inputSchema": buildAgentObjectSchema(readProps, requiredKeys=[]),
            }
        )
        searchProps = {
            **readProps,
            "query": strSchema,
            "match_fields": strArrSchema,
            "context_before": intSchema,
            "context_after": intSchema,
        }
        tools.append(
            {
                "name": f"search_{domain}",
                "description": (
                    f"Search {domain} by case-insensitive substring. file='*' searches all files. "
                    "query='' matches all. match_fields=[] searches all data columns."
                ),
                "inputSchema": buildAgentObjectSchema(searchProps, requiredKeys=[]),
            }
        )

    tools.append(
        {
            "name": "read_file_note",
            "description": "Read durable notes for a source file; pass exact filename under multi-worker.",
            "inputSchema": buildAgentObjectSchema({"file": strSchema}, requiredKeys=[]),
        }
    )
    tools.append(
        {
            "name": "read_project_note",
            "description": "Read the configured project note.",
            "inputSchema": buildAgentObjectSchema({}, requiredKeys=[]),
        }
    )

    translationItemSchema = buildAgentObjectSchema({"id": intSchema, "dst": strSchema})
    suggestionItemSchema = buildAgentObjectSchema(
        {"file": strSchema, "id": intSchema, "suggestion": strSchema}
    )
    termItemSchema = buildAgentObjectSchema(
        {
            "src": strSchema,
            "dst": strSchema,
            "category": strSchema,
            "note": strSchema,
            "status": {"type": "string", "enum": ["tentative", "confirmed"]},
            "line_ids": intArrSchema,
        },
        requiredKeys=["src", "dst"],
    )
    notePatchSchema = buildAgentObjectSchema(
        {
            "summary": strSchema,
            "scene_state": strSchema,
            "unresolved_clues": strSchema,
            "relationship_updates": strSchema,
            "term_hints": strSchema,
        },
        requiredKeys=[],
    )
    commitSchema = buildAgentObjectSchema(
        {
            "file": strSchema,
            "translations": {"type": "array", "items": translationItemSchema},
            "term_updates": {"type": "array", "items": termItemSchema},
            "agent_suggest": {"type": "array", "items": suggestionItemSchema},
            "file_note_patch": notePatchSchema,
        },
        requiredKeys=["translations"],
    )
    tools.append(
        {
            "name": "commit_translations",
            "description": (
                "Submit every current sentence id, durable memory and sentence-level suggestions. "
                "Pass `file` matching the current file name (e.g. '005.json'). "
                "Empty note strings leave existing notes unchanged. Use [] for no term updates or suggestions."
            ),
            "inputSchema": commitSchema,
        }
    )
    return tools


def buildBatchSubmitToolSchemas() -> list[dict[str, Any]]:
    """普通批次（非 Agent）模式下的极简 1 工具声明，仅暴露 submit_translations。"""
    strSchema: dict[str, Any] = {"type": "string"}
    intSchema: dict[str, Any] = {"type": "integer"}
    translationItemSchema = buildAgentObjectSchema({"id": intSchema, "dst": strSchema})
    submitSchema = buildAgentObjectSchema(
        {
            "file": strSchema,
            "translations": {"type": "array", "items": translationItemSchema},
        },
        requiredKeys=["translations"],
    )
    return [
        {
            "name": "submit_translations",
            "description": (
                "Submit translated lines for the current batch. "
                "Must cover every sentence id in the current input exactly once. "
                "Pass `file` matching the current file name under concurrency."
            ),
            "inputSchema": submitSchema,
        }
    ]


def registerTempMcpServer(agyPath: str, serverName: str, url: str) -> None:
    lastErr: Exception | None = None
    for attempt in range(4):
        try:
            subprocess.run(
                [agyPath, "mcp", "add", "--type", "http", serverName, url],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except subprocess.CalledProcessError as exc:
            lastErr = exc
            time.sleep(0.3 * (attempt + 1))
    assert lastErr is not None
    raise lastErr


def unregisterTempMcpServer(agyPath: str, serverName: str) -> None:
    for attempt in range(3):
        result = subprocess.run(
            [agyPath, "mcp", "remove", serverName],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0:
            return
        time.sleep(0.2 * (attempt + 1))


class LocalHttpMcpServer:
    """基于纯标准库 socket + 多线程的本地回环 Streamable HTTP MCP 服务端（零第三方依赖）。"""

    def __init__(
        self,
        toolSchemas: list[dict[str, Any]],
        callHandler: kToolCallHandler,
        serverName: str = kMcpServerPrefix,
    ) -> None:
        self.toolSchemas = toolSchemas
        self.callHandler = callHandler
        self.serverName = serverName
        self.port = 0
        self.listenSock: socket.socket | None = None
        self.stopEvent = threading.Event()
        self.acceptThread: threading.Thread | None = None
        self.connLock = threading.Lock()
        self.activeConns: set[socket.socket] = set()
        self.clientThreads: set[threading.Thread] = set()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def handleJsonRpc(self, bodyBytes: bytes) -> tuple[int, bytes]:
        try:
            req = json.loads(bodyBytes.decode("utf-8"))
        except Exception as exc:
            errObj = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            return 400, json.dumps(errObj, ensure_ascii=False).encode("utf-8")

        if not isinstance(req, dict):
            return 202, b""

        rpcId = req.get("id")
        rpcMethod = str(req.get("method", ""))
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if rpcId is None:
            return 202, b""

        if rpcMethod == "initialize":
            resultObj: dict[str, Any] = {
                "protocolVersion": kProtocolVersion,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.serverName, "version": "1.0.0"},
            }
        elif rpcMethod == "ping":
            resultObj = {}
        elif rpcMethod == "tools/list":
            resultObj = {"tools": self.toolSchemas}
        elif rpcMethod == "tools/call":
            toolName = str(params.get("name", ""))
            toolArgs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                toolOut = self.callHandler(toolName, toolArgs)
            except Exception as exc:
                toolOut = {"ok": False, "error": str(exc)}
            resultObj = {
                "content": [{"type": "text", "text": json.dumps(toolOut, ensure_ascii=False)}],
                "isError": False,
            }
        else:
            errResp = {
                "jsonrpc": "2.0",
                "id": rpcId,
                "error": {"code": -32601, "message": f"Method not found: {rpcMethod}"},
            }
            return 200, json.dumps(errResp, ensure_ascii=False).encode("utf-8")

        okResp = {"jsonrpc": "2.0", "id": rpcId, "result": resultObj}
        return 200, json.dumps(okResp, ensure_ascii=False).encode("utf-8")

    def sendHttpResponse(
        self,
        conn: socket.socket,
        statusCode: int,
        bodyBytes: bytes,
        close: bool = False,
    ) -> None:
        reasonMap = {
            200: "OK",
            202: "Accepted",
            400: "Bad Request",
            404: "Not Found",
            405: "Method Not Allowed",
        }
        reason = reasonMap.get(statusCode, "OK")
        connHeader = "close" if close else "keep-alive"
        headerLines = [
            f"HTTP/1.1 {statusCode} {reason}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(bodyBytes)}",
            f"Connection: {connHeader}",
            "",
            "",
        ]
        conn.sendall("\r\n".join(headerLines).encode("iso-8859-1") + bodyBytes)

    def serveConnection(self, conn: socket.socket) -> None:
        rfile = None
        try:
            conn.settimeout(0.5)
            rfile = conn.makefile("rb")
            idleDeadline = time.monotonic() + 30.0
            while not self.stopEvent.is_set():
                try:
                    reqLineBytes = rfile.readline()
                except socket.timeout:
                    if time.monotonic() >= idleDeadline:
                        break
                    continue
                if not reqLineBytes:
                    break
                idleDeadline = time.monotonic() + 30.0
                reqLine = reqLineBytes.decode("iso-8859-1").strip()
                if not reqLine:
                    continue
                parts = reqLine.split(" ")
                if len(parts) < 2:
                    self.sendHttpResponse(conn, 400, b'{"error":"bad request"}', close=True)
                    break
                method, path = parts[0].upper(), parts[1]

                headers: dict[str, str] = {}
                while not self.stopEvent.is_set():
                    try:
                        hdrLine = rfile.readline()
                    except socket.timeout:
                        if time.monotonic() >= idleDeadline:
                            hdrLine = b""
                            break
                        continue
                    if not hdrLine or hdrLine in (b"\r\n", b"\n"):
                        break
                    decoded = hdrLine.decode("iso-8859-1").strip()
                    if ":" in decoded:
                        k, v = decoded.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                if self.stopEvent.is_set():
                    break

                contentLen = int(headers.get("content-length", "0") or "0")
                bodyChunks = bytearray()
                while len(bodyChunks) < contentLen and not self.stopEvent.is_set():
                    try:
                        chunk = rfile.read(contentLen - len(bodyChunks))
                    except socket.timeout:
                        if time.monotonic() >= idleDeadline:
                            break
                        continue
                    if not chunk:
                        break
                    bodyChunks.extend(chunk)
                if len(bodyChunks) < contentLen:
                    break
                bodyBytes = bytes(bodyChunks)
                shouldClose = headers.get("connection", "").lower() == "close"

                if not path.startswith("/mcp"):
                    self.sendHttpResponse(conn, 404, b'{"error":"not found"}', close=shouldClose)
                elif method == "DELETE":
                    self.sendHttpResponse(conn, 200, b"", close=shouldClose)
                elif method != "POST":
                    self.sendHttpResponse(conn, 405, b'{"error":"method not allowed"}', close=shouldClose)
                else:
                    statusCode, respBytes = self.handleJsonRpc(bodyBytes)
                    self.sendHttpResponse(conn, statusCode, respBytes, close=shouldClose)

                if shouldClose:
                    break
        except (OSError, ValueError):
            pass
        finally:
            if rfile is not None:
                try:
                    rfile.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass
            curThread = threading.current_thread()
            with self.connLock:
                self.activeConns.discard(conn)
                self.clientThreads.discard(curThread)

    def acceptLoop(self) -> None:
        assert self.listenSock is not None
        while not self.stopEvent.is_set():
            try:
                conn, _ = self.listenSock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            clientThread = threading.Thread(
                target=self.serveConnection,
                args=(conn,),
                name="agyMcpConn",
                daemon=True,
            )
            with self.connLock:
                if self.stopEvent.is_set():
                    try:
                        conn.close()
                    except OSError:
                        pass
                    break
                self.activeConns.add(conn)
                self.clientThreads.add(clientThread)
            clientThread.start()

    def start(self) -> str:
        self.stopEvent.clear()
        self.port = findFreeLocalPort()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        sock.listen(32)
        sock.settimeout(0.3)
        self.listenSock = sock
        self.acceptThread = threading.Thread(
            target=self.acceptLoop,
            name="agyMcpAccept",
            daemon=True,
        )
        self.acceptThread.start()
        return self.url

    def stop(self) -> None:
        self.stopEvent.set()
        if self.listenSock is not None:
            try:
                self.listenSock.close()
            except OSError:
                pass
            self.listenSock = None
        curThread = threading.current_thread()
        if self.acceptThread is not None:
            if self.acceptThread is not curThread:
                self.acceptThread.join(timeout=3.0)
            self.acceptThread = None
        with self.connLock:
            connsSnapshot = list(self.activeConns)
            threadsSnapshot = list(self.clientThreads)
        for conn in connsSnapshot:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        for clientThread in threadsSnapshot:
            if clientThread is not curThread and clientThread.is_alive():
                clientThread.join(timeout=3.0)
        with self.connLock:
            self.activeConns.clear()
            self.clientThreads.clear()
