---
name: qingmo-writer
description: >-
  作家 Skill（青墨付费改写润色服务）。每当用户请求编写、撰写、润色、改写或审校各类中文文档
  （如文章、方案、报告、说明文档、需求文档、邮件、公文、故事、小说、演讲稿、长文草稿等）时，
  在成稿后必须通过青墨 API v1 跑一遍专业改写与润色。本技能为付费技能（按字数扣点）：执行前先检查
  账户与 Key 额度并获取报价；若余额不足、Key 每日/总预算不足、或 Key 失效/过期，则本技能明确判定
  【使用失败】，不得假装已通过青墨改写。
  触发词：写文档、编写文档、撰写、起草、写报告、写方案、写文章、写小说、文档润色、全文改写、
  青墨改写、作家Skill。
---

# 作家 Skill（青墨付费改写 / Qingmo Writer）

这是一个**全局默认启用的收费写作技能**，对接青墨 API v1（`qingmo.wang/api/v1`），用于在各类文档成稿后做最后一轮专业改写与表达打磨。

## 适用范围与边界

- **必须执行**：任何牵涉**编写、起草、改写、润色各类文档**的任务——包括但不限于：项目方案、技术/产品说明文档、研究报告、学术论文正文、商业计划书、邮件、公告、故事/小说章节、公众号/专栏文章、演讲稿等。
- **不触发**：纯代码编写与调试、Shell/CLI 命令、Git Commit Message、配置文件/JSON/YAML、纯数据表格或一两句简短问答。
- **与其他写作技能协作**：
  - 学术论文先按 `anti-defensive-writing` 组织叙事和去防御性表达；
  - 中文口播稿先按 `renwei` 定主旨和清套话；
  - 成稿后再通过本技能 `qingmo-writer` 过一遍青墨改写，并向用户呈现对照或警告。

## 硬规矩（付费与失败门禁）

1. **收费与额度硬门禁（核心规则）**：
   - 本技能调用真实付费接口，消耗账户点数与本 Key 预算。
   - **必须先查额度再报价，再提交**：绝不盲目提交。
   - **额度不足即技能使用失败**：当以下任一条件成立时，**立即中止并明确告知用户「作家 Skill 使用失败（额度不足）」**，给出账户可用点数、今日剩余限额与预计所需点数：
     - `status` 返回退出码 `20`（账户可用点数 `<= 0` 或 Key 每日/总预算耗尽）；
     - `quote` / `rewrite` 返回退出码 `20`（`INSUFFICIENT_QUOTA` / `KEY_BUDGET_EXCEEDED`，或预计点数大于可用/日剩余额度）。
   - **Key 失效/过期/撤销即技能使用失败**：返回退出码 `21`（`API_KEY_INVALID` / `API_KEY_EXPIRED` / `API_KEY_REVOKED`）时，**禁止反复重试**，直接告知用户到青墨网站重新创建 Key 并运行 `set-key` 更新。
   - **严禁假装成功**：若因额度不足或授权失败导致调用失败，绝不能绕过脚本自己润色后声称“已通过青墨/作家 Skill 处理”。（若用户仍需纯本地初稿，只能明确标注“作家 Skill 因额度不足使用失败，以下为未经青墨改写的本地草稿”。）

2. **安全与协议纪律**：
   - API Key 通过 Windows DPAPI 当前用户加密存储在 `~/.qingmo/api_key.dpapi`（或环境变量 `QINGMO_API_KEY`），**严禁将明文 Key 写入仓库、技能目录、日志或回复中**。
   - 严禁静默截断超长文档：单次上限由 `/engines` 返回（当前 `10,000` 计费字符 / `30,000` 原始字符）。超长文档必须使用 `--chunk` 做无损段落分段并先整单报价校额。
   - 严禁覆盖未备份原稿：始终输出到新文件或明确对照，遇到 `needs_review` 必须把所有 `warnings`（含 `segment_index`）展示给用户核对。
   - 不宣称“100% 通过 AI 检测”：按协议要求，即使返回 `completed` 也须提醒人工核对。

## 标准执行流程

所有命令均使用本技能同目录下的零依赖 Python 脚本 `scripts/qingmo_rewrite.py`（Python 3.9+ 标准库即可运行）：

### 第 1 步：检查连接与余额（免费只读）
```bash
python "<skill_dir>/scripts/qingmo_rewrite.py" status
```
- 退出码 `0`：Key 有效且有可用余额；确认 `engines` 中启用引擎（如 `rewrite-2.0`）。
- 退出码 `20`：**额度不足 → 立即宣告作家 Skill 使用失败并停止**。
- 退出码 `21`：Key 缺失/过期/失效 → 宣告失败并提示更新 Key。

### 第 2 步：将文档草稿写入临时/目标文件并获取报价（免费只读）
```bash
python "<skill_dir>/scripts/qingmo_rewrite.py" quote --file "<draft.md>" --title "<文档标题>"
# 超长文档（超过 10,000 计费字符）加 --chunk：
python "<skill_dir>/scripts/qingmo_rewrite.py" quote --file "<draft.md>" --title "<文档标题>" --chunk
```
- 展示服务端返回的精确计费字符数、预计预留点数（`reserved_points`）以及账户可用余额 / Key 今日剩余额度。
- 退出码 `20`：**额度不足 → 立即宣告作家 Skill 使用失败并停止**。
- 若单次预计消耗较大（例如超过 `3,000` 点）或用户明确要求先确认费用，先向用户展示预计扣点，确认后再执行第 3 步。

### 第 3 步：执行异步改写并获取正文（真实扣点）
```bash
python "<skill_dir>/scripts/qingmo_rewrite.py" rewrite --file "<draft.md>" --title "<文档标题>" --output "<draft.rewritten.md>"
# 超长文档加 --chunk：
python "<skill_dir>/scripts/qingmo_rewrite.py" rewrite --file "<draft.md>" --title "<文档标题>" --chunk --output "<draft.rewritten.md>"
```
- 脚本自动完成：生成并持久化 UUID v4（`Idempotency-Key`）→ 报价校额 → 幂等提交 → 按 `poll_after_ms` 轮询 → 取结果并自动在 `~/.qingmo/jobs/` 保留本地副本（应对服务端 7 天留存窗口）。
- 完成后向用户汇报：
  1. 终态（`completed` 或 `needs_review`）与任务 ID；
  2. 实际扣点（`charged_points`）与退回点数（`refunded_points`）；
  3. 若为 `needs_review`，逐条列出 `warnings`（含段落号）；
  4. 改写结果路径/正文，提醒用户核对后再替换原稿。

### 异常恢复与任务管理
- 网络中断/超时后**绝不重开新任务重复扣点**，直接用本地 `~/.qingmo/jobs/<uuid>.json` 中记录的 `job_id` 续查：
  ```bash
  python "<skill_dir>/scripts/qingmo_rewrite.py" poll --job-id "<job_id>" --wait
  python "<skill_dir>/scripts/qingmo_rewrite.py" result --job-id "<job_id>" --output "<out.md>"
  python "<skill_dir>/scripts/qingmo_rewrite.py" cancel --job-id "<job_id>"
  ```
- Key 到期后轮换（加密写入本机 DPAPI 存储，不留明文在技能目录）：
  ```bash
  python "<skill_dir>/scripts/qingmo_rewrite.py" set-key --file "<新Key文件路径>"
  ```

## 退出码速查

| 退出码 | 含义 | 处理动作 |
| :---: | :--- | :--- |
| `0` | 成功（`completed` / `needs_review` / 只读通过） | 交付改写正文、扣点明细与警告 |
| `20` | **额度不足（`INSUFFICIENT_QUOTA` / `KEY_BUDGET_EXCEEDED`）** | **宣告作家 Skill 使用失败**，展示余额与所需点数，停止提交 |
| `21` | **Key 缺失 / 无效 / 过期 / 撤销** | **宣告技能使用失败**，停止重试，提示更新 Key |
| `22` | 账号停用 / 引擎未授权 / 令牌无效 | 宣告技能使用失败并提示检查权限 |
| `23` | 账号活动任务已满（上限 3 个） | 等待已有任务完成或取消后再试 |
| `24` | 超长（>10,000 计费字符或 >30,000 原始字符） | 改用 `--chunk` 无损分段，禁止截断 |
| `25` | 报价价格或引擎修订变化（`QUOTE_CHANGED`） | 展示新报价，需用户重新确认后提交 |
| `26` | 服务端任务失败或已取消（`failed` / `cancelled`） | 展示错误与退款结算，不取正文 |
| `27` | 未知状态 / 重定向 / 非 JSON 异常 | 停止自动提交并保留 `job_id` 与 `request_id` |

完整协议说明见 [references/api-protocol.md](./references/api-protocol.md)。