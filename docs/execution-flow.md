# Agent 执行流程（对照当前实现）

本文以默认 `single` 模式的 `Runner.run()` 为主线。模型决定下一步做什么；`run_agent()` 维护模型与工具交互循环；`Runner` 提供预算、权限、调度、验证、恢复与持久化能力。可选的固定 research workflow 另见第 7 节。

## 1. 对原流程总结的补充与修正

| 环节 | 当前代码的准确行为 |
| --- | --- |
| 恢复来源 | Session 的 JSONL 保存未被上下文压缩覆盖的完整协议 groups；可重建的 HistoryIndex 增量索引日志。恢复时校验 context checkpoint，有效则只加载 covered 之后的原始尾部到内存，并恢复 summary/episodes/covered；无效则回退原始历史。Runner 再读取关联 run 的 checkpoint 检查副作用。 |
| 新 run 与预算 | `Runner.__init__()` 创建 `Events` 时就生成新的 run ID；恢复检查通过后才把它绑定到 session。正常 CLI 恢复会创建新 Runner/Budget，运行预算重新开始，session 累计用量保留。 |
| 未知副作用 | pending 表示上次没有完成整个工具消息批次的持久化，副作用可能已发生。缺少 `--acknowledge-unknown` 时返回 `unknown_effect`；确认后继续，不自动重放旧调用，也不据此证明上次成功。 |
| 预算阶段 | 正确名称是 `HIGH_BUDGET → LOW_BUDGET → FINALIZING`，只向前推进。`advance(step)` 综合 token、工具次数、时间和步数；模型请求前再加入本次请求大小判断，不是前者只看 step、后者只看 token。 |
| 系统提示词 | 每步创建 `active_system = system_prompt + Budget.prompt()`，不反复修改基础 system_prompt；因此预算提示不会逐步重复累加。 |
| 上下文组成与压缩 | context 按序组合 system prompt、episode 目录、summary、必要时补入的最近 user group、本次 current_request 和未覆盖的 recent groups；达到 soft 阈值可后台生成候选 episode，达到 hard 阈值才采纳或同步压缩，不必等到输入真正超限。 |
| 任务上下文交接 | `TaskProgress.checkpoint()` 保存模型传入的 summary/next_step，再设置延迟交接；`verify_task` 通过后也可触发。下一步由 `builder.handoff()` 归档覆盖范围、持久化任务工作状态并移除内存旧尾部，不额外调用摘要模型。 |
| 模型结果 | 必须先检查 `stop_reason == completed`。incomplete/refused/empty_output 等直接结束，不执行该响应里的工具，也不进入普通完成验证。 |
| 权限 | read 通常直接允许，但 deny 优先；write/execute 仅在没有自动批准或已保存授权时询问。未配置交互回调时返回 permission_required 工具错误，正常答案路径最终会被同名状态拦截。 |
| 并行条件 | 仅连续的 `effect == read AND parallel == True` 工具组成并行组。其他调用都是串行屏障；结果始终按原调用顺序回填。delegate 默认符合并行条件，task_status 则显式禁止并行。 |
| changed 与 evidence | V4 的 changed 只追踪实际写回或恢复的路径，暂存变更在完成验证时一并检查。旧模式沿用文件工具级追踪。`EvidenceMap.add()` 只接收成功工具的 sources，规范化并去重，来源记录本身不证明结论正确。 |
| 完成验证 | 除 Markdown 本地链接外，还执行 before_finish hooks（包括任务计划完成检查），有 changed 且配置了 validation_command 时执行验收命令。失败最多反馈修复 max_repairs 次，之后 validation_failed。 |
| 重复检测 | signature 包含工具名、规范化参数与序列化结果，并排序、排除 call ID。默认最近 12 个批次中同一 signature 第 2 次触发低预算提示，第 3 次立即无工具收尾，状态 no_progress；不要求连续重复。 |
| 最终收尾 | finalize 使用原始请求、预算提示和能容纳的最近完整工具证据，不纳入 assistant 计划文字，不携带工具；绕过普通 before_finish 验证，保留 step_limit/budget_limit/no_progress 原因。硬预算或时间耗尽可能无法再请求收尾。 |

默认值来自 [options.py](../src/ajagent/options.py) 的 ContextOptions 与 HarnessOptions，可被配置覆盖。主流程依据 [loop.py](../src/ajagent/core/loop.py) 的 run_agent / _run_agent 和 [runner.py](../src/ajagent/harness/runner.py) 的 Runner.run。

## 2. 启动、恢复与主循环总览

```mermaid
flowchart TD
    A([CLI: prompt / resume / task]) --> B[加载配置、项目指令与长期记忆<br/>创建 Session / ContextBuilder / Runner]
    B --> C[恢复 summary / episodes / covered 与原始尾部<br/>ToolManager 装配工具、hooks 和可选任务计划]
    C --> D[Runner.run<br/>配置预算、记录 run_started]
    D --> E{有关联的旧 run checkpoint?}
    E -->|有| F[恢复 Hooks.changed 与 EvidenceMap]
    F --> G{pending 非空且未确认?}
    G -->|是| U([unknown_effect<br/>检查工作区后用 acknowledge-unknown 继续])
    G -->|否| H[绑定新 run ID，保存初始 checkpoint]
    E -->|无| H
    H --> I[run_agent: 绑定 session.groups 原始尾部<br/>设置 current_request，追加本次用户请求]
    I --> J[每一步 before_step<br/>检查预算、推进阶段、处理任务交接与补充输入]
    J --> K{FINALIZING?}
    K -->|是| Z[finalize: 一次受预算限制的无工具收尾<br/>保留停止原因，跳过普通完成验证]
    K -->|否| L[基础指令加入 Budget.prompt<br/>ContextBuilder 组合六部分 context<br/>摘录工具输出；soft 预生成 / hard 提交 episode]
    L --> M[ObservedModel.generate<br/>估算、预留、请求模型、结算真实 usage]
    M --> N{请求前要求收尾?}
    N -->|FinalizeRequired| Z
    N -->|收到响应| O{stop_reason 为 completed?}
    O -->|否| P[返回 incomplete / refused / empty_output 等状态]
    O -->|是| Q{包含 tool_calls?}
    Q -->|是| R[execute_many<br/>按权限与并行规则执行工具]
    R --> S[序列化结果，按 call ID 回填<br/>record 完整消息批次并 flush]
    S --> T[batch_finished<br/>清空 pending，保存 checkpoint]
    T --> V{重复批次次数达到阈值?}
    V -->|是| W[reason = no_progress]
    W --> Z
    V -->|否| X[必要时降至 LOW_BUDGET<br/>追加改变策略的提示]
    X --> J
    Q -->|否| Y[record 答案并 flush<br/>batch_finished 后执行 before_finish]
    Y --> AA{验证决定}
    AA -->|允许修复| AB[追加验证错误反馈<br/>repairs 加一]
    AB --> J
    AA -->|通过| AC[返回 completed；空文本为 empty_output]
    AA -->|权限未满足或修复次数耗尽| AD[返回 permission_required / validation_failed]
    Z --> AE[关闭压缩线程池，结清后台摘要用量<br/>run_agent 汇总用量；Session.finish / flush]
    P --> AE
    AC --> AE
    AD --> AE
    AE --> AF[Runner 更新 RunState<br/>保存最终 checkpoint，记录 run_finished]
    AF --> AG([返回 RunResult])
```

图中 `J → … → J` 受 `for step in range(1, max_steps + 1)` 限制。默认在最后一步进入 FINALIZING；若循环自然耗尽，直接返回 step_limit。预算检查还可能抛出硬限制异常，处理见第 5 节。

启动依据 [cli.py](../src/ajagent/cli.py) 第 76、99 行、[session.py](../src/ajagent/memory/session.py) 第 12 行、[ToolManager](../src/ajagent/tools/runtime/loader.py) 第 38 行；主循环见 [loop.py](../src/ajagent/core/loop.py) 第 21、88 行。

## 3. 上下文构建与每次模型调用

### 3.1 Session 原始历史与 context 的六部分

Session 将 `record()` 收到的完整协议组追加到 JSONL；上下文压缩不会用 summary 或工具摘录覆盖这些 messages。`session.groups` 是内存中的 ActiveGroups，可在提交压缩后移除 covered 之前的旧组；`group_count = groups.start + len(groups)` 仍表示整个会话的组数。旧原文通过 history_search / history_read 按 gN 召回，HistoryIndex 的 SQLite 文件只是可重建索引。

`_pack()` 按以下顺序构建模型输入；六部分按条件出现，不是每次固定六条消息。

| 顺序 | 部分 | 实际内容与加入条件 |
| --- | --- | --- |
| 1 | system prompt | 当前系统指令，主循环每步加入 Budget.prompt。 |
| 2 | episodes | 最近 visible_episodes 个冻结 episode 的目录：group 范围、hash、简短 hint；不是把所有 episode 的完整 state 都放进 context。 |
| 3 | summary | 可变工作状态。普通压缩提交时，从所有冻结 episode.state 按 goals、constraints、decisions、progress、open_questions 各选取最后 state_entries 条记录，确定性地构建 JSON；任务 handoff 时可替换为持久任务状态文本。 |
| 4 | last user prompt | 当前传入 groups 中最后一个以 role=user 开头的组；仅当它已落入 covered 范围、否则会被尾部排除时单独补入。它也可能是补充输入或验证反馈。 |
| 5 | current user prompt | builder.current_request，即本次 run 的请求；如果前缀和未覆盖尾部已包含完全相同的 user 消息，则不重复添加。 |
| 6 | recent groups | covered 之后尚未归档的完整协议组，复制后展平为消息；必要时只在副本上截短工具结果。recent_groups 配置是压缩时必须保留的尾部组数，不是每次只发送这么多组。 |

`covered` 是已经归档的绝对组数，也是下一段待压缩原文的起点；episode 的 start/end 为零基半开区间，引用 gN 使用从 1 开始的稳定编号。输入估算同时计算 context 与工具定义，输入上限为 `max_tokens - output_tokens`。

实现依据：[session.py](../src/ajagent/memory/session.py) 第 12、69 行、[history.py](../src/ajagent/memory/history.py) 第 14、31 行、[builder.py](../src/ajagent/context/builder.py) 第 123、132 行。

### 3.2 工具摘录、soft 预生成与 hard 提交

```mermaid
flowchart TD
    A[ContextBuilder.build<br/>validate_pairs 检查未覆盖组的工具配对] --> B[_pack 按序组合六部分<br/>UTF-8 字节粗估输入及 tool definitions]
    B --> C{未摘录的输入超过 hard 阈值?}
    C -->|是| D[只在副本中截短 tool / function_call_output<br/>Session 原始 groups 不改写]
    C -->|否| E[计算摘录后的 size]
    D --> E
    E --> F{summarization_enabled?}
    F -->|否| R{size 超过完整输入 budget?}
    F -->|是| G{size 达到 hard 阈值?}
    G -->|否| H{达到 soft 阈值<br/>且允许 speculative、有可压缩旧组<br/>无 pending、当前数据未失败过?}
    H -->|否| R
    H -->|是| I[复制未覆盖原文与当前版本<br/>后台线程执行 _propose]
    I --> R
    I -.后台完成.-> J[候选 episode 停放在 pending<br/>不修改 summary / episodes / covered]
    G -->|是| K[如有 pending，等待结果<br/>校验版本、起止范围与原文 hash<br/>有效且能缩短输入才提交，否则丢弃]
    J -.后续达到 hard 才采纳.-> K
    K --> L{重算仍达到 hard<br/>且存在保留尾部以外的旧组?}
    L -->|否| R
    L -->|是| M[_propose: 从 covered 起选取能容纳的<br/>连续原始完整 groups<br/>保留最后 recent_groups 个组]
    M --> N[无工具模型摘要<br/>校验五个字段、条目长度与 gN 引用<br/>生成 start / end / hash / state 的 episode]
    N --> O[_commit: 追加冻结 episode<br/>从 episode states 选取新 summary<br/>确认候选输入确实更短]
    O --> P[先持久化 context checkpoint 并 flush<br/>更新 episodes / summary / covered<br/>从内存 ActiveGroups 移除已覆盖组]
    P --> L
    A -.工具配对不完整.-> CE
    M -.单组过大.-> CE([context_error])
    N -.摘要或引用无效.-> CE
    O -.无法缩短输入.-> CE
    R -->|是| CE
    R -->|否| S[返回临时 context，记录 context_stats<br/>context_ready 后进入主模型调用]
```

- 默认 soft_ratio=0.80、hard_ratio=0.95。每次 `_pack()` 先在未摘录输入超过 hard 阈值时缩短工具输出，build 再按摘录后的 size 判断 soft/hard；因此不是等到整个 budget 超限才开始压缩。
- soft 分支不等待候选，也不采纳已经完成的候选。hard 分支才等待并尝试提交；新增或修改未被候选覆盖的尾部不会使它自动过期，候选覆盖原文的 hash 或工作状态版本变化才会使其失效。
- `_propose()` 只摘要尚未覆盖的原始 groups，不把旧 summary 或已冻结 episode 再交给模型。单次摘要输入受限，hard 路径可能连续提交多个 episode，并非只尝试一次，也不保证一次就能覆盖全部较旧 groups。
- episode.state 必须包含 goals、constraints、decisions、progress、open_questions 五个数组；每条记录包含 text 与真实输入组的 refs。`_commit()` 比较压缩前后的输入大小，持久化成功后才推进 covered 和移除内存旧组。
- 后台失败或过期的候选被丢弃并记录诊断；hard 路径可继续同步尝试。关闭摘要或没有可压缩旧组时，只有最终输入仍超过完整 budget 才返回 context_error。原始日志始终保留。

实现依据：[builder.py](../src/ajagent/context/builder.py) 第 132、164、185、197、216 行、[compaction.py](../src/ajagent/context/compaction.py) 第 17、34、46 行。

### 3.3 主模型与摘要调用的预算记账

```mermaid
flowchart TD
    L[ObservedModel.generate 主调用] --> M[估算 context、工具定义与输出预留]
    M --> N[非收尾调用执行 Budget.advance<br/>同时考虑资源余额与 request_headroom]
    N --> O{进入 FINALIZING?}
    O -->|是| FR([抛 FinalizeRequired<br/>返回主循环转入收尾])
    O -->|否| P[阶段变化时刷新预算提示<br/>Budget.request 检查并预留 token]
    P --> Q[底层模型适配器发送 HTTP<br/>解析为统一 ModelTurn]
    Q --> R{请求成功?}
    R -->|是| S[同一预算锁内结算<br/>charge 实际 usage，再释放预留]
    S --> T[更新当前 Runner 及祖先 used<br/>主调用更新 last_usage；检查硬预算]
    T --> U([返回 ModelTurn])
    R -->|否| V[finally 释放未结算预留<br/>记录错误并向外抛出]
```

- 摘要使用独立的 `ObservedModel.generate_summary()`：复制模型适配器、限制摘要输出、不携带工具，经 Budget.request 预留与结算同一运行预算；不走主调用的 Budget.advance，也不覆盖 last_usage，便于后台与主请求并发。
- 即使摘要格式无效、候选过期或最终未提交，已经收到模型 usage 的请求仍计入 used 和 builder.usage。退出 run 前先 close 压缩线程池、等待已运行请求结算，再保存累计用量；未提交的候选会丢弃。
- HTTP 层只重试请求本身：网络错误、429、5xx 按策略退避重试；不会重跑整个 step，也不会重放工具副作用。错误最终返回 api_error。
- `Budget.request()` 的 settle 在锁内先计入实际用量、再释放估算预留；异常退出只释放预留，没有可用 usage 时不会凭空记账。
- 图中的正常调用先执行 advance；finalize 已设置 finalizing 标记，会跳过再次要求收尾的判断，但仍受 request/check 约束。

实现依据：[harness/model.py](../src/ajagent/harness/model.py) 第 17、37 行、[builder.py](../src/ajagent/context/builder.py) 第 246 行、[loop.py](../src/ajagent/core/loop.py) 第 31 行、[budget.py](../src/ajagent/harness/budget.py) 第 135 行。

## 4. 工具调度、权限、副作用与结果

调度规则：连续的可并行 read 一组一组执行，遇到其他工具就等待前一组并串行执行。prepare 和 finish 按原调用顺序执行，只有 invoke 进入线程池。delegate 还受 subagent_slots 限制。

```mermaid
flowchart TD
    A[execute_many 按调用顺序遍历] --> B{下一调用为 read<br/>且 parallel 为 true?}
    B -->|是| C[收集连续的并行 read 组<br/>按序 prepare，invoke 提交线程池<br/>按序等待结果并 finish]
    B -->|否| D[串行屏障<br/>execute 完整处理这一调用]
    C --> E{还有调用?}
    D --> E
    E -->|是| B
    E -->|否| F[全部结果按原顺序交给主循环]

    P0[每个调用: _prepare_call] --> P1[记录 tool_started<br/>Budget.tool 检查并计工具次数]
    P1 --> P2[prepare: 工具查找、JSON 解析<br/>JSON Schema 参数验证]
    P2 --> P3[Hooks.before<br/>构建写入预览或 proposal 审批描述]
    P3 --> P4{Policy.decide}
    P4 -->|deny 或 ask 无回调| ER[生成失败 ToolResult<br/>ask 时标记 needs_permission]
    P4 -->|已有授权或用户允许| P5{effect 非 read?}
    P5 -->|是| P6[pending 追加 unknown 意图<br/>保存 checkpoint 后才执行副作用<br/>限制执行超时]
    P5 -->|否| P7[invoke handler]
    P6 --> P7
    P7 --> P8[成功或异常统一封装 ToolResult<br/>成功 sources 规范化为 source_record]
    P8 --> P9[_finish_call: Hooks.after<br/>追踪受支持文件工具的成功修改]
    ER --> P9
    P1 -.预算不足.-> ER
    P2 -.未知工具或参数错误.-> ER
    P3 -.hook 拒绝.-> ER
    P9 --> P10[脱敏结果<br/>仅成功时将 sources 加入 EvidenceMap]
    P10 --> P11{结果超过 artifact 阈值?}
    P11 -->|是| P12[将脱敏完整结果保存 artifacts<br/>data 改为 preview、artifact 路径和提示]
    P11 -->|否| P13[记录 tool_finished，返回结果]
    P12 --> P13
    P13 --> P14[主循环记录 tool_result 事件<br/>serialize 再限制模型可见输出<br/>通过 call ID 回填协议消息]
    P14 --> P15[record 完整 assistant 与工具消息组<br/>Session.flush]
    P15 --> P16[batch_finished<br/>清空整个批次 pending，保存 checkpoint]
```

权限按以下顺序生效：deny 优先；否则 read、auto_approve_tools、会话 allow_all、已保存 scoped grant 可直接允许；其余需要用户 once/session/allow_all 授权。write 的 scope 是工具名与 path，execute 使用完整参数。等待审批时先记录 waiting_for_user 并保存 checkpoint；授权决定返回后恢复 running。

pending 不在单个调用结束后删除。即使前面的写入已成功，后续调用中断导致完整消息批次未落盘，恢复时仍按 unknown_effect 处理。它保护的是“副作用与可重放消息批次之间的边界”，不代表文件工具有事务回滚。

输出限制有三层：Runner 将长结果保存为 artifact 并返回摘录；serialize 限制发给模型的 JSON 大小；ContextBuilder 在后续未摘录输入超过 hard 阈值时缩短历史观察。第三层只修改临时副本，摘录前的协议组在 session 日志中，不意味着每次上下文截断都会新建 artifact。

EvidenceMap 的记录包含 id、uri、kind、title、locator，并保留原有 path/line 等字段；id 根据 kind、uri、locator 生成，用于去重。命令工具的 `ok=True` 只表示调用成功，还需看 exit_code 判断进程是否成功。

实现依据：[runner.py](../src/ajagent/harness/runner.py) 第 153、205、230 行、[policy.py](../src/ajagent/harness/policy.py) 第 18 行、[registry.py](../src/ajagent/tools/common/registry.py) 第 15、37、60 行、[evidence.py](../src/ajagent/tools/common/evidence.py) 第 6 行。

### 4.1 命令执行与 Docker Sandbox（单命令模式）

`run_command` 和 `run_python` 共用同一执行策略。CLI 从配置读取 `[sandbox]`，创建 `Execution` 时选择后端。模型只能提交工具参数，不能更换后端、镜像、挂载或网络策略。已有的审批、pending、Budget 和结果脱敏仍由 Runner 负责。

```mermaid
flowchart TD
    A[Runner 完成审批并限制超时] --> B[执行工具校验工作目录或脚本路径]
    B --> C{配置的 backend}
    C -->|local| L[宿主机进程组]
    C -->|docker| D[检查 Docker CLI 和命令白名单或脚本入口]
    D --> E[筛选文件并复制到临时目录]
    E --> F[docker create 离线容器]
    F -->|read-only| G[docker start -a 执行命令]
    F -->|workspace-write| W[只读快照复制到容器 tmpfs]
    W --> X[docker exec 执行命令]
    X -->|退出码为 0| Y[比较快照与副本，生成待审批变更]
    X -->|非零退出| H
    X -->|超时或中断| I
    Y --> H
    G --> H[限量收集输出与退出码]
    G -->|超时或中断| I[结束附着的 CLI 进程组]
    H --> J[docker rm -f 并释放临时目录]
    I --> J
    F -->|创建失败| J
    D -->|不可用| K[返回工具错误]
    E -->|超限| K
    J --> M[返回结果或传播异常]
    L --> M
    M --> N[Runner 记录结果并继续原有流程]
```

**启用。** 在仓库根目录构建镜像，构建时需要联网下载依赖。运行时使用 `--pull=never`，不会自行拉取缺失镜像。

```sh
docker build -t ajagent-sandbox:v1 - < sandbox/Dockerfile
AJAGENT_TEST_DOCKER=1 uv run pytest -q tests/test_sandbox*.py tests/test_session_sandbox.py tests/test_run_workspace.py
```

[工具配置模板](../config/tools.example.toml) 默认选择 Docker。已有配置在 `config/tools.local.toml` 中添加或修改以下表。省略整个表时兼容旧配置，使用 `local`，命令具有宿主机用户权限。Docker 模式下缺少 CLI、引擎或镜像会报错，不会切换到 local。

```toml
[sandbox]
backend = "docker"
mode = "workspace-write"
lifecycle = "session"
workspace_scope = "run"
idle_seconds = 900
memory_mb = 512
cpus = 1.0
pids_limit = 64
snapshot_bytes = 67108864
snapshot_entries = 5000
```

**单次执行的边界。** 上图展示 `lifecycle = "command"`（旧配置省略该字段时的行为）。第 4.3 节说明会话容器，第 4.4 节说明当前模板启用的 Run 级工作区。

1. `run_command` 校验 argv 首项，保留相对工作目录。`run_python` 只接受工作区内现有的 Python 脚本，在容器中使用 `python -B /workspace/...`。两个入口都不拼接 Shell 字符串。
2. 每次调用复制整个工作区中允许访问的普通文件。沿用 Workspace 路径规则，排除隐藏路径、主配置、`*.local.toml`、软硬链接及特殊文件。默认最多扫描 5000 个条目、复制 64 MiB，超限返回 `too_large`。普通文件中的凭据仍可能被读取，请将密钥放在受保护位置。
3. `read-only` 模式把快照只读挂载到 `/workspace`。V2 将快照只读挂载到 `/input`，再复制到容器内可写的 `/workspace`。两种模式下，根文件系统只读，`/tmp` 提供 64 MiB 临时空间。容器使用 UID/GID 10001，禁用外部网络、额外 capabilities 和提权。镜像包含 Python 3.12、pytest、rg，不继承宿主机虚拟环境。需要其他依赖时在可信镜像中预装并重新构建。
4. 快照、创建和执行共享 Runner 给出的剩余时间。单命令模式在正常结束、超时或中断时均尝试强制删除指定容器，清理另设 5 秒上限。若 Docker 服务中断导致无法确认清理，根据错误中的容器名运行 `docker ps -a` 核查。进程被强制杀死时无法保证 finally 执行。
5. `run_command` 合并输出，`run_python` 分离 stdout/stderr。两者保留首尾截断、`exit_code` 和原有来源字段，并在 Docker 结果中附加 `sandbox` 信息。进程非零退出仍需按退出码判断。

### 4.2 V2 可写副本、逐文件审批和恢复（command 工作区）

模板默认使用 `workspace-write`。已有 Docker 配置省略 `mode` 时沿用 V1 的 `read-only`。两者复用同一镜像。可写副本使用 tmpfs，容量为 `snapshot_bytes`，初始文件也占用其中的空间。

例如脚本把结果写到 `reports/summary.txt`。命令退出后，真实项目中尚无该文件。模型从 `changes` 获取 `proposal_id`，调用 `apply_sandbox_change` 才能请求写回。命令返回的 Diff 可以截断，审批描述展示完整 Diff。批准后可用返回的 `change_id` 调用 `restore_file`。

```mermaid
flowchart TD
    A[命令成功退出] --> B[隔离的 Python 进程比较 /input 和 /workspace]
    B --> C{宿主机校验路径、文件类型、大小和基线哈希}
    C -->|不符合| D[rejected 并附原因]
    C -->|符合| E[pending 提案和 Diff]
    E --> F[apply_sandbox_change]
    E --> G[discard_sandbox_change 丢弃]
    F --> H{Runner 权限策略}
    H -->|拒绝| G
    H -->|未获得授权| I[保持待审批]
    H -->|允许| J{再次检查路径与原始 SHA-256}
    J -->|冲突| K[拒绝覆盖，重新执行生成提案]
    J -->|一致| L[写入或删除文件并记录 FileHistory]
    L --> M[更新 changed 和 Task 进度]
    L --> N[restore_file 校验写后哈希或路径空缺并恢复]
```

- **范围。** 支持普通 UTF-8 文件的新增、修改和删除。新增与修改受 `write_chars` 和 `max_file_bytes` 限制，删除要求原文件在快照内且不超过文件大小上限。链接、特殊文件、二进制、受保护路径和权限变更不会写回。移动文件会产生独立的新增与删除提案。非零退出、超时或采集失败不会写回文件。
- **删除。** `type = "deleted"` 与写入空文件明确区分。批准后复查原始哈希，备份内容和权限再删除。恢复时要求原路径仍空缺，避免覆盖后来创建的同名文件。不会递归删除目录。
- **审批。** 每个提案只对应一个固定路径和内容。拒绝写回会丢弃该提案，禁用 `write_file` 同样阻止写回。沿用已有的 `allow_all` 和工具自动批准配置，已授权时不会重复弹窗。多文件逐个处理，没有跨文件事务。
- **生命周期。** 单次最多采集 64 个变更，采集报告上限 2 MiB，超限返回 `sandbox_diff`。当前执行器内存最多保留 64 个待处理提案。提案在当前进程内可用，退出后需要重新生成。文件历史保存在 `.ajagent/changes`。
- **Plan 与 Task。** 先应用生成文件，再调用 `verify_task`。验收命令仍经 Runner 调用 `run_command`，读取新快照，检查真实文件及退出码。生成提案本身不计入持久进度。长输出进入 artifact 时仍保留退出码。文件工具、RAG 内部检索和 MCP 服务不在此容器内。

变更采集见 [collect.py](../src/ajagent/sandbox/collect.py#L31)，提案校验和写回见 [changes.py](../src/ajagent/sandbox/changes.py#L19)。

实现入口见 [Execution](../src/ajagent/tools/execution/runtime.py#L11)、[策略](../src/ajagent/sandbox/policy.py#L5)、[工作区快照](../src/ajagent/sandbox/workspace.py#L17)、[Docker 执行器](../src/ajagent/sandbox/docker.py#L24)、[进程管理](../src/ajagent/sandbox/process.py#L11) 和 [Task 验收](../src/ajagent/tasks/progress.py#L160)。

### 4.3 V3 会话级 Docker 容器

下图与路径表描述 `workspace_scope = "command"`。V4 复用会话容器的管理机制，工作区的刷新与审批时机见第 4.4 节。

`lifecycle = "session"` 按工作区绝对路径与 Session ID 共同确定容器和数据卷。CLI 创建 Session 时只绑定 ID，首次获准运行命令时才连接 Docker。Plan、Task、上下文压缩都不切换容器。使用相同工作区和 `--resume SESSION_ID` 恢复会话，单独使用 `--task` 会创建新会话。

```mermaid
flowchart TD
    A[获准执行命令] --> B[获取会话独占锁]
    B --> C{检查容器、镜像和策略}
    C -->|不存在或配置变化| D[创建或重建容器并连接专属卷]
    C -->|已停止或上次异常退出| E[启动或重启容器]
    C -->|当前进程已启动| F[刷新工作区快照]
    D --> E
    E --> F
    F --> G[docker exec 执行命令]
    G -->|正常返回| H[按 V2 生成提案并清空宿主机暂存目录]
    H -->|下一条命令| C
    H -->|空闲 900 秒或 CLI 退出| I[停止容器并保留数据卷]
    G -->|超时或中断| I
    I -->|恢复会话| C
    I -->|显式 purge| J[删除对应容器和卷，保留会话记录]
```

| 路径 | 用途 | 下一条命令 | 停止后恢复 |
|---|---|---|---|
| `/workspace` | 当前项目副本 | 从真实项目刷新，未批准变更不参与验收 | 重新生成 |
| `/session` | 专属 Docker 卷，也是 HOME，存放缓存、依赖和中间文件 | 保留 | 保留 |
| `/tmp` | 容器临时文件 | 容器仍运行时可用 | 清空 |

例如第一条命令用 Python 写入 `/session/result.json`，恢复会话后仍能通过 `run_command` 读取。需要交付到项目时，再复制到 `/workspace` 并申请写回。每次 exec 都启动新进程，Shell 变量和当前目录不会自动延续。不同会话可以看到同一真实项目中已批准的文件，各自的 `/session` 互不共享。持久卷不受 `snapshot_bytes` 限制，会占用 Docker 的磁盘空间。

**资源管理。** 同一会话被其他进程占用时返回 `sandbox_busy`。正常退出时释放锁并停止容器。进程被强制终止后，下一次恢复会重启遗留的运行中容器。容器缺失或策略、镜像发生变化时复用原数据卷重建容器。卷自身被删除后无法恢复其中的数据。会话记录与 Docker 资源各自独立，直接删除记录不会触发清理。

确定不再需要某个会话的运行环境时，在原项目目录执行以下命令。它会永久删除该会话的容器和数据卷，不删除项目文件、对话记录或 FileHistory。其他工作区可加 `--workspace /absolute/path`。

```sh
uv run python -m ajagent.sandbox purge SESSION_ID --yes
```

实现见 [SessionContainer](../src/ajagent/sandbox/session.py#L14)、[CLI 接入](../src/ajagent/cli.py#L106) 和 [生命周期测试](../tests/test_session_sandbox.py)。

### 4.4 V4 Run 级统一工作区

当前模板使用 `lifecycle = "session"`、`mode = "workspace-write"`、`workspace_scope = "run"`。容器按会话复用，项目副本按一次 `Runner.run()` 隔离。仅在首次需要项目文件时复制一次。纯对话不创建副本，单纯读取文件也不需要启动新容器。旧配置省略 `workspace_scope` 时仍采用 `command`，可按 4.1～4.3 的流程运行。Run 模式要求 Docker、会话生命周期和可写副本同时启用。

#### V4.1 快照与容器

```mermaid
flowchart TD
    A[Runner.run] --> B{需要项目文件?}
    B -->|否| C[继续对话或使用独立工具]
    C --> B
    B -->|是| D[获取会话锁，清理遗留副本]
    D --> E[筛选并复制一次，边读边计算每个文件的 SHA-256]
    E --> F[RunWorkspace 工作副本]
    F --> G{当前操作}
    G -->|文件工具或本地代码检索| H[直接访问工作副本]
    G -->|命令| I[创建或恢复会话容器，可写挂载副本到 /workspace]
    I --> J[docker exec 执行命令]
    J --> K[暂停容器，检查文件类型和容量]
    K --> G
    H --> G
    G -->|查询变化或到达提交点| L[按需比较工作副本和基线]
    L --> M[审阅并提交、丢弃或继续编辑]
    M -->|继续| G
    M -->|结束| N[停止容器，清空副本并释放锁，保留 /session]
```

宿主机目录 `.ajagent/sandboxes/<session-key>/work` 是固定的挂载源。Docker 只能看到筛选后的项目副本，不挂载真实项目根目录。命令之间保留副本，容器因空闲停止或因超时重启后仍可使用它。命令非零退出时，已写入的内容保留在副本中，后续步骤可以排查、修复或丢弃。下一次 Run 重新建立基线，不做跨 Run 增量同步或 CoW。

| 资源或工具 | 实际访问位置 |
|---|---|
| `read_file`、`write_file`、`list_files`、`search_files`、项目 SQLite 查询 | 同一份 Run 副本 |
| `run_command`、`run_python` | 容器中的 `/workspace`，直接对应上述副本 |
| 本地项目检索、子 Agent 读取与补丁提案 | 读取副本。父 Agent 应用提案后也只写入副本 |
| 外部知识库、已有语义索引、Web、MCP | 沿用独立的数据源和权限，不自动重建语义索引 |
| Session、Task、预算、授权、FileHistory | 由宿主机管理，容器无法通过项目副本读取隐藏状态 |
| `/session` | 当前会话独立的数据卷，用于跨 Run 的缓存和中间数据 |

例如，`write_file` 创建 `generate.py`，`run_python` 执行后生成 `report.txt`，下一步 `read_file` 可以直接看到报告。这时两个文件都尚未写回。若只希望交付报告，可先调用 `discard_changes({"paths":["generate.py"]})`，然后审阅报告。

实现见 [RunWorkspace](../src/ajagent/workspace/manager.py#L28)、[快照与哈希](../src/ajagent/sandbox/workspace.py#L18)、[目录检查](../src/ajagent/workspace/manifest.py#L14) 和 [容器调度](../src/ajagent/sandbox/session.py#L132)。

#### V4.2 变更审阅与写回

| 工具 | 行为 |
|---|---|
| `workspace_status` | 列出相对基线的新增、修改、删除 |
| `workspace_diff` | 预览文本 Diff 和前后哈希，可用 `paths` 指定文件 |
| `commit_changes` | 审阅并提交指定路径，省略 `paths` 时审阅全部待提交变更 |
| `discard_changes` | 将指定路径恢复为宿主机当前版本，省略 `paths` 时丢弃全部待提交修改 |
| `restore_file` | 通过 `change_id` 恢复已提交文件；有未处理变更时需先提交或丢弃 |

1. `write_file` 和 `apply_proposal` 返回 `staged`，明确的 deny 规则仍生效。命令执行授权与真实项目写回分开。V4 用上述工具替代逐命令的 `apply_sandbox_change` 和 `discard_sandbox_change`。
2. 需要比较时才读取副本内容计算哈希。未再次写入时，状态、验证和审阅可复用同一次扫描。每次审阅最多 64 个文件，Diff 合计最多 2 Mi 字符。超限时用 `paths` 分批处理。只提交符合限制的普通 UTF-8 文件；隐藏目录不参与提交，权限变化不会写回。
3. CLI 支持 `all`、`review`、`no`。授权对象包含完整变更的摘要，批准后复查整批文件，再逐文件核对基线。若宿主机内容发生变化则返回 `workspace_conflict`，不覆盖外部编辑。可以先保存自己的修改，再用 `discard_changes` 取回外部版本并重新编辑。已有 `allow_all`、显式允许 `commit_changes` 的自动授权仍然有效，禁止 `write_file` 或 `apply_sandbox_change` 同样阻止提交。
4. 每个成功提交的文件生成独立的 `change_id`，记录 `workspace_committed` 并更新基线与 `Hooks.changed`。逐文件只批准部分时，已接受项保留，拒绝项从宿主机刷新，本轮不能直接报告成功。跨文件提交不是原子事务，中途发生错误时需按记录检查已写入项。

实现见 [CommitManager](../src/ajagent/workspace/commit.py#L29)、[FileWriter](../src/ajagent/tools/files/writer.py) 和 [Runner 审批接入](../src/ajagent/harness/runner.py#L178)。

#### V4.3 完成、验收和异常退出

| 边界 | 执行顺序 |
|---|---|
| 普通 Step、上下文压缩 | 继续使用同一副本，无自动提交 |
| `checkpoint_task` | 先处理待提交变更，再保存进度和下一步 |
| `verify_task` | 先提交已有修改，再运行声明的检查。检查成功后审阅新产物，核对真实项目输出哈希及工作区基线，通过后才标记 passed |
| 正常完成 | 对已提交和暂存路径运行 Markdown 检查与配置的验收命令；验证成功且回答非空时自动请求提交剩余修改 |
| 无授权、拒绝、冲突或部分通过 | 返回相应的未完成状态，不把未提交文件当作真实交付 |
| 预算耗尽、异常结束 | 不自动写回，尽可能保存脱敏的审阅 artifact。查看 `workspace_uncommitted` 事件；无法安全生成 Diff 时只记录错误 |
| 用户取消 | 停止执行并清理工作副本，不自动撤销之前已批准的提交 |

自动提交也经过 Runner 的工具预算、审批和 pending 记录。恢复会话保留真实项目和 `/session`，不会自动重放未提交的变更。恢复用的 artifact 仅供人工核对，不是精确的文件备份。

**隔离边界。** Run 模式使用可写 bind mount，容器以非 root 身份执行，保留断网、CPU、内存、进程数和只读根文件系统限制。对单文件设置 `fsize` 上限，长命令期间轮询目录大小和条目数量，命令返回后复查并拒绝链接或特殊文件。总量检查不等同于文件系统硬配额，短时间内可能超限。需要 tmpfs 硬容量限制时，选择 `workspace_scope = "command"`。两种模式的 `/session` 卷都没有独立硬配额。

实现见 [提交与收尾](../src/ajagent/harness/workspace.py#L21)、[Task 验收](../src/ajagent/tasks/progress.py#L162) 和 [V4 测试](../tests/test_run_workspace.py)。

## 5. 完成验证、预算收尾与异常退出

```mermaid
flowchart TD
    A[正常 completed 模型响应<br/>没有 tool_calls] --> B[持久化答案批次<br/>batch_finished]
    B --> C[before_finish 调用 Hooks.validate]
    C --> D[before_finish hooks<br/>可含 TaskProgress 计划完成检查]
    D --> E[遍历已提交和暂存的 Markdown<br/>只检查有 path 且无 scheme 的链接是否存在]
    E --> F{有修改且配置 validation_command?}
    F -->|是| G[经 Runner.execute 执行验收命令<br/>记录结果、flush、batch_finished]
    F -->|否| H{needs_permission?}
    G --> H
    H -->|是| P([permission_required])
    H -->|否| I{有验证错误?}
    I -->|否| W{V4 非空回答有待提交修改?}
    W -->|是| WC[经 Runner 审阅并提交]
    WC -->|拒绝、冲突或未全部接受| WS([未完成，返回具体原因])
    WC -->|全部通过| OK([completed])
    W -->|否| WO([completed；空文本为 empty_output])
    I -->|是| J{repairs 已达 max_repairs?}
    J -->|是| VF([validation_failed])
    J -->|否| K[repairs 加一<br/>追加验证错误反馈，继续下一步]

    L[预算阶段要求停止工作<br/>或重复检测达到阈值] --> M[Runner.finalize<br/>使用原始请求、预算提示和最近工具证据]
    M --> N[限制输入与输出<br/>ObservedModel.generate，tools 为空]
    N --> O[记录收尾结果<br/>返回 step_limit / budget_limit / no_progress]
    N -.ModelError.-> ME[保留原停止原因<br/>报告无法生成最终总结]
    M -.硬预算不足.-> HB([budget_limit])

    X[运行期间未在内部转成 ToolResult 的异常] --> Y{异常类别}
    Y -->|ContextError| CE([context_error])
    Y -->|ModelError| AE([api_error])
    Y -->|BudgetExceeded| HB
    Y -->|KeyboardInterrupt| CA([cancelled])
    Y -->|其他 Exception| HE([harness_error])
```

正常结束时 run_agent 先关闭后台压缩线程池、结清已运行摘要的用量，再将本次主模型、摘要与所有子 agent 的实际 used 汇总一次，加上 session 旧累计用量，保存 Session.end。Runner 随后更新 RunState、保存 checkpoint、发出 run_finished。BudgetExceeded/KeyboardInterrupt/其他异常由 Runner 外层生成结果并保存会话；unknown_effect 则在进入循环前提前返回。

| RunResult.status | RunState.status |
| --- | --- |
| completed | completed |
| cancelled | cancelled |
| permission_required / unknown_effect | waiting_for_user |
| 其他停止原因 | failed |

收尾内容即使写得完整，status 仍保留停止原因；不能把收尾输出等同于任务通过验证。任意硬限制也不保证还能发起最后一次模型请求。

实现依据：[runner.py](../src/ajagent/harness/runner.py) 第 102、261、281 行、[hooks.py](../src/ajagent/harness/hooks.py) 第 26 行、[state.py](../src/ajagent/harness/state.py) 第 11 行、[loop.py](../src/ajagent/core/loop.py) 第 21、71 行。

## 6. 长任务、验收、反馈与延迟上下文交接

```mermaid
flowchart TD
    A[模型调用 plan_tasks<br/>定义目标、输出 paths、验收 checks] --> B[tasks.json 持久化计划<br/>一次只允许一个活动目标]
    B --> C[start_task<br/>主 agent 实现，按需委派独立分析]
    C --> D{阶段操作}
    D -->|checkpoint_task| E[V4 先提交，再保存 summary / next_step<br/>不调用额外摘要模型]
    D -->|verify_task| F[V4 先审阅已有修改，执行 checks<br/>成功后审阅新增产物，再核对宿主机文件哈希]
    F --> G{检查全部 exit 0、产物存在<br/>且检查前已存在文件内容未变?}
    G -->|否| H[failed 或工具错误<br/>保留活动目标，继续修复]
    H --> C
    G -->|是| I[目标 passed<br/>清空 active，保存验收证据]
    E --> J{compact_on_checkpoint?}
    I --> J
    J -->|是| K[设置 Runner.context_handoff = progress.context]
    K --> L[当前整个工具批次完成并落盘]
    L --> M[下一步 before_step 调用 progress.context]
    U[用户通过 ajagent-task feedback 提交反馈<br/>保存为 feedback 目录下的 JSON] -.此时读取.-> M
    M --> N[refresh 核对已通过项哈希<br/>变化或缺失则退回 pending]
    N --> O[读取任务状态、summary、当前请求<br/>加入未 rejected 的反馈，省略完整 evidence]
    O --> P[builder.handoff 归档新覆盖范围为 task episode<br/>持久化任务 summary / episodes / covered<br/>移除内存已覆盖组，清空 context_handoff]
    P --> Q[后续 context 组合 episode 目录、交接状态<br/>当前请求与交接后的新消息<br/>旧 groups 原文仍可通过 history 工具召回]
    J -->|否| Q2[继续使用常规 ContextBuilder 历史管理]
    Q --> R[选择下一个目标或准备完成]
    Q2 --> R
    R --> S{普通完成验证时<br/>所有目标仍为 passed?}
    S -->|否| C
    S -->|是| T[任务计划 hook 通过<br/>继续其他完成验证]
```

这里的 summary 是工作进度数据，包含模型已写下的摘要，不是第二次 LLM 压缩。`builder.handoff()` 为新覆盖范围增加 kind=task、state 为空的 episode，再保存任务状态；这也会改变工作状态版本，使旧后台压缩候选在尝试采纳时失效。`context()` 在下一次 before_step 才读取反馈，因此能带入 checkpoint 之后、交接之前新提交的反馈；不会每一步自动监听反馈目录。

`Feedback.list()` 读取 `.ajagent/tasks/<task_id>/feedback/*.json`，不是任意手写文本文件。pending 与 accepted 反馈均可进入任务上下文；只有显式 accept-feedback 才写入长期 Memory，rejected 反馈不进入交接上下文。

`--resume SESSION_ID` 恢复历史会话；`--task TASK_ID` 默认创建新会话，以持久任务状态重新开始上下文。TaskProgress.bind 还会关联任务记录的旧 run，继续检查未知副作用。新会话初次加载任务时，ToolManager 已将 context() 加入系统指令。

实现依据：[progress.py](../src/ajagent/tasks/progress.py) 第 28、97、152、160、203、210 行、[feedback.py](../src/ajagent/tasks/feedback.py) 第 20 行、[loader.py](../src/ajagent/tools/runtime/loader.py) 第 67 行、[Runner.before_step](../src/ajagent/harness/runner.py) 第 85 行。

## 7. 可选子 agent 与固定 research workflow

这两种机制分别是主循环里的一个工具和 CLI 选择的外层工作流。

```mermaid
flowchart TD
    A[默认 single 模式中的 delegate 调用] --> B[申请 subagent_slots<br/>创建独立 Session / Builder / Runner]
    B --> C[ChildBudget 受父预算约束<br/>共用预算锁与取消事件]
    C --> D[子 agent 运行相同 run_agent 循环<br/>仅使用允许的 read 工具及 propose_patch]
    D --> E[返回 report / evidence / proposal artifacts<br/>子会话原始历史留在自己的 session]
    E --> F[父 agent 根据结果继续决策<br/>通过 apply_proposal 等串行写入]

    G[CLI 选择 research workflow] --> H[Coordinator.run]
    H --> I[researcher: 收集带 evidence ID 的事实]
    I --> J[writer: 生成带引用草稿]
    J --> K[reviewer: 检查草稿]
    K --> L{审阅通过?}
    L -->|是| M[协调器保存 final.md<br/>workflow completed]
    L -->|否且可修订| N[reviser: 根据问题生成新版本]
    N --> K
    L -->|否且次数耗尽| O[保存 partial 结果与问题]
```

- delegate 默认禁止继续嵌套委派；子 agent 只能产生分析或 proposal artifact，主 agent 才能修改工作区。多个同批 delegate 调用可并行，used 向父 Runner 汇总。
- research 模式的每个角色也复用 Runner。节点有独立的结构化输出/证据校验及有限重试，外层协调器负责版本与发布。该模式不经过父 Runner.run 的单主循环入口，CLI 明确不支持 research 配合 --resume/--task。

实现依据：[delegation/agent.py](../src/ajagent/tools/delegation/agent.py) 第 18 行、[coordinator.py](../src/ajagent/multi_agent/coordinator.py) 第 30、74 行、[cli.py](../src/ajagent/cli.py) 第 83、140 行。

## 8. 持久化数据与恢复职责

| 路径 | 内容与用途 |
| --- | --- |
| `.ajagent/sessions/<session_id>.jsonl` | 未被上下文压缩覆盖的完整可重放 messages 组（含 gN 编号）、授权、context checkpoint、task/run 关联及累计 usage；context checkpoint 保存 format、summary、episodes、summarized_groups、prefix_hash，context_stats 仅保存每步统计。完整消息组与压缩提交立即 flush。 |
| `.ajagent/sessions/<session_id>.history.sqlite` | JSONL 的可重建增量索引：原始 groups、元数据、前缀哈希链与搜索索引；支持 history_search/history_read，恢复时校验 checkpoint 并只加载未覆盖尾部。不是压缩后的历史替代品。 |
| `.ajagent/runs/<run_id>/checkpoint.json` | state、completed_step、pending、changed、会话绝对 group_count、session usage、evidence；通过临时文件替换。恢复只取需要的 changed/evidence/pending，不续用旧运行预算或旧步数。 |
| `.ajagent/runs/<run_id>/events.jsonl` | 模型、工具、权限、预算阶段、压缩、验证与结束事件；trace 读取它而不重新执行。 |
| `.ajagent/runs/<run_id>/artifacts/` | 超长工具结果、子任务 report/proposal、可选 workflow 版本；read_artifact 可按 offset/length 读取受限片段。 |
| `.ajagent/tasks/<task_id>/tasks.json` | 长任务唯一权威状态：目标、active、summary、next_step、状态、验收证据与文件哈希。 |
| `.ajagent/tasks/<task_id>/checkpoints/` | 长任务每个 revision 的快照；区别于 run 的副作用 checkpoint。 |
| `.ajagent/tasks/<task_id>/progress.md` | 供人查看的任务进度投影。 |
| `.ajagent/tasks/<task_id>/feedback/` | 用户反馈 JSON；接受后才另写长期记忆。 |

两种预算需要分清：ContextBuilder 的预算约束单次输入能否放进模型上下文；Budget 的限额约束整个 run 和它的子 agent 的资源使用。二者的超限分支分别可能产生 context_error 与 budget_limit。
