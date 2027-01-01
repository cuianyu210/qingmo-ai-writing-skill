# 青墨改写 API v1 协议速查

- 服务根地址：`qingmo.wang/api/v1`（仅 HTTPS，禁止向非青墨域名发送 Bearer，禁止自动跟随跨域重定向）
- 认证方式：`Authorization: Bearer <KEY>`（从 `QINGMO_API_KEY` 或 `~/.qingmo/api_key.dpapi` 加载）
- 接口列表：
  - `GET /usage`：查询 Key 有效期（UTC，建议转 UTC+8 展示）、账户可用点数（`account.available_points` 已扣预留，不可二次减 `reserved_points`）、Key 每日/总预算剩余额度、活动任务上限（默认 3）。
  - `GET /engines`：查询可用引擎与倍率（`rate_basis_points: 10000` = 1.0x）及 `max_input_chars`（当前 10,000 计费字符）。
  - `POST /rewrite-quotes`：只读报价，返回 `quote_token`、`input_chars`、`reserved_points`、`expires_in_seconds`、`account_available_points`、`key_remaining_daily_points`。原文/标题/引擎在报价后必须保持字节级一致。
  - `POST /rewrites`：必带 `Idempotency-Key`（36 字符标准 UUID v4）。首次创建返回 `202`，幂等重试返回 `200`。
  - `GET /rewrites/{id}`：查询状态。7 种状态：`queued`、`running`、`cancelling` 及 4 种终态 `completed`、`needs_review`、`failed`、`cancelled`。终态 `poll_after_ms == 0`。`progress.total == 0` 时不可做除法。
  - `GET /rewrites/{id}/result`：仅在 `completed` / `needs_review` 时调用；结果留存 7 天（`result_expires_at`），下载不续期，脚本会自动落盘到 `~/.qingmo/jobs/`。
  - `POST /rewrites/{id}/cancel`：请求体必须是空对象 `{}`。
- 关键计费与安全边界：
  - 计费字符：Unicode 标点计入、空白不计入，最终以服务端报价为准；原始长度上限 30,000 码点，UTF-8 请求体上限 262,144 字节。
  - 终态结算满足 `charged_points + refunded_points == reserved_points`。失败或取消不交付正文且 `charged_points == 0`。
  - Key 有效期、Pro 有效期、点数有效期三者独立。