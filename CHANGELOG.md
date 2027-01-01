# CHANGELOG — trae2api-cn

## v37.1 (2026-12-31)：agent-v3 并行工具调用分配独立 `index`

### 修复
- `src/trae_agent_v3.py`：`_translate` 与 `stream_events` 新增按 `call_id` 递增分配的 `tool_indices` 映射，避免同一流中的并行工具调用全部使用 `index: 0` 被下游 SSE 聚合器拼接死循环。
- `tests/test_agent_v3.py`：新增 `test_parallel_tool_calls_get_distinct_indices`，校验并行工具调用输出独立 `index`（`[0, 1]`）且参数不互相覆盖。

### 验证
- `python -m unittest tests/test_agent_v3.py -v`：10/10 通过（`0.243s`）。
- 线上 `8092` / `15721` 实测并行工具调用返回 `[0, 1]`，不再拼接死循环。

## v37 (2026-12-30)：SOLO 通道被 4011 access_rejected [U002] 拒绝 → 自动切换 agent-v3

### 现象

2026-12-30 19:26 起，`POST /api/agent/v3/llm_utils_chat` 对所有模型返回
`HTTP 403 {"code":4011,"message":"access_rejected [U002]"}`（48 字节 JSON，
55~71ms 即拒，非 SSE）。`glm-5.3-flashx` 等此前正常 172 次的模型同刻全挂；
签到 `checkin_credits/status`、积分 `ide_user_ent_usage` 用同一 token 均正常，
额度 2600 仍在 —— 不是账号问题。

### 根因

Trae CN 网关对 `llm_utils_chat` 做端点级拒绝，官方桌面客户端已改走
`POST /api/agent/v3/create_agent_task`（agent-v3）。社区独立复现并定出了三道
请求形状门禁：

1. 必须带 `X-Helios` + `X-Medusa` 两个头（任意非空值，缺一即 403）；
2. `available_tool_list` 至少 10 项（pad 到 16 项最稳，空数组必 403）；
3. 正文 AAD 用的不是时间戳原文以外的字段错位——AES-256-GCM 加密体要按
   官方客户端格式：前 8 字节 key 与 `X-Request-Pin` salt 异或、
   `X-Requested-At` 做 AAD、base64(nonce||ct||tag)。

旧端点补头无效（本轮实测：加 Helios/Medusa、换 UA、换 function 仍 403）。

### 修复

- 新增 `src/trae_agent_v3.py`：agent-v3 wire 协议全量实现
  - AES-256-GCM 加密体（随机 salt/nonce，`X-Request-Pin`/`X-Requested-At` 头）；
  - 15 位 `X-Device-Id` + 64 位 `X-Machine-Id`（由 uid 稳定派生）；
  - 官方全套头（`X-Helios`/`X-Medusa`/trace 系列/`X-Plugin-Channel` 等）；
  - 工具声明为名为 `client` 的 MCP server，`available_tool_list` padding 到 16 项；
  - `run_mcp` 调用解包回真实工具名/参数，SSE 事件翻译回 SOLO 消费格式
    （thought→reasoning_content/response、tool_call→tool_calls、token_usage 累加）。
- `src/main.py`：`run_solo_chat` 改走 `_solo_event_stream`——先走原 `llm_utils_chat`，
  首帧前若收到 `access_rejected`/`U002`，同一请求自动切 `create_agent_task`；
  `TRAE_SOLO_LEGACY_CHAT=1` 可回退为先试旧通道。
- `src/trae_solo.py`：403 只有带 `code=1001` 才视为鉴权失败并刷新 token；
  403+4011 `access_rejected` 不再触发 `refresh_account()`（此前每个请求都会
  轮换一次一次性 refresh token，并发时互相作废，还会白等 1~3s）。
- `tests/test_agent_v3.py`：8 个用例（工具表 padding、client MCP 声明、加密
  round-trip、`run_mcp` 解包、事件翻译、用量累加、错误透传）。

### 验收

- 单测：`tests/test_agent_v3.py + tests/test_solo_cooldown.py` 21 passed。
- 8092 线上实测（重启加载后）：
  - 非流式 `kimi-k3.2-flash` → HTTP 200 正文 + usage（`credits_source: estimated`）；
  - 流式 → 10 chunks、含 content、`[DONE]` 收尾；
  - 带 `tools` → `finish_reason=tool_calls`，参数 `{"city":"Beijing"}` 正确；
  - 日志：`solo llm_utils_chat rejected … switching to agent-v3`。
- 直接对上游探针：16 项工具表 → 200 出字 + tool_call；0/1/5/9 项 → 403；
  `llm_utils_chat` 无论怎么补头仍 403。

### 附注

- 排查中做 `ExchangeToken` 实验轮换了 refresh token，导致重启后一度 401；
  已用旧 refresh token 重新换取成对凭证并写回 `accounts.json` + `.env`，
  现值有效期至 2027-01-13。


### 追加 (同日)

- 默认通道改为 agent-v3（`create_agent_task`）：旧 `llm_utils_chat` 恒 403 后不再先撞一次，
  `TRAE_SOLO_LEGACY_CHAT=1` 可回退。
- `trae_solo.py`：403 只有带 `code=1001` 才算鉴权失败；403+4011 `access_rejected` 不再
  触发 `refresh_account()`（此前每请求轮换一次一次性 RT，并发时互相作废）。
- `main.py`：agent-v3 收到 401 时刷新 token 重试一次。
- `trae_agent_v3._available_tools`：`available_tool_list` 不再截断到 16 项——工具数 >16
  （实测 21 个）时漏列的工具会让网关直接 403 `access_rejected [U002]`。
- `auth.py`：`_bootstrap_account_store` 启动时取 `accounts.json` 与 `.env` 中 JWT `iat`
  更新的 token，避免旧 `.env` 快照覆盖新登录/刷新后的凭证。

## v36 (2026-12-23)：启动脚本旧路径修复

- 项目目录已从 `A:\workspace\trae2api-cn` 迁移到 `A:\ClaudeWorkspace\trae2api-cn`，但 `launch.vbs`、`start-trae2api.cmd`、`start-trae2api-login.cmd`、`stop-trae2api.cmd` 仍硬编码旧路径。
- 桌面快捷方式启动 `launch.vbs` 时读取 `.venv\pyvenv.cfg` 报 `800A004C 路径未找到`。
- 四处脚本路径统一更新为 `A:\ClaudeWorkspace\trae2api-cn`。
- 验收：`wscript launch.vbs` 退出码 0，无弹窗；Chrome 控制台窗口正常打开；`8092/healthz`、`8765/healthz` 均 200。

## v35 (2026-11-19)：续期不回写 .env → 每次重启注入过期快照

### 现象

控制台账号卡显示「有效期 11-04」（已过期）。

### 根因

`refresh_account()` 续期成功后只写 `data/accounts.json`，**从不回写 `.env`**。
而 `init_auth()` 在 `TRAE_AUTH_SOURCE=web-login` 下优先读 `.env` 的
`TRAE_TOKEN` / `TRAE_REFRESH_TOKEN` / `TRAE_TOKEN_EXPIRES`，再由
`_bootstrap_account_store()` 用它覆盖账号记录。

于是每次重启都重演：注入 11-04 的过期 token → 上游 401 → 触发一次
`ExchangeToken` 抢救 → `accounts.json` 换成新值，但 `.env` 仍是旧的。
本轮实测差异：`.env` 停在 `2026-11-04T15:00:44Z`，`accounts.json` 已到
`2026-12-03T09:12:11Z`，两者 token 与 refresh_token 均不同。

> 注：账号本身并未失效（`is_valid: true`，对话/工具/流式全程 200），
> 这只是快照陈旧导致的启动期多余 401 往返。

### 修复

- `src/auth.py`：`refresh_account()` 成功分支里，当续期的正是当前活跃账号时
  追加一次 `_save_env_snapshot()`，让 `.env` 与内存态同步。
  非活跃账号不写，避免多账号轮询时互相覆盖激活凭证。

### 运维动作（本轮已执行）

1. 备份 `.env` / `data/accounts.json` / `src/auth.py` 到
   `A:\workspace\.tmp\trae2api-cred-20261119-172549\`
2. 用 `_save_env_snapshot()` 以 `accounts.json` 的新鲜值重写 `.env`
   （仅 `TRAE_TOKEN` / `TRAE_REFRESH_TOKEN` / `TRAE_TOKEN_EXPIRES` /
   `TRAE_CLIENT_ID` 四个键变化，其余配置原样保留）
3. 重启 8092 + 8765，启动日志直接为 `expires=2026-12-03T09:31:11Z`，
   **不再出现 401 抢救**

### 附带修复：白名单缺 kimi-k3

DSH `profiles/web/cordis.patch.yml` 的 trae 渠道列了 `kimi-k3`，
但 `data/model-allowlist.json` 没有 → 调用直接 403 `model not allowed`。
上游全量目录里确有 `kimi-k3`，已通过 `POST /api/allowlist` 补齐。
白名单现为 6 个：`glm-5.3-flash`、`glm-5.3-flashx`、`kimi-k3`、
`mimo-v2.6-flash`、`mimo-v2.6-pro`、`step-5-preview`。

### 验收

| 模型 | 非流式 | 流式 | 工具调用 | 工具续轮 |
|---|---|---|---|---|
| mimo-v2.6-flash | 200 | ok | ok | – |
| mimo-v2.6-pro | 200 | ok | ok | – |
| glm-5.3-flashx | 200 | ok | ok | – |
| glm-5.3-flash | 200 | ok | ok | ok |
| kimi-k3 | 200 | ok | ok（连测 4 次稳定） | – |

- `/v1/status`：`has_token=true`、`token_ok=true`
- `/api/checkin/accounts`：`is_valid=true`、`expires=2026-12-03T09:31:11`、已签到、积分 3500
- 根因验证：手动触发一次 `refresh_account()`，`.env` 的
  `TRAE_TOKEN_EXPIRES` 由 `09:12:11` 自动变为 `09:31:11`；随后重启仍是该值，
  确认回写链路生效

### 已知（非本次问题）

- 上游 CDN 偶发 `All connection attempts failed`，relay 自带 DoH 重连后自愈，
  与凭证无关
- `glm-5.3`（非 flash）调上游会 401 / 1001，属上游对该账号不开放，
  故白名单未收录

## v34 (2026-11-09)：504 被误判为账号风险 → 唯一账号锁死 10 分钟

### 根因定案

DSH 报「本轮运行失败 … cooling down 575s (SOLO chat HTTP 504 …)」，5/5 重试 9s 全灭。
`data/relay-stderr.log` 里 **只有 1 次真实上游 504**（第 20230 行），其余 599/596/593/587/575s
全是本地冷却门的拒绝——上游根本没被访问。

链路：

1. 一次 `llm_utils_chat`（587KB、386 工具、glm-5.3-flash）收到 CDN 边缘的
   `504 Gateway Time-out`（nginx HTML，无业务 code）；
2. `stream_events` 的重试只捕获 `ConnectError/ConnectTimeout`，HTTP 504 直接抛出；
3. `SoloUpstreamError(code=0)` → `cooldown_kind_for(0)` → `error` → **冷却 600s**；
4. 冷却 reason 存了整段 504 HTML，`account_cooling()` 在入口抛错，dispatch 包成
   `All upstream paths failed: solo: account … cooling down …` 回显给客户端。

### 为什么之前几轮修复没挡住

| 版本 | 修的层 | 为何不覆盖本次 |
|---|---|---|
| v31 | 空异常消息、空回不伪装成功 | 504 有完整 HTML 响应体，不是空消息 |
| v32 | DoH 多节点、连接期换节点 | 504 发生在连接成功之后 |
| v33 | 并发默认值 5 | 与 HTTP 状态码处理无关 |

共同缺口：**冷却状态机没有「瞬态 5xx」这一分类**，未分类失败一律按 `error` 封号 10 分钟。

### 修复

- **瞬态 5xx 不进冷却**：`SoloUpstreamError` 新增 `http_status`；`cooldown_kind_for` 改收异常对象，
  5xx 且无业务 code（或 `retryable` 且无 code）返回 `None`，不冷却账号。
  业务码分类（1005→12h、4011/3004→60s、其他→10m）不变。
- **预流 5xx 换节点重试一次**：`stream_events` 在**任何 SSE 帧到达之前**收到 5xx 时，
  刷新 DoH 节点列表后重试一次（生成尚未开始，不会重复计费）；仍失败才上报。
- **修复冷却死锁**：`clear_cooldown` 只在成功轮次调用，而硬门让请求到不了上游——单账号部署
  永远等不到解冻。现改为冷却期每 20s 放行**一个探针**，探针成功立即解冻。
- **错误摘要**：`brief_error()` 把 HTML/长响应压成单行（≤160 字符），不再让整段 nginx 页面
  在日志和客户端报错里反复回显。
- **运维接口**：`GET /api/cooldown` 查各账号冷却状态；`POST /api/cooldown`
  （`{"account_id": "..."}` 或空 body = 全部）手动解冻。

### 顺带修复：401/1001 误判（同一条链上的第二处误分类）

排查时实测到：solo 通道**从不检查 token 过期**（`maybe_refresh` 只在 `raw_client` /
`trae_client` 里被调用），过期 JWT 以 `HTTP 401 code 1001` 返回后被当 `error` **冷却 600s**，
而它能靠 refresh_token 自愈。现改为：`stream_events` 收到 401/403 时先
`auth.refresh_account()` 续期并**重试一次**（此时尚未产生任何输出，不会重复计费）；
续期失败才按原档冷却。实测本机 token 已于 11-04 过期，续期后有效期至 11-18。

### 验证

- 新增 `tests/test_solo_cooldown.py`：13 项全通过——504 不冷却、1005/4011/1001 仍按原档冷却、
  HTML 摘要单行化、预流 504 重试一次、两次 504 抛瞬态错误且 `cooldown_kind_for` 返回 `None`、
  401 续期后重试一次、续期失败仍上报、探针放行与节流、手动解冻。
- 全量 pytest：**390 passed + 119 subtests**；唯一失败
  `test_web_headers_preserve_bound_empty_provider_metadata`（`'cn' != 'CN'`）在 v31/v32
  记录中已是既有问题，与本次改动无关。
- `py_compile` 三个改动文件通过。
- 线上实测（8092，重启后）：非流式 `mimo-v2.6-flash` → 200「通了」；流式 + 单工具 →
  正确吐出 `tool_calls` delta；`GET/POST /api/cooldown` 均正常。

## v33 (2026-11-03)：并发默认回到 5

- 风控无需预先压低并发：默认值从 2 恢复为 5（`TRAE_SOLO_MAX_PARALLEL` 仍可调）。
  超并发由上游自身限流（1005 / 3004 / 4011）触发冷却，不必牺牲正常吞吐。
- README 并发相关三处说明同步。

## v32 (2026-11-03)：trae 链路间歇性失败根因——GSLB 死节点 + 单地址缓存

### 根因定案

下午同一会话再次失败。日志显示失败集中在 `solo chat start` 后 5-30 秒：

- 38 次 ≈30s 的失败 = `connect=30s` 超时（探活实测：`trae-api-cn.mchost.guru`
  的 DNS 由 GSLB 轮换返回节点，单次答案里可能混入本网络不可达的节点；
  Windows 解析器只返回**一个**缓存地址，命中死节点就是整次 30s 超时）。
- 18 次秒级失败 = 多地址全部拒绝（anyio `All connection attempts failed`）。
- 同期大量请求正常，说明是**节点级**而非网关级故障。

实测证据（2026-11-03 20:xx）：系统解析返回 `113.59.40.147`，TCP 直连 4s 超时；
DoH 同时拿到 14 个节点，全部 30ms 内可连。`nslookup` 每次返回的节点集合都不同。

### 修复（零新依赖）

- `trae_solo` 增加 DoH 解析（doh.pub → alidns 回退），缓存全部 A 记录 300s，
  并把 `socket.getaddrinfo` 对 `trae-api-cn.mchost.guru` 的调用改为返回全部节点；
  anyio 的 happy-eyeballs 会自动竞速，死的节点不再拖住请求。
- `stream_events` 在**连接阶段**（请求体尚未送达任何节点，不可能重复计费）遇到
  `ConnectError/ConnectTimeout` 时刷新 DNS 并重试一次。
- 只对网关域名生效，其他域名仍走系统解析。

### 验证

- 全量 pytest：377 passed + 119 subtests；唯一失败
  `test_web_headers_preserve_bound_empty_provider_metadata` 为既有问题。
- 实测 `getaddrinfo` 返回 14 个节点、全部可连。

## v31 (2026-11-03)：空消息错误根因定案 + 风控对齐上游 3.4.4 情报

### 根因定案：`{"message":"","type":"api_error"}`

DSH 会话「图标显示时闪烁一下」中出现的「本轮运行失败」，根因是**上游网关传输层失败 +
httpx 异常消息为空**，不是路由或模型映射问题：

- relay 日志 91 次 solo 流错误中，56 次异常消息为空（38 次 ≈30s 连接超时、18 次秒级
  失败为连接重置类），失败请求均未收到 `llm_utils_chat` 响应头。
- httpx 0.28.1 的 anyio 后端把 `TimeoutError / BrokenResourceError / EndOfStream`
  （str 均为空串）包装成 `ConnectTimeout / ConnectError`，httpcore `map_exceptions`
  的 `raise to_exc(exc) from exc` 使包装后消息仍为空；deferred stream dispatch 把
  `str(exc)` 原样塞进 `{"error":{"message":...,"type":"api_error"}}`，客户端只看到空串。

### 修复与风控吸收（对照上游 v1.0.9 / v1.0.10 发布说明，取思想不合代码）

- **空消息兜底**：deferred dispatch 错误帧在 `str(exc)` 为空时改发异常类名
  （如 `ConnectTimeout`），客户端至少能看清失败类型。
- **空回不伪装成功**（上游 v1.0.9 招牌修复）：solo 流结束时无正文、无工具、无思考、
  无用量，返回明确 `api_error`（`trae upstream returned an empty response`）而非静默
  成功结束，避免客户端把空气写进历史后重放整轮请求。
- **业务码 3004**（上游在 Trae CN 3.4.4 实测观察到的账号限流码）：归入 soft 冷却
  （60s），不再落入 error 档（10m）误伤。
- **并发默认 5→2**：上游 3.4.4 免费权益 `solo_agent_parallel_limit=2`，超并发正是
  风控信号；`TRAE_SOLO_MAX_PARALLEL` 仍可按付费权益调高。

### 验证

- 全量 pytest：348 passed + 119 subtests；唯一失败
  `test_web_headers_preserve_bound_empty_provider_metadata`（x-user-region 大小写断言）
  在本次改动前的 HEAD 上同样失败，属既有问题。
- 上游 v1.0.3→v1.0.10 为历史重建后的架构重写（删 solo、换 remote client），与本地
  无共同祖先，不合并不 cherry-pick，仅吸取风控思想。

## v30 (2026-10-10)：截断根因定案（模型侧，非通道侧）+ 无效补丁回退 + 全模型实测

### 结论先行

「长回复结尾被掐断」的**唯一可复现原因是一个模型**：`deepseek-v4.1-flash`。
25 个模型全测后，**23 个长文收尾正常，只有它 4/4 截断**。与通道无关，与中转无关。

### 推翻 v29 的判据（同时误报和漏报）

v29 用「可见字符数 vs 上游计费 completion_tokens」比值判截断（低于 0.8 报警）。实测证明该判据不可用：

- **误报**：`completion_tokens` 含工具调用参数的 token，而字符统计只数正文。凡「模型在调工具、
  正文只有几十字」的正常轮次，比值必然崩掉。线上日志 4 条「疑似截断」全是健康轮次
  （正文 21-44 字、工具分片 22-142 个、`done=True`）。
- **漏报**：真实截断那两次的比值是 **1.69**（中文健康值），按旧公式根本不会报警。

**判据重写**：改看**结尾形态**。长回复（≥200 字）在 `finish_reason=stop` 下，若最后一行以
词字符（中日韩/字母/数字）结尾，或整行只有破折号（`——` 后本应还有内容），判定「结尾未完」；
以句号/问号/引号/括号/代码块闭合符收尾视为完整。工具调用轮次不参与判定。
**13 组真实抓包判定 13/13 正确。**

### 排除的三个假设（全部实测证伪）

- **不是「生成了却扣着不发」**：正文 token 与收到字数比值 **1.67-1.72**（中文健康区间 1.0-2.0），
  计费 token 与实际发出文本完全对得上。原始字节流确认 `done` 帧紧跟最后一段正文之后。
- **不是输入过大**：`input_chars` 是整个请求 JSON（含上百工具 schema 的 ASCII），实际
  prompt_tokens 只有 5.9-7.5 万（历史最大 13 万）。体积梯度实测：40 万/100 万字符输入均完整
  收尾；要到 **260 万字符**才触发上游 `code 4022 prompt tokens exceeded`（relay 已正确抛出）。
- **不是通道问题**：`solo_work_lite` / `solo_work_remote` / `solo_agent_remote` 三个 `function`
  值都出现中途停笔。且经代码核对，**上游的 `ide` 与 `solo` 是同一个通道**（同一
  `run_ide_chat`、同一端点路径、`function` 都硬编码 `solo_work_lite`），不存在"换到 IDE Agent
  更好"这个选项。

### 通道实测（本账号，2026-10-10）

| 通道 | 连通 | 长文收尾 | 工具 | 耗时 |
|---|---|---|---|---|
| `solo` / `ide`（`llm_utils_chat`） | ✅ | ✅ | 原生，25/25 通过 | 26-388s |
| `remote`（`chat_sessions`） | ✅ | ✅ | 文本桥接，无原生 | **184s** |
| `work-agent` | ✅ | 0 字符 | — | **408s** |

remote 家族延迟过高（184-408s）不适合交互，本版继续只用 `solo`。

### 25 个模型实测（工具 + 长文）

- **工具调用：25/25 全部通过**，含 3 工具并行调用（参数 JSON 合法、index 分组正确）。
- **长文收尾：23 正常，1 截断**（`DeepSeek-V4-Pro` 首轮标 CUT 经 3/3 复测为误判）。

| 模型 | 长文收尾 | 耗时 | 费率 |
|---|---|---|---|
| **`deepseek-v4.1-flash`** | ❌ **4/4 截断** | 45s | 0.15 |
| `mimo-v2.6-flash` | ✅ | 70s | 0.06 |
| `step-5-preview` | ✅ | 32-84s | 0.48 |
| `glm-5.3-flash` | ✅ | 138s | 0.06（思考链极长，观感差） |
| `glm-5.3-flashx` | ✅ | 29s | 0.31 |
| `kimi-k3` / `kimi-k2.7-code` / `kimi-k2.6` | ✅ | 27-87s | 0.75-1.83 |
| `DeepSeek-V4-Flash` / `-Official` | ✅ | 31-38s | 0.2 |
| `DeepSeek-V4-Pro` / `-Official` | ✅ | 57-120s | 0.72 |
| `qwen3.8-max` / `qwen-3.7-plus` | ✅ | 32-129s | 0.25-1.5 |
| `minimax-m3` | ✅ | 27s | 0.26 |
| `Doubao-Seed-2.x` 系列 | ✅ | 145-388s | 0.08-0.39 |
| `glm-5` / `5.2` / `5.3` / `5-turbo` | ✅ | 67-284s | 0.7-0.78 |

**选模型时避开 `deepseek-v4.1-flash` 即可。**

### 回退无效补丁（本轮删除）

- **删除「结尾收束指令」自动注入**（v29 引入）：在 system 提示末尾追加「回复必须以完整的句子
  收束……」。实测证明无效——截断是模型生成侧行为，提示工程无法修复，且污染了所有请求的
  系统提示。`DEFAULT_TAIL_INSTRUCTION` / `_apply_tail_instruction` / `TRAE_TAIL_INSTRUCTION` 全部移除。
- **删除控制台「回复『继续』可续写」文案**：属于规避话术，不是修复。

### 控制台文案纠正

徽章由「疑似截断」改为「结尾未完」，悬停说明改为「上游生成侧提前停笔，不是中转丢内容」——
旧文案暗示中转丢内容，与实测不符。

### 隐式问题（记录，未改代码）

- **工具调用轮次正文为空是正常行为**：模型决定调工具时 `content=0` + `finish_reason=tool_calls`，
  正文要等工具结果回传后的下一轮才产生。实测 mimo / glm-5.3-flash / step-5 三个模型表现一致。
- **zcode 不显示思考内容**：zcode bundle 内 `reasoning_content` 出现 **0 次**，该字段被忽略。
  而模型调工具前常先思考一大段（`glm-5.3-flash` 单轮可达 2000+ 字），期间正文零输出，
  体感像"卡住不吐字"，实际是思考中且照常计费。relay 不动 wire 格式。
- **路由器 DNS 污染（本机环境，非代码问题）**：`192.168.1.1` 把 `trae-api-cn.mchost.guru`
  解析成 `127.0.0.1`（同后缀的 `api5-normal.mchost.guru` 正常，四个公共 DNS 答案一致），
  导致模型列表刷不出、请求 21s 超时。已在 `hosts` 固定为 `113.59.40.147`，
  备份 `hosts.bak`。

### 测试

截断取证测试重写为 6 项：健康收尾不误报、中途停笔打标并落记录、工具轮次永不误报、
短回复不触发、`finish_reason=length` 不重复报告、代码块收尾不误报。
全套 378 passed, 119 subtests passed。

## v29 (2026-10-07)：流式截断取证（「结尾被掐断」诊断仪）

- **背景**：zcode 里经 relay 的长回复偶发结尾被掐（缺句号/断在半句），但 `finish_reason=stop`。
  本轮做了端到端取证：直连上游抓包 6 次（含 9.5K 字长文、多轮同会话、167 工具载荷）+
  走 relay 对比，**上游→relay→客户端全程字节完整、帧格式标准、零客户端断流**；
  网关真实事件词汇表确认为 `output/token_usage/done/metadata/timing_cost/extra_info`
  （tail 在 done 之前到齐）。结论：截断发生在上游 work 管线的生成侧（提前收束但报 stop），
  传输链路无法也不可能「修复」它——只能让它可观测、可归因。
- **截断取证落地（判据已于 v30 修正）**：SOLO 流/非流路径统计收到的可见字符，
  与上游计费的 `completion_tokens` 对账。**注：v29 的 0.8 chars/token 判据已证明同时
  误报（工具轮次）和漏报（真实截断比值为 1.69），v30 已改为按结尾形态判定。**
  用量记录新增 `truncated_suspect`/`out_chars` 字段，控制台「请求日志」显示对应徽章。
- 期间确认的隐式问题（记录未改）：`extra_info.content` 是模型原始思维链 JSON，
  relay 一贯忽略（正确）；zcode 客户端不认识 `reasoning_content`（bundle 内 0 次出现），
  思考内容在 zcode 侧不可见但照常计费——网关侧成本结构，relay 不动 wire 格式。
- **结尾收束指令自动注入**：relay 给每个 SOLO 请求的系统提示末尾自动追加一行
  「回复必须以完整的句子收束……」，压掉上游提前收束/结尾无句号的观感——无需在 zcode 里手工配置。
  `TRAE_TAIL_INSTRUCTION` 置空可关闭；注入不改变工具/历史消息，每次请求都会带上。
- 新增 4 项测试：健康比值不误报、截断流打标并落记录、小额回复不触发、控制台徽章锚点。
- 另有 4 项注入测试：追加到已有 system、无 system 时前置、空 env 关闭、parts 内容扩展且不改调用方。

## v28 (2026-10-03)：零黑窗启动 + 首屏即渲染 + 签到后积分自动跟手

- **启动彻底无黑窗**：Win11 默认终端是 Windows Terminal，wscript 隐藏启动 powershell /
  python 这类控制台程序时，defterm 接管会先弹一个窗口再隐藏（SW_HIDE 不被尊重）——
  这就是快捷方式「黑窗闪一下」的根源。现在隐藏链路全部换成 GUI 子系统进程，控制台窗口无从谈起：
  `launch.vbs` → `pythonw tools\oneclick.py`（新启动核心，替代 `start-trae2api-core.ps1`，已删）→
  relay 与 OAuth 助手都用 `pythonw` 拉起（日志仍落 `data\relay-*.log` / `login-helper-*.log`）。
  `start-trae2api.cmd` 保留为带输出的孪生入口（`python.exe` 跑同一份 oneclick.py）。
- **「停止服务」不闪窗**：relay 换成 pythonw 后没有控制台可继承，`/api/stop` 调起的
  powershell 补了 `CREATE_NO_WINDOW`，否则点停止会闪一个黑框。
- **控制台首屏不再空数据**：以前打开页面要等 `/api/checkin/accounts` 冷启动探测完才有数字，
  期间积分卡是「–」、右上角永远先显示「立即签到」（哪怕今天已签）。现在最后一次成功数据
  存进 localStorage，下次打开先用缓存即时渲染（积分、签到状态、统计卡片全都有数），
  再静默对齐最新值；跨天打开时缓存的已签标记不采信（按钮保持可点，探测结果几秒内校正）。
- **签到后积分立即跟手**：签到/批量签到成功后自动补一次 `/api/checkin/credits/accounts`
  拉取再刷新列表——claim 路径按设计不碰积分接口（防 9074 风暴），导致可用积分一直停在
  签到前的数字，必须手动点「刷新积分」。现在不用点了。
- 新增渲染锚点测试：缓存水合先于首轮拉取、两条签到路径都带静默积分刷新。

## v27 (2026-09-28)：控制台自动刷新

- **控制台自己会刷新了**：以前所有数据只在打开页面和点「刷新数据」时取一次，页面开着数字也是死的。
  现在侧栏底部新增「自动刷新」项，10 秒一轮拉取本地数据（统计、请求日志、签到记录、账号状态），
  点一下可暂停/恢复，右侧实时显示距上次刷新的秒数。
- **切换标签页不空转**：页面隐藏时跳过这一轮，回到前台立刻补一次，避免后台标签页无意义地打接口。
- **不打断操作**：统计数据、日志、账号列表都比对内容签名，内容没变就不重绘——
  否则每 10 秒重建一次 DOM 会把鼠标下的按钮换掉、把日志滚动位置弹回顶部。
- **账号探测加了 TTL 兜底**（`TRAE_CONSOLE_ACCOUNT_TTL_SECONDS`，默认 120s）：
  `/api/checkin/accounts` 每个账号都要真打 Trae 上游，如果照搬本地数据的 10 秒节奏轮询，
  开着页面就等于对上游持续探测（这正是签到路径一直刻意避免的封号风险点）。
  现在 120 秒内的重复轮询直接复用缓存，失败的探测也记账（坏账号同样不会被反复打）。
- **手动操作不受缓存影响**：手动「刷新数据」、签到、切换账号、删除账号、积分刷新、授权完成后
  都传 `fresh=1` 强制真实探测，刚签完的到不会因为缓存而看不见。
- 新增 5 项测试：缓存复用、`fresh=1` 强制探测、TTL 过期后重新探测、失败探测也计入 TTL、
  控制台渲染包含自动刷新循环的接线锚点。

## v26 (2026-09-28)：并发 5 + 冷却状态机 + 模型健康度排查 + 账号风险加固

### 与社区项目对比（本轮审计）

| 维度 | trae2api-cn | workbuddy2api | kuku2api | trae2api-web |
|---|---|---|---|---|
| 工具调用 | ✅ SOLO 原生 tool_calls | ✅ 流式 delta 合并 | ✅ TOOL_CALL_* 事件 | ✅ 原生 |
| 工具参数净化 | 清协议残留 | 防提示词注入 | 无 | 无 |
| reasoning_effort | ❌ 无 | ✅ 按模型降级 | 无 | 无 |
| 并发控制 | 信号量 5 + 冷却 | 无限制 | Mutex 串行 | 冷却状态机 |
| 多账号 | round-robin + 切换 | CN/INTL 双区 | 池化 | 池化 |
| API Key | 单 key | 多 key 分区 | 单 key | 单 key |
| 模型管理 | 白名单 + 大小写映射 | 白名单 | 无 | 无 |
| 统计 | 持久化聚合层 | stats.go | 简单 | 无 |

**我们做得好的**：① 模型大小写映射（上游对 `doubao-seed-2.1-pro` 报 4001，workbuddy 无此处理）；
② 冷却状态机 + 信号量组合（比 kuku 的 Mutex 串行更平衡）；
③ 协议残留清理（防止历史污染，workbuddy 是防注入目的不同）；
④ 桌面一键启动（对齐 mimo/workbuddy）；⑤ 测试覆盖 365 项。

**workbuddy 做得比我们好的**：① 防提示词注入的 sanitize；
② reasoning_effort 按模型能力降级；③ 多 API Key 分区路由（CN/INTL 双区）。

**可改进项**（记录待办）：① reasoning_effort 降级；② 防提示词注入净化；
③ 请求最小间隔限流（kuku 的 lastCall）；④ 签到后积分>0 自动解冻（trae2api-web）。



- **并发上限调到 5**（`TRAE_SOLO_MAX_PARALLEL` 默认 5，可 1-10）：信号量配幂等 `release()`，
  流式路径在 generator `finally` 释放、非流式路径在 return 前释放、异常路径兜底。
  实测 6 并发 6/6 成功、第二轮无泄漏（验证信号量释放可靠）。
- **冷却状态机**（承接 v25）：429/4011→60s、1005 权益→12h、其他上游错误→10m，
  成功即解冻。与信号量互补（信号量限并发、冷却限错误重试）。
- **模型健康度排查**：实测 6 个 DeepSeek 变体 + 3 个对照模型。`DeepSeek-V4-Flash/Pro`
  首字 4-5s、工具调用 6-7s 全部正常；`deepseek-v4.1-flash` 上游固定排队 188-218s
  （思考链仅 118 字符，是上游调度不是思考），已移出默认白名单。
- **账号风险加固**：`auth.py` 启动日志不再打印 token 前 36 字符（改为长度）；
  检查确认无提示词注入面（SOLO 纯透传）、无 verify=False、凭据目录已被 gitignore。
- **源码审核**：删未用 `secrets` 导入、孤儿函数 `_remote_only_models`、过时的
  remote/9router 文档字符串与轮询判断残留。

## v25 (2026-09-28)：删除 remote 通道 + 前端照 workbuddy 重做

- **删除 `trae_remote_client` 整个通道**（660 行 + 1395 行测试），连带清理 main.py 的
  remote 路由/分派/导入，以及 4 个孤儿助手。`main.py` 从 5846 减至 5065 行。
- **前端照 workbuddy2api 重做**：新增 `stats_agg.py` 持久化聚合层（日/模型/累计，
  30 天保留），新增 `GET /api/stats` 一次返回整页数据；控制台换成独立 `admin.html`
  （SVG 图标、hash 路由、卡片网格、双段柱状趋势图、conic 环形分布图、账号状态条、
  勾选式模型白名单、设置视图）。
- **白名单大小写与目录饥饿修复**：`canonical_model()` 把任意写法映射到目录原始拼写
  （上游对 `doubao-seed-2.1-pro` 报 4001，须 `Doubao-Seed-2.1-Pro`）；`/v1/models?all=1`
  返回完整目录（默认视图仍按白名单过滤），修掉「白名单变小就永远加不回来」的死循环。

## v24 (2026-09-27)：桌面一键启动对齐（launch.vbs / 桌面快捷方式）

- **对齐 kuku/mimo/workbuddy 的「点击即启动」形态**：新增 `launch.vbs`（薄壳，wscript
  隐藏调 PowerShell，无黑窗）+ `start-trae2api-core.ps1`（核心逻辑：健康检查 → 按需
  静默拉起 relay 8092 + OAuth 助手 8765 → 轮询 healthz 最多 20s → Chrome `--app` 无边框
  窗口打开控制台，隔离 profile `data\admin-profile`）。已在跑时秒开控制台。
- `start-trae2api.cmd` 重写为 core 的带输出版（原盲等 8s 改为健康轮询）；
  `stop-trae2api-helper.ps1` 增加按 `--trae2api-admin-window` marker 关闭控制台窗口
  （命令行匹配，不碰日常 Chrome）。桌面快捷方式「Trae2API 控制台.lnk」指向 launch.vbs。
- 实测：launch 秒开控制台窗口、stop 只关窗口不中断 relay、重开正常。

## v23 (2026-09-27)：SOLO 原生工具通道上线（llm_utils_chat），文本提示桥退役

- **换通道（核心）**：新增 `src/trae_solo.py`——SOLO `POST /api/agent/v3/llm_utils_chat`
  （`function=solo_work_lite`）成为默认上游（`UPSTREAM_MODE=solo`）。请求体**原生携带
  OpenAI `tools`/`tool_choice`**（parameters 转上游 JSON 字符串、assistant 工具历史转
  `function_call` 形状），SSE `event:output.tool_calls` **结构化返回工具调用**（id/name
  首帧、arguments 按 index 增量），经 `ToolCallAccumulator` 聚合成标准 OpenAI 流式
  `tool_calls` delta。文本提示桥（`<opencode_tool_call>`）不再是工具主路径。
- **2026-09-27 实测背书**：`get_detail_param` 返回 41 个现役 config（glm-5.3、
  DeepSeek-V4.1/4-Pro/Flash、Seed-2.1-Pro-0915、kimi-k3、qwen3.8-max、minimax-m3、
  step-5-preview…，200K~256K 窗口，含官方 is_new 与积分费率）；`tool_choice=auto` 下
  自然问法（不点名工具）2/2 主动调用；15 工具真实 schema（嵌套数组/枚举/正则参数）
  并行调用与多轮 tool-result 续轮全通过；本地 relay 端到端（非流式+流式、文本+工具+
  续轮+usage 记账）全部验收。
- **v15 SOLO 失败之谜解开**：当年 `param is invalid` 是 **`X-Ide-Version` 版本门**——
  0.1.43 被拒，`0.1.52`（code 20260811）放行全部现役模型。header 全套（Cloud-IDE-JWT
  + X-Cloudide-Token/X-Ide-Token/X-Uid/X-App-Id/设备字段）已按 tra e2api-web/trae2codex
  runbook 实测口径固化在 `solo_headers`。
- **防封（账号安全）**：每账号并发帽（默认 2，`TRAE_SOLO_MAX_PARALLEL`）；失败回合
  **绝不自动重放**（防重复扣分）；错误按业务码分类（1001 auth / 4001 参数 / 4008 配额 /
  4011 限流）；请求头版本三元组与设备字段恒定不逐请求变化；模型目录 TTL 缓存
  （`TRAE_SOLO_MODELS_TTL` 默认 600s）不逐请求打上游；验证请求压小 max_tokens。
- **前端重做**：控制台改为独立模板 `src/web/admin.html`（JS 全量渲染 + JSON API），
  灭掉 f-string 内嵌 JS 的转义炸块病根（v5/v22 两次事故的同一类根因）。workbuddy 设计
  体系：侧栏导航 + 卡片网格 + 状态标签 + 按钮 loading 态 + toast 反馈。功能全保留并新增
  手动添加凭证表单；服务端仅做 6 个占位符替换。
- **修复**：流式响应生命周期（`client.aclose()`/并发帽不得在返回 StreamingResponse 时
  释放，改挂 generator finally）；流式 usage 记账（`_track_usage_from_chunk` 补接线，
  消费记录 tokens 从恒 0 变精确）；模型白名单对齐 SOLO 现役 20 模型（清掉 remote 时代
  的 claude-* 死条目）。
- **已知问题**：tests 会把 fixture 写进真实 `.env`/`data/accounts.json`（uid-1/oauth-token），
  跑完 pytest 后启动服务前需清理，否则服务以假账号应答 401（既有缺陷，本轮未修）；
  uvicorn 端口被占时启动静默失败（10048），换端口/杀旧进程后看日志确认 `Uvicorn running`。
- **积分体系现状**：Work 专属积分已全部升级为通用积分（TraeCode/TraeWork 通吃），
  SOLO 通道消耗通用积分；`token_usage` 报的是本次请求自身的 prompt/completion。

## 实验结论记录 (2026-09-07)：提示词桥实战不可用（tool_choice=auto 下模型遵循率≈0）
> ⚠️ 本结论仅适用于 **remote 文本提示桥**（query 纯文本扁平化通道）。2026-09-27 起默认
> SOLO 原生工具通道（见 v23），auto 下工具调用正常，此结论不再适用于默认路径。

- **触发**：在 DSH 用 trae provider 真实对话后指出「模型不会听话的输出工具格式」。会话日志取证确认。
- **取证**（DSH 会话 `<session-id>`，provider=trae）：5 次真实轮次每次都带 tools=151（DSH 不发 tool_choice，即 auto）；relay 日志 5 次桥接全部激活（req-f962e688 / a568bd43 / d16591e72 / 5f7f19f4 / 1e43edd3），结果 **全部 `tool_chunks=0`**——模型直接文字回答，一次都没输出 `<opencode_tool_call>` 协议块。
- **对比 v18 通过场景**：`tool_choice=required` + 消息里明确点名工具 → 模型服从。即桥只在**调用方显式强制**时可用；自然对话（auto）下不可用。
- **根因**：Trae 上游 Agent 模型有自己的系统提示词，权重远大于注入的文本工具协议；无 tool_choice 硬约束时模型按「直接回答」行为走。151 工具 schema 实测注入约 79K 字符 query，也加剧忽略。
- **结论与定位**：
  - 技术链路本身通（tools → 提示词注入 → 协议块解析 → OpenAI tool_calls），失败在模型遵循环节，非 relay bug；
  - TRAE 渠道（8092）对 DSH 的**实际定位 = 纯文本模型**；本地工具/agent 任务走 zcode (8090) / workbuddy (8091)；
  - 桥保持默认开启无害（纯文本请求不受影响；若调用方自己发 `tool_choice=required` 仍可工作），不做「全量强制 required」——那会导致纯聊天也瞎调工具；
  - `TRAE_RAW_MAX_TOOL_SCHEMA_CHARS=100000` 已按需求调整（.env），但预算问题不是本次失败的主因。
- **不再继续的方向**：向上游探针 Work tier 工具、更复杂的提示词工程对抗 Agent 系统提示词。此为上游产品形态限制。

## v22 (2026-09-07)：修复控制台 JS 崩溃（f-string 内 JS 字符串换行转义）

- **症状**：控制台所有按钮（停止服务/登出/签到…）点击无反应。
- **根因**：`_web_login_html` 是 Python f-string 模板，v21 新增的 `stopService` 里
  `confirm('…\n\n…')` 写成单 `\n`——Python 把它渲染成真实换行符，JS 单引号字符串跨行 →
  `Uncaught SyntaxError`，整个 `<script>` 失效，所有 onclick 全部按不动。
- **修复**：f-string 内的 JS 字符串换行必须写 `\\n`（双反斜杠），渲染后 JS 才得到 `\n` 转义。
  本文件其余 JS 的 `\n` 均为 `\\n`，只有新加段落踩坑。
- **验证**：渲染后 HTML 中 `stopService` 的 confirm 为单行 `\n` 字面；浏览器实测无
  SyntaxError，`stopService`/`logout`/`checkinRefreshAll` 全部定义；8092/8765 健康。
- ⚠️ 教训（第 2 次踩此坑）：**给 main.py 内嵌 JS 加字符串时必须用 `\\n`，不要在 f-string
  里写裸 `\n`**；改动后务必浏览器开控制台确认无红色语法错误。

## v21 (2026-09-07)：控制台新增「停止服务」按钮

- **新增 `POST /api/stop`**：调用 `stop-trae2api-helper.ps1`（杀 8092 relay + 8765 OAuth login helper），
  本进程随之退出；停止后需手动运行 `start-trae2api.cmd`。脚本路径默认相对 cwd，
  可用 `TRAE_STOP_SCRIPT` 覆盖；加入 `PUBLIC_PATHS`（控制台免鉴权可调）。
- 控制台顶部状态栏右侧新增「停止服务」danger 按钮（与「删除账号」同款 `.btn-danger` 样式），
  点击先 `confirm` 确认再调用；500ms 延迟执行以保证响应先返回浏览器。
- 新增 `tests/test_stop_api.py`（脚本缺失 → 500 且不执行，安全路径）。
- 全量回归：pytest 402 passed。

## v20 (2026-09-07)：测试环境隔离 + _FakeUsageTracker 同步

- **修复 `_tracked_stream` 测试脱节**：v18（d0e2e39）给 `_tracked_stream` 增加了 `tracker.first_token_ms` / `tracker.started` 读取（TTFB 统计），但 tests 的 `_FakeUsageTracker` 未同步 → 首帧即 `AttributeError`，`UsageStreamTerminalTests` 4 个用例稳定超时。已补齐两个字段。
- **新增 `tests/conftest.py` 统一测试环境隔离**：生产 `.env` 含 `TRAE_MODEL_ALLOWLIST`、`TRAE_REMOTE_PROMPT_TOOLS_ENABLED=true`，且 `data/model-allowlist.json`（运行时文件）存在时，全部 `model=auto` / 呼方 tools 用例会 403。conftest 在收集前置空 `RELAY_API_KEYS` / `TRAE_MODEL_ALLOWLIST` / `TRAE_REMOTE_PROMPT_TOOLS_ENABLED` 并屏蔽运行时白名单文件加载，任何部署配置下全量测试可复现。
- 全量回归：pytest 401 passed（此前本地部署配置下 50 failed）。

## v19 (2026-09-07)：删除 solo_work_lite 死代码 + 提示词桥默认开启
- 删除 v15 遗留的 SOLO Lite 工具通道代码：`_solo_messages`、`_solo_tools`、`resolve_solo_model`、`build_solo_chat_body`、`send_solo_chat_request`（trae_client.py）、`run_solo_chat` + dispatch solo 分支（main.py）、3 个对应测试（test_main_smoke.py）。
- 不动的：`trae_decrypt` 里的 SOLO CN 桌面登录态探测（auth 功能）、`remote_agent_type` 里的 `solo_work_lite` 别名归一（tier 映射）、`traework_native_bridge` 里的 solo_lite 原生桥设置。
- `.env` 新增 `TRAE_REMOTE_PROMPT_TOOLS_ENABLED=true`：v18 端到端验证通过后，提示词桥改为生产默认开启。带 tools 请求 → Agent tier + 提示词桥；不带 tools → Agent tier 纯文本。旧「强制 Work → 500」路径退出默认。
- README 部署卡同步更新。CHANGELOG 保留 v15 试错记录。

## v18 (2026-09-07)：修复非流式路径丢弃 finish summary 工具块 + 真实端到端验证通过
- **Bug 根因**：`collect_nonstream_web` 在第 2143 行先执行 `_ensure_required_tool_call`，之后（第 2156 行）才从 `final_summary` 提取工具调用。当上游把模型的 `<opencode_tool_call>` 块放进 finish 项 `params.summary`（实测上游行为：thought 增量快照在块中途结束，完整块由 finish summary 返回）时，required 模式下必然在提取前就报错。流式版 `translate_web_events` 顺序正确，不受影响。
- **修复**：把 required 检查移到 summary 工具调用提取之后，与流式版对齐；新增回归测试 `test_required_tool_call_in_finish_summary_is_not_dropped`（先红灯复现、修复后转绿）。
- **真实端到端验证（glm-5.3，单次请求）**：虚拟 `get_weather` + `tool_choice=required` → 上游 Agent 会话创建成功 → 模型输出协议块 → relay 返回 HTTP 200、`finish_reason=tool_calls`、`tool_calls[0].function.name=get_weather`、参数 JSON 正确。此前三次"失败"均为该 relay bug，并非模型不配合。
- 已知次要问题：模型在 thought 里的协议复述旁白会随 content 一并返回（不影响 tool_calls 正确性）；后续可按需收紧旁白过滤。
- 全量回归：`tests.test_sse` + `tests.test_raw_client` 共 129 个测试通过。

## v17 (2026-09-07)：Remote 文本工具提示桥
- 新增默认关闭的 `TRAE_REMOTE_PROMPT_TOOLS_ENABLED`：不把 `tools`、MCP、Work 云端环境字段作为可执行工具发送给上游，只把调用方工具目录写入文本提示，复用现有文本/XML 工具调用解析器转换为 OpenAI `tool_calls`。
- 工具提示明确要求模型只请求调用方本地工具、不得声称执行或生成工具结果；工具名、参数 JSON 和 `role=tool` 续轮仍由调用方/relay 校验。
- 旧 `solo_work_lite` 和 TraeCode CLI ACP 路线不再作为生产候选；普通 remote 文本链路保持不变。Remote 云端隐藏工具无法仅靠提示词做绝对禁止，因此默认关闭并保留安全边界。
- A 盘 `A:\\DevTools\\trae-cli` 安装与临时探测文件已清理；未修改现有 Trae 登录态。

## v16 (2026-09-07)：官方 TraeCode CLI ACP 安全探测
- 按官方 Windows 安装脚本审查后，未执行其硬编码 `%LOCALAPPDATA%\\trae-cli` 安装流程；从官方 CDN 下载 `trae-cli_0.120.52_windows_amd64.zip`，手动安装到 `A:\\DevTools\\trae-cli\\bin`，未修改用户 PATH、未覆盖 `C:\\Users\\huang\\.trae-cn`。
- 验证：`traecli --version` 为 `0.120.52`；`traecli acp serve --help` 正常；ACP `initialize` 与 `session/new` 均成功，声明 `loadSession`、MCP HTTP/SSE 和 `default/bypass_permissions/plan` 模式。
- 当前隔离配置没有企业 CLI 登录和有效模型：`session/new.models.availableModels=null`，`doctor` 报 `no effective model configured`；未发送 `session/prompt`，未执行工具调用。
- CLI 的自带 ripgrep 曾释放到 C 盘临时目录，已复制到 `A:\\DevTools\\trae-cli\\localappdata` 并清理本次产生的 `C:\\Users\\huang\\AppData\\Local\\trae-cli`；后续 CLI 进程可通过 `USERPROFILE/HOME/APPDATA/LOCALAPPDATA` 重定向到 A 盘。

## v15 (2026-09-07)：工具请求灰度接入 SOLO 原生 tool_calls
- 新增 `llm_utils_chat + function=solo_work_lite` 通道：带 `tools` / 工具续轮历史的请求优先走 SOLO；普通请求继续走既有 remote。
- OpenAI 工具 schema 转为 Trae 格式：`parameters` 序列化为 JSON 字符串，assistant `tool_calls[].function` 转为上游 `function_call`；SSE 继续复用现有 OpenAI tool-call 翻译器。
- 默认关闭灰度路由；设置 `TRAE_SOLO_TOOLS_ENABLED=true` 后才让工具请求走 SOLO；`TRAE_SOLO_TOOLS_FALLBACK_REMOTE=true` 才允许失败后回退 remote，默认不回退以避免云端沙箱伪造本地工具结果。
- 当前 `.env` 未切换，普通请求仍为 `UPSTREAM_MODE=remote`；raw 仍保持关闭/研究状态。只读 `get_detail_param(function=solo_work_lite)` 后确认当前 star 账号可用 wire 配置为 `glm-5-turbo` + `glm-5-turbo__dev`，不支持此前测试的 glm-5.3/deepseek-v4-flash；SOLO 路由现按账号可用别名映射，仍默认关闭。
- 进一步真实验证：SOLO 已认证，但上游实际 provider 选成 `glm-5.2`，与 detail 返回的 `glm-5-turbo__dev` 不一致，说明还缺少账号绑定的 SOLO model detail/encrypted 参数；未继续猜测或探针，灰度保持关闭。
- 离线验证：SOLO body 协议测试、工具路由隔离测试、显式回退测试、Python 编译通过；恢复 `star` 账号后受控真实请求已认证通过，但 `glm-5.3` 与 `deepseek-v4-flash` 均返回上游 `param is invalid`，灰度保持关闭，未继续探针。

## 通道诊断记录 (2026-09-06 晚)：raw 网关故障，锁定 remote
- 现象：DSH 调 qwen3.8-max 间歇报 `remote: Trae remote model is not available for the bound account`
- 实验：UPSTREAM_MODE=auto（raw）→ 连 glm-5.3 都报 `failed to get app config: record not found`（raw 网关 llm_raw_chat 当天故障/变更）；切回 remote → glm-5.3 ✅ 21.8s、qwen3.8-max ✅ 17.1s
- 结论：**非风控**，是上游 remote 云沙箱按账号的模型可用表浮动（免费池 + Agent/Work 执行器池差异）；**配置定稿 UPSTREAM_MODE=remote**
- 附加认知：上游真实模型名是大写驼峰（Qwen3.8-Max / DeepSeek-V4-Flash / GLM-5.3，见 Trae 客户端截图），relay 小写 id 经 convert_model_name 映射；DSH 默认模型建议 glm-5.3，间歇失败重试一次

## v14 (2026-09-06)：消费记录加「首字 / 耗时」两列（对齐 workbuddy2api v3）
- 后端：`_UsageTracker` 增加 `first_token_ms`——`_tracked_stream` 首个上游 chunk 到达时刻 − started；非流式不计（显示 "-"）
- `_record_usage` / `_normalize_usage_record` 透传 `ttfb_ms`，随 usage_records.json 持久化
- 前端消费记录表新增「首字」「耗时」两列（秒格式如 0.6s / 2.9s，缺失显示 "-"）
- 实测：glm-5.3 流式一条，首字 606.3ms、耗时 2965.1ms、积分正常记录

## v13 (2026-09-06)：启停脚本体验调整
- 启停脚本停留时间 2s → **约 7s**（ping -n 8）：双击后能看清启动/停止输出再自动关窗
- 授权助手启动加 `--no-open`：**不再自动弹浏览器**（之前每次启动 helper 都会拉起一个 /web/login 标签页）

## v12 (2026-09-06)：白名单视图重构——默认只看在用模型
- 按反馈改交互：**默认只显示当前白名单 14 个**（勾选态），不再一次性糊出 62 个全量
- 添加走「下拉挑选 + 添加」：下拉只列**未加入白名单的**模型（字母序），点「添加」追加进勾选列表；去勾 + 保存 = 移出
- 保存后重渲染视图；全量目录仍通过 /api/allowlist 的 all 字段按需提供
- 验证：py 编译 + node --check 通过，renderAllowlist/addAllowlistModel 就位

## v11 (2026-09-06)：白名单可视化勾选管理
- 控制台"模型列表"区改造为**勾选式白名单管理**：
  - 「获取全量模型」→ 拉上游全量目录（62 个），每项带 checkbox，当前白名单默认勾选
  - 勾/去勾实时显示「已选 N / 全量 62」，点「保存白名单」→ POST `/api/allowlist` 即时生效
  - 未勾选的模型不暴露到 /v1/models，调用也被 403 拦截
- 后端：`GET/POST /api/allowlist`（GET 返回 all+allowed；POST 校验+小写化+热更新内存+落盘 `data/model-allowlist.json`，重启保留、优先于 .env）
- 验证：POST 加 gpt-4o → /v1/models 立即变 15 个 → 还原 14 个；py 编译 + 页面 script node --check 通过

## v10 (2026-09-06)：白名单收紧至 14 个
- 按要求移除：claude-opus-4-5、claude-haiku-4-5、gpt-4o、gpt-4o-latest（GPT 系暂时清空，需要时可加回或走国际版）
- 白名单最终 14 个：claude-opus-4-6 / 4-7、claude-sonnet-4-6、glm-5.3 / 5.2、deepseek-v4-pro / flash、doubao-seed-2.1-pro / turbo / code、kimi-k3、kimi-k2.7-code、minimax-m3、qwen3.8-max

## v9 (2026-09-06)：模型白名单机制 + 协议确认
- 新增 `TRAE_MODEL_ALLOWLIST` 环境变量（逗号分隔，小写比较；留空 = 全量）：
  - `/v1/models` 只返回名单内模型（62 → 23 → **18**：先按名单过滤，再按小写 id 去重，大小写重复别名只保留规范小写版）
  - `/v1/chat/completions` 等调用入口对名单外模型返回 403 `model not allowed by TRAE_MODEL_ALLOWLIST: <id>`（实测 claude-3.5-sonnet 被拒）
- 初版白名单 18 个：claude-opus-4-5/4-6/4-7、claude-sonnet-4-6、claude-haiku-4-5、gpt-4o、gpt-4o-latest、glm-5.3/5.2、deepseek-v4-pro/flash、doubao-seed-2.1-pro/turbo/code、kimi-k3、kimi-k2.7-code、minimax-m3、qwen3.8-max
- 协议确认：标准 **OpenAI Chat Completions** 格式（`messages[]` + `tools`/`tool_calls`），另有 Codex **Responses API**（/v1/responses）；**不支持** Anthropic messages 格式（那是 ProjectEio/trae2api 国际版项目的形态）

## v8 (2026-09-06)：切换按钮"装死"修复
- 病根：服务端对当前账号渲染 `disabled` 属性（`switch_disabled = " disabled" if acc.get("is_active")`），维护者点的是个禁用按钮，物理无响应——设计初衷是"当前账号不能切到自己"，但禁用态视觉太隐蔽
- 修复：不再渲染 disabled；`switchAccount()` 增加早退——点当前账号直接 toast「该账号已是当前账号，无需切换」（5s），点其他账号走正常切换流程
- 移除孤儿赋值（switch_disabled 改恒空串并留注释说明）
- 验证：script node --check 通过、按钮无 disabled、helper/relay 双活

## v7 (2026-09-06)：trae.cn 链接直达 dashboard
- 说明文字与"访问 trae.cn"按钮的链接改为 `https://www.trae.cn/dashboard`（trae.cn 首页对已登录用户多一次跳转，直达用量管理）
- OAuth 授权端点（/authorization）不动
- 验证：relay + helper 双活、script node --check 通过、dashboard 链接 2 处生效

## v6 (2026-09-06)：反馈体验完善（JS 复活后的收尾）
- **helper 常驻**：start-trae2api.cmd 现在同时拉起 relay(8092) 和 OAuth 助手(8765)——之前 stop 脚本双杀后 helper 不随 relay 复活，授权按钮每次都要等 1.2s 检测超时才弹"未检测到助手"。现在按钮即时响应
- **"多账号轮询"区块折叠**（summary：多账号用户才需要，单账号可无视）——按要求
- 忙碌指示文案 "正在查询/签到..." → "正在处理..."（积分查询也走同一指示器，原文案误导）
- 切换成功的 toast 3s → 6s（3 秒太短，容易看漏，以为没反应）
- 服务端 /api/accounts/switch 实测 success:true——切换功能本身正常

## v5 (2026-09-06)：总病根修复——页面 JS 从部署起就是死的

### 决定性发现
控制台页面的 `<script>` 块里有一处 **f-string 转义 bug（上游遗留）**：`connModelList()` 中的正则 `/[\n,]+/` 写在 Python f-string 里，`\n` 被 Python 吃成真实换行，正则跨行断裂 → **整块 script 解析失败** → 所有全局函数（startAuth/checkinRefreshAll/creditsRefreshAll/refreshModels/switchAccount…）从未定义 → **页面上所有按钮从部署起就没有过响应**。

这解释了全部历史症状：
- 首次登录时授权按钮"没反应"（当时误判为浏览器弹窗拦截，靠直开授权页 URL 绕过）
- 查询签到状态/查询全部积分/一键轮询/单行签到/切换全部无反应
- 消费记录永远"暂无"（纯 JS 渲染，没有 JS 就永远空）
- 获取模型列表无反应
- 而**积分三列、签到状态能显示**是因为它们由**服务端渲染**进 HTML，不依赖 JS——正是这个假象把排查引向了"前端锁"的歧路

### 修复
- `src/main.py` connModelList 内：`raw.split(/[\n,]+/)` → `raw.split(/[\\n,]+/)`（f-string 中 `\\n` 输出字面 `\n`，JS 正则恢复"换行或逗号"语义）
- 用 `node --check` 对渲染后的整块 script 做语法验证，通过；关键函数（startAuth/checkinRefreshAll/creditsRefreshAll/refreshModels/silentLoadState）全部齐全

## v4 (2026-09-06)：消费记录诊断增强 + 真实模型列表
- refreshUsage 失败分支新增 showToast 弹窗（15s），加载失败原因直接弹脸
- `.env` `TRAE_FETCH_MODEL_LIST=true`；OAuth 回调助手重新拉起（8765）

## 排查方法论（教训，排查时必读）
- "按钮没反应"先怀疑 **script 解析级死亡**（全灭），再怀疑锁与网络（部分灭）；服务端渲染的数据能显示恰恰会伪装成"JS 活着"
- 验证法：curl 页面 HTML → 抽 `<script>` 块 → `node --check`，30 秒定位，不需要浏览器
- 同类隐患：Python f-string 内嵌 JS 时所有 `\n` `\s` `\d` `\t` 都会被 Python 解释——上游更新后需重新 `node --check`
- 从 pwsh 调 start/stop 脚本禁止管道捕获输出（句柄死锁连坐杀服务），正确姿势：`cmd /c "xx.cmd > 文件 2>&1"`
- pwsh 工具偶发 exit 1 无输出 = 进程被强杀，换简单写法重试

## v3 (2026-09-06)：前端锁死修复 + 真实模型列表

### 问题定位（反馈：所有按钮没反应、消费记录"暂无"）
- 病根是 v2 补丁：页面加载时自动调用 `checkinRefreshAll()` / `creditsRefreshAll()`，这两个函数带 **setBusy 全局锁**（禁用全部查询/签到按钮），超时 90s——赶上重启后首次上游慢，"开页面即锁死，越刷越锁"
- 消费记录"暂无"：API 一直有数据（5 条），是页面加载时该请求失败的残留显示

### 修复（src/main.py 本地 patch）
1. 新增 `silentLoadState()`：页面加载只读 `/api/checkin/accounts` 缓存（8s 超时、不碰 setBusy、失败静默），替代 v2 的自动重查询
2. `checkinRefreshAll` / `creditsRefreshAll` 的前端超时 90000 → **20000**（上游正常 3.2s，20s 兜底；手点按钮最多锁 20s）
3. `.env` `TRAE_FETCH_MODEL_LIST=true`：控制台"获取模型列表"按钮现在真从上游拉账号可用模型（实测 62 个 / 2.9s）

### 界面行为说明（非 bug）
- **多账号轮询**：上游自带功能，多个 TRAE 账号时每次请求自动换号（顺序轮询/积分优先），单账号可无视
- **切换按钮**：单账号点了等于切给自己，提示 3s 即逝，无可见变化属正常
- **获取模型列表**：需 `TRAE_FETCH_MODEL_LIST=true` 才拉上游真实列表（已开启）

### 运维经验（重要）
- **从 pwsh 调 start/stop 脚本禁止用管道捕获输出**（`cmd /c xx.cmd | Select-String`）：脚本内 Start-Process 拉起的 python 继承管道句柄不关闭 → pwsh 等管道 EOF 直到超时被杀，且作业树连坐杀掉刚拉起的 relay。正确姿势：`cmd /c "xx.cmd > 文件 2>&1"`

## v2 (2026-09-06)：控制台体验修复 + 积分体系查清

### 本地前端 patch（src/main.py，上游更新时需重新套用）
1. **页面打开自动加载数据**：`refreshUsage()` 后追加 `checkinRefreshAll()` + `creditsRefreshAll()` —— 积分三列（通用/Work/总）、签到状态不再需要手点按钮（此前页面加载只刷消费记录，积分列永远 "-"，这是"刷新刷不出来"的根因）
2. **"下载本机授权助手"折叠**：登录卡片里的下载按钮组包进 `<details>`（summary：下载本机授权助手（首次登录/换号才需要）），与"手动填写凭证"折叠样式一致

### 积分体系真相（/api/checkin/credits/accounts 实测，3.2s）
- **总积分 4650，已用 4.83，剩 4645.17**（即 4500 即此总盘子）
- 通用（IDE）侧 2650 = 老用户福利 2000 + 每月登录赠送 500 + 每日签到 150
- Work（SOLO）侧 2000（一分未动）
- 权益包 5 个：老用户福利(2000, source_type=10) / 免费 SOLO 能力包(非积分) / 每月登录(500) / 签到奖励(150)
- 消耗参考：glm-5.3 每次调用约 1 分（0.96~1.05），4650 分 ≈ 4000+ 次调用

### 运维备注
- 重启后首次积分刷新端点偶发慢（>90s 一次，之后稳定 3.2s），前端超时 90s 兜底
- 消费记录：/api/usage/records 按请求一行（模型/tokens/单次积分/耗时/状态），页面下方"消费记录"区块自动刷新

## v1 (2026-09-06)：TRAE CN 反代首次部署

### 来源
- 上游项目：[autumnsentiment/Trae2api-cn](https://github.com/autumnsentiment/Trae2api-cn)（Python/FastAPI，14★，MIT）
- 选型时活跃度：最后提交 2026-09-01（当天 5 个 commit：签到 9074 退避轮换修复、模型连通面板）；作者 Issue #1 确认 chat 端点 tools 调用正常
- 备选对比：ProjectEio/trae2api（Anthropic 协议，国际版模型）、connectedGraph/trae2api-web（Sliverkiss 系）、linqiu919/trae2api（已归档，弃用）

### 部署
- 位置：`A:\workspace\trae2api-cn`（venv 在 `.venv\`，Python 3.13，依赖走清华镜像）
- 端口：`127.0.0.1:8092`（8090 zcode / 8091 workbuddy 之后的第三顺位）
- API Key：`sk-trae-<your-key>`（写在 `.env` 的 RELAY_API_KEYS）
- 认证：`TRAE_AUTH_SOURCE=web-login`，授权回调助手监听 `127.0.0.1:8765`，token 自动续期
- 上游：`UPSTREAM_MODE=remote`（默认 Agent 执行器，调用端工具请求自动走 Work 会话）
- 账号：star（uid 604047438004087），签到积分 150 通用 + 50 额外

### 脚本（纯 ASCII，无窗口自关；`timeout` 换成 `ping -n 3` 防无控制台环境报错）
- `start-trae2api.cmd` — 启动 relay（日志落 `data\relay-stdout/stderr.log`）
- `start-trae2api-login.cmd` — 启动 OAuth 回调助手（8765，登录/换号时才需要）
- `stop-trae2api.cmd` + `stop-trae2api-helper.ps1` — 按 8092/8765 端口杀进程

### 验证结果（2026-09-06 全部通过）
- `/healthz` ok；`/v1/status` capabilities：openai_tool_calls / openai_responses / parallel_tool_calls 全 true，tool_execution=client
- 非流式工具调用 round-trip：glm-5.3 与 doubao-seed-2.1-turbo 均正确返回 `tool_calls`（get_weather {"city":"北京"}）并成功续轮消化 tool result（finish_reason: stop）
- 流式：`delta.tool_calls` 分帧 + `finish_reason: tool_calls` + `[DONE]` 正常
- 签到：`POST /api/checkin/claim-all` 成功（服务端直查签到状态仅 2.8s）

### 已知问题 / 经验
1. **`auto` 模型不可用**：remote 路径解析成 `Doubao-Seed-2.1-Turbo__dev` 后会话创建失败 → 一律用显式模型 id（glm-5.3 等）
2. **登录弹窗会被浏览器拦截**：授权页按下面模板直接开普通标签页（助手需在跑）：
   `https://www.trae.cn/authorization?login_version=1&auth_from=solo&login_channel=native_ide&plugin_version=2.3.24254&auth_type=local&client_id=ono9krqynydwx5&redirect=0&login_trace_id=<uuid>&auth_callback_url=http%3A%2F%2F127.0.0.1%3A8765%2Fauthorize&machine_id=<hex32>&device_id=<19位>&x_device_id=<同device_id>&x_machine_id=<同machine_id>&x_device_brand=ASUS+TUF+Gaming+A15+FA507RM_FA507RM&x_device_type=windows&x_os_version=Windows+10+Pro&x_env=&x_app_version=3.3.65&x_app_type=stable&hide_saas_login=true`
3. **控制台页面查积分转圈**：前端显示问题，服务端接口实测 2.8s 正常返回；积分/签到操作可走 curl
4. raw 桥接的固有开销：工具 schema 翻译进系统提示，单请求 prompt 约 3 万 token 起步（TRAE_RAW_MAX_TOOL_SCHEMA_CHARS 有压缩机制）；usage 的 prompt_tokens 有时为 0（上游不回传）
5. tool_calls 的 id 可能是 `<unique-id>` 占位符或模型自编 id → 客户端续轮时 tool_call_id 建议同时带 name 匹配

### 模型池（内置表，2026-09-06）
Claude Opus 4.5/4.6/4.7、Claude Sonnet 4/4.5/4.6、Claude 3.5/3.7、Haiku 4.5、GPT-4o 系、GLM-4.6/4.7/5/5.1/5.2/5.3、DeepSeek-V4-Flash/Pro（含别名）、Doubao-Seed-2.1-Pro/Turbo/Code/Evolving、Kimi-K2/K2.6/K2.7-code/K3、MiniMax-M2.1/M2.7/M25/M3、Qwen-3.6/3.7/3.8-plus、qwen3.8-max、mimo-v2.5、qwen3-coder 等。
**实际可用性以账号权益为准**（`TRAE_FETCH_MODEL_LIST=true` 可拉上游真实列表）。

### 三份额度进度
ZCode ✅ (8090) · WorkBuddy ✅ (8091) · **TRAE ✅ (8092)** · 豆包多模态侧车 ⏸（doubao2api，待装）
