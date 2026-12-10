"""GalTranslPP 通用官方 Antigravity (agy) FilePlugin 入口。

在工程 Config.toml 中将 `[plugins]` 设为：
  filePlugin = "%PROJECT_DIR%/AgyAgent/AgyFilePlugin.py"
  customFilePlugin = "%PROJECT_DIR%/AgyAgent/AgyFilePlugin.py"
  baseClassName = "NormalJson"
即可直接在 GalTranslPP_GUI.exe / GalTranslPP_CLI.exe 中使用官方 agy 订阅额度翻译，
同时 100% 复用 C++ 原生 PreDict/PostDict/SkipTrans/repeatedBlock/BetterLinebreakFix2/
CheckTranslationMixup/ProblemOverview 与 GUI 实时日志和进度条。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
import tomllib
from typing import Any, cast

kPluginDir = Path(__file__).resolve().parent
if str(kPluginDir) not in sys.path:
    sys.path.insert(0, str(kPluginDir))

import gpp_plugin_api as gpp  # noqa: E402
from agyMcpServer import (  # noqa: E402
    LocalHttpMcpServer,
    buildBatchSubmitToolSchemas,
    buildSafeRunTag,
    buildTransAgentToolSchemas,
    kMcpServerPrefix,
    registerTempMcpServer,
    unregisterTempMcpServer,
)
from agyTransCore import ActiveBatchContext, AgyPluginWorkspace  # noqa: E402
from agyWorker import (  # noqa: E402
    PersistentAgyWorker,
    UserStopRequestedError,
    isContentSafetyError,
    isQuotaExhaustedError,
    removeTranslatorAgentDefinition,
    writeTranslatorAgentDefinition,
)

# C++ PythonTranslator 会在 init/run 前注入这两个对象
pythonTranslator = cast(gpp.NormalJsonTranslator, None)
logger = cast(gpp.spdlogLogger, None)


def loadAgyRuntimeOptions(projectDir: Path) -> tuple[str, str, int, float, int, str, Path | None]:
    """独立读取插件 agy_config.toml 配置；并发数与超时直接复用工程 Config.toml。"""
    modelName = ""
    effort = ""
    compactThresholdTokens = 0
    batchOutputMode = "tool"
    cfgUsed: Path | None = None

    candidates = [projectDir / "agy_config.toml", kPluginDir / "agy_config.toml"]
    for cfgPath in candidates:
        if cfgPath.is_file():
            with cfgPath.open("rb") as fileObj:
                pluginCfg = tomllib.load(fileObj)
            modelName = str(pluginCfg.get("model", "") or "").strip()
            effort = str(pluginCfg.get("effort", "") or "").strip()
            compactThresholdTokens = max(0, int(pluginCfg.get("compactThresholdTokens", 0) or 0))
            rawOutputMode = str(pluginCfg.get("batchOutputMode", "tool") or "tool").strip().lower()
            batchOutputMode = rawOutputMode if rawOutputMode in ("text", "tool") else "tool"
            cfgUsed = cfgPath
            break

    if not modelName:
        modelName = "gemini-4-carbon-medium"

    workers = max(1, int(pythonTranslator.m_threadsNum or 1))
    timeoutMs = int(pythonTranslator.m_apiTimeOutMs or 600000)
    timeoutSec = max(30.0, float(timeoutMs) / 1000.0)
    return modelName, effort, workers, timeoutSec, compactThresholdTokens, batchOutputMode, cfgUsed


def sleepInterruptible(seconds: float, stopEvent: threading.Event) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if stopEvent.is_set() or pythonTranslator.m_controller.shouldStop():
            return
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))


def translateBatchWithWorker(
    worker: PersistentAgyWorker,
    workspace: AgyPluginWorkspace,
    relStr: str,
    pending: list[Any],
    timeoutSec: float,
    modelLabel: str,
    mcpServerName: str,
    stopEvent: threading.Event,
    mode: str = "agent",
) -> bool:
    controller = pythonTranslator.m_controller
    if not pending or stopEvent.is_set() or controller.shouldStop():
        return False if (stopEvent.is_set() or controller.shouldStop()) else True

    useToolSubmit = mode in ("agent", "batch_tool")
    toolName = "commit_translations" if mode == "agent" else "submit_translations"
    maxReq = max(1, int(pythonTranslator.m_maxRequestCount or 4))
    startId = int(pending[0].index)
    endId = int(pending[-1].index)

    batchCtx: ActiveBatchContext | None = None
    if useToolSubmit:
        batchCtx = ActiveBatchContext(
            relFileStr=relStr,
            pending=pending,
            workerId=worker.workerId,
            modelLabel=modelLabel,
        )
        with workspace.stateLock:
            workspace.activeBatches[relStr] = batchCtx

    remainingPending = list(pending)

    def makePrompt(targetPending: list[Any]) -> str:
        if mode == "agent":
            return workspace.buildUserPrompt(relStr, targetPending)
        return workspace.buildNormalBatchUserPrompt(
            relStr=relStr,
            pending=targetPending,
            useToolOutput=useToolSubmit,
            mcpServerName=mcpServerName,
        )

    try:
        fullPrompt = makePrompt(remainingPending)
        nextInput = fullPrompt
        for attempt in range(1, maxReq + 1):
            if stopEvent.is_set() or controller.shouldStop():
                return False
            if not worker.isAlive():
                nextInput = fullPrompt
            try:
                responseText, _ = worker.sendTurn(
                    nextInput,
                    timeoutSec=timeoutSec,
                    shouldStopFn=lambda: stopEvent.is_set() or controller.shouldStop(),
                )
                for preCtx in worker.lastTurnCheckpoints:
                    logger.info(
                        f"[线程 {worker.workerId}] 检测到 agy 原生自动压缩 (checkpoint)，"
                        f"触发前活跃上下文={preCtx} tokens"
                    )
                delta = worker.lastTurnDeltaUsage
                dIn = delta.get("input_tokens", 0)
                dOut = delta.get("output_tokens", 0)
                dCache = delta.get("cache_read_tokens", 0)
                ctxTok = worker.lastContextTokens

                if useToolSubmit:
                    assert batchCtx is not None
                    if batchCtx.committed:
                        if mode == "agent":
                            extraStats = f"术语+{batchCtx.termUpdateCount}, 建议+{batchCtx.suggestCount}, "
                        else:
                            extraStats = "工具提交, "
                        logger.info(
                            f"[线程 {worker.workerId}] [{relStr}] {startId}-{endId} "
                            f"已提交 {batchCtx.committedCount} 句 "
                            f"({extraStats}ctx={ctxTok}, Δtok={dIn}/{dOut}, Δcache={dCache})"
                        )
                        return True
                    logger.warn(
                        f"[线程 {worker.workerId}] [{relStr}] {startId}-{endId} "
                        f"第 {attempt}/{maxReq} 次未调用 {toolName}，提醒重试..."
                    )
                    nextInput = (
                        f"请调用 `{mcpServerName}` 的 `{toolName}` 工具提交当前文件 `{relStr}` "
                        f"(id {startId}-{endId}) 的全部译文。"
                    )
                else:
                    parsedMap = workspace.parseBatchTextResponse(responseText, remainingPending)
                    if pythonTranslator.m_retransAllWhenFail and len(parsedMap) != len(remainingPending):
                        parsedMap = {}
                    committedNow = workspace.applyBatchTextTranslations(
                        relStr=relStr,
                        pending=remainingPending,
                        parsedMap=parsedMap,
                        modelLabel=modelLabel,
                    )
                    remainingPending = [se for se in remainingPending if not se.transCompleted]
                    if not remainingPending:
                        logger.info(
                            f"[线程 {worker.workerId}] [{relStr}] {startId}-{endId} "
                            f"已提交 {len(pending)} 句 "
                            f"(纯文本, ctx={ctxTok}, Δtok={dIn}/{dOut}, Δcache={dCache})"
                        )
                        return True
                    logger.warn(
                        f"[线程 {worker.workerId}] [{relStr}] {startId}-{endId} "
                        f"第 {attempt}/{maxReq} 次纯文本解析不完整（本轮成功 {committedNow} 句，"
                        f"仍缺 {len(remainingPending)} 句），重试中..."
                    )
                    fullPrompt = makePrompt(remainingPending)
                    nextInput = fullPrompt
            except UserStopRequestedError:
                stopEvent.set()
                return False
            except Exception as exc:
                errStr = str(exc)
                logger.warn(
                    f"[线程 {worker.workerId}] [{relStr}] {startId}-{endId} "
                    f"第 {attempt}/{maxReq} 次异常: {errStr}"
                )
                errEvent = gpp.RuntimeTransErrorEvent()
                errEvent.kind = "agy_error"
                errEvent.level = "warn"
                errEvent.message = errStr
                errEvent.filename = relStr
                errEvent.indexRange = f"{startId}-{endId}"
                errEvent.requestCount = attempt
                errEvent.model = modelLabel
                errEvent.sleepSeconds = min(30.0, 5.0 * attempt)
                controller.recordRuntimeTransError(errEvent)

                if isQuotaExhaustedError(errStr):
                    logger.error(
                        f"[线程 {worker.workerId}] 检测到账号额度/限流熔断，安全停止派发新批次并保留已提交缓存！"
                    )
                    stopEvent.set()
                    return False

                if isContentSafetyError(errStr):
                    worker.close()
                    if pythonTranslator.m_smartRetry and len(remainingPending) > 1:
                        logger.warn(
                            f"[线程 {worker.workerId}] [{relStr}] {startId}-{endId} "
                            "命中内容安全拦截，跳过同批重复重试，直接进入 smartRetry 折半定位敏感句..."
                        )
                        break
                    if len(remainingPending) == 1:
                        logger.error(
                            f"[线程 {worker.workerId}] [{relStr}] 单句 id={int(remainingPending[0].index)} 命中内容安全拦截，跳过本句。"
                        )
                        break

                sleepInterruptible(min(30.0, 5.0 * attempt), stopEvent)
                if useToolSubmit and worker.isAlive():
                    nextInput = (
                        f"上一轮执行失败（{errStr}），请继续翻译文件 `{relStr}` "
                        f"(id {startId}-{endId}) 并调用 `{toolName}` 提交。"
                    )
                else:
                    nextInput = fullPrompt
    finally:
        if useToolSubmit:
            with workspace.stateLock:
                workspace.activeBatches.pop(relStr, None)

    if stopEvent.is_set() or controller.shouldStop():
        return False

    retryPending = [se for se in pending if not se.transCompleted]
    if not retryPending:
        return True

    if pythonTranslator.m_smartRetry and len(retryPending) > 1:
        mid = len(retryPending) // 2
        logger.warn(
            f"[线程 {worker.workerId}] [{relStr}] 触发 smartRetry 折半重试: "
            f"{len(retryPending)} -> {mid} + {len(retryPending) - mid}"
        )
        leftOk = translateBatchWithWorker(
            worker, workspace, relStr, retryPending[:mid], timeoutSec, modelLabel, mcpServerName, stopEvent, mode=mode
        )
        if stopEvent.is_set() or controller.shouldStop():
            return False
        rightOk = translateBatchWithWorker(
            worker, workspace, relStr, retryPending[mid:], timeoutSec, modelLabel, mcpServerName, stopEvent, mode=mode
        )
        return leftOk and rightOk

    logger.error(f"[线程 {worker.workerId}] [{relStr}] 批次 {startId}-{endId} 翻译失败，已保留未完成状态。")
    return False


def runAgyPipeline() -> None:
    workspace = AgyPluginWorkspace(pythonTranslator, logger)
    filePlan = [
        relStr
        for relStr in workspace.knownRelFiles
        if any(not se.transCompleted for se in workspace.fileSentences[relStr])
    ]
    if not filePlan:
        logger.info("[AgyAgent] 全部文件均已命中缓存，直接进入收尾。")
        workspace.syncBackToCppTranslator()
        return

    if str(pythonTranslator.m_sortMethod) == "size":
        filePlan.sort(key=lambda f: len(workspace.fileSentences[f]), reverse=True)

    agyPath = shutil.which("agy")
    if agyPath is None:
        raise FileNotFoundError("未在 PATH 中找到官方 agy 可执行文件")

    (
        modelName,
        effort,
        workerCount,
        timeoutSec,
        compactThresholdTokens,
        batchOutputMode,
        cfgUsed,
    ) = loadAgyRuntimeOptions(workspace.projectDir)
    batchSize = max(1, int(pythonTranslator.m_batchSize or 128))
    isAgentMode = bool(pythonTranslator.m_agentEnabled)
    runMode = "agent" if isAgentMode else ("batch_tool" if batchOutputMode == "tool" else "batch_text")
    needsMcp = runMode in ("agent", "batch_tool")

    rawSysPrompt = (
        str(pythonTranslator.m_agentSystemPrompt or pythonTranslator.m_systemPrompt)
        if isAgentMode
        else str(pythonTranslator.m_systemPrompt)
    )
    targetLang = str(pythonTranslator.m_targetLang or "zh-cn")
    systemPrompt = rawSysPrompt.replace("[TargetLang]", targetLang).replace("[AgentTargetLang]", targetLang)

    mcpServer: LocalHttpMcpServer | None = None
    mcpUrl = ""
    mcpServerName = ""
    if needsMcp:
        schemas = buildTransAgentToolSchemas() if runMode == "agent" else buildBatchSubmitToolSchemas()
        mcpServer = LocalHttpMcpServer(schemas, workspace.handleMcpToolCall)
        mcpUrl = mcpServer.start()
        runTag = buildSafeRunTag(workspace.projectDir.name, mcpServer.port)
        mcpServerName = f"{kMcpServerPrefix}-{runTag}"
        mcpServer.serverName = mcpServerName
    else:
        runTag = buildSafeRunTag(workspace.projectDir.name, int(time.time() * 1000) % 100000)

    agentName = f"gpp-translator-{runTag}"
    agentPath: Path | None = None
    mcpRegistered = False

    try:
        agentPath = writeTranslatorAgentDefinition(
            systemPrompt=systemPrompt,
            mcpServerName=mcpServerName,
            agentName=agentName,
            mode=runMode,
        )

        modeDescMap = {
            "agent": "Agent 模式 (12工具 MCP)",
            "batch_tool": "普通批次模式 (1工具 submit_translations)",
            "batch_text": "普通批次模式 (零 MCP 纯文本直出)",
        }
        if isAgentMode:
            compactDesc = (
                f"主动压缩阈值={compactThresholdTokens} tokens (/compact)"
                if compactThresholdTokens > 0
                else "原生自动压缩管理 (compactThresholdTokens=0)"
            )
        else:
            compactDesc = "无会话历史（每批独立新会话）"
        logger.info(
            f"[AgyAgent] {modeDescMap[runMode]}, 模型=agy/{modelName} (effort={effort or 'default'}), "
            f"并发 Worker={workerCount} (来自 Config.threadsNum), 超时={timeoutSec:.0f}s (来自 Config.apiTimeout), "
            f"{compactDesc}, 批大小={batchSize}, 待翻文件={len(filePlan)}/{len(workspace.knownRelFiles)}"
        )
        if cfgUsed is not None:
            logger.debug(f"[AgyAgent] 插件模型配置: {cfgUsed}")
        logger.debug(f"[AgyAgent] 纯净翻译 Agent 定义: {agentPath}")

        if needsMcp:
            registerTempMcpServer(agyPath, mcpServerName, mcpUrl)
            mcpRegistered = True
            logger.info(f"[AgyAgent] 已临时挂载纯标准库本地原生 MCP 服务: {mcpServerName} -> {mcpUrl}")

        fileQueue: queue.Queue[str] = queue.Queue()
        for relStr in filePlan:
            fileQueue.put(relStr)

        modelLabel = f"agy:{modelName}"
        stopEvent = threading.Event()

        def workerLoop(workerId: int) -> None:
            controller = pythonTranslator.m_controller
            controller.addThreadNum()
            worker = PersistentAgyWorker(
                workerId=workerId,
                agyPath=agyPath,
                modelName=modelName,
                effort=effort,
                agentName=agentName,
                enableManualCompact=isAgentMode and compactThresholdTokens > 0,
            )
            try:
                while not stopEvent.is_set() and not controller.shouldStop():
                    try:
                        relStr = fileQueue.get_nowait()
                    except queue.Empty:
                        break

                    controller.setRuntimeStage("处理文件", relStr)
                    pendingAll = [se for se in workspace.fileSentences[relStr] if not se.transCompleted]
                    for offset in range(0, len(pendingAll), batchSize):
                        if stopEvent.is_set() or controller.shouldStop():
                            break
                        chunk = pendingAll[offset : offset + batchSize]
                        batchOk = translateBatchWithWorker(
                            worker=worker,
                            workspace=workspace,
                            relStr=relStr,
                            pending=chunk,
                            timeoutSec=timeoutSec,
                            modelLabel=modelLabel,
                            mcpServerName=mcpServerName,
                            stopEvent=stopEvent,
                            mode=runMode,
                        )
                        if not isAgentMode:
                            # 普通批次模式严格无历史：每批结束后关闭会话，下一批起全新会话
                            worker.close()
                            continue
                        hasMoreWork = (offset + batchSize < len(pendingAll)) or (not fileQueue.empty())
                        if (
                            batchOk
                            and hasMoreWork
                            and compactThresholdTokens > 0
                            and worker.lastContextTokens >= compactThresholdTokens
                            and not stopEvent.is_set()
                            and not controller.shouldStop()
                        ):
                            beforeCtx = worker.lastContextTokens
                            logger.info(
                                f"[线程 {workerId}] 活跃上下文 {beforeCtx} >= 阈值 {compactThresholdTokens}，"
                                "主动发送 /compact 触发原生 checkpoint 压缩..."
                            )
                            try:
                                summaryTok = worker.compactSession(
                                    timeoutSec=timeoutSec,
                                    shouldStopFn=lambda: stopEvent.is_set() or controller.shouldStop(),
                                )
                                logger.info(
                                    f"[线程 {workerId}] /compact 压缩完成（摘要约 {summaryTok} tokens）"
                                )
                            except UserStopRequestedError:
                                stopEvent.set()
                                break
                            except Exception as exc:
                                logger.warn(
                                    f"[线程 {workerId}] /compact 主动压缩失败，继续沿用当前会话: {exc}"
                                )

                    with workspace.stateLock:
                        workspace.saveFileCache(relStr)
                        if not stopEvent.is_set() and not controller.shouldStop():
                            if all(se.transCompleted for se in workspace.fileSentences[relStr]):
                                workspace.finalizeFileOutput(relStr)
                                logger.info(f"[线程 {workerId}] [{relStr}] 处理完成")
                    fileQueue.task_done()
            finally:
                worker.close()
                controller.reduceThreadNum()

        actualWorkers = min(workerCount, len(filePlan))
        with ThreadPoolExecutor(max_workers=actualWorkers, thread_name_prefix="agyWorker") as executor:
            futures = [executor.submit(workerLoop, i + 1) for i in range(actualWorkers)]
            for future in as_completed(futures):
                future.result()
    finally:
        if mcpRegistered:
            unregisterTempMcpServer(agyPath, mcpServerName)
        if agentPath is not None:
            removeTranslatorAgentDefinition(agentPath)
        if mcpServer is not None:
            mcpServer.stop()
        workspace.syncBackToCppTranslator()
        if mcpRegistered:
            logger.info(f"[AgyAgent] 已卸载临时 MCP `{mcpServerName}` 并同步缓存回 C++。")
        else:
            logger.info("[AgyAgent] 已完成普通批次纯文本翻译并同步缓存回 C++。")


def shouldSkipCppApiCheck(projectDir: Path) -> bool:
    """除依赖内置 HTTP ApiPool 的 NameTrans/GenDict 外，跳过 C++ Api key 检查。"""
    cfgPath = projectDir / "Config.toml"
    if not cfgPath.is_file():
        return True
    try:
        with cfgPath.open("rb") as fileObj:
            cfg = tomllib.load(fileObj)
        transEngine = str(cfg.get("plugins", {}).get("transEngine", "") or "").strip()
        return transEngine not in ("NameTrans", "GenDict")
    except Exception:
        return True


def init() -> None:
    pythonTranslator.m_skipApiCheck = shouldSkipCppApiCheck(Path(pythonTranslator.m_projectDir))
    logger.info("AgyFilePlugin 初始化完成（项目目录: " + str(pythonTranslator.m_projectDir) + "）")


def run() -> None:
    pythonTranslator.m_skipApiCheck = shouldSkipCppApiCheck(Path(pythonTranslator.m_projectDir))
    pythonTranslator.normalJsonInit()
    pythonTranslator.normalJsonBeforeRun()
    try:
        engine = pythonTranslator.m_transEngine
        if engine in (
            gpp.TransEngine.DumpName,
            gpp.TransEngine.NameTrans,
            gpp.TransEngine.GenDict,
            gpp.TransEngine.Rebuild,
            gpp.TransEngine.ShowNormal,
        ):
            pythonTranslator.normalJsonProcess()
            return

        runAgyPipeline()

        if (
            pythonTranslator.m_reuseRepeatedBlocks
            and pythonTranslator.m_transEngine != gpp.TransEngine.ShowNormal
        ):
            pythonTranslator.resolveRepeatedBlockReferences()
    finally:
        pythonTranslator.normalJsonAfterRun()


def unload() -> None:
    logger.info("AgyFilePlugin 卸载完成")
