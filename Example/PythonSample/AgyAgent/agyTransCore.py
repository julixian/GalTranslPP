"""GalTranslPP AgyFilePlugin 核心工作区：桥接 C++ 预处理/后处理、缓存、11 个只读工具与 commit_translations。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import threading
import tomllib
from typing import Any

import gpp_plugin_api as gpp

kNaturalSortPattern = re.compile(r"(\d+)")


@dataclass
class DictEntry:
    org: str
    rep: str
    note: str


@dataclass
class ActiveBatchContext:
    relFileStr: str
    pending: list[Any]
    workerId: int
    modelLabel: str
    committed: bool = False
    committedCount: int = 0
    termUpdateCount: int = 0
    suggestCount: int = 0


def naturalSortKey(text: str) -> list[Any]:
    parts = kNaturalSortPattern.split(text.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def atomicWriteJson(targetPath: Path, payload: Any) -> None:
    targetPath.parent.mkdir(parents=True, exist_ok=True)
    tmpPath = targetPath.with_suffix(targetPath.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmpPath.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmpPath, targetPath)


def normalizeCommitText(rawDst: str, preprocText: str) -> str:
    """修正部分 MCP 传输将换行符二次转义为字面 `\\n`/`\\r` 的情况。"""
    cleaned = rawDst
    if "\\n" not in preprocText and "\\n" in cleaned:
        cleaned = cleaned.replace("\\n", "\n")
    if "\\r" not in preprocText and "\\r" in cleaned:
        cleaned = cleaned.replace("\\r", "\r")
    return cleaned


def getSentenceSpeaker(se: Any) -> str:
    if se.nameType == gpp.NameType.Single:
        return str(se.name)
    if se.nameType == gpp.NameType.Multiple:
        return "|".join(str(x) for x in se.names)
    return ""


def getCacheItemSpeaker(item: dict[str, Any]) -> str:
    if isinstance(item.get("name"), str):
        return item["name"]
    if isinstance(item.get("names"), list):
        return "|".join(str(x) for x in item["names"])
    return ""


def generateCacheKeyFromSentences(sentences: list[Any], idx: int) -> str:
    curr = sentences[idx]
    currText = f"{getSentenceSpeaker(curr)}{curr.orig}{curr.preproc}"
    prevText = "None"
    nextText = "None"
    if idx > 0:
        prev = sentences[idx - 1]
        prevText = f"{getSentenceSpeaker(prev)}{prev.orig}{prev.preproc}"
    if idx + 1 < len(sentences):
        nxt = sentences[idx + 1]
        nextText = f"{getSentenceSpeaker(nxt)}{nxt.orig}{nxt.preproc}"
    return prevText + currText + nextText


def generateCacheKeyFromJsonArray(jsonArr: list[dict[str, Any]], pos: int) -> str:
    item = jsonArr[pos]
    itemIdx = int(item.get("index", -1))
    currText = (
        f"{getCacheItemSpeaker(item)}"
        f"{item.get('original_text', '')}"
        f"{item.get('pre_processed_text', '')}"
    )
    prevText = "None"
    nextText = "None"
    if pos > 0:
        prevItem = jsonArr[pos - 1]
        if int(prevItem.get("index", -999)) == itemIdx - 1:
            prevText = (
                f"{getCacheItemSpeaker(prevItem)}"
                f"{prevItem.get('original_text', '')}"
                f"{prevItem.get('pre_processed_text', '')}"
            )
    if pos + 1 < len(jsonArr):
        nextItem = jsonArr[pos + 1]
        if int(nextItem.get("index", -999)) == itemIdx + 1:
            nextText = (
                f"{getCacheItemSpeaker(nextItem)}"
                f"{nextItem.get('original_text', '')}"
                f"{nextItem.get('pre_processed_text', '')}"
            )
    return prevText + currText + nextText


def loadGptDictionaries(dictPaths: list[Path]) -> list[DictEntry]:
    entries: list[DictEntry] = []
    for rawPath in dictPaths:
        dictPath = Path(rawPath)
        if not dictPath.is_file():
            continue
        with dictPath.open("rb") as fileObj:
            data = tomllib.load(fileObj)
        for item in data.get("gptDict", []):
            if not isinstance(item, dict):
                continue
            org = str(item.get("org", ""))
            rep = str(item.get("rep", ""))
            note = str(item.get("note", ""))
            if not org and not rep and not note:
                continue
            entries.append(DictEntry(org=org, rep=rep, note=note))
    return entries


def loadRetranslKeys(projectDir: Path) -> list[str]:
    configPath = projectDir / "Config.toml"
    if not configPath.is_file():
        return []
    with configPath.open("rb") as fileObj:
        cfg = tomllib.load(fileObj)
    keys = cfg.get("problemAnalyze", {}).get("retranslKeys", [])
    return [str(k) for k in keys if isinstance(k, str) and k]


def hasSimpleRetranslKey(retranslKeys: list[str], item: dict[str, Any]) -> bool:
    if not retranslKeys:
        return False
    problems = item.get("problems", [])
    transRaw = str(item.get("translated_raw_text", ""))
    transView = str(item.get("translated_view_text", ""))
    haystack = "\n".join([*(str(p) for p in problems), transRaw, transView])
    return any(key in haystack for key in retranslKeys)


def sentenceToCacheItem(se: Any) -> dict[str, Any]:
    cacheItem: dict[str, Any] = {"index": int(se.index)}
    if se.nameType == gpp.NameType.Single:
        cacheItem["name"] = str(se.name)
        cacheItem["name_translated"] = str(se.nametrans)
    elif se.nameType == gpp.NameType.Multiple:
        cacheItem["names"] = [str(x) for x in se.names]
        cacheItem["names_translated"] = [str(x) for x in se.namestrans]
    cacheItem["original_text"] = str(se.orig)
    otherInfo = dict(se.otherinfo)
    if otherInfo:
        cacheItem["other_info"] = otherInfo
    cacheItem["pre_processed_text"] = str(se.preproc)
    problems = [str(p) for p in se.problems]
    if problems:
        cacheItem["problems"] = problems
    cacheItem["translated_by"] = str(se.transby)
    cacheItem["translated_raw_text"] = str(se.transraw)
    cacheItem["translated_view_text"] = str(se.transview)
    if se.ref is not None:
        cacheItem["_gpp_ref_to"] = {"file": str(se.ref.file), "index": int(se.ref.index)}
    if se.refBy:
        cacheItem["_gpp_ref_by"] = [{"file": str(r.file), "index": int(r.index)} for r in se.refBy]
    if se.isRefPending:
        cacheItem["_gpp_ref_pending"] = True
    return cacheItem


class AgyPluginWorkspace:
    """在 GPP PythonTranslator 进程内管理全部文件句子、C++ 预/后处理、缓存与 MCP 工具状态。"""

    def __init__(self, translator: Any, logger: Any) -> None:
        self.translator = translator
        self.logger = logger
        self.controller = translator.m_controller
        self.projectDir = Path(translator.m_projectDir)
        self.transCacheDir = Path(translator.m_transCacheDir)
        self.outputDir = Path(translator.m_outputDir)
        self.outputCacheDir = Path(translator.m_outputCacheDir)
        self.termLedgerPath = Path(translator.m_agentTermLedgerPath)
        self.fileNotesDir = Path(translator.m_agentFileNotesDir)
        self.projectNotePath = (
            Path(translator.m_agentProjectNotePath)
            if translator.m_agentProjectNotePath is not None
            else None
        )
        self.searchResultLimit = max(1, int(translator.m_agentSearchResultLimit or 80))
        self.contextLinesLimit = max(1, int(translator.m_agentContextLinesLimit or 20))

        self.dictEntries = loadGptDictionaries([Path(p) for p in translator.m_gptDictionaryPaths])
        self.retranslKeys = loadRetranslKeys(self.projectDir)
        self.relPathObjects: dict[str, Path] = {}
        self.knownRelFiles: list[str] = []
        self.fileRawJson: dict[str, list[dict[str, Any]]] = {}
        self.fileSentences: dict[str, list[Any]] = {}
        self.savedCacheMap: dict[Path, list[dict[str, Any]]] = dict(translator.m_savedTranslCacheMap)
        self.completedRepeatedFiles: set[Path] = set(translator.m_repeatedBlockCompletedRelFilePaths)
        self.termLedger: dict[str, Any] = {}
        self.fileNotes: dict[str, dict[str, Any]] = {}
        self.activeBatches: dict[str, ActiveBatchContext] = {}
        self.stateLock = threading.Lock()

        self.prepareAllFiles()
        self.loadAgentState()

    def recordSentenceDone(self, relFileStr: str, se: Any, streamSuccess: bool) -> None:
        self.controller.updateBar(1)
        problems = [str(p) for p in se.problems]
        self.controller.recordFileSentenceDone(relFileStr, bool(problems))
        if streamSuccess and "翻译失败" not in problems:
            event = gpp.RuntimeTransSuccessEvent()
            event.filename = relFileStr
            event.index = int(se.index)
            if se.nameType == gpp.NameType.Single:
                event.speakers = [str(se.nametrans)]
            elif se.nameType == gpp.NameType.Multiple:
                event.speakers = [str(x) for x in se.namestrans]
            else:
                event.speakers = []
            event.problems = problems
            event.sourcePreview = str(se.preproc)
            event.translationPreview = str(se.transraw)
            event.transby = str(se.transby)
            self.controller.recordRuntimeTransSuccess(event)

    def prepareAllFiles(self) -> None:
        rawRelPaths = self.translator.m_currentRunRelFilePaths or []
        inputJsonMap = self.translator.m_inputJsonMap

        for rawRel in rawRelPaths:
            relPath = Path(rawRel)
            relStr = relPath.as_posix()
            self.relPathObjects[relStr] = relPath
            self.knownRelFiles.append(relStr)

        self.knownRelFiles.sort(key=naturalSortKey)
        noneNameType = getattr(gpp.NameType, "None")

        for relStr in self.knownRelFiles:
            relPath = self.relPathObjects[relStr]
            rawList = inputJsonMap.get(relPath, [])
            self.fileRawJson[relStr] = rawList

            sentences: list[Any] = []
            for idx, item in enumerate(rawList):
                se = gpp.Sentence()
                se.index = idx
                se.filename = relStr
                if "name" in item:
                    se.nameType = gpp.NameType.Single
                    se.name = str(item["name"])
                elif "names" in item:
                    se.nameType = gpp.NameType.Multiple
                    se.names = [str(x) for x in item["names"]]
                else:
                    se.nameType = noneNameType
                se.orig = str(item.get("message", ""))

                refObj = item.get("_gpp_ref_to")
                if isinstance(refObj, dict) and "file" in refObj and "index" in refObj:
                    posObj = gpp.SentencePosition()
                    posObj.file = str(refObj["file"])
                    posObj.index = int(refObj["index"])
                    se.ref = posObj
                refByList = item.get("_gpp_ref_by")
                if isinstance(refByList, list) and refByList:
                    positions = []
                    for r in refByList:
                        if isinstance(r, dict) and "file" in r and "index" in r:
                            posObj = gpp.SentencePosition()
                            posObj.file = str(r["file"])
                            posObj.index = int(r["index"])
                            positions.append(posObj)
                    se.refBy = positions
                sentences.append(se)

            for idx in range(len(sentences) - 1):
                sentences[idx].next = sentences[idx + 1]
                sentences[idx + 1].prev = sentences[idx]

            # 直接调用 C++ 原生 preProcess（含 PreHUnify/ProjPreDict/SkipTrans/前置插件）
            for se in sentences:
                self.translator.preProcess(se)

            self.hydrateCacheForFile(relStr, relPath, sentences)
            self.fileSentences[relStr] = sentences

            pendingCnt = sum(1 for se in sentences if not se.transCompleted)
            if pendingCnt == 0:
                self.saveFileCache(relStr)
                self.finalizeFileOutput(relStr)
            else:
                self.logger.info(
                    f"[AgyAgent] [{relStr}] 共 {len(sentences)} 句，命中缓存/跳过 {len(sentences) - pendingCnt} 句，待翻 {pendingCnt} 句"
                )

    def hydrateCacheForFile(self, relStr: str, relPath: Path, sentences: list[Any]) -> None:
        cachePath = self.transCacheDir / relPath
        cacheMap: dict[str, dict[str, Any]] = {}
        if cachePath.is_file():
            cacheArr = json.loads(cachePath.read_text(encoding="utf-8-sig"))
            for pos, item in enumerate(cacheArr):
                if item.get("_gpp_ref_pending") is True:
                    continue
                cacheKey = generateCacheKeyFromJsonArray(cacheArr, pos)
                cacheMap.setdefault(cacheKey, item)

        for idx, se in enumerate(sentences):
            if se.ref is not None:
                se.nametrans = str(se.name)
                se.namestrans = [str(x) for x in se.names]
                se.transby = "GPP-Reference"
                se.transraw = str(se.preproc)
                se.transview = str(se.preproc)
                se.transCompleted = True
                se.problemAnalyzeDisabled = True
                se.isRefPending = True
                self.recordSentenceDone(relStr, se, streamSuccess=False)
                continue

            if se.transCompleted:
                self.translator.postProcess(se)
                self.recordSentenceDone(relStr, se, streamSuccess=False)
                continue

            key = generateCacheKeyFromSentences(sentences, idx)
            cached = cacheMap.get(key)
            if cached is None:
                continue

            if isinstance(cached.get("other_info"), dict):
                merged = {str(k): str(v) for k, v in cached["other_info"].items()}
                merged.update(dict(se.otherinfo))
                se.otherinfo = merged

            if not hasSimpleRetranslKey(self.retranslKeys, cached):
                se.transby = str(cached.get("translated_by", ""))
                se.transraw = str(cached.get("translated_raw_text", ""))
                se.transCompleted = True
                self.translator.postProcess(se)
                self.recordSentenceDone(relStr, se, streamSuccess=False)
                continue

            if isinstance(cached.get("problems"), list):
                se.problems = [str(p) for p in cached["problems"]]

    def loadAgentState(self) -> None:
        self.fileNotesDir.mkdir(parents=True, exist_ok=True)
        if self.termLedgerPath.is_file():
            try:
                loaded = json.loads(self.termLedgerPath.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    self.termLedger = loaded
            except json.JSONDecodeError:
                self.termLedger = {}

        for relStr, relPath in self.relPathObjects.items():
            notePath = self.fileNotesDir / relPath
            if notePath.is_file():
                try:
                    loaded = json.loads(notePath.read_text(encoding="utf-8-sig"))
                    if isinstance(loaded, dict):
                        self.fileNotes[relStr] = loaded
                except json.JSONDecodeError:
                    continue

    def saveFileCache(self, relStr: str) -> None:
        relPath = self.relPathObjects[relStr]
        sentences = self.fileSentences[relStr]
        cacheArr = [sentenceToCacheItem(se) for se in sentences if se.transCompleted]
        atomicWriteJson(self.transCacheDir / relPath, cacheArr)
        self.savedCacheMap[relPath] = cacheArr

    def finalizeFileOutput(self, relStr: str) -> None:
        relPath = self.relPathObjects[relStr]
        if self.translator.m_reuseRepeatedBlocks:
            self.completedRepeatedFiles.add(relPath)
            return

        outBase = self.outputCacheDir if self.translator.m_splitFileEnabled else self.outputDir
        outPath = outBase / relPath
        rawList = self.fileRawJson[relStr]
        sentences = self.fileSentences[relStr]
        outList: list[dict[str, Any]] = []
        for se, origItem in zip(sentences, rawList):
            itemCopy = dict(origItem)
            itemCopy.pop("_gpp_ref_to", None)
            itemCopy.pop("_gpp_ref_by", None)
            itemCopy.pop("_gpp_ref_pending", None)
            if se.nameType == gpp.NameType.Single:
                itemCopy["name"] = str(se.nametrans)
            elif se.nameType == gpp.NameType.Multiple:
                itemCopy["names"] = [str(x) for x in se.namestrans]
            itemCopy["message"] = str(se.transview)
            if self.translator.m_outputWithSrc:
                itemCopy["src_msg"] = str(se.orig)
            outList.append(itemCopy)
        atomicWriteJson(outPath, outList)
        if self.translator.m_onFileProcessed is not None:
            self.translator.m_onFileProcessed(relPath)

    def syncBackToCppTranslator(self) -> None:
        """将内存缓存与重复块完成集合写回 C++ NormalJsonTranslator，供 resolveRepeatedBlockReferences 与 normalJsonAfterRun 使用。"""
        self.translator.m_savedTranslCacheMap = self.savedCacheMap
        self.translator.m_repeatedBlockCompletedRelFilePaths = self.completedRepeatedFiles

    def buildInputBlock(self, pending: list[Any]) -> str:
        isNovel = self.translator.m_transEngine in (gpp.TransEngine.ForNovelTsv,)
        lines: list[str] = []
        for se in pending:
            row: dict[str, Any] = {"id": int(se.index)}
            if not isNovel:
                speaker = getSentenceSpeaker(se)
                if speaker:
                    row["name"] = speaker
            row["src"] = str(se.preproc)
            lines.append(json.dumps(row, ensure_ascii=False))
        return "\n".join(lines)

    def buildGlossaryPrompt(self, pending: list[Any]) -> str:
        joined = "\n".join(f"{getSentenceSpeaker(se)}\n{se.orig}\n{se.preproc}" for se in pending)
        matched: list[DictEntry] = []
        seenOrg: set[str] = set()
        for entry in self.dictEntries:
            if not entry.org or entry.org in seenOrg:
                continue
            if entry.org in joined:
                seenOrg.add(entry.org)
                matched.append(entry)
        if not matched:
            return "None"
        rows = ["| src | dst | note |", "| --- | --- | --- |"]
        for entry in matched:
            rows.append(f"| {entry.org} | {entry.rep} | {entry.note} |")
        return "\n".join(rows)

    def buildKnownTermsExcerpt(self, relStr: str, inputBlock: str) -> str:
        if not self.termLedger:
            return "None"
        inputLower = inputBlock.lower()
        fileNoteLower = json.dumps(self.fileNotes.get(relStr, {}), ensure_ascii=False).lower()
        relevant: list[tuple[str, dict[str, Any]]] = []
        fallback: list[tuple[str, dict[str, Any]]] = []
        for term, entry in self.termLedger.items():
            if not isinstance(entry, dict):
                continue
            termLower = term.lower()
            dstLower = str(entry.get("dst", "")).lower()
            noteLower = str(entry.get("note", "")).lower()
            isRelevant = (
                (termLower and termLower in inputLower)
                or (termLower and termLower in fileNoteLower)
                or (dstLower and dstLower in fileNoteLower)
                or (noteLower and noteLower in fileNoteLower)
            )
            if isRelevant:
                relevant.append((term, entry))
            elif len(fallback) < self.searchResultLimit:
                fallback.append((term, entry))

        chosen = relevant if relevant else fallback
        if not chosen:
            return "None"
        rows = ["| src | dst | status | category | note |", "| --- | --- | --- | --- | --- |"]
        for term, entry in chosen:
            rows.append(
                f"| {term} | {entry.get('dst', '')} | {entry.get('status', 'tentative')} "
                f"| {entry.get('category', '')} | {entry.get('note', '')} |"
            )
        return "\n".join(rows)

    def buildUserPrompt(self, relStr: str, pending: list[Any]) -> str:
        inputBlock = self.buildInputBlock(pending)
        glossary = self.buildGlossaryPrompt(pending)
        knownTerms = self.buildKnownTermsExcerpt(relStr, inputBlock)
        problems: list[str] = []
        for se in pending:
            for prob in se.problems:
                probStr = str(prob)
                if probStr not in problems:
                    problems.append(probStr)
        problemText = "\n".join(problems) if problems else "None"

        prompt = str(self.translator.m_agentUserPrompt)
        targetLang = str(self.translator.m_targetLang)
        replacements = {
            "[AgentCurrentFile]": relStr,
            "[CurrentFile]": relStr,
            "[AgentChunkIdRange]": f"{int(pending[0].index)}-{int(pending[-1].index)}",
            "[TargetLang]": targetLang,
            "[AgentTargetLang]": targetLang,
            "[AgentProblemDescription]": problemText,
            "[AgentGlossary]": glossary,
            "[AgentKnownTerms]": knownTerms,
            "[AgentCurrentChunkJson]": inputBlock,
        }
        for placeholder, value in replacements.items():
            prompt = prompt.replace(placeholder, value)
        return prompt

    def buildNormalInputBlock(self, pending: list[Any]) -> str:
        """按 C++ NormalJsonTranslatorHelperTool::fillBlockAndMap 构造普通批次输入块。"""
        engine = self.translator.m_transEngine
        lines: list[str] = []
        if engine in (gpp.TransEngine.ForGalJson, gpp.TransEngine.ForNovelJson):
            for se in pending:
                row: dict[str, Any] = {"id": int(se.index)}
                if engine == gpp.TransEngine.ForGalJson and se.nameType != getattr(gpp.NameType, "None"):
                    row["name"] = getSentenceSpeaker(se)
                row["src"] = str(se.preproc)
                lines.append(json.dumps(row, ensure_ascii=False))
            return "\n".join(lines)
        if engine == gpp.TransEngine.ForGalTsv:
            for se in pending:
                speaker = "null" if se.nameType == getattr(gpp.NameType, "None") else getSentenceSpeaker(se)
                lines.append(f"{speaker}\t{se.preproc}\t{int(se.index)}")
            return "\n".join(lines)
        if engine == gpp.TransEngine.ForNovelTsv:
            for se in pending:
                lines.append(f"{se.preproc}\t{int(se.index)}")
            return "\n".join(lines)
        for se in pending:
            speaker = getSentenceSpeaker(se)
            lines.append(f"{speaker}:::::{se.preproc}" if speaker else str(se.preproc))
        return "\n".join(lines)

    def buildNormalBatchUserPrompt(
        self,
        relStr: str,
        pending: list[Any],
        useToolOutput: bool,
        mcpServerName: str = "",
    ) -> str:
        """按 C++ NormalJsonTranslator.Batch.cpp 占位符构造普通批次 UserPrompt。"""
        inputBlock = self.buildNormalInputBlock(pending)
        glossary = self.buildGlossaryPrompt(pending)
        problems: list[str] = []
        for se in pending:
            for prob in se.problems:
                probStr = str(prob)
                if probStr not in problems:
                    problems.append(probStr)
        problemText = "\n".join(problems) if problems else "None"

        prompt = str(self.translator.m_userPrompt)
        targetLang = str(self.translator.m_targetLang)
        replacements = {
            "[CurrentFile]": relStr,
            "[Problem Description]": problemText,
            "[RollingContext]": "None",
            "[Input]": inputBlock,
            "[TargetLang]": targetLang,
            "[Glossary]": glossary,
        }
        for placeholder, value in replacements.items():
            prompt = prompt.replace(placeholder, value)

        if useToolOutput:
            startId = int(pending[0].index)
            endId = int(pending[-1].index)
            prompt = (
                f"{prompt}\n\n"
                f"当前文件：`{relStr}`（句子 id {startId}-{endId}，共 {len(pending)} 句）。"
                f"请直接调用 `{mcpServerName}` 的 `submit_translations` 工具提交全部译文"
                "（不要在正文输出代码块）。"
            )
        return prompt

    def parseBatchTextResponse(self, responseText: str, pending: list[Any]) -> dict[int, str]:
        """按 C++ parseContent 规则从普通批次纯文本回复中解析 {id: dst}。"""
        content = responseText or ""
        for tag in ("</think>", "<end_think>"):
            pos = content.find(tag)
            if pos != -1:
                content = content[pos + len(tag) :]
        content = re.sub(r"<rolling_context>[\s\S]*?</rolling_context>", "", content)

        expectedIds = {int(se.index) for se in pending}
        parsed: dict[int, str] = {}
        engine = self.translator.m_transEngine

        if engine in (gpp.TransEngine.ForGalJson, gpp.TransEngine.ForNovelJson):
            for rawLine in content.splitlines():
                line = rawLine.strip()
                if not line.startswith("{"):
                    continue
                if line.endswith(","):
                    line = line[:-1].strip()
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict) or "id" not in item or "dst" not in item:
                    continue
                try:
                    sentId = int(item["id"])
                except (TypeError, ValueError):
                    continue
                dst = str(item["dst"])
                if sentId in expectedIds and sentId not in parsed and dst:
                    parsed[sentId] = dst
            return parsed

        if engine in (gpp.TransEngine.ForGalTsv, gpp.TransEngine.ForNovelTsv):
            header = "NAME\tDST\tID" if engine == gpp.TransEngine.ForGalTsv else "DST\tID"
            start = content.find(header)
            body = content[start + len(header) :] if start != -1 else content
            for rawLine in body.splitlines():
                line = rawLine.strip()
                if not line or "```" in line:
                    continue
                parts = line.split("\t")
                if engine == gpp.TransEngine.ForGalTsv and len(parts) >= 3:
                    dstPart, idPart = parts[1], parts[2]
                elif engine == gpp.TransEngine.ForNovelTsv and len(parts) >= 2:
                    dstPart, idPart = parts[0], parts[1]
                else:
                    continue
                try:
                    sentId = int(idPart.strip())
                except ValueError:
                    continue
                if sentId in expectedIds and sentId not in parsed and dstPart:
                    parsed[sentId] = dstPart
            return parsed

        lines = [ln for ln in content.strip().splitlines() if ln.strip() and not ln.strip().startswith("```")]
        if len(lines) == len(pending):
            for se, line in zip(pending, lines):
                dstLine = line
                if se.nameType != getattr(gpp.NameType, "None") and ":::::" in dstLine:
                    dstLine = dstLine.split(":::::", 1)[1]
                if dstLine:
                    parsed[int(se.index)] = dstLine
        return parsed

    def applyBatchTextTranslations(
        self,
        relStr: str,
        pending: list[Any],
        parsedMap: dict[int, str],
        modelLabel: str,
    ) -> int:
        """将普通批次纯文本解析结果写入 Sentence、执行 C++ postProcess 并原子保存缓存。"""
        committedCount = 0
        with self.stateLock:
            for se in pending:
                sentId = int(se.index)
                if se.transCompleted or sentId not in parsedMap:
                    continue
                normalizedDst = normalizeCommitText(parsedMap[sentId], str(se.preproc))
                se.transby = modelLabel
                se.transraw = normalizedDst
                se.transCompleted = True
                self.translator.postProcess(se)
                self.recordSentenceDone(relStr, se, streamSuccess=True)
                committedCount += 1
            if committedCount > 0:
                self.saveFileCache(relStr)
        return committedCount

    def resolveTargetFile(self, fileArg: str) -> str:
        cleaned = (fileArg or "").strip().replace("\\", "/")
        if cleaned:
            return cleaned
        if len(self.activeBatches) == 1:
            return next(iter(self.activeBatches.keys()))
        activeList = ", ".join(sorted(self.activeBatches.keys()))
        raise ValueError(
            f"当前有多个并发活动文件 ({activeList})，请在参数 `file` 中显式填写当前文件名。"
        )

    def executeReadTool(self, toolName: str, arguments: dict[str, Any]) -> dict[str, Any]:
        limitRaw = int(arguments.get("limit", 0) or 0)
        limit = self.searchResultLimit if limitRaw <= 0 else min(limitRaw, self.searchResultLimit)
        offset = max(0, int(arguments.get("offset", 0) or 0))

        if toolName == "list_files":
            spec = str(arguments.get("spec", "") or "").lower()
            matched = [f for f in self.knownRelFiles if not spec or spec in f.lower()]
            sliced = matched[offset : offset + limit]
            return {
                "files": [{"file": f, "lines": len(self.fileSentences[f])} for f in sliced],
                "offset": offset,
                "limit": limit,
                "total": len(matched),
            }

        if toolName == "read_file_note":
            targetFile = self.resolveTargetFile(str(arguments.get("file", "") or ""))
            return {"file": targetFile, "note": self.fileNotes.get(targetFile, {})}

        if toolName == "read_project_note":
            if self.projectNotePath is None or not self.projectNotePath.is_file():
                return {"available": False, "file": None, "content": ""}
            return {
                "available": True,
                "file": self.projectNotePath.name,
                "content": self.projectNotePath.read_text(encoding="utf-8-sig"),
            }

        isSearch = toolName.startswith("search_")
        domain = toolName[7:] if isSearch else toolName[5:]
        rows: list[dict[str, Any]] = []
        if domain in ("source", "cache"):
            reqFile = str(arguments.get("file", "") or "").strip()
            targetFiles = self.knownRelFiles if reqFile == "*" else [self.resolveTargetFile(reqFile)]
            for relStr in targetFiles:
                if relStr not in self.fileSentences:
                    raise ValueError(f"未知源文件: {relStr}")
                for se in self.fileSentences[relStr]:
                    if domain == "source":
                        rows.append({
                            "file": relStr,
                            "id": int(se.index),
                            "name": getSentenceSpeaker(se),
                            "src": str(se.preproc),
                        })
                    elif se.transCompleted:
                        rows.append({
                            "file": relStr,
                            "id": int(se.index),
                            "name": getSentenceSpeaker(se),
                            "src": str(se.preproc),
                            "dst": str(se.transraw),
                        })
        elif domain == "dictionary":
            for idx, entry in enumerate(self.dictEntries):
                rows.append({"file": "", "id": idx, "src": entry.org, "dst": entry.rep, "note": entry.note})
        elif domain == "terms":
            for idx, (term, entry) in enumerate(self.termLedger.items()):
                if not isinstance(entry, dict):
                    continue
                rows.append({
                    "file": "",
                    "id": idx,
                    "src": term,
                    "dst": entry.get("dst", ""),
                    "status": entry.get("status", "tentative"),
                    "category": entry.get("category", ""),
                    "note": entry.get("note", ""),
                })
        else:
            raise ValueError(f"未知检索域: {domain}")

        idFilter = {int(x) for x in arguments.get("ids", []) if str(x).lstrip("-").isdigit()}
        if idFilter:
            rows = [r for r in rows if int(r["id"]) in idFilter]

        if isSearch:
            query = str(arguments.get("query", "") or "").lower()
            matchFields = [str(f) for f in arguments.get("match_fields", []) if str(f)]
            ctxBefore = min(max(0, int(arguments.get("context_before", 0) or 0)), self.contextLinesLimit)
            ctxAfter = min(max(0, int(arguments.get("context_after", 0) or 0)), self.contextLinesLimit)

            matchedIndices: list[int] = []
            for pos, row in enumerate(rows):
                if not query:
                    matchedIndices.append(pos)
                    continue
                cols = matchFields if matchFields else [k for k in row if k not in ("file", "id")]
                if any(query in str(row.get(col, "")).lower() for col in cols):
                    matchedIndices.append(pos)

            if domain in ("source", "cache") and (ctxBefore > 0 or ctxAfter > 0):
                expandedSet: set[int] = set()
                for pos in matchedIndices:
                    baseFile = rows[pos]["file"]
                    for cur in range(max(0, pos - ctxBefore), min(len(rows), pos + ctxAfter + 1)):
                        if rows[cur]["file"] == baseFile:
                            expandedSet.add(cur)
                rows = [rows[pos] for pos in sorted(expandedSet)]
            else:
                rows = [rows[pos] for pos in matchedIndices]

        fieldsFilter = [str(f) for f in arguments.get("fields", []) if str(f)]
        total = len(rows)
        sliced = rows[offset : offset + limit]
        if fieldsFilter:
            projected: list[dict[str, Any]] = []
            for row in sliced:
                outRow: dict[str, Any] = {"file": row.get("file", ""), "id": row["id"]}
                for col in fieldsFilter:
                    if col in row:
                        outRow[col] = row[col]
                projected.append(outRow)
            sliced = projected

        return {"offset": offset, "limit": limit, "total": total, "rows": sliced}

    def handleMcpToolCall(self, toolName: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if toolName == "commit_translations":
            return self.applyCommit(
                fileArg=str(arguments.get("file", "") or ""),
                translations=list(arguments.get("translations", []) or []),
                termUpdates=list(arguments.get("term_updates", []) or []),
                agentSuggest=list(arguments.get("agent_suggest", []) or []),
                fileNotePatch=dict(arguments.get("file_note_patch", {}) or {}),
            )
        if toolName == "submit_translations":
            return self.applyCommit(
                fileArg=str(arguments.get("file", "") or ""),
                translations=list(arguments.get("translations", []) or []),
                termUpdates=[],
                agentSuggest=[],
                fileNotePatch={},
            )
        with self.stateLock:
            return self.executeReadTool(toolName, arguments)

    def applyCommit(
        self,
        fileArg: str,
        translations: list[dict[str, Any]],
        termUpdates: list[dict[str, Any]],
        agentSuggest: list[dict[str, Any]],
        fileNotePatch: dict[str, Any],
    ) -> dict[str, Any]:
        relStr = self.resolveTargetFile(fileArg)
        ctx = self.activeBatches.get(relStr)
        if ctx is None:
            activeList = ", ".join(sorted(self.activeBatches.keys()))
            return {
                "ok": False,
                "error": f"文件 `{relStr}` 当前没有待提交的活动批次（活动文件: {activeList}）。",
            }

        transMap: dict[int, str] = {}
        for item in translations:
            if not isinstance(item, dict):
                continue
            try:
                sentId = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            dst = str(item.get("dst", ""))
            if dst:
                transMap[sentId] = dst

        missingIds = [int(se.index) for se in ctx.pending if int(se.index) not in transMap]
        if missingIds:
            preview = ", ".join(str(x) for x in missingIds[:12])
            return {
                "ok": False,
                "error": f"提交结果缺少或为空的句子 id（共 {len(missingIds)} 条）: {preview}。请补全后重新调用 commit_translations。",
            }

        with self.stateLock:
            for se in ctx.pending:
                normalizedDst = normalizeCommitText(transMap[int(se.index)], str(se.preproc))
                se.transby = ctx.modelLabel
                se.transraw = normalizedDst
                se.transCompleted = True
                # 直接调用 C++ 原生 postProcess（含 PostDict/BetterLinebreakFix2/CheckTranslationMixup/ProblemAnalyzer）
                self.translator.postProcess(se)
                self.recordSentenceDone(relStr, se, streamSuccess=True)

            termUpdateCount = 0
            for termObj in termUpdates:
                if not isinstance(termObj, dict):
                    continue
                srcTerm = str(termObj.get("src", "")).strip()
                dstTerm = str(termObj.get("dst", "")).strip()
                if not srcTerm or not dstTerm:
                    continue
                existing = self.termLedger.get(srcTerm, {})
                if not isinstance(existing, dict):
                    existing = {}
                existing["dst"] = dstTerm
                if str(termObj.get("category", "")).strip():
                    existing["category"] = str(termObj["category"]).strip()
                if str(termObj.get("note", "")).strip():
                    existing["note"] = str(termObj["note"]).strip()
                status = str(termObj.get("status", "tentative")).strip()
                existing["status"] = status if status in ("tentative", "confirmed") else "tentative"
                self.termLedger[srcTerm] = existing
                termUpdateCount += 1
            if termUpdateCount > 0:
                atomicWriteJson(self.termLedgerPath, self.termLedger)

            if isinstance(fileNotePatch, dict):
                currentNote = self.fileNotes.setdefault(relStr, {})
                changed = False
                for key, val in fileNotePatch.items():
                    valStr = str(val).strip()
                    if valStr:
                        currentNote[str(key)] = valStr
                        changed = True
                if changed:
                    atomicWriteJson(self.fileNotesDir / self.relPathObjects[relStr], currentNote)

            suggestCount = 0
            touchedFiles: set[str] = set()
            for sugObj in agentSuggest:
                if not isinstance(sugObj, dict):
                    continue
                suggestion = str(sugObj.get("suggestion", "")).strip()
                if not suggestion:
                    continue
                targetFile = str(sugObj.get("file", "") or "").strip() or relStr
                try:
                    targetId = int(sugObj["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                targetList = self.fileSentences.get(targetFile)
                if targetList is None or not (0 <= targetId < len(targetList)):
                    continue
                targetSe = targetList[targetId]
                infoDict = dict(targetSe.otherinfo)
                oldSug = infoDict.get("gpp.agent.suggestion", "")
                infoDict["gpp.agent.suggestion"] = f"{oldSug}\n{suggestion}" if oldSug else suggestion
                targetSe.otherinfo = infoDict
                touchedFiles.add(targetFile)
                suggestCount += 1
            for extraFile in touchedFiles:
                if extraFile != relStr:
                    self.saveFileCache(extraFile)

            self.saveFileCache(relStr)
            ctx.committed = True
            ctx.committedCount = len(ctx.pending)
            ctx.termUpdateCount = termUpdateCount
            ctx.suggestCount = suggestCount

        return {
            "ok": True,
            "file": relStr,
            "committed": len(ctx.pending),
            "term_updates": termUpdateCount,
            "agent_suggest": suggestCount,
        }
