# paper-glance-deep-read（v1.6）

一个用于**快速速览与深度解析中英文 PDF 论文、期刊文章、学位论文及扫描文献**的 Agent Skill。兼容玻尔科学空间（网页端及 macOS / Windows 桌面端）、DSH、Claude Code、Codex、Cursor 等支持 Agent Skills 标准的工具。

## 功能说明

- **极简文献速览**：按文档篇幅动态控字（短文 260–360 字、常规论文 400–560 字、超长/学位论文 550–720 字），坚持数值成立条件完整优先于压字数；固定按「一句话核心结论 → 速查标签条 → 核心发现 → 本文硬边界 → 阅读建议与直达重点」五段式一屏输出，无局限段时如实写明不编造推断。
- **分学科按需精读**：自动识别理工工程、医学临床、法学与社科三类口径，按需展开分节精读，统一采用 PDF 物理页码，明确区分原文事实与原文未提及项。
- **矢量图表看图读数**：自动过滤知网分享二维码、期刊投稿自查表等非正文干扰；双栏多图页与复合多面板图优先整页防截断看图读数，附清晰页码与图号。
- **复杂表格与多公式核对**：对中文三线表、合并单元格及易丢小数点表格自动附带高清原图核验，支持窄栏宽表与长文本汇总表自适应拆表、显著性星号与货币美元符排版保护；多页复杂公式支持一键分栏防截断高清拼条核对、全篇编号索引与跳号/特殊符号预警。
- **双栏还原、乱码预警与防注入扫描**：自动理顺中英文双栏阅读顺序并补齐中文无书签目录；自动扫描缺字乱码页、扫描页以及文档内白色/极小号隐藏指令，在速览卡顶部逐页提示并披露篡改意图。
- **跨平台自适应运行**：支持 macOS（Apple Silicon / Intel）、Windows、Linux 及云端沙盒；环境具备本地解析库时启用高清看图解析与底层隐藏字扫描，缺少扩展组件时自动降级为纯文本可溯源阅读。

## 安装方式

### 方式一：玻尔科学空间网页端（零配置）

1. 进入 **智能体广场 → 我的 Skill → + 添加 Skill**；
2. 上传 `paper-glance-deep-read-v1.6.zip` 并开启启用开关（在玻尔中可搭配 `DeepSeek V4.1 Flash 1214` 使用）。

### 方式二：玻尔科学空间桌面客户端（macOS / Windows）

直接将 `paper-glance-deep-read-v1.6.zip` 或解压后的目录发给客户端内助手，让其自动安装到当前生效的本地技能目录。

### 方式三：其他兼容 Agent Skills 的工具

克隆本仓库或下载 Release 中的 `paper-glance-deep-read-v1.6.zip` 解压后，将整个 `paper-glance-deep-read/` 目录放入对应工具的技能目录（如 `~/.dsh/skills/`、`~/.claude/skills/`、`~/.codex/skills/` 或项目 `.agents/skills/`）即可识别。

## 使用方法

全部功能均通过**自然对话触发**（无独立图形按钮），上传 PDF 或直接提供本地文件路径即可：

- **自动生效的能力**：上传文件后，双栏阅读顺序还原、乱码/缺字/扫描页检测与学科口径识别均自动完成，无需额外说明。
- **常用提问示例**：
  - 极简速览：`帮我做一份文献速览`
  - 深度精读：`展开分节精读`（或指定某几节追问论证与方法）
  - 图表与表格：`解析核心图表与表格` / `读一下 Fig. 2 的变化趋势和具体数值，并提取表 2 完整数据`
  - 公式核对：`把第 3–4 章的核心公式核对并列出来`

## 运行环境说明（可选）

- **云端 / 网页环境**：无需任何本地配置，开箱即用。
- **本地环境**：脚本仅依赖 **Python 3（≥ 3.8）**，其余扩展组件均为可选：
  - **PyMuPDF（推荐）**：提供最佳双栏还原、表格抽取与高清切图体验。Windows 执行 `python -m pip install --user pymupdf`；macOS / Linux 执行 `python3 -m pip install --user pymupdf`（macOS 14/15 如提示 `externally-managed-environment`，可改用虚拟环境或追加 `--break-system-packages`）。
  - **Poppler（轻量替代）**：未装 PyMuPDF 时可由 `pdftotext` / `pdftoppm` 完成解析与出图。macOS 执行 `brew install poppler`（脚本自动探测 `/opt/homebrew/bin` 与 `/usr/local/bin`）；Linux 执行 `apt install poppler-utils`。

## 目录结构

```text
paper-glance-deep-read/
├── SKILL.md                          # 核心阅读规范、速览红线与工具调用约束
├── README.md                         # 功能与使用说明
├── references/
│   └── discipline-templates.md       # 分学科精读、看图读数与表格/公式还原规范
└── scripts/
    ├── paper_triage.py               # 一键体检、去噪与摘要包生成
    ├── sciparse.py                   # 多栏版面还原、目录补齐与乱码检测
    ├── visual_tools.py               # 高清矢量图裁剪、四宫格切片与多公式拼条
    └── query.py                      # 原文定向检索、查表与引文核验
```
