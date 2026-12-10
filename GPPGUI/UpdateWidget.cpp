#include "UpdateWidget.h"

#include <QVBoxLayout>
#include "ElaText.h"

import GPPVersion;

using namespace gpp;

UpdateWidget::UpdateWidget(QWidget* parent)
    : QWidget(parent)
{
    setMinimumSize(200, 260);
    QVBoxLayout* mainLayout = new QVBoxLayout(this);
    mainLayout->setSizeConstraint(QLayout::SetMaximumSize);
    mainLayout->setContentsMargins(5, 10, 5, 0);
    mainLayout->setSpacing(4);

    ElaText* updateTitle = new ElaText("v" + QString::fromUtf8(GPPVERSION) + " 更新", 15, this);
    QStringList updateList = {
        "1. NormalJsonTranslator 新增暴露 m_skipApiCheck 开关，支持自定义文件插件跳过内置 Api key 校验；在 Example/PythonSample/AgyAgent 新增基于官方 Antigravity (agy) CLI 订阅额度的通用文件插件（支持 Agent 模式与无状态普通批次模式）。",
        "2. 修复 Python 插件将嵌套 dict/list/tuple 转换为 JSON 时，因 absl::btree_set 迭代器失效导致的偶发崩溃问题。",
        "3. [GUI] 修复左侧导航栏运行进度百分比与底部进度条取整方式不一致（相差 1%）的问题。",
    };

    mainLayout->addWidget(updateTitle);
    for (const auto& updateQStr : updateList) {
        ElaText* updateItem = new ElaText(updateQStr, 13, this);
        updateItem->setIsWrapAnywhere(true);
        mainLayout->addWidget(updateItem);
    }

    mainLayout->addStretch();
}
