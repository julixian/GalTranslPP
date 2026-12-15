module;

#include "GPPMacros.hpp"

module NormalJsonTranslator;

import NormalJsonTranslatorHelperTool;
import TextImageRenderer;
import Tool;

NAMESPACE_BEGIN(gpp)

namespace fs = std::filesystem;

namespace {

void appendTaggedImageSection(std::string& dst, std::string_view tag, std::string_view body)
{
    if (!dst.empty()) {
        dst += "\n\n";
    }
    dst += '<';
    dst += tag;
    dst += ">\n";
    dst += body;
    if (!body.ends_with('\n')) {
        dst += '\n';
    }
    dst += "</";
    dst += tag;
    dst += '>';
}

std::string resolveSmartRetryImageFont(const fs::path& projectDir, std::string_view configuredFont)
{
    while (!configuredFont.empty() && (configuredFont.front() == ' ' || configuredFont.front() == '\t'
        || configuredFont.front() == '\r' || configuredFont.front() == '\n')) {
        configuredFont.remove_prefix(1);
    }
    while (!configuredFont.empty() && (configuredFont.back() == ' ' || configuredFont.back() == '\t'
        || configuredFont.back() == '\r' || configuredFont.back() == '\n')) {
        configuredFont.remove_suffix(1);
    }
    if (configuredFont.empty()) {
        return {};
    }
    const fs::path candidate(ascii2Wide(configuredFont));
    if (candidate.is_relative()) {
        std::error_code ec;
        const fs::path underProject = projectDir / candidate;
        if (fs::is_regular_file(underProject, ec) && !ec) {
            const fs::path absPath = fs::absolute(underProject, ec);
            return wide2Ascii(ec ? underProject : absPath);
        }
    }
    return std::string(configuredFont);
}

} // namespace

bool NormalJsonTranslator::translateBatch(const fs::path& relInputPath, std::span<Sentence*> batch, std::string& rollingContext,
    int& recursionIndex, int& recursionCount, int threadId, int batchIndex)
{
    for (Sentence* se : batch) {
        if (se->preproc.empty()) {
            se->transCompleted = true;
        }
    }

    int requestCount = 0;
    std::string glossary = m_gptDictionary->generatePrompt(batch, m_transEngine);
    const std::string batchIndexLog = recursionCount == 0
        ? std::format("{}", batchIndex)
        : std::format("{}-({}/{})", batchIndex, recursionIndex, recursionCount);


    while (requestCount < m_maxRequestCount) {
        if (m_controller->shouldStop()) {
            return false;
        }

        std::vector<Sentence*> batchToTransThisRound = batch
            | std::views::filter([](Sentence* se) { return !se->transCompleted; })
            | std::ranges::to<std::vector>();

        if (batchToTransThisRound.empty()) {
            return true;
        }

        const int splitRequestCount = m_smartRetryImageInput ? 3 : 2;
        const int clearContextRequestCount = m_smartRetryImageInput ? 4 : 3;

        if (m_smartRetry && requestCount == splitRequestCount && batchToTransThisRound.size() > 1) {
            m_logger->warn(gppTr(
                "NormalJsonTranslator.translateBatch",
                "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 开始对半拆分句子重新请求...")
                .arg(threadId)
                .arg(wide2Ascii(relInputPath))
                .arg(batchIndexLog)
                .arg(requestCount + 1)
                .toStdString());

            const size_t mid = batchToTransThisRound.size() / 2;
            std::span<Sentence*> batchToTransThisRoundSpan(batchToTransThisRound);
            std::span<Sentence*> firstHalf = batchToTransThisRoundSpan.subspan(0, mid);
            std::span<Sentence*> secondHalf = batchToTransThisRoundSpan.subspan(mid);

            recursionCount += 2;
            ++recursionIndex;
            bool firstOk = translateBatch(relInputPath, firstHalf, rollingContext,
                                          recursionIndex, recursionCount, threadId, batchIndex);
            ++recursionIndex;
            bool secondOk = translateBatch(relInputPath, secondHalf, rollingContext,
                                           recursionIndex, recursionCount, threadId, batchIndex);

            return firstOk && secondOk;
        }
        else if (m_smartRetry && requestCount == clearContextRequestCount) {
            m_logger->warn(gppTr(
                "NormalJsonTranslator.translateBatch",
                "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 清空上下文后再次尝试...")
                .arg(threadId)
                .arg(wide2Ascii(relInputPath))
                .arg(batchIndexLog)
                .arg(requestCount + 1)
                .toStdString());
            rollingContext.clear();
        }

        const std::string inputProblems = std::ranges::fold_left(
            batchToTransThisRound
                | std::views::transform([](Sentence* se) { return se->problems; })
                | std::views::join,
            std::string{},
            [](const auto& acc, const auto& value)
            {
                if (!acc.contains(value)) {
                    return acc + value + "\n";
                }
                return acc;
            }
        );

        std::string inputBlock;
        absl::flat_hash_map<int, Sentence*> id2SentenceMap; // TSV/JSON 解析需要的索引表
        fillBlockAndMap(batchToTransThisRound, inputBlock, m_transEngine, &id2SentenceMap);
        const std::string inputLogBlock = limitLogLines(inputBlock, m_inputBlockMaxLines);

        std::string logBlock;
        if (!inputProblems.empty()) {
            logBlock += "\nProblems:\n" + limitLogLines(inputProblems, m_problemMaxLines);
        }
        if (m_logger->should_log(spdlog::level::debug) && !rollingContext.empty()) {
            logBlock += "\nRollingContext:\n" + rollingContext + "\n";
        }
        if (!glossary.empty()) {
            logBlock += "\nDict:\n" + limitLogLines(glossary, m_glossaryMaxLines);
        }
        logBlock += "\ninputBlock:\n" + inputLogBlock;
        m_logger->info(gppTr("NormalJsonTranslator.translateBatch",
            "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 开始翻译，剩余 %5 句:\n%6")
            .arg(threadId)
            .arg(wide2Ascii(relInputPath))
            .arg(batchIndexLog)
            .arg(requestCount + 1)
            .arg(batchToTransThisRound.size())
            .arg(logBlock)
            .toStdString());


        const bool useImageInput = m_smartRetry && m_smartRetryImageInput && requestCount >= 2;
        const bool hasRollingContext = !rollingContext.empty();
        std::vector<std::vector<std::uint8_t>> pngPages;
        bool imageInputActive = false;
        if (useImageInput) {
            std::string imageText;
            if (hasRollingContext) {
                appendTaggedImageSection(imageText, "rolling_context", rollingContext);
            }
            appendTaggedImageSection(imageText, "input", inputBlock);
            TextImageRenderOptions renderOptions;
            renderOptions.preferredFont = resolveSmartRetryImageFont(m_projectDir, m_smartRetryImageFont);
            std::string fontWarning;
            auto rendered = renderTextToPngPages(imageText, renderOptions, &fontWarning);
            if (!fontWarning.empty() && !m_smartRetryImageFontWarned.exchange(true)) {
                m_logger->warn(gppTr(
                    "NormalJsonTranslator.translateBatch",
                    "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 图片替换字体警告（后续同类提示不再重复）: %5")
                    .arg(threadId)
                    .arg(wide2Ascii(relInputPath))
                    .arg(batchIndexLog)
                    .arg(requestCount + 1)
                    .arg(fontWarning)
                    .toStdString());
            }
            if (rendered && !rendered->empty()) {
                pngPages = std::move(*rendered);
                imageInputActive = true;
                m_logger->info(gppTr(
                    "NormalJsonTranslator.translateBatch",
                    "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 智能重试已启用图片替换输入，共渲染 %5 张图片")
                    .arg(threadId)
                    .arg(wide2Ascii(relInputPath))
                    .arg(batchIndexLog)
                    .arg(requestCount + 1)
                    .arg(pngPages.size())
                    .toStdString());
            }
            else {
                m_logger->warn(gppTr(
                    "NormalJsonTranslator.translateBatch",
                    "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 图片替换输入渲染失败，本次回退为纯文本发送: %5")
                    .arg(threadId)
                    .arg(wide2Ascii(relInputPath))
                    .arg(batchIndexLog)
                    .arg(requestCount + 1)
                    .arg(rendered ? std::string("empty page list") : rendered.error())
                    .toStdString());
            }
        }

        constexpr std::string_view kImagePlaceholder = "(provided in the attached image)";
        const std::string rollingContextValue = !hasRollingContext
            ? "None"
            : (imageInputActive ? std::string(kImagePlaceholder) : rollingContext);
        const std::string inputValue = imageInputActive ? std::string(kImagePlaceholder) : inputBlock;

        std::string systemPrompt = m_systemPrompt;
        std::string promptReq = m_userPrompt;
        // 普通 batch 的两种提示词共用批次占位符，使用副本避免改写下一批的模板。
        const std::string relInputPathStr = wide2Ascii(relInputPath);
        for (std::string* prompt : {&systemPrompt, &promptReq}) {
            replaceStrInplace(*prompt, "[CurrentFile]", relInputPathStr);
            replaceStrInplace(*prompt, "[Problem Description]", inputProblems.empty() ? "None" : inputProblems);
            replaceStrInplace(*prompt, "[RollingContext]", rollingContextValue);
            replaceStrInplace(*prompt, "[Input]", inputValue);
            replaceStrInplace(*prompt, "[TargetLang]", m_targetLang);
            replaceStrInplace(*prompt, "[Glossary]", glossary.empty() ? "None" : glossary);
        }

        if (imageInputActive) {
            const std::string_view partsDesc = hasRollingContext
                ? "the <rolling_context> and <input> contents are"
                : "the <input> content is";
            while (!promptReq.empty() && (promptReq.back() == '\n' || promptReq.back() == '\r' || promptReq.back() == ' ')) {
                promptReq.pop_back();
            }
            promptReq += std::format(
                "\n\nNote: {} provided as {} attached image(s), in reading order. "
                "Read them carefully, preserve every ID, tag, and symbol verbatim as shown, "
                "and reply in plain text in the required output format.",
                partsDesc, pngPages.size());
        }

        json messages = json::array({
            {{"role", "system"}, {"content", systemPrompt}},
            makeApiUserMessage(promptReq, ApiProtocol::OpenAI, pngPages)
        });

        const std::optional<TranslationApi> apiOpt = m_apiPool->getApi(m_apiStrategy);
        if (!apiOpt.has_value()) {
            throw std::runtime_error(gppTr("NormalJsonTranslator.translateBatch", "没有可用的 Api key 了")
                .toStdString());
        }
        const TranslationApi& currentApi = apiOpt.value();

        json payload = { {"messages", messages} };

        ApiResponse response = performApiRequest(payload, currentApi, m_onPerformApi, m_controller, m_logger, threadId, m_apiTimeOutMs);

        const std::string relInputPathLog = wide2Ascii(relInputPath);
        if (!response.content) {
            if (m_controller->shouldStop()) {
                return false;
            }
            const std::string errorLogPrefix = gppTr(
                "NormalJsonTranslator.translateBatch",
                "[线程 %1] [文件 %2] [批次 %3] [请求 %4]")
                .arg(threadId)
                .arg(relInputPathLog)
                .arg(batchIndexLog)
                .arg(requestCount + 1)
                .toStdString();
            handleApiError(
                response.content.error(), m_apiPool, currentApi, errorLogPrefix, relInputPath,
                m_apiStrategy, m_controller, m_logger, requestCount, m_checkQuota);
            continue;
        }


        if (m_logger->should_log(spdlog::level::trace)) {
            m_logger->trace(gppTr(
                "NormalJsonTranslator.translateBatch",
                "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 成功响应，响应内容:\n%5")
                .arg(threadId)
                .arg(wide2Ascii(relInputPath))
                .arg(batchIndexLog)
                .arg(requestCount + 1)
                .arg(response.content.value())
                .toStdString());
        }

        int parsedCount = parseContent(
            response.content.value(),
            batchToTransThisRound,
            id2SentenceMap,
            makeTransby(currentApi.apikey, currentApi.modelName),
            rollingContext,
            m_transEngine,
            m_logger->should_log(spdlog::level::debug),
            m_retransAllWhenFail
        );

        if (parsedCount == batchToTransThisRound.size()) {
            m_logger->info(gppTr(
                "NormalJsonTranslator.translateBatch",
                "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 剩余 %5 句文本均被解析完毕，解析结果:\n%6")
                .arg(threadId)
                .arg(wide2Ascii(relInputPath))
                .arg(batchIndexLog)
                .arg(requestCount + 1)
                .arg(batchToTransThisRound.size())
                .arg(limitLogLines(response.content.value(), m_inputBlockMaxLines))
                .toStdString());
            return true;
        }
        else {
            if (!m_controller->shouldStop()) {
                m_logger->warn(gppTr(
                    "NormalJsonTranslator.translateBatch",
                    "[线程 %1] [文件 %2] [批次 %3] [请求 %4] 解析失败或不完整 (%5 / %6), 解析结果:\n%7")
                    .arg(threadId)
                    .arg(wide2Ascii(relInputPath))
                    .arg(batchIndexLog)
                    .arg(requestCount + 1)
                    .arg(parsedCount)
                    .arg(batchToTransThisRound.size())
                    .arg(response.content.value().empty()
                        ? gppTr("NormalJsonTranslator.translateBatch", "[GPP.内容不为空但输出翻译为空]").toStdString()
                        : limitLogLines(response.content.value(), m_inputBlockMaxLines))
                    .toStdString());
                m_controller->recordRuntimeTransError(RuntimeTransErrorEvent{
                    .kind = "parse",
                    .level = "warning",
                    .message = gppTr("NormalJsonTranslator.translateBatch", "解析失败或不完整 (%1 / %2)")
                        .arg(parsedCount)
                        .arg(batchToTransThisRound.size())
                        .toStdString(),
                    .filename = wide2Ascii(relInputPath),
                    .indexRange = std::format("{}-{}", batchToTransThisRound.front()->index, batchToTransThisRound.back()->index),
                    .requestCount = requestCount + 1,
                    .model = makeTransby(currentApi.apikey, currentApi.modelName),
                    .sleepSeconds = -1.0
                });
            }
            ++requestCount;
            continue;
        }
    }

    size_t failedCount = 0;
    for (Sentence* se : batch | std::views::filter([](Sentence* se_) { return !se_->transCompleted; })) {
        ++failedCount;
        se->transraw = "(Failed to translate)" + se->preproc;
        se->transCompleted = true;
    }
    m_logger->error(gppTr(
        "NormalJsonTranslator.translateBatch",
        "[线程 %1] [文件 %2] [批次 %3] 在 %4 次请求后彻底失败，共翻译 (%5 / %6) 句")
        .arg(threadId)
        .arg(wide2Ascii(relInputPath))
        .arg(batchIndexLog)
        .arg(requestCount)
        .arg(batch.size() - failedCount)
        .arg(batch.size())
        .toStdString()
    );
    return false;
}

NAMESPACE_END(gpp)
