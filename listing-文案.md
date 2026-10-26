# 商店详情页文案（直接复制粘贴）

## 基本信息

| 字段 | 内容 |
|---|---|
| 名称 | Hover Translate · 悬停翻译 |
| 简短说明（132 字内） | 悬停网页任意句子即时翻译（按句粒度、流式显示）。支持全文翻译与双语对照；可接入智谱 GLM-4-Flash，也可免 Key 直接使用。 |
| 类别 | 工具 |
| 语言 | 中文（简体） |

## 详细说明

```
悬停翻译 Hover Translate —— 鼠标指到哪，句子翻到哪。

不用选中、不用复制粘贴、不用跳出当前页面。把鼠标移到任何一句话上，点一下「译」按钮，这句话的译文立刻出现在句子下方。一个段落里三句话想各翻各的？没问题，它按句翻译，指哪翻哪。

【核心功能】
· 按句悬停翻译：自动识别鼠标所在的句子，译文以浮层显示，并标注翻译引擎与耗时
· 全文翻译：一键把整页翻成双语对照（或仅译文），随时「还原」
· 流式输出：接入大模型后边译边显示，不用干等整段返回
· 三种触发方式：点击按钮（默认，最稳）/ 按住 Alt / 悬停即翻
· 译文样式：双语对照 / 仅译文，随时切换
· 右键菜单翻译选中文本
· 快捷键：Alt+T 开关悬停翻译，Alt+Y 切换显示方式

【翻译引擎】
· 免 Key 默认引擎：MyMemory 公共翻译接口，装上就能用
· 大模型增强：在面板里粘贴智谱 GLM-4-Flash 的免费 API Key（bigmodel.cn 可免费获取），即可获得更自然的大模型译文，支持流式显示
· 引擎策略可设为：自动（推荐）/ 仅大模型 / 免 Key 接口
· 多引擎自动降级：一个接口失败会自动换下一个，不中断使用

【隐私说明】
扩展本身没有服务器、没有统计、没有广告。只有当你主动触发翻译时，被翻译的文字才会发给你所使用的翻译服务；你的设置保存在本地浏览器中。详细说明见隐私权政策链接。
```

## 截图（1280×800，3 张，按此顺序上传）

1. `shot-1-hover.png` —— 悬停出译文
2. `shot-2-panel.png` —— 控制面板与引擎设置
3. `shot-3-fullpage.png` —— 全文双语翻译

## 宣传图

`promo-440x280.png`（440×280，必填）

## 审核备注（Permission justification，逐条粘贴）

**Single purpose（单一用途）**

```
Translate text on the web page the user is reading: hover a sentence to see its translation, or translate the whole page. No other functionality.
```

**storage**

```
Store the user's preferences locally (target language, trigger mode, display mode, streaming preference) and optionally the user's own translation API key. chrome.storage only; no remote storage.
```

**contextMenus**

```
Add a context-menu entry so the user can translate selected text via right-click.
```

**activeTab / scripting**

```
Inject the hover-translation UI and translated text into the page the user is currently viewing, only when the user triggers a translation.
```

**Host permissions（http://*/*、https://*/*）**

```
The single purpose of this extension is to translate whatever page the user is reading, so the content script must run on all http/https pages. It does not read or transmit any page content unless the user triggers a translation (hover click, context menu, or full-page translate button). No background scanning.
```

**file:///***

```
Lets users hover-translate local HTML files they open in the browser. Requires the user to manually enable "Allow access to file URLs"; it is off by default.
```

**远程代码（Remote code）**

```
This extension does not load, execute, or fetch any remote code. All scripts are bundled in the package.
```

**数据使用披露（Privacy tab）**

| 问题 | 答案 |
|---|---|
| 是否收集/使用以下数据？Website content（网页内容） | 是，勾选 |
| 理由 | The text the user chooses to translate is sent to a third-party translation service (MyMemory by default, or Zhipu/Google if configured) to be translated. Nothing is collected unless the user triggers a translation. |
| 是否出售数据 / 用于无关用途 / 用于征信放贷 | 三个都选「否」 |
| 是否需要隐私权政策 URL | 需要（见指南第 4 步） |
