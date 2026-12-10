module;

#include "GPPMacros.hpp"
#ifdef RESHARPER_HIGHLIGHT
#include <proxy/proxy.h>
#endif

module NormalJsonTranslator;

import ConditionTool;
import NLPTool;
import Tool;
import ProjectConfig;

NAMESPACE_BEGIN(gpp)

namespace fs = std::filesystem;

NormalJsonTranslator::~NormalJsonTranslator()
{
    m_logger->info(gppTr(
        "NormalJsonTranslator.~NormalJsonTranslator",
        "所有任务已完成！NormalJsonTranslator 结束，总耗时 %1 秒")
        .arg(std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - m_startTimePoint)
            .count() / 1000.0, 0, 'f', 2)
        .toStdString());
}

NormalJsonTranslator::NormalJsonTranslator(
    const fs::path& projectDir,
    const std::shared_ptr<IController>& controller,
    const std::shared_ptr<spdlog::logger>& logger,
    const std::optional<fs::path>& inputDir,
    const std::optional<fs::path>& inputCacheDir,
    const std::optional<fs::path>& outputDir,
    const std::optional<fs::path>& outputCacheDir
) :
    m_controller(controller), m_logger(logger), m_projectDir(projectDir),
    m_luaManager(std::make_unique<LuaManager>(logger)), m_pythonManager(std::make_unique<PythonManager>(logger))
{
    m_logger->info(gppTr(
        "NormalJsonTranslator.NormalJsonTranslator",
        "GalTransl++ NormalJsonTranslator 启动...")
        .toStdString());

    m_inputDir = inputDir.value_or(m_projectDir / L"gt_input");
    m_inputCacheDir = inputCacheDir.value_or(L"cache" / m_projectDir.filename() / L"gt_input_cache");
    m_outputDir = outputDir.value_or(m_projectDir / L"gt_output");
    m_outputCacheDir = outputCacheDir.value_or(L"cache" / m_projectDir.filename() / L"gt_output_cache");
    m_transCacheDir = m_projectDir / transCacheDirName;
    m_otherCacheDir = m_projectDir / otherCacheDirName;
    m_nameTablePath = m_projectDir / L"NameTable.toml";
    m_rollingContextCachePath = m_otherCacheDir / L"rollingContextCache.json";
    m_agentRootDir = m_otherCacheDir / L"agent";
    m_agentTermLedgerPath = m_agentRootDir / L"term_ledger.json";
    m_agentFileNotesDir = m_agentRootDir / L"file_notes";
    try {
        if (fs::exists(m_rollingContextCachePath)) {
            parseJson(m_rollingContextCachePath).get_to(m_rollingContextCacheMap);
        }
        else {
            m_logger->debug(gppTr("NormalJsonTranslator.NormalJsonTranslator", "未找到 rolling context 缓存文件 [%1]")
                .arg(wide2Ascii(m_rollingContextCachePath))
                .toStdString());
        }
    }
    catch (...) {
        m_logger->error(gppTr("NormalJsonTranslator.NormalJsonTranslator", "读取 rolling context 缓存文件 [%1] 失败")
            .arg(wide2Ascii(m_rollingContextCachePath))
            .toStdString());
    }
}

void NormalJsonTranslator::normalJsonInit()
{
    const fs::path configPath = m_projectDir / L"Config.toml";
    try {
        const auto configData = parseToml(configPath);

        const std::string& transEngineStr = configData.at("plugins").at("transEngine").asString();
        if (const auto it = names2TransEngine.find(transEngineStr); it != names2TransEngine.end()) {
            m_transEngine = it->second;
        }
        else {
            throw std::runtime_error(gppTr(
                "NormalJsonTranslator.normalJsonInit",
                "无效的 TransEngine: %1")
                .arg(transEngineStr)
                .toStdString());
        }

        const auto pluginConfigData = parseToml(filePluginConfigPath / L"NormalJson.toml");
        m_outputWithSrc = parsePluginToml<bool>(configData, pluginConfigData, "plugins.NormalJson.outputWithSrc");
        m_outputWithRefInfo = parsePluginToml<bool>(configData, pluginConfigData, "plugins.NormalJson.outputWithRefInfo");

        const auto settings = readTranslationSettings(configData);
        m_batchSize = settings.batchSize;
        m_threadsNum = settings.threadsNum;
        m_nameTransBatchSize = settings.nameTransBatchSize;
        m_sortMethod = settings.sortMethod;
        m_targetLang = settings.targetLang;
        m_splitFileMethod = settings.splitFileMethod;
        m_problemOverviewFormat = settings.problemOverviewFormat;
        m_splitFileNum = settings.splitFileNum;
        m_reuseRepeatedBlocks = settings.reuseRepeatedBlocks;
        m_repeatedBlockMinSize = settings.repeatedBlockMinSize;
        m_cacheSearchDistance = settings.cacheSearchDistance;
        m_saveCacheInterval = settings.saveCacheInterval;
        m_keepPreviousOtherInfo = settings.keepPreviousOtherInfo;
        m_linebreakSymbol = settings.linebreakSymbol;
        m_maxRequestCount = settings.maxRequestCount;
        m_inputBlockMaxLines = settings.inputBlockMaxLines;
        m_problemMaxLines = settings.problemMaxLines;
        m_glossaryMaxLines = settings.glossaryMaxLines;
        m_smartRetry = settings.smartRetry;
        m_smartRetryImageInput = settings.smartRetryImageInput;
        m_smartRetryImageFont = settings.smartRetryImageFont;
        m_checkQuota = settings.checkQuota;
        m_retransAllWhenFail = settings.retransAllWhenFail;
        m_agentEnabled = settings.agentEnabled;
        m_agentAllowPython = settings.agentAllowPython;
        m_agentMaxTurnsPerChunk = settings.agentMaxTurnsPerChunk;
        m_agentSearchResultLimit = settings.agentSearchResultLimit;
        m_agentContextLinesLimit = settings.agentContextLinesLimit;
        fs::path projectNotePath = ascii2Wide(settings.projectNotePath);
        if (projectNotePath.is_relative()) {
            projectNotePath = m_projectDir / projectNotePath;
        }
        if (fs::exists(projectNotePath)) {
            m_agentProjectNotePath = fs::canonical(projectNotePath);
            m_logger->info(gppTr(
                "NormalJsonTranslator.normalJsonInit",
                "ProjectNote 路径已注册: [%1]")
                .arg(wide2Ascii(m_agentProjectNotePath.value()))
                .toStdString());
        }
        if (m_agentEnabled)
        {
            if (!supportsTransAgent(m_transEngine))
            {
                m_agentEnabled = false;
                m_logger->warn(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                        "Agent 模式在 TransEngine %1 下已自动关闭")
                    .arg(transEngineStr)
                    .toStdString());
            }
            else {
                m_logger->info(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                    "Agent 模式已启用")
                    .toStdString());
            }
        }

        validateTranslationSettings(settings, m_agentEnabled);

        m_usePreDictInName = tomlkit::findOr(configData, "dictionary", "usePreDictInName", false);
        m_usePostDictInName = tomlkit::findOr(configData, "dictionary", "usePostDictInName", false);
        m_usePreDictInMsg = tomlkit::findOr(configData, "dictionary", "usePreDictInMsg", true);
        m_usePostDictInMsg = tomlkit::findOr(configData, "dictionary", "usePostDictInMsg", true);
        m_useGptDictToReplaceName = tomlkit::findOr(configData, "dictionary", "useGPTDictToReplaceName", false);
        auto resolveDictPathsFunc = [&](const std::string& dictType)
            {
                std::vector<fs::path> paths;
                for (const auto& file : resolveProjectDictionaries(m_projectDir, configData, dictType))
                {
                    if (file.exists) {
                        paths.push_back(file.path);
                    }
                    else {
                        m_logger->warn(gppTr("NormalJsonTranslator.normalJsonInit",
                            "未找到字典文件 [%1]，已忽略").arg(file.name).toStdString());
                    }
                }
                return paths;
            };

        auto loadDictsFunc = [&]<typename DictionaryType>(const std::string& dictType, DictionaryType& dict)
            {
                for (const fs::path& dictPath : resolveDictPathsFunc(dictType)) {
                    const fs::path canonicalPath = fs::canonical(dictPath);
                    dict->loadFromFile(canonicalPath);
                    if (dictType == "gpt") {
                        if (!std::ranges::contains(m_gptDictionaryPaths, canonicalPath)) {
                            m_gptDictionaryPaths.push_back(canonicalPath);
                        }
                    }
                }
                dict->sort();
            };

        m_preDictionary = std::make_unique<NormalDictionary>(m_projectDir, m_luaManager, m_pythonManager, m_logger);
        loadDictsFunc("pre", m_preDictionary);

        if (m_transEngine == TransEngine::DumpName) {
            return;
        }

        // 这些模式需要初始化 Api 池和提示词。
        if (m_transEngine != TransEngine::Rebuild && m_transEngine != TransEngine::ShowNormal) {
            m_apiStrategy = tomlkit::findOr(configData, "backend", "apiStrategy", "random");
            if (!m_skipApiCheck && m_apiStrategy != "random" && m_apiStrategy != "fallback") {
                throw std::invalid_argument(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                    "apiStrategy 必须为 random 或 fallback")
                    .toStdString());
            }
            int apiTimeOutSecond = tomlkit::findOr(configData, "backend", "apiTimeout", 300);
            m_apiTimeOutMs = apiTimeOutSecond * 1000;

            if (m_skipApiCheck) {
                m_apiPool = std::make_unique<ApiPool>(m_logger);
            }
            else {
                std::vector<TranslationApi> apis;
                for (auto& entry : readProjectApis(configData, m_transEngine, m_agentEnabled,
                    [&](const std::string& message) { m_logger->warn(message); }))
                {
                    apis.insert_range(apis.end(), std::move(entry.tokens));
                }
                if (apis.empty()) {
                    throw std::invalid_argument(gppTr(
                        "NormalJsonTranslator.normalJsonInit",
                        "找不到可用的 Api key")
                        .toStdString());
                }
                else {
                    m_apiPool = std::make_unique<ApiPool>(m_logger);
                    m_apiPool->loadApis(std::move(apis));
                }
            }

            auto prompts = readProjectPrompts(m_projectDir, m_transEngine, m_agentEnabled);
            if (m_agentEnabled) {
                m_agentSystemPrompt = std::move(prompts.system.text);
                m_agentUserPrompt = std::move(prompts.user.text);
            }
            else {
                m_systemPrompt = std::move(prompts.system.text);
                m_userPrompt = std::move(prompts.user.text);
            }
        }

        std::vector<std::string> allTextPlugins;
        if (m_transEngine != TransEngine::NameTrans) {
            // TODO: 未来大版本更新中可移除 textPlugins 内混写自定义脚本插件的兼容，仅允许内置插件在 textPlugins、脚本在 customTextPlugins
            allTextPlugins = tomlkit::findOr(configData, "plugins", "textPlugins", std::vector<std::string>{});
            if (const auto customTextPluginsOpt = tomlkit::findOptional<std::vector<std::string>>(
                configData, "plugins", "customTextPlugins"))
            {
                allTextPlugins.insert(allTextPlugins.end(),
                    customTextPluginsOpt->begin(), customTextPluginsOpt->end());
            }

            // 普通翻译路径需要分词和文本插件。
            const std::string tokenizerBackend = tomlkit::findOr(configData, "common", "tokenize", "backend", "MeCab");
            if (tokenizerBackend == "MeCab") {
                const std::string mecabDictDir = tomlkit::findOr(configData, "common", "tokenize", "mecabDictDir",
                    "BaseConfig/mecab/mecab-ipadic-utf8");
                m_logger->info(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                    "已配置 MeCab 分词器，首次使用时加载")
                    .toStdString());
                m_tokenizeSourceLangFunc = getMeCabTokenizeFunc(mecabDictDir, m_logger);
            }
            else if (tokenizerBackend == "spaCy") {
                const std::string spaCyModelName = tomlkit::findOr(configData, "common", "tokenize", "spaCyModelName",
                    "ja_core_news_lg");
                m_logger->info(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                    "已配置 spaCy 分词器，首次使用时加载")
                    .toStdString());
                m_tokenizeSourceLangFunc = getPythonNLPTokenizeFunc({ "click", "spacy" }, "tokenizer_spacy",
                    spaCyModelName, m_logger);
            }
            else if (tokenizerBackend == "Stanza") {
                const std::string stanzaLang = tomlkit::findOr(configData, "common", "tokenize", "stanzaLang", "ja");
                m_logger->info(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                    "已配置 Stanza 分词器，首次使用时加载")
                    .toStdString());
                m_tokenizeSourceLangFunc = getPythonNLPTokenizeFunc({ "stanza" }, "tokenizer_stanza",
                    stanzaLang, m_logger);
            }
            else {
                throw std::invalid_argument(gppTr(
                    "NormalJsonTranslator.normalJsonInit",
                    "无效的 tokenizerBackend: %1")
                    .arg(tokenizerBackend)
                    .toStdString());
            }

            if (!allTextPlugins.empty()) {
                registerPlugins(m_textPlugins, allTextPlugins, m_projectDir, m_otherCacheDir,
                    m_pythonManager, m_luaManager, m_logger, configData, true);
            }
        }
        else {
            m_gptDictionary = std::make_unique<GptDictionary>(
                m_projectDir, m_otherCacheDir, m_tokenizeSourceLangFunc,
                m_luaManager, m_pythonManager, m_logger
            );
            loadDictsFunc("gpt", m_gptDictionary);
        }

        // 需要翻译中后处理的模式会在这里补齐字典、插件和问题分析器。
        if (m_transEngine != TransEngine::ShowNormal && m_transEngine != TransEngine::GenDict && m_transEngine != TransEngine::NameTrans) {
            m_gptDictionary = std::make_unique<GptDictionary>(
                m_projectDir, m_otherCacheDir, m_tokenizeSourceLangFunc,
                m_luaManager, m_pythonManager, m_logger
            );
            loadDictsFunc("gpt", m_gptDictionary);
            m_postDictionary = std::make_unique<NormalDictionary>(m_projectDir, m_luaManager, m_pythonManager, m_logger);
            loadDictsFunc("post", m_postDictionary);

            if (!allTextPlugins.empty()) {
                registerPlugins(m_textPlugins, allTextPlugins, m_projectDir, m_otherCacheDir,
                    m_pythonManager, m_luaManager, m_logger, configData, false);
            }

            const std::string punctSet = tomlkit::findOr(configData, "problemAnalyze", "punctSet",
                "（()）：:*[]{}<>『』「」“”;；'/\\");
            const std::string codePage = tomlkit::findOr(configData, "problemAnalyze", "codePage", "gbk");
            const double langProbability = tomlkit::findOr(configData, "problemAnalyze", "langProbability", 0.94);
            m_problemAnalyzer = std::make_unique<ProblemAnalyzer>(m_gptDictionary, m_targetLang, punctSet,
                codePage, langProbability, m_logger);
            struct ProblemRuleDefault
            {
                const char* key;
                bool enabled;
                const char* base;
                const char* check;
            };
            for (const ProblemRuleDefault& problemDefault : {
                ProblemRuleDefault{ "HighFrequency", false, "orig", "transview" },
                ProblemRuleDefault{ "PunctuationMismatch", true, "orig", "transview" },
                ProblemRuleDefault{ "LinebreakLost", true, "orig", "transview" },
                ProblemRuleDefault{ "LinebreakAdded", true, "orig", "transview" },
                ProblemRuleDefault{ "LongerThanSource", false, "orig", "transview" },
                ProblemRuleDefault{ "StrictlyLongerThanSource", false, "orig", "transview" },
                ProblemRuleDefault{ "DictionaryUnused", true, "preproc", "transview" },
                ProblemRuleDefault{ "JapaneseRemains", true, "orig", "transview" },
                ProblemRuleDefault{ "LatinIntroduced", false, "orig", "transview" },
                ProblemRuleDefault{ "HangulIntroduced", true, "preproc", "transview" },
                ProblemRuleDefault{ "TraditionalChineseIntroduced", true, "orig", "transview" },
                ProblemRuleDefault{ "NotTargetLanguage", false, "orig", "transview" },
                ProblemRuleDefault{ "InvalidCharacter", false, "orig", "transview" }
                })
            {
                m_problemAnalyzer->setProblemRule(
                    problemDefault.key,
                    tomlkit::findOr(configData, "problemAnalyze", problemDefault.key, "enable", problemDefault.enabled),
                    tomlkit::findOr(configData, "problemAnalyze", problemDefault.key, "base", problemDefault.base),
                    tomlkit::findOr(configData, "problemAnalyze", problemDefault.key, "check", problemDefault.check)
                );
            }

            const auto retranslKeysOpt =
                tomlkit::findOptional<tomlkit::Item>(configData, "problemAnalyze", "retranslKeys");
            if (retranslKeysOpt.has_value()) {
                if (!retranslKeysOpt->isArray()) {
                    throw tomlkit::TypeError("Expected TOML array for problemAnalyze.retranslKeys");
                }
                for (const auto& elem : retranslKeysOpt.value()) {
                    if (elem.isString()) {
                        GppConditionPattern pattern;
                        pattern.conditionTarget = CachePart::Problems;
                        pattern.conditionReg.setPattern(elem.asString()).setModifier(defaultRegCompileModifier).compile();
                        if (!pattern.conditionReg) {
                            throw std::runtime_error(gppTr(
                                "NormalJsonTranslator.normalJsonInit",
                                "retranslKeys 正则表达式 `%1` 编译失败")
                                .arg(elem.asString())
                                .toStdString());
                        }
                        GPPCondition cond{ std::move(pattern) };
                        CheckSeCondNormalFunc checkFunc = [condr = std::move(cond)](Sentence* se) -> bool
                        {
                            return checkGppCondition(condr, se);
                        };
                        m_retranslKeys.push_back(std::move(checkFunc));
                    }
                    else if (elem.isArray() || elem.isTable()) {
                        CheckSeCondNormalFunc checkFunc = getCheckSeCondFunc(elem, m_projectDir, m_pythonManager, m_luaManager, m_logger);
                        m_retranslKeys.push_back(std::move(checkFunc));
                    }
                    else {
                        throw std::invalid_argument(gppTr(
                            "NormalJsonTranslator.normalJsonInit",
                            "retranslKeys 的元素必须是字符串、表或表数组")
                            .toStdString());
                    }
                }
            }

            const auto skipProblemsOpt =
                tomlkit::findOptional<tomlkit::Item>(configData, "problemAnalyze", "skipProblems");
            if (skipProblemsOpt.has_value()) {
                if (!skipProblemsOpt->isArray()) {
                    throw tomlkit::TypeError("Expected TOML array for problemAnalyze.skipProblems");
                }
                for (const auto& elem : skipProblemsOpt.value()) {
                    if (elem.isString()) {
                        m_skipProblems.emplace_back(jpc::Regex(elem.asString(), defaultRegCompileModifier), std::nullopt);
                    }
                    else if (elem.isArray() && elem.size() > 0) {
                        if (!elem[0].isString()) {
                            throw std::invalid_argument(gppTr(
                                "NormalJsonTranslator.normalJsonInit",
                                "skipProblems 的内联表数组第一个元素必须是字符串")
                                .toStdString());
                        }
                        jpc::Regex pattern(elem[0].asString(), defaultRegCompileModifier);
                        if (elem.size() == 1) {
                            m_skipProblems.push_back({ std::move(pattern), std::nullopt });
                        }
                        else {
                            CheckSkipProblemCondFunc checkSkipFunc = getCheckSeCondFunc<std::string_view>
                                (elem, m_projectDir, m_pythonManager, m_luaManager, m_logger);
                            m_skipProblems.push_back({ std::move(pattern), std::move(checkSkipFunc) });
                        }
                    }
                    else {
                        throw std::invalid_argument(gppTr(
                            "NormalJsonTranslator.normalJsonInit",
                            "skipProblems 的元素必须是字符串或表数组")
                            .toStdString());
                    }
                }
            }

        }
    }
    catch (const tomlkit::Exception& e) {
        throw std::runtime_error(gppTr("NormalJsonTranslator.normalJsonInit", "项目配置文件解析失败: %1")
            .arg(e.what())
            .toStdString());
    }
}

void NormalJsonTranslator::recordSentenceDoneHelper(const fs::path& relInputPath, const Sentence& se, bool addToRuntimeTransSuccessStream) const
{
    m_controller->updateBar();
    if (m_transEngine != TransEngine::Rebuild && m_transEngine != TransEngine::ShowNormal) {
        m_controller->recordFileSentenceDone(wide2Ascii(relInputPath), !se.problems.empty());
        if (addToRuntimeTransSuccessStream &&
            !std::ranges::contains(se.problems, gppTr(
            "NormalJsonTranslator.postProcess",
            "翻译失败").toStdString()))
        {
            RuntimeTransSuccessEvent event;
            event.filename = wide2Ascii(relInputPath);
            event.index = se.index;
            if (se.nameType == NameType::Single) {
                event.speakers.push_back(se.nametrans);
            }
            else if (se.nameType == NameType::Multiple) {
                event.speakers = se.namestrans;
            }
            event.problems = se.problems;
            event.sourcePreview = se.preproc;
            event.translationPreview = se.transraw;
            event.transby = se.transby;
            m_controller->recordRuntimeTransSuccess(std::move(event));
        }
    }
}

void NormalJsonTranslator::preProcess(Sentence* se)
{
    se->preproc = se->orig;

    for (auto& plugin : m_textPlugins) {
        plugin->dPreRun(se);
    }

    if (se->nameType != NameType::None && m_usePreDictInName) {
        if (se->nameType == NameType::Single) {
            se->name = m_preDictionary->doReplace(se, CachePart::Name);
        }
        else {
            for (auto& name : se->names) {
                se->name = std::move(name);
                name = m_preDictionary->doReplace(se, CachePart::Name);
            }
        }
    }

    if (m_linebreakSymbol == "auto") {
        if (se->preproc.contains("<br>")) {
            se->linebreak = "<br>";
        }
        else if (se->preproc.contains("\\r\\n")) {
            se->linebreak = "\\r\\n";
        }
        else if (se->preproc.contains("\\n:")) {
            se->linebreak = "\\n:";
        }
        else if (se->preproc.contains("\\n")) {
            se->linebreak = "\\n";
        }
        else if (se->preproc.contains("\\r")) {
            se->linebreak = "\\r";
        }
        else if (se->preproc.contains("\r\n")) {
            se->linebreak = "\r\n";
        }
        else if (se->preproc.contains("\n")) {
            se->linebreak = "\n";
        }
        else if (se->preproc.contains("\r")) {
            se->linebreak = "\r";
        }
        else if (se->preproc.contains("[r][n]")) {
            se->linebreak = "[r][n]";
        }
        else if (se->preproc.contains("[n]")) {
            se->linebreak = "[n]";
        }
        else if (se->preproc.contains("[r]")) {
            se->linebreak = "[r]";
        }
    }
    else {
        se->linebreak = m_linebreakSymbol;
    }
    if (!se->linebreak.empty()) {
        replaceStrInplace(se->preproc, se->linebreak, "<br>");
    }
    replaceStrInplace(se->preproc, "\t", "<tab>");
    if (m_usePreDictInMsg) {
        se->preproc = m_preDictionary->doReplace(se, CachePart::Preproc);
    }

    for (auto& plugin : m_textPlugins) {
        plugin->preRun(se);
    }
}

void NormalJsonTranslator::postProcess(Sentence* se)
{
    se->nametrans = se->name;
    se->namestrans = se->names;
    se->problems.clear();
    se->transview = se->transraw;

    if (se->transview.starts_with("(Failed to translate)")) {
    	se->problems.push_back(gppTr("NormalJsonTranslator.postProcess", "翻译失败").toStdString());
        se->problemAnalyzeDisabled = true;
    }
    if (se->transview.starts_with("(GPPCProblem:")) {
        if (const size_t pos = se->transview.find(')'); pos != std::string::npos) {
            se->problems.push_back(std::format("GPPCProblem:{}", std::string_view(se->transview.data() + 13, pos - 13)));
            se->transview = se->transview.substr(pos + 1);
        }
    }
    else if (se->transview.contains("GPPCProblem")) {
        se->problems.push_back(gppTr("NormalJsonTranslator.postProcess", "错误的 GPPCProblem 格式")
            .toStdString());
    }

    for (auto& plugin : m_textPlugins) {
        plugin->postRun(se);
    }

    if (m_usePostDictInMsg) {
        se->transview = m_postDictionary->doReplace(se, CachePart::Transview);
    }
    replaceStrInplace(se->transview, "<tab>", "\t");
    if (!se->linebreak.empty()) {
        replaceStrInplace(se->transview, "<br>", se->linebreak);
    }

    auto replaceName = [&]()
        {
            if (m_useGptDictToReplaceName) {
                se->nametrans = m_gptDictionary->doReplace(se, CachePart::NameTrans);
            }
            if (!se->nametrans.empty()) {
                const auto it = m_nameMap.find(se->nametrans);
                if (it != m_nameMap.end() && !it->second.empty()) {
                    se->nametrans = it->second;
                }
            }
            if (m_usePostDictInName) {
                se->nametrans = m_postDictionary->doReplace(se, CachePart::NameTrans);
            }
        };

    if (se->nameType != NameType::None) {
        if (se->nameType == NameType::Single) {
            replaceName();
        }
        else {
            for (auto& nametrans : se->namestrans) {
                se->nametrans = std::move(nametrans);
                replaceName();
                nametrans = std::move(se->nametrans);
            }
        }
    }

    for (auto& plugin : m_textPlugins) {
        plugin->dPostRun(se);
    }

    if (!se->problemAnalyzeDisabled) {
        m_problemAnalyzer->analyze(se);
    }

    std::erase_if(se->problems, [&](const std::string& problem)
        {
            return std::ranges::any_of(m_skipProblems, [&](const SkipProblemCondition& skipProblemCondition)
                {
                    const bool problemMatch = checkString(skipProblemCondition.first, problem);
                    if (!problemMatch) {
                        return false;
                    }
                    if (!skipProblemCondition.second.has_value()) {
                        return true;
                    }
                    return skipProblemCondition.second.value()(se, problem);
                });
        });
}

NAMESPACE_END(gpp)
