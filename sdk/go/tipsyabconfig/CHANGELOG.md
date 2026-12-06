# Changelog

All notable changes to the Tipsy AB-config Go SDK (`sdk/go/tipsyabconfig`)
are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Tag scheme: `sdk/go/tipsyabconfig/vX.Y.Z` (Go monorepo sub-module rule —
the tag MUST be prefixed with the relative module path). Consumers
install via:

```bash
go get github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/sdk/go/tipsyabconfig@vX.Y.Z
```

The SDK transitively pulls `api/gen/go` at the version pinned in
`go.mod`. Major proto changes therefore land via an `api/gen/go` tag
bump first, then an SDK tag bump.

## [Unreleased]

## [0.19.0] - 2026-12-06

### Added

- `(*Client).AbtestContextForUID(ctx, experimentHashID)`：只按 uid 向请求级 AbtestContext 缓存取
  上下文，不比较条件。缓存里已有本 client 为这个 uid 建的上下文时，返回最先建的那个（不管它带什么
  条件），同一请求内之后每次调用都返回它，不新建、不发请求；没有时按「uid + 空条件」建一个并放进
  缓存，之后 `AbtestContextFor(ctx, uid, nil)` 拿到的也是它；ctx 上没有缓存时与
  `NewAbtestContext(ctx, uid, nil)` 相同，每次新建。别的 client 建的上下文不会被返回；uid 为 `""` /
  `"0"` 时照旧不发实验请求。
  - 返回的上下文可能带着别的读取点的条件，所以只适用于不按条件准入、只按 uid 比例或白名单分组的
    实验；按条件准入的实验仍用 `AbtestContextFor` 并传自己的条件。
- `HasAbtestContextCache(ctx)`：ctx（或它的上游 ctx）上装了 AbtestContext 缓存时返回 `true`，没装
  或 ctx 为 `nil` 时返回 `false`，不建任何东西。
- 只装缓存的中间件 `CacheMiddleware(traceID)`（net/http）和 `GinCacheMiddleware(gc, traceID)`
  （gin 形态，沿用 `GinLikeContext`）：只在请求 ctx 上装一个 AbtestContext 缓存，然后调用下一个
  处理器；不调用 `UserProvider`，不建 `AbtestContext`，不往请求上挂上下文（`GinCacheMiddleware`
  也不设 `"abtest_ctx"`），不预取，不发请求。处理函数里用 `AbtestContextFor` /
  `AbtestContextForUID` 取到的上下文都来自这个缓存，带它的 trace id。
  - trace id 由 `traceID func(*http.Request) string` 给出；函数为 `nil`、返回空串或 panic 时由 SDK
    生成 UUID，请求照常处理，panic 记一条 WARN（两个函数都是包级函数，不属于某个 `Client`，日志
    记到 `slog.Default()`）。不读 `X-Trace-Id` / `X-Request-Id`，要用请求头就在函数里自己读。
  - 请求上原先已有缓存时沿用它，连同已有的上下文和 trace id，函数给的 trace id 不生效。

## [0.18.0] - 2026-12-02

### Added

- 请求级 AbtestContext 缓存：同一请求里 uid 和条件相同的读取拿到同一个 `AbtestContext`，共用
  它按 namespace 记忆的实验结果；条件不同的读取各建各的、各发各的请求，SDK 不合并条件。
  - `WithAbtestContextCache(ctx)` / `WithAbtestContextCacheTraceID(ctx, traceID)`：在 ctx 上安装
    缓存，返回带缓存的子 ctx。`traceID` 为空或用前者时生成 UUID，缓存建的所有上下文共用它。
    ctx 上已有缓存时原样返回传入的 ctx（第二次给的 trace id 不生效）。
  - `(*Client).AbtestContextFor(ctx, experimentHashID, userAttrs)`：从 ctx 上的缓存取或建。
    "条件相同"按发给服务端的内容判断（与 RPC 用同一套编码规则：`nil` 与空 map 相同，
    `int` / `int32` / `int64` 值相同即相同，`float32` / `float64` 按转成 64 位后的位模式比较（`0.0` 与 `-0.0` 视为不同），不支持的
    类型丢弃，整数 / 浮点 / 字符串 / 布尔互不相同）。缓存建的上下文保存条件 map 的浅拷贝，
    绑定创建它的 client，实验请求在 `context.WithoutCancel(安装缓存时的 ctx)` 下发出：保留该 ctx
    上的值，不继承它的取消和截止时间，只受 `AbtestTimeout` 限制。ctx 上没有缓存时与
    `NewAbtestContext(ctx, ...)` 相同，每次新建。
  - 缓存不设上限、不淘汰，要按请求或按任务安装；比请求活得久的任务（例如在
    `context.WithoutCancel(r.Context())` 上起的后台任务）会一直沿用请求的缓存，这类任务应从全新的
    ctx 起，或直接用 `NewAbtestContext`。

### Changed

- `Middleware` / `GinMiddleware` 用解析出的 trace id 在请求 ctx 上安装 AbtestContext 缓存（请求上
  已有缓存时沿用它及其 trace id；`GinMiddleware` 把带缓存的 ctx 设回 `gc.SetRequest`），
  `UserProvider` 正常返回时挂到请求上的 `AbtestContext` 改由 `AbtestContextFor` 从缓存取，于是
  处理函数里以相同 uid + 条件调用 `AbtestContextFor` 拿到的就是它。`UserProvider` 为空或出错时
  照旧挂 `EmptyAbtestContext`，不放进缓存。通过 `AbtestContextFromContext` 和 `GinMiddleware`
  的 `"abtest_ctx"` 键照旧能取到，读取结果不变；升级后有以下行为变化：
  - 中间件挂的 `AbtestContext` 的实验请求不再跟随请求的取消和截止时间，只受 `AbtestTimeout`
    限制：请求中途取消时那次 `GetExperimentResult` 正常完成（最多多跑到 `AbtestTimeout`），不再
    计入 `sdk_abtest_canceled_total`，也不再打对应的 Info 日志；请求结束后在
    `context.WithoutCancel(r.Context())` 上的读取仍能拿到真实的实验结果。
  - 中间件挂的 `AbtestContext` 的 `UserInfo().Attrs` 由 `UserProvider` 返回的那个 map 变成它的
    浅拷贝。

## [0.17.0] - 2026-11-27

### Changed

- `GetConfigJSON` / `GetConfigStaticJSON` 按版本缓存解码结果，供每秒读上百次的大 JSON 配置
  使用，调用方不用改代码。`*out` 为零值时，同一版本（按 `out` 的类型分开）只解码一次，并发
  首次读取也只解码一次；之后每次读把缓存的结果深拷贝进 `out`：map、slice、指针各自一份，
  字符串共用（不可变），所以 `out` 仍归调用方，可以随意修改。缓存挂在本地 namespace 快照上，
  快照被替换时一起丢弃，不需要失效逻辑。约 100 KB 的 JSON：解码进结构体每次从约 360 µs、
  253 KB 分配降到约 30 µs、25 KB；解码进 `map[string]any` 从约 360 µs 降到约 110 µs。
  - 返回值、错误（包括包装的错误文本）、命中日志与之前相同；类型不匹配时 `out` 里的部分
    结果也与 `json.Unmarshal` 相同；自定义 `UnmarshalJSON` panic 时照旧向调用方抛出。
  - 以下情况不走缓存，每次照旧 `json.Unmarshal` 进 `out`：`*out` 不是零值（例如预先填了
    默认值，保留 `json.Unmarshal` 的合并语义）；类型里有自定义的 `UnmarshalJSON` /
    `UnmarshalText`（`time.Time`、`json.RawMessage` 除外），这类代码可能在结果里放入带未导出
    字段的值、指针环或有意共用的指针，深拷贝无法正确复制；类型里有带未导出字段的结构体
    （`time.Time` 除外）或 chan / func；`out` 不是非 nil 指针。
- `GetConfigStatic` 改为从同一份快照读取全量版本号和值（之前分两次读快照，并发替换时可能
  误报未命中）；返回值和命中日志不变。

### Deprecated

- 共享 proto 将枚举 2、`custom_flat_kv` 与 `params_custom` 标记为 deprecated；保留数值、
  字段编号和访问方法。Go/Java 生成接口会增加废弃诊断，严格 lint 消费方需迁移或局部抑制。

- 在服务端全量升级前，原始 config 查询必须显式传类型 1；旧服务端仍将 0 作为 custom 查询。
- 标记 `ExperimentTypeCustomParams` 已废弃，新接入使用 `ExperimentTypeConfigVersion`；
  更新原始结果 API 文档与示例。保留所有枚举值、字段、公共方法和零值请求的 wire 值，
  `GetConfig`、get-all 与 prefetch 的 config 读取语义不变。
- 服务端退役 custom 后，类型 0 等同 `CONFIG_VERSION`（结果与上报均按 config），显式类型 2 返回
  `FailedPrecondition` / HTTP 400，ALL 只返回 config；旧服务端仍沿用历史行为。
- staticcheck 会对废弃枚举引用报告 `SA1019`；将 lint 诊断视为错误的消费方需迁移
  为显式 config 查询，或对兼容测试按项目规范局部抑制。

### Dependencies

- `api/gen/go` 从 v0.7.0 升到 v0.8.0。v0.8.0 只多了上述 proto deprecated 选项，已先于本版
  打 tag；顺序不能颠倒，因为仓库内 `go.work` 解析的是树内 `api/gen/go`，CI 的 workspace 测试
  不会暴露过期的 pin（同 [0.13.1] 的教训）。Python 生成代码（`_proto/*_pb2.py`）已在仓库中
  更新；Java 生成代码在构建期由仓库内已更新的 `api/proto` 生成。二者发版均无需额外步骤。

## [0.16.0] - 2026-11-03

### Added
- **返回默认值时也打命中日志**。动态 `GetConfig` / `GetConfigDefault`（以及基于它们的
  `GetConfigBool` / `GetConfigInt64` / `GetConfigFloat64` / `GetConfigString` /
  `GetConfigJSON`）没有解析出值、返回调用方默认值时，打一行 Info
  `tipsyabconfig: get_config hit (default)`。此前这个分支不打任何日志：key 没有全量版本时，
  空参数组（例如对照组）的用户读这个 key 完全不留痕迹。
  - 字段：`ns`、`key`、`reason=default`、`default_cause`、`uid`、`trace_id`。不带 `version`、
    `experiment_id`、`group_id`、`release_id`，也不记默认值本身（命中日志不记 config value）。
  - `default_cause` 按下列顺序判定，取第一个满足的：
    1. `unknown_key`：该 namespace 还没有快照，或快照里没有这个 key；
    2. `fast_path`：服务端明确下发 `has_dynamic_resolution=false`，SDK 跳过了 abtest；
    3. `no_user`：uid 为 `""` 或 `"0"`（`EmptyAbtestContext` 也属于这一类）；
    4. `abtest_unavailable`：abtest 结果是 SDK 的降级空结果（RPC 失败或超时、未配置 abtest
       服务、`MockAbtestContext` 未预置的 namespace 等）；
    5. `ab_version_missing`：abtest 评估成功，合并结果里该 key 的版本非 0，但本地缓存缺这个
       版本，且 key 没有全量版本；
    6. `no_full_release`：abtest 评估成功，合并结果里没有该 key（或版本为 0），且 key 没有
       全量版本。合并结果整体为空（用户在该 namespace 只落在空参数组）也属于这一类；
    7. `full_release_value_missing`：全量版本 id 存在，但取不到值（防御分支）。
  - 每次走到默认值分支都打一行，不采样、不去重（与现有命中日志一致）。返回值仍是
    `(defaultValue, nil)`。错误出口不打这一行，行为不变：nil `*Client`（`ErrClosed`）、
    nil `AbtestContext`、namespace 错误、等待 abtest 结果时 ctx 被取消。`Close()` 之后
    `GetConfig` 仍从缓存解析，走到默认值分支时照常打这一行。
  - `GetConfigStatic`、`GetAllConfigs` 不变。

### Changed
- 命中日志的 `reason` 枚举不再是 4 值：新增第 5 个取值 `default`，只出现在
  `get_config hit (default)` 行上。按 `reason` 分支解析的下游需要容纳这个新值。现有 4 种
  reason（`full_release` / `experiment` / `gray_whitelist` / `abtest_unattributed`）的日志行
  逐字不变：消息、字段、字段顺序都没有改。

## [0.15.1] - 2026-10-29

### Fixed
- **服务端或代理发来的 `codes.Canceled` 不再让后台循环永久停掉**。0.14.0（#15）起，
  `runSubscribe` 和周期 PullAll 循环用 `isContextCanceled(err)` 判断是否退出，它同时匹配
  对端发来的 `codes.Canceled`，于是一次远端取消就让本 Client 从此不再订阅或拉取（拉取时
  所有 namespace 一起停），缓存冻结，而且没有 ERROR、指标或 `BackgroundErrorEvent`，
  `Health.SubscribeConnected` 也一直是 true。
  - 现在是否退出只看 `rootCtx.Err()`：`Close()` 仍静默退出；rootCtx 存活时收到的
    `codes.Canceled` 按故障处理——Subscribe 计 `subscribeDisc`、打 ERROR、发 `subscribe`
    事件并退避重连；周期拉取计 `pullFailure`、打 ERROR、发 `periodic_pull` 事件并继续下一轮。
  - abtest 拉取的 `Canceled` 分级（Info + `abtestCanceled`）不变。

### Changed
- GitHub 仓库转为私有：新 tag 不再进入公共 Go 代理与 checksum 数据库。消费方需设置
  `GOPRIVATE=github.com/Lightspeed-Intelligence/*`，并提供能读取本仓库的 git 凭证；镜像内
  （`docker build`）无凭证的 `go mod download` 需改为外层编译或 vendor。已缓存于公共代理的历史版本
  可能仍可取到，但不应依赖。

## [0.15.0] - 2026-09-02

### Changed (BREAKING)
- 动态配置 / 实验入参 `userID` 统一改名为 `experimentHashID`，让语义更直观：它是实验平台
  用来哈希分桶的稳定标识（可以是 uid，也可以是设备 id 等任意稳定主体键），线上协议字段
  仍为 `user_id`，运行时行为不变。涉及公开 API：
  - `NewAbtestContext` / `NewAbtestContextWithTraceID` / `MockAbtestContext` 的参数名
    （Go 按位置传参，调用方无需改动）；
  - `AbtestContext.UserID()` → `AbtestContext.ExperimentHashID()`；
  - `UserInfo.UID` 字段 → `UserInfo.ExperimentHashID`；
  - `UserProvider` 返回值命名 `uid` → `experimentHashID`（仅命名，签名类型不变）。
  日志字段名 `uid` 保持不变，避免影响既有日志查询。

## [0.14.0] - 2026-08-27

### Added
- 新增 per-ns 计数器 `sdk_abtest_canceled_total`（`Metrics.AbtestCanceledTotal(ns)`）：
  记录因 ctx 取消而降级到全量发布的 GetExperimentResult 次数（与
  `abtest_fallback_total` 互斥，后者保持纯故障信号）。（#15）
- `Config.SecretKey`（issue #16）：仅配置 secretKey（即平台 `TIPSY_SERVICE_SECRET`
  本身）即可完成鉴权，免走可信 issuer 签发 JWT。凭据优先级
  `SecretKey > TokenProvider > Token`（逐请求求值）；传输形态为
  `Authorization: SecretKey <secret>`，gRPC metadata 与 HTTP header 一致。
  Init 校验放宽为三者至少其一（错误文案改为
  `SecretKey, Token or TokenProvider must be set`，三语言对齐）。SDK 不从
  环境变量读取 secretKey。注意：secretKey 校验通过＝平台侧全量访问（任意
  namespace），且需平台先升级支持 `SecretKey` scheme（部署顺序详见
  docs/usage-and-integration.md §3.1）。
- `GetConfig` / `GetConfigDefault` 命中日志（Info）新增结构化字段 `reason`
  （4 值枚举：`full_release` / `experiment` / `gray_whitelist` / `abtest_unattributed`），
  并按 reason 条件输出归因字段：`reason=experiment` 时带 `experiment_id` + `group_id`，
  `reason=gray_whitelist` 时带 `release_id`；缺席字段整键省略（omit 语义，非空串占位）。
  msg 文本（`get_config hit (full)` / `get_config hit (abtest)`）与既有字段
  （`ns`/`key`/`version`/`uid`/`trace_id`）不变。`GetConfigStatic` 日志行不变
  （无 reason，不属入组事件契约）。

### Fixed
- ctx 取消不再被当作故障处理（#15）：grpc-go 把 `context.Canceled` 转成
  **不 wrap 哨兵值**的 status error（`codes.Canceled`），SDK 原有的
  `errors.Is(err, context.Canceled)` 判定对真实 gRPC 取消错误全部失效，导致
  每次正常关停 / 上游断连都产生假 ERROR 日志 + 失败指标 + BackgroundErrorEvent。
  现新增 `isContextCanceled`（哨兵 || `status.Code==codes.Canceled`）统一判定：
  - Subscribe 流 / 周期 PullAll 命中 ⇒ 静默退出：不打 ERROR、不计
    `subscribe_disconnect_total` / `pull_failure_total`、**不发** BackgroundErrorEvent
    （避免把 `Health.SubscribeConnected` 误翻 false）；保留 rootCtx 兜底。
  - abtest per-ns 拉取命中 ⇒ 降为 Info 日志（含 ns/trace_id）+ 计
    `abtest_canceled_total`，不计 `abtest_fallback_total`、不打 WARN；
    返回语义不变（getConfig 仍降级 full/default）。
  - `DeadlineExceeded`（真超时）不在范围内，继续按错误处理。
  - **Python SDK 不改**（issue #15 已实测论证）：grpcio 取消场景抛
    `asyncio.CancelledError`（`BaseException`，不被 `except Exception` 捕获），
    且现有代码已显式拦截——机制不同、行为已正确，属三语言对齐规则的合理例外，
    非漏改。

### Changed
- 内部 per-ns abtest fetch 的请求 display_type 从 `FLAT_KV` 切换为
  `EACH_EXPERIMENT_GROUP`（experiment_type 仍为 `CONFIG_VERSION`），SDK 本地把
  groups + gray_hits 合并为同一 key→versionId 扁平 map（逐行复刻平台 flat 合并
  语义：灰度无条件优先于实验；实验组间后写覆盖；灰度间 first-writer-wins），
  值解析结果与原 FLAT_KV 消费语义等价，同时保留每-key 归因供命中日志使用。
  公共 API 签名与语义零改动（`GetExperimentResult` /
  `PrefetchConfigVersionFlatKvForNamespace` 等均不变；后者 docstring 更新说明
  内部已切 per-group）。

## [0.13.2] - 2026-08-24

### Changed
- `GetConfig` / `GetConfigDefault` / `GetConfigStatic` 命中日志从 `Debug` 提升到 `Info`
  （字段 `ns`/`key`/`version`，动态路径另带 `uid`/`trace_id`）。目的：在默认 `Info`
  级别下即可从调用方日志观测业务实际请求的 config key 与命中版本，无需临时开 Debug。
  出于泄漏风险，命中日志**不记录 config value**。

## [0.13.1] - 2026-07-28

### Fixed

- `go.mod` now correctly requires `api/gen/go` **v0.7.0**. v0.13.0 shipped with
  a stale `v0.5.0` pin, but the SDK source references
  `configv1.ConfigUpdateEvent_Heartbeat`, which only exists since `api/gen/go`
  v0.6.0 — so a plain
  `go get .../sdk/go/tipsyabconfig@v0.13.0` (MVS-resolving the pinned v0.5.0)
  failed to compile with `undefined: configv1.ConfigUpdateEvent_Heartbeat`.
  CI never caught it because the repo's committed `go.work` workspace resolves
  `api/gen/go` to the in-tree copy, masking the pin. No source changes; module
  manifest (`go.mod`/`go.sum`) only.

## [0.13.0] - 2026-07-28

### Added

- `Client.GetAllConfigs(ctx, abctx, ns)` and `Client.GetAllConfigsDefault(ctx,
  abctx)` — resolve EVERY dynamic config key under a namespace for one user in a
  single call and return a freshly allocated, caller-owned `map[string]string`.
  Each key resolves with the identical precedence as `GetConfig` (abtest
  whitelist / experiment hit > full release), sharing the same internal per-key
  resolver, so a key yields the same value under either call. Keys with neither
  an abtest hit nor a full-release value are **omitted** from the map (the
  batched form has no per-key default); an empty-string value is a valid value
  and is kept. The whole namespace is resolved against ONE cache snapshot
  captured up front (snapshot-consistent — never torn across a concurrent cache
  replace). At most one `GetExperimentResult` RPC is issued per (request link,
  ns) and it is **reused** with any `GetConfig` on the same `AbtestContext` +
  ns; when every key is pure full-release (`has_dynamic_resolution` explicitly
  `false`) no RPC is issued at all — a zero-key snapshot counts as vacuously
  all-static (no key could be an abtest hit), matching the Python/Java SDKs.
  A subscribed-but-not-yet-pulled namespace
  returns a non-nil empty map with a nil error and no RPC. `GetAllConfigsDefault`
  is the ns-optional form (resolves the project default namespace; returns
  `ErrNamespaceRequired` when none is configured). Nil-receiver / nil-`abctx`
  errors match `GetConfig` (`ErrClosed` / `ErrAbtestContextMissing`).

### Changed

- **A user id of `""` or `"0"` is now treated as identity-less.** When an
  `AbtestContext` carries such a uid, `GetConfig` / `GetAllConfigs` no longer
  issue a `GetExperimentResult` RPC — every namespace short-circuits to static
  full-release resolution (equivalent to `EmptyAbtestContext`), because neither
  value can be bucketed into an experiment or matched against a whitelist
  server-side. In particular `"0"`, previously sent verbatim as a real user id,
  is now identity-less. The short-circuit lives in the shared lazy-fetch layer,
  so it applies uniformly to `GetConfig`, `GetAllConfigs`,
  `PrefetchConfigVersionFlatKvForNamespace`, and `WaitForAbtest`. This is a
  behavior change but not breaking: an empty/`"0"` uid had no dependable
  experiment semantics before (server-side bucketing of an empty identity is
  meaningless). It is a deliberate short-circuit, not a degraded fallback, so it
  does NOT bump the `abtestFallback` metric; a single DEBUG line
  (`skip abtest: no-user uid`) is logged instead. Pre-seeded `MockAbtestContext`
  results still win (the results-map lookup precedes the short-circuit).

## [0.12.0] - 2026-07-23

### Changed

- **env is now judged server-side; the SDK no longer sends an env request
  field.** `env` matching moved to the abConfig server, which reads its own
  `TIPSY_ENV` process environment variable and compares it against each
  experiment's env set. As a result the SDK no longer stamps env onto any
  outbound request. Removed `Config.Env` and the `Client.Env()` accessor; the
  four request construction points (`GetExperimentResult`, the `config_version`
  flat_kv fetch behind `GetConfig`, `PullAll`, `Subscribe`) no longer set the
  request's `env` field.

### Compatibility

- The `env` field remains in the proto request messages (`api/gen/go` v0.7.0)
  and is left unset by this SDK — it is retained for wire compatibility with the
  previously released v0.11.0 and is now deprecated on the request path. Newer
  servers ignore any request-supplied env and use `TIPSY_ENV` instead, so both
  old (v0.11.0, still sending env) and new SDK builds interoperate with the new
  server. The `go.mod` `api/gen/go` pin is unchanged (no proto regen).

## [0.11.0] - 2026-07-22

### Added

- `Config.Env` (`string`, default `""`) — a single-value environment
  identifier stamped onto **every** outbound request: `GetExperimentResult`,
  the `config_version` flat_kv fetch behind `GetConfig`, the background
  `PullAll`, and the `Subscribe` stream. It tells the server which environment
  this process runs in so experiment env filtering can apply (an experiment
  with a non-empty env set is only entered when this env is a member; `env=""`
  enters only experiments that do not restrict their env). There is **no**
  environment-variable fallback and no `applyDefaults` handling — the value is
  used verbatim.
- `Client.Env()` accessor returning the configured env (`""` when unset),
  for debugging / parity with the Python and Java SDKs.

### Changed

- Requires `api/gen/go` v0.7.0 for the new `env` request field (added to the
  five SDK-facing request messages). The `go.mod` pin is bumped at release,
  alongside the `api/gen/go/v0.7.0` tag; the same bump also catches up the pin,
  which had lagged at `v0.5.0` while the v0.10.0 `Heartbeat` handling already
  required `v0.6.0`.

### Compatibility

- 100% backwards compatible. `Env` defaults to `""`; protojson omits an empty
  scalar in HTTP mode, so an unset `Env` is byte-for-byte wire-compatible with
  older servers. A configured env sent to an older server that predates the
  field is safely ignored (gRPC drops unknown fields; the HTTP gateway decodes
  with `DiscardUnknown`).

## [0.10.0] - 2026-07-16

### Added

- Ignore Subscribe `Heartbeat` events (forward-compat). The server may emit
  liveness-only `Heartbeat` frames on an otherwise-idle Subscribe stream so
  intermediary proxies (e.g. Cloudflare's ~100s edge timeout, which otherwise
  tears the idle stream down with HTTP 524) keep it alive. `handleEvent` now
  switches on the `ConfigUpdateEvent` payload oneof and treats `Heartbeat` as an
  explicit no-op — no cache mutation, no sequence advance, not counted as a
  subscribe event. Requires `api/gen/go` v0.6.0 (adds the `Heartbeat` member to
  the `ConfigUpdateEvent` payload oneof).

### Changed

- Reset the Subscribe reconnect backoff after a healthy connection drop. A
  stream that stayed up at least 60s before dropping now reconnects at the
  initial 1s delay instead of inheriting the escalated exponential backoff; a
  short-lived connection (genuinely unreachable server) still backs off
  exponentially, capped at 30s. Pure helper `resetBackoffIfStable`
  (threshold ≤ 0 never counts as stable). The reset happens before the log/sleep
  so the logged backoff matches the actual wait. Complements the server-side
  heartbeat above.

## [0.9.0] - 2026-07-03

### Added

- Debug-level per-call timing log for `GetExperimentResult`. Both call sites
  (the public `GetExperimentResult` and the `AbtestContext` lazy per-namespace
  fetch) emit one Debug record per RPC with `ns`, `trace_id` and
  float-millisecond `duration_ms` (the error is attached on failure). Info level
  stays silent; the existing fallback warnings are unchanged.

## [0.8.0] - 2026-07-01

### Changed (BREAKING)

- **`GetExperimentResultResponse.gray_hits` is now grouped per gray release.**
  `GrayReleaseHit` changed from the flat `{release_id, key, version_id}` (one
  entry per `(release, key)`) to `{release_id, map<string,int64> key_versions}`
  (one entry per hit `release_id`; `key_versions` maps each `config_key.key`
  name → versionId). This aligns `gray_hits` with
  `ExperimentGroupResult.params_versions`. Read a single key's target via
  `gray_hits[i].GetKeyVersions()[keyName]` instead of the removed
  `gray_hits[i].GetVersionId()`. No backward compatibility — the old flat
  fields are gone. The int64 values remain versionId (config_version PRIMARY
  KEY id, globally unique), never the semantic version_no.
- Requires `api/gen/go` v0.5.0 (grouped `GrayReleaseHit` +
  `ConfigService.GetConfigVersionNos`).

## [0.7.0] - 2026-06-30

### Added

- Typed config accessors. Five per-type getter families resolve the
  canonical string value and parse it at the edge, for both the static
  (`GetConfigStatic*`) and dynamic (`GetConfig*`) paths:
  `GetConfig{Bool,Int64,Float64,String,JSON}` and their `Static` variants.
  - **Bool is lenient and never errors**: `TrimSpace` then
    `EqualFold "true" || == "1"` ⇒ `true`, everything else ⇒ `false`.
  - **Int64 via `strconv.ParseInt`** with no float round-trip, so values
    `> 2^53` are returned losslessly.
  - **JSON** unmarshals into the caller's `out` pointer.
  - Static variants return `(T, ok)`; dynamic variants return `(T, error)`
    and treat a resolved-but-empty value as a miss (returning the default).
  - The value stays a canonical string end-to-end; the config's declared
    type (`value_type`) is a console-side write contract and is **not**
    carried on the wire, in the snapshot, or in the SDK cache. The legacy
    string `GetConfigStatic` / `GetConfig` / `GetConfigDefault` are retained.

### Changed

- Pins `api/gen/go` at `v0.4.0` (drops `ConfigVersionInfo.change_note`).

### Removed

- `ConfigVersionInfo.change_note` is gone from the config proto
  (`reserved 3` / `"change_note"`). Per-version change notes are no longer
  carried; consoles display `versionNo-value` instead.

## [0.6.0] - 2026-06-27

### Added

- The SDK now deserializes the new `optional bool has_dynamic_resolution`
  field on each full-config `KeyState` (from both the `PullAll` and
  `Subscribe` snapshot paths). The value is presence-aware and preserves the
  proto `optional` tri-state: explicitly `true`/`false` when the server set
  it, absent when the field is missing (an older server that predates it).

### Changed

- `GetConfig` fast-path. When the server explicitly reports a key as pure
  full-rollout (`has_dynamic_resolution` is present **and** `false`),
  `GetConfig` now **skips** the abtest wait (`resultFor`, and its potential
  `GetExperimentResult` RPC) and returns the full-release value directly.
  This removes a guaranteed-wasted RPC for pure-full-release keys; the
  fallback / default semantics are unchanged. Gated on an EXPLICIT `false`:
  a key whose field is `true` or absent (old server) keeps the existing
  always-wait abtest path, so a new SDK pointed at an old server never
  mis-skips and silently breaks gray release / experiments.

### Compatibility

- **Server-first upgrade ordering (REQUIRED).** This version expects the
  server to already emit `has_dynamic_resolution`, i.e. a server built
  against **`api/gen/go` v0.3.0 or newer**. **Upgrade the server FIRST, then
  this SDK.** If the field is absent (old server), the SDK safely falls back
  to always waiting on the abtest result — functionally correct (gray release
  / experiments keep working), just without the fast-path benefit. There is
  no version-negotiation logic; the absent field is the only compatibility
  signal, and the fast path is taken only on an explicit `false`, never on an
  absent field.

## [0.5.0] - 2026-06-25

### Removed (BREAKING)

- `Client.NewAbtestContextForNamespace` and
  `Client.NewAbtestContextForNamespaceWithTraceID`. These existed only to pick
  the construction-time eager-prefetch namespace, which no longer happens (see
  Changed). Use the retained `NewAbtestContext` /
  `NewAbtestContextWithTraceID` to construct, then opt into warming a specific
  namespace via `AbtestContext.PrefetchConfigVersionFlatKvForNamespace`. No
  compatibility shim — this is a deliberate breaking change.

### Changed (BREAKING)

- `AbtestContext` construction is now pure-create and issues NO
  `GetExperimentResult` RPC. Previously `NewAbtestContext*` eagerly pre-fetched
  the project default namespace in the background. **Latency-shape change**:
  the default namespace is no longer warmed at construction, so the first
  `GetConfig` for it now pays the `GetExperimentResult` RPC latency inline
  (previously that cost was often hidden by the background prefetch). All
  namespaces are now fetched lazily on first dynamic `GetConfig` and memoised
  (still at most one RPC per namespace per request link).
- `Client.Middleware` and `Client.GinMiddleware` no longer prefetch on every
  request. They gained a variadic `...MiddlewareOption`; pass
  `PrefetchPaths(paths...)` to opt specific **exact** request paths into
  default-namespace prefetch. Default (no option) = no prefetch on any path,
  avoiding a flood of useless empty experiment RPCs for handlers that never
  call `GetConfig`. Existing callers that pass no options still compile and now
  simply attach the context without prefetching.

### Added

- `AbtestContext.PrefetchConfigVersionFlatKvForNamespace(ns)` — explicit,
  opt-in, non-blocking, idempotent (at-most-once) warm of the config_version
  flat_kv experiment result for `ns` into the context. A subsequent
  `GetConfig` / `WaitForAbtest` for the same `ns` reuses the in-flight or
  completed result (no second RPC). Empty / mock contexts and unsubscribed
  namespaces short-circuit without an RPC.

### Internal

- Renamed the misleading internal per-ns fetch helper
  `getExperimentResultForNamespace` →
  `fetchConfigVersionFlatKvForNamespace` (it is hardwired to
  `CONFIG_VERSION` + `RESULT_DISPLAY_TYPE_FLAT_KV`, distinct from the public
  custom_params `GetExperimentResult`, which is unchanged). Extracted the
  per-ns at-most-once ensure-fetch critical section into a shared internal
  `ensureFetch` primitive used by both `resultFor` and the new prefetch API.

## [0.4.0] - 2026-06-19

### Added

- Auto-enable client-side `round_robin` load balancing when the dial
  target uses the `dns:///` gRPC name resolver scheme (typically
  `dns:///<service>.<ns>.svc.cluster.local:<port>` for K8S Headless
  Service deployment). All other address forms (bare `host:port`,
  `grpc://`, `grpcs://`, `passthrough:///`, `unix:`) keep grpc-go's
  default `pick_first` behavior. No SDK Config field changes; opt-in
  via address string only. See `docs/usage-and-integration.md` §4.1.

## [0.3.0] - 2026-06-18

### Removed (BREAKING)

- `Config.ExposureSink`, `Config.ExposureDedupTTL`, type `ExposureSink`,
  type `ExposureSinkFunc`, type `ExposureEvent`, internal `exposureEmitter`
  and `logSink`. The SDK no longer emits exposure events on `GetConfig`.
  Use the upstream experiment-result data report channel instead.
- `GetExperimentResultResponse.exposures` is retained on the proto wire
  for backward compatibility but is never populated by the server.

### Added

- `GetExperimentResultResponse.gray_hits` (`repeated GrayReleaseHit`) —
  populated when `display_type==EACH_EXPERIMENT_GROUP` and
  `experiment_type ∈ {CONFIG_VERSION, ALL}`; otherwise an empty slice.

## [0.2.0] - 2025-11-21

### Added

- Optional `TraceID` field on `ExperimentResultRequest`. When omitted or
  empty the SDK generates a fresh UUID v4 (`uuid.New().String()`, 36-char
  with dashes) before writing the proto, so every request is
  trace-identifiable end-to-end without caller changes.
- `AbtestContext.traceID` field + public `TraceID()` accessor. Set at
  construction and reused by every per-namespace `GetExperimentResult`
  RPC the context issues (both eager prefetch and lazy `WaitForAbtest`).
- New constructors `Client.NewAbtestContextWithTraceID` /
  `Client.NewAbtestContextForNamespaceWithTraceID`. The legacy
  `NewAbtestContext` / `NewAbtestContextForNamespace` keep working — they
  delegate with `""` and auto-generate. `EmptyAbtestContext` and
  `MockAbtestContext` also carry an auto-generated trace_id so every
  context is uniformly attributable.
  (Historical: the `*ForNamespace*` constructors and the eager prefetch they
  fed were REMOVED in the Unreleased section above.)
- `Middleware` and `GinMiddleware` now resolve the per-request trace_id
  from inbound headers: `X-Trace-Id` first, then `X-Request-Id`, with a
  fresh UUID as the final fallback. Whitespace-only header values are
  treated as missing. The chosen id is attached to the AbtestContext so
  all `GetConfig` / `GetExperimentResult` calls inside the request share
  the same trace.
- Background `PullAll` and `Subscribe` RPCs (the 10-second safety-net
  pull and the server-streaming subscribe loop) now generate a fresh
  trace_id per call and emit a `Debug` log line with the id before
  issuing the RPC. This makes "why did this RPC fire?" debuggable from
  both SDK and server logs.
- `ExposureEvent.TraceID` field. The default `logSink` includes the
  field in its JSON line, and consumer-supplied `ExposureSink`
  implementations now receive it on every event — this is the wire-up
  point for upcoming server-side experiment-result reporting.

### Changed

- `Client.go.mod` now requires `api/gen/go v0.2.0` for the proto
  `trace_id` field. External consumers re-running `go mod tidy` will
  see this transitively.
- `go.mod` promotes `github.com/google/uuid v1.6.0` to a direct require
  (it was already indirect via the workspace).

### Compatibility

- 100% backwards compatible. All existing constructor signatures, public
  methods, struct field names, and middleware behaviour are preserved.
  Callers ignoring `trace_id` get a SDK-generated UUID transparently.

## [0.1.0] - 2026-06-16

Initial public release of the Tipsy AB-config Go SDK.

- `Client` / `Init` / `Config` — process-local config cache populated by
  a startup `PullAll`, a long-lived server-streaming `Subscribe`, and a
  10-second fallback `PullAll` safety net.
- `Client.GetConfigStatic` — pure cache read, no abtest, no exposure.
- `Client.GetConfig` / `Client.GetConfigDefault` — abtest-aware lookup
  with the per-request `AbtestContext` (abtest hit > full release
  fallback); emits exposure events asynchronously with a 5-minute
  per-process dedup window.
- `Client.NewAbtestContext` / `NewAbtestContextForNamespace` — eagerly
  pre-fetches the prefetch namespace; lazy per-ns fetch + dedup on first
  access.
  (Historical: eager prefetch and the `NewAbtestContextForNamespace`
  constructor were REMOVED in the Unreleased section above; construction is
  now pure-create.)
- `Client.GetExperimentResult` — low-level proxy for
  `AbtestService.GetExperimentResult`.
- `Middleware` (net/http) + `GinMiddleware` adapter.
- `ExposureEvent`, `ExposureSink`, `ExposureSinkFunc`, default `logSink`
  + async `exposureEmitter` with per-process 5-min dedup.

[Unreleased]: https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/compare/sdk/go/tipsyabconfig/v0.6.0...HEAD
[0.6.0]: https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/releases/tag/sdk%2Fgo%2Ftipsyabconfig%2Fv0.6.0
[0.5.0]: https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/releases/tag/sdk%2Fgo%2Ftipsyabconfig%2Fv0.5.0
[0.3.0]: https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/releases/tag/sdk%2Fgo%2Ftipsyabconfig%2Fv0.3.0
[0.2.0]: https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/releases/tag/sdk%2Fgo%2Ftipsyabconfig%2Fv0.2.0
[0.1.0]: https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/releases/tag/sdk%2Fgo%2Ftipsyabconfig%2Fv0.1.0
