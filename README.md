# Qingmo Writer（作家 Skill）

对接青墨 API v1（`qingmo.wang/api/v1`）的付费文档改写与润色 Agent Skill，零第三方依赖（仅需 Python 3.9+ 标准库）。

## 功能特性

- **完整异步协议**：实现 `usage` → `engines` → `rewrite-quotes` → `rewrites`（UUID v4 幂等提交与重试）→ 终态轮询 → `result` 本地落盘（`~/.qingmo/jobs/`）→ `cancel`。
- **付费与额度硬门禁**：执行前强制只读校验账户余额与 Key 每日/总预算；额度不足返回退出码 `20`（`INSUFFICIENT_QUOTA` / `KEY_BUDGET_EXCEEDED`），Key 过期/失效返回退出码 `21`，明确判定技能使用失败，不假装改写成功。
- **无损超长分段**：超过单次 `10,000` 计费字符时禁止静默截断，支持 `--chunk` 按段落边界无损分段并先整单报价校额。
- **安全凭据管理**：本仓库**不包含任何 API Key**。本地运行通过环境变量 `QINGMO_API_KEY` 或 Windows DPAPI 当前用户加密存储（`~/.qingmo/api_key.dpapi`）读取密钥。

## 目录结构

```text
qingmo-writer/
├── SKILL.md                    # Agent Skill 主指令与触发/门禁规则
├── references/
│   └── api-protocol.md         # 青墨 API v1 协议速查
└── scripts/
    └── qingmo_rewrite.py       # 零依赖 Python CLI 客户端
```

## 快速开始

### 1. 安装 Skill

将本仓库目录复制到你使用的 Agent 全局技能目录（例如 `~/.agents/skills/qingmo-writer`、`~/.claude/skills/qingmo-writer`、`~/.codex/skills/qingmo-writer`、`~/.gemini/config/skills/qingmo-writer` 等）。

### 2. 配置个人 API Key（不进仓库）

方式一（推荐，Windows DPAPI 当前用户加密存储到 `~/.qingmo/api_key.dpapi`）：

```bash
python scripts/qingmo_rewrite.py set-key --file <你的Key文件路径>
```

方式二（环境变量）：

```bash
export QINGMO_API_KEY="<你的青墨API Key>"
```

### 3. 常用命令

```bash
# 只读检查 Key 有效性、余额、每日限额与可用引擎（0 扣点）
python scripts/qingmo_rewrite.py status

# 只读获取报价并校验额度（0 扣点）
python scripts/qingmo_rewrite.py quote --file draft.md --title "文档标题"

# 执行异步改写并保存结果（真实扣点；超长文档加 --chunk）
python scripts/qingmo_rewrite.py rewrite --file draft.md --title "文档标题" --output draft.rewritten.md
```

完整工作流与退出码说明见 [SKILL.md](./SKILL.md)。

## 开源协议

本项目采用 [GNU General Public License v3.0 (GPL-3.0)](./LICENSE) 开源。
