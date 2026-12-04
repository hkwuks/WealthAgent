# Plan — 市场行情批量查询和多源兜底
> Task version: v1
> Status: completed

No spec required — small, self-contained task.

## Reference Pointers
- TaskFlowDocs/repository-docs/index.md
- backend/api/market.py、backend/market_data.py 和 frontend/src/marketDataUI.ts。

## Related Tasks
- 最新 main 包含已归档的系统可靠性任务及 PR #85。

## Skills / Tools Used
- [PRD] Declared `debugging-and-error-recovery` — 从路由、服务层、提交记录和公开数据源确认失败原因。
- [Plan] Declared `planning-and-task-breakdown` — 拆分批量和来源验证，先确定接口行为及报价语义。
- [Test] Declared `python-testing` — 用合成响应验证批量请求、同标的报价与异常边界。

## Capability Contributions
- [PRD] `debugging-and-error-recovery` | prd.md#Requirements | 把缺失方法、批量变单笔、行情误标和占位值分别纳入修复。
- [Plan] `planning-and-task-breakdown` | plan.md#Step 1 — 批量执行 | 先修共享批量链路，再补标的与数据源。
- [Test] `python-testing` | plan.md#Step 2 — 真实行情及估值 | 用脱敏合成报价验证日期、标的与缺失处理。

## Preconditions
- 已复用 system-reliability worktree 并切到包含 PR #85 的 e1f9e65。
- 用户已回答批量范围、收盘回退与估值缺失处理。

## Plan Review
- Verdict: sound
- Coverage: 四种批量入口、两条 SSE、收盘回退及PE真实性各有对应回归。
- Verifiability: 在共享接口测调用数量和返回值，在浏览器或构建检查展示。
- Layer ownership: 数据源验证在服务层，批量和缓存由 API 调度，展示由页面消费。

## Approval
- Status: approved
- Approved by: 用户（当前对话的三项确认）
- Approved at: 2026-12-04 14:50 +0800
- Approved version: v1
- Approved scope: PRD / Plan

## Steps
### Step 1 — 批量执行
- Goal: 合并可合并的上游请求，并给缺项兜底。
- Dependencies: 用户确认覆盖股票、ETF、国内外指数。
- Files: backend/api/market.py、backend/market_data.py。
- Implementation checklist:
  - [x] 四类行情使用共同的缓存与批量补缺链路。
  - [x] 复用流式链路，保持 API 结果结构并正确处理超时。
- Acceptance: 共同上游只发一批请求，缺项不会影响其他结果。
- Verification: 合成上游和真实公开代码。
- Rollback: 回退代码即可。
- Status: done

### Step 2 — 真实行情及估值
- Goal: 可核验同标的日线与同口径PE，失效状态准确。
- Dependencies: 公共报价和日期可验证。
- Files: 市场服务、行情模型与页面、估值来源和回归测试。
- Implementation checklist:
  - [x] 接入验证过的收盘数据，修正名称和债券占位。
  - [x] 标记收盘来源与日期，真实PE缺失时展示暂无。
  - [x] 运行行情测试与前端构建。
- Acceptance: 无错标、零占位和旧样本冒充即时行情。
- Verification: pytest、公开源探针、前端构建。
- Rollback: 回退代码，不做存储迁移。
- Status: done

### Step 3 — 指数页保留最近一次有效报价
- Goal: 打开或刷新指数页时先显示已缓存的报价，后台逐条更新。
- Files: frontend/src/marketDataUI.ts、frontend/tests/marketDataUI.test.cjs。
- Implementation checklist:
  - [x] 新鲜缓存直接显示，过期缓存和手动刷新保持旧报价并标出更新状态。
  - [x] 刷新失败保留有效旧报价，无有效旧报价时显示暂无。
  - [x] 验证两组指数的缓存命中、刷新成功、逐条失败和流断开。
- Acceptance: 日期和来源仍对应原报价。刷新成功只替换对应卡片，失败不擦掉可核验的上次报价。
- Verification: 模拟报价流和网络错误，在前端运行缓存回归检查并构建。
- Rollback: 回退界面缓存改动。
- Status: done

### Step 4 — 按来源并行返回并限制整页等待
- Goal: 有效行情尽早显示，并把报价批次的排队与取数纳入同一截止时间。
- Files: backend/api/market.py、backend/market_data.py、backend/market_quotes.py、backend/cache_service.py、frontend/src/api.ts、frontend/src/marketDataUI.ts 和行情回归测试。
- Implementation checklist:
  - [x] 按标的标识合并同组别名，保留各请求代码的结果。
  - [x] 并行执行可批量来源和独立来源，只逐项补缺。
  - [x] 后端 8 秒结束，浏览器 10 秒收尾，明确区分超时与无可核验行情。
- Acceptance: 慢组不拖住已取得的报价；批次到期将未完成项逐个标为超时并返回汇总；页面保留原报价。
- Verification: 合成慢源和排队回归、全页真实公开行情、浏览器缓存与超时状态。
- Rollback: 回退报价调度与浏览器截止逻辑。
- Status: done

### Step 5 — 单独重试超时的指数卡片
- Goal: 点击超时卡片或其重试按钮，只查询该指数。
- Files: frontend/src/marketDataUI.ts、frontend/tests/marketDataUI.test.cjs。
- Implementation checklist:
  - [x] 按卡片的市场类型复用现有行情流，仅请求该代码并跳过缓存。
  - [x] 重试期间保留旧报价、防止重复点击，成功后恢复详情入口，再次超时可继续重试。
- Verification: 前端回归、构建及本地预览点击验证。
- Rollback: 回退该卡片的重试交互。
- Status: done

### Step 6 — 修复可核验来源和市场页宽度
- Goal: 修复错误的黄金股票指数映射，用官方同标的日线覆盖已验证的缺项，并对齐市场页与顶部。
- Files: backend/market_data.py、backend/api/market.py、backend/fund_valuation.py、backend/valuation_sources.py、frontend/src/style.css 和行情回归测试。
- Implementation checklist:
  - [x] 黄金股修正为已核验的 931238，创新药与黄金股复用中证官方收盘源。
  - [x] 市场页沿用和顶部相同的容器宽度。
- Verification: 行情回归、真实单标的流及桌面和窄屏浏览器测量。
- Status: done

## Checkpoints
## Verification / Review
- 已按基金公司、交易所和中证指数资料修正恒生科技、恒生指数、黄金 ETF 联接、纳指 ETF 联接及恒生红利低波的代码。港股通科技接入 931573CNY00 官方日线，实测取得 2026-12-03 收盘。基金实时估值拒用前一日收盘。
- 用户要求市场指数去重。目录隐藏重复别名和跨组重复项，保留已有查询代码；富时现金流与 A50 明确分离，现金流同标的报价暂缺。行情回归 21 项通过。
- 复测仍有国内指数超时。国内 A50 及标普港股通低波红利别名已复用各自的海外指数行情链路；合成回归确认标的对应。单独公开源测试中标普港股通低波红利与 A50 本次均无可核验返回，恒生港股通红利成功。行情测试 21 项通过。
- 恒生官方资料确认恒生港股通红利指数代码 HSSCHKY。腾讯与新浪旧代码返回空值，新浪 hkHSSCHKY 返回可核验的名称和日期。已修正国内及海外映射，两个国内别名均通过实际来源验证，行情回归 17 项通过。
- 标普 SPAHLVHP 及富时 XIN9 已核对官方指数身份，本次腾讯和新浪对应符号未取得可核验数据。中债其他指数内部标识仍未核实，继续显示缺失。
- 数据源复测显示腾讯批量、中证及中债成功，新浪港股有时等待超过 9 秒。为新浪港股兜底设 2 秒时限，让后续 Yahoo 来源有机会执行，相关回归 6 项通过。A50 的新浪和腾讯端点均返回 HTTP 200，但未返回有效报价；Yahoo 单次探测无有效数据。
- 最终全量 pytest 通过 830 项，Windows 跳过 POSIX 测试 1 项。前端构建通过。
- 在真实应用路由上用 15 个公开样本验证四类批量均能返回。DAX、CAC40 使用带日期的新浪收盘，中证国债、中证短融50和中债新综合财富用各自官方收盘。
- 用主线提交 382c2e6 核实断点。逐项失败会保留，批量回退只补缺项。发布和提交均待用户另行指示。

- 冷启动整页在多个慢源并发时仍有缺失。已避免缺项重打同一个腾讯接口，优先处理已验证的来源，并修复取消限流等待时的名额回收。
- 最终预览 DAX、CAC40 单批 API 于约 0.4 秒返回。同一浏览器页在已有有效报价时，确认两张卡片均显示实际收盘日期和新浪财经来源。
- Git 记录显示 382c2e6 在 3 月增加批量路由和逐条展示的 SSE。39bffee 在 7 月为单项设置 15 秒上限，注释明确说明用于防止慢源拖住整个流。两次变更均保留批量路由。
- 指数缓存回归通过 3 项。前端构建通过。独立浏览器预置已过期的合成报价后，已知缺源的中债国债总指数返回失败，卡片仍保留报价、日期、来源及缓存并显示更新失败。
- 整页冷查询覆盖 65 个目录项。国内和海外首条成功分别在 0.06 秒和 0.16 秒出现，两个流均约 8.0 秒结束，分别取得 32/47 和 12/18 个有效报价。未取得的 21 项中，16 项超时、5 项暂无可核验行情。
- 本地临时 HTTP 实例用合成慢源验证首条先显示、流约 8.27 秒结束且不等待历史写盘。独立浏览器验证两路未结束的请求到期均被取消，旧报价和明确的失败原因保留。
- 最终后端全量 834 项通过、2 项跳过。前端 5 项回归与生产构建通过。开发预览 8000 后端仍是已有进程，验证使用工作树中的新代码。
- 独立浏览器验证点击超时卡片两次只提交一条单标的重试，刷新成功后卡片恢复报价。1720px 桌面窗口的顶部和市场页外框均为 1576px，390px 窄屏的两处边缘也完全对齐。
- 本地预览已重新加载后端。黄金股 931238 和创新药 931152 分别于 0.46 秒和 0.18 秒取得中证官方 2026-12-03 收盘价。富时中国 A50 的同口径报价仍在 8.03 秒超时。深交所公开 ETF 月报确认 159562 的跟踪指数为 931238。
- 最新后端全量 835 项通过、2 项跳过，前端 7 项回归和生产构建通过。

## Change Log
- 用户选择四类批量、带日期收盘、同口径PE缺失显示暂无。
- 用户确认前端保留上次有效报价。作为报价展示的工作修订，延续 v1 的逐项 SSE 与同口径要求。
- 用户确认延续 v1 批量与流式方案，在现有 API 内合并别名，并限制批次与页面的总等待时间。
- 用户要求点击查询超时的卡片时只重查该卡片，作为现有报价展示的工作修订。
## Follow-ups
## Version History
- v1 — 市场行情可靠性修复。
