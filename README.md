# paper-glance-deep-read（v1.4.1）

面向日常科研阅读打造的**文献速览与精读助手 Skill**，已适配**玻尔科学空间（网页端及 macOS / Windows 桌面端）**，并兼容 DSH、Claude Code、Codex、Cursor 等支持 Agent Skills 标准的工具。推荐使用 **`DeepSeek V4.1 Flash 1214`**。

## 核心功能

- **极简文献速览**：按原文篇幅自动控字（短文 ≤320 字、常规 380–550 字、超长/学位论文 550–700 字），以固定 5 模块骨架（一句话结论 → 速查标签条 → 核心发现 → 本文硬边界 → 阅读建议与直达重点）一屏呈现高价值决策信息，拒绝逐节复述。
- **分学科按需精读**：自动识别理工工程、医学临床、法学与社科三大学科口径，按需展开分节精读，严格区分原文事实与原文未提及项。
- **矢量图表看图读数**：自动过滤知网分享二维码与期刊投稿自查表，对纯矢量图与多面板大图高清裁剪后看图读数，附带清晰的页码与图号。
- **复杂表格与多公式核对**：支持宽表防错位还原、显著性星号保护，以及多页复杂公式一键高清拼条核对与特殊符号页预警。
- **双栏还原与乱码页提醒**：自动理顺中英文双栏阅读顺序并补齐中文无书签目录；遇到缺字乱码页、老扫描件或文档内异常隐藏指令时，在速览卡首屏主动提醒。
- **跨平台平滑运行**：支持 macOS（Apple Silicon / Intel）、Windows、Linux 及云端沙盒；有本地解析库时开启满血看图版，缺少扩展组件时自动降级，不空转报错。

## 安装方式

### 1. 玻尔科学空间网页端（推荐，零配置）

1. 打开玻尔科学空间网页端，进入 **智能体广场 → 我的 Skill → + 添加 Skill**；
2. 上传 `paper-glance-deep-read-v1.4.1.zip`，开启启用开关即可使用。

### 2. 玻尔科学空间桌面客户端（macOS / Windows）

直接把 `paper-glance-deep-read-v1.4.1.zip`（或解压后的文件夹）发给客户端内助手，让它自动安装到当前客户端生效的本地技能目录。

### 3. 其他兼容 Agent Skills 的工具

将整个 `paper-glance-deep-read/` 目录放入对应工具的技能目录（如 `~/.dsh/skills/`、`~/.claude/skills/`、`~/.codex/skills/` 或项目 `.agents/skills/`）即可识别。

## 使用方法（无需背复杂指令）

在「任务」模式上传一篇 PDF（桌面端也可直接发本机文件路径），按日常说话方式提问即可：

- **默认极简速览（自动生效双栏还原与乱码提醒）**
  > 帮我做一份文献速览
- **展开深度精读**
  > 展开分节精读
- **看图读数与表格提取**
  > 解析核心图表与表格
  > 读一下 Fig. 2 的变化趋势和关键数值，并提取表 2 完整数据
- **多公式核对**
  > 把第 3–4 章的核心公式核对并列出来

## 运行环境说明（可选）

- **网页端用户**：无需任何本地配置，开箱即用。
- **桌面端 / 本地用户**：脚本仅依赖 **Python 3（≥ 3.8）**，其余扩展组件均为可选（有则提速并启用满血看图，无则自动降级）：
  - **推荐装 PyMuPDF**：桌面端可直接让客户端助手装进内置 Python；终端手动安装时 Windows 用 `python -m pip install --user pymupdf`，macOS / Linux 用 `python3 -m pip install --user pymupdf`（macOS 14/15 如提示 `externally-managed-environment`，可改用虚拟环境或追加 `--break-system-packages`）。
  - **轻量替代 Poppler**：macOS 执行 `brew install poppler`（脚本自动兼容 `/opt/homebrew/bin` 与 `/usr/local/bin`），Linux 执行 `apt install poppler-utils`。

## 目录结构

```text
paper-glance-deep-read/
├── SKILL.md                          # 核心阅读规范、速览红线与工具调用约束
├── README.md                         # 使用与安装说明
├── references/
│   └── discipline-templates.md       # 分学科精读、看图读数与表格/公式还原规范
└── scripts/
    ├── paper_triage.py               # 一键体检、去噪与摘要包生成
    ├── sciparse.py                   # 多栏版面还原、目录补齐与乱码检测
    ├── visual_tools.py               # 高清矢量图裁剪、四宫格切片与多公式拼条
    └── query.py                      # 原文定向检索、查表与引文核验
```
