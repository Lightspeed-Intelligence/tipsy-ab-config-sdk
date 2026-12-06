# Tipsy AB Config 集成手册

本文是业务服务接入 Go、Python、Java SDK 的当前说明。平台管理面的配置流程与 Admin API
不属于 SDK 契约，应以部署中的 Tipsy AB Config 服务文档为准。

## 1. 运行模型

SDK 初始化时向 `ConfigService.PullAll` 拉取所订阅 namespace 的完整快照，然后在进程内
解析配置：

1. 实验或灰度命中的 `config_key.key → config_version.id`；
2. 未命中时使用 full release；
3. 单 key 仍无值时返回调用方提供的 default；get-all 则省略该 key。

同一个业务请求应只创建一个 `AbtestContext`，并传给本请求中的所有动态配置读取。
上下文按 namespace 惰性调用 `AbtestService.GetExperimentResult`，同一个上下文中每个
namespace 至多拉取一次。创建上下文本身不发 RPC；可显式 prefetch 以提前启动拉取。

`experimentHashId`（Go `experimentHashID` / Python `experiment_hash_id` / Java `experimentHashId`；
线上协议字段仍为 `user_id`）是实验平台用来哈希分桶的稳定标识，不限定为自然人 uid，任何稳定的
分流主体键（设备 id、会话 id 等）均可。`user_attrs` 是 admission 条件使用的
标量属性，支持 string、integer、double 和 boolean。空字符串、`"0"`（Python 还包括
`None`）表示无真实用户身份：三语言均跳过实验与白名单 RPC，只按 full release 解析。

### 当前缓存与更新语义

- gRPC：启动 `PullAll`，维持 server-streaming `Subscribe`，并保留周期性 `PullAll`
  安全网；空闲 heartbeat 只维持流，不更新缓存。
- HTTP：启动和周期性调用 `PullAll`，不建立 Subscribe；变更可见延迟受
  `PullInterval`（默认 10 秒）约束。
- `has_dynamic_resolution` 明确为 `false` 时，SDK 知道 key 是纯 full release，跳过
  必然无结果的 A/B 调用。字段为 `true` 或缺失时走完整 A/B 路径；因此连接旧服务端时
  功能安全，只是没有快路径。
- `GetConfigStatic` 是纯本地缓存读，不做实验计算。
- AbtestService 不可用时，动态读取降级到 full release/default。ConfigService 是缓存
  数据源；其启动拉取失败默认使初始化失败，只有显式开启 `StartupFailOpen` 才允许空缓存启动。

## 2. 版本与安装

本仓是多模块 monorepo，各语言独立发布。使用 Releases、模块 CHANGELOG 或包仓库元数据
确定版本；生产依赖应 pin 到明确版本。

| 模块 | 发布标识/坐标 | 当前仓库元数据 |
|---|---|---|
| Go | module path + `sdk/go/tipsyabconfig/vX.Y.Z` tag | `v0.19.0` |
| Python | `python-sdk/vX.Y.Z` / `tipsy-ab-config` | `v0.19.0` |
| Java | `io.github.lightspeed-intelligence:tipsy-abconfig` | `v0.15.0` |
| Go proto | `api/gen/go/vX.Y.Z` | `v0.8.0` |

版本入口：

- [GitHub Releases](https://github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/releases)
- [Go CHANGELOG](../sdk/go/tipsyabconfig/CHANGELOG.md)
- [Python CHANGELOG](../sdk/python/CHANGELOG.md)
- [Java CHANGELOG](../sdk/java/tipsy-abconfig/CHANGELOG.md)

Go：仓库为私有，`go get` 需要 `GOPRIVATE` 和能读取本仓库的 git 凭证：

```bash
go env -w GOPRIVATE='github.com/Lightspeed-Intelligence/*'
go get github.com/Lightspeed-Intelligence/tipsy-ab-config-sdk/sdk/go/tipsyabconfig@v0.19.0
```

构建环境的凭证要求：

- 云效流水线：代码源服务连接的 GitHub 凭证会写入构建容器的 git 配置，在容器内直接
  `go build` 即可，前提是该服务连接的账号能读本仓库。`docker build` 内部拿不到这份
  凭证；镜像内不要 `go mod download`，改为在外层编译或 `go mod vendor` 后 COPY。
- GitHub Actions：默认 `GITHUB_TOKEN` 只能读当前仓库。跨仓库读取时，用有本仓库
  `Contents: Read` 权限的 GitHub App token（或 fine-grained PAT）配置
  `url."https://x-access-token:<token>@github.com/Lightspeed-Intelligence/".insteadOf`。
- 已缓存在公共 Go 代理中的历史版本仍可能被直接取到，这不代表凭证配置正确；新版本
  只能经 git 直连获取。

Python 从 PyPI 安装（`tipsy-ab-config==X.Y.Z`），Java 从 Maven Central 安装。两者的完整依赖要求分别见
[Python README](../sdk/python/README.md) 和 [Java README](../sdk/java/README.md)。Python
当前要求 Python 3.10+、`grpcio>=1.66.2,<2`、`protobuf>=5.29.1,<7`；HTTP transport
还需安装 `http` extra。Java 当前要求 Java 21。

## 3. 鉴权

SDK 支持两种凭据，gRPC 与 public-read HTTP 两条 transport 行为一致：

| 模式 | 配置 | 传输形态 | 权限 |
|---|---|---|---|
| secretKey | Go `SecretKey` / Python `secret_key` / Java `Builder.secretKey(...)` | `Authorization: SecretKey <secret>` | 全量（任意 namespace） |
| service JWT | `Token` 或 `TokenProvider` | `Authorization: Bearer <token>` | 按 token claims 细粒度授权 |

两者均不同于 Console/Admin 使用的人类会话 token。初始化要求
secretKey / Token / TokenProvider 至少配置其一。

### 3.1 secretKey 模式（免签发 token）

secretKey 就是平台的 `TIPSY_SERVICE_SECRET` 本身，由部署方直接分发给业务服务，
业务方无需再经可信 issuer 签发 JWT。信任模型如实描述如下，部署方自行评估是否可接受：

- **持有 secretKey 即拥有全量访问权限**：校验通过等效于 `internal_service` role +
  `"*"` namespace，可请求任何 namespace 的配置与实验；role/namespace 细粒度授权在
  该模式下不生效。持有者也能用同一 secret 自行签发任意权限的 JWT——这是该模式
  有意的取舍，不是缺陷。
- **secret 随每个请求明文上线**（gRPC metadata / HTTP header）。建议仅在可信内网
  使用，或走 TLS（`grpcs://` / `https://`）入口。
- 需要按服务、按 namespace 收敛权限或做短 TTL 轮换时，仍应使用 JWT 模式。

行为约定：

- **优先级：`SecretKey > TokenProvider > Token`**（三端一致，逐请求求值）。同时配置
  时发送的是 `SecretKey <secret>`，token 形态的凭据不参与该请求。
- 平台侧校验 fail-closed：secretKey 无效时请求直接失败（Unauthenticated / 401），
  **不回退**到 Bearer token 校验。
- SDK 不从环境变量读取 secretKey，由业务方显式传入 Config。
- **部署顺序**：平台（verifier）先升级，SDK 侧后启用 secretKey。顺序颠倒时
  平台不认识 `SecretKey` scheme，请求会以 401 失败。

### 3.2 service JWT 模式

service JWT 为 HS256 签名，授权信息为：

```json
{
  "sub": "my-service",
  "roles": ["business_sdk"],
  "namespaces": ["my-app"],
  "iat": 1710000000,
  "exp": 1710003600
}
```

- 普通业务 SDK 使用 `business_sdk` role，并只授予业务需要的 namespace。平台进程间调用
  使用的 `internal_service` role 与 `"*"` namespace 属于内部服务身份，不应用于普通业务 SDK。
- 需要细粒度授权（限定 namespace/role）时使用本模式：token 的权限范围在签发时收敛，
  业务服务只持有 token 而非 secret。
- SDK 接受静态 token，也接受 `TokenProvider`。Go/Java 在每次请求取当前 token，适合由
  部署方的可信 issuer 做短 TTL 轮换。Python 的当前限制见下方“待人工核实”。
- 本 SDK 仓库不提供在线 token 申请服务。endpoint、token 和签发方式均由目标环境的
  部署方提供；不要把真实 token 或 secret 提交进仓库。

可信 issuer 可使用 Go `tipsyauth` 或 Java `tipsy-auth`。Go 示例：

```go
signer, err := tipsyauth.NewSigner(os.Getenv("TIPSY_SERVICE_SECRET"))
if err != nil {
	return err
}
token, err := signer.Issue(tipsyauth.IssueOptions{
	Subject:    "my-service",
	Roles:      []string{"business_sdk"},
	Namespaces: []string{"my-app"},
	TTL:        time.Hour,
})
```

## 4. Transport 与部署

三语言的显式配置优先于 `TIPSY_SDK_TRANSPORT` 环境变量；均未设置时默认为 gRPC。

| 模式 | 地址 | 配置更新 | 适用场景 |
|---|---|---|---|
| gRPC plaintext | `host:port`、`grpc://host:port` | Subscribe + PullAll | 可信内网 |
| gRPC resolver target | `dns:///host:port` 等原生 target | Subscribe + PullAll | Headless Service、xDS 等 |
| gRPC TLS | `grpcs://host:port` | Subscribe + PullAll | 跨网络或需 TLS 的入口 |
| HTTP | `http://` / `https://` base URL | 仅周期 PullAll | 环境无法稳定支持 gRPC streaming |

### Kubernetes 与负载均衡

`dns:///` 是显式 gRPC DNS resolver target。Go、Python、Java 都会对此类 target 注入
`round_robin`；bare address、`grpc://`、`grpcs://` 及其他 resolver target 保持 gRPC
默认的 `pick_first`，除非调用方通过语言特有的 channel 配置覆盖。

若要让 SDK 直接轮询多个后端 pod，部署方必须提供 Headless Service；普通 ClusterIP DNS
通常只返回一个虚拟 IP，客户端 `round_robin` 无法看到 pod 列表。经 L7 gRPC proxy 接入
时应使用 proxy 地址，由 proxy 做后端分配。完整模型见
[gRPC、负载均衡与配置更新](tech-notes/grpc-load-balancing-and-push.md)。

### gRPC 地址语法

- bare `host:port` 与 `grpc://host:port`：明文 h2c；
- gRPC 原生 resolver target（如 `dns:///`、`unix:`、`xds:///`）：原样交给语言运行时，
  当前 SDK 将它们作为 plaintext target；
- `grpcs://host:port[?authority=name&insecure=true]`：TLS。`authority` 覆盖 HTTP/2
  `:authority` 和 SNI/证书名；`insecure=true` 只适合开发诊断，生产不得跳过证书校验；
- HTTP URL 不能用于 gRPC transport，反之亦然。

Python `grpcio` 没有等价的 `InsecureSkipVerify`：`insecure=true` 只产生警告，不会关闭证书
校验；私有 CA 应通过 `tls_root_certificates` 注入。各语言的 channel 注入能力见其 README。

### HTTP wire contract

HTTP transport 使用 protojson POST，并追加以下固定路径：

- `POST {config-base}/api/v1/config/pull_all`
- `POST {abtest-base}/api/v1/abtest/experiment_result`

请求包含 `Content-Type: application/json` 和 `Authorization` 凭据（§3 的两种模式
均适用）。HTTP 模式不调用 Subscribe；
它不是对任意 gRPC 方法的通用转码层。

## 5. Go 接入

```go
client, err := tipsyabconfig.Init(context.Background(), tipsyabconfig.Config{
	Namespaces:        []string{"my-app"},
	ConfigServiceAddr: os.Getenv("CONFIG_SERVICE_ADDR"),
	AbtestServiceAddr: os.Getenv("ABTEST_SERVICE_ADDR"),
	Token:             os.Getenv("TIPSY_TOKEN"),
	// Transport: tipsyabconfig.TransportHTTP, // HTTP 时显式选择
})
if err != nil {
	return err
}
defer client.Close()

abctx := client.NewAbtestContext(ctx, "user-123", map[string]any{
	"country": "JP",
	"vip":     true,
})
value, err := client.GetConfig(ctx, abctx, "my-app", "feature_x", "off")
all, err := client.GetAllConfigs(ctx, abctx, "my-app")
staticValue, found := client.GetConfigStatic("my-app", "feature_x", "off")
```

动态 token：

```go
TokenProvider: func(ctx context.Context) (string, error) {
	return tokenStore.Current(ctx)
},
```

`PROJECT_DEFAULT_NAMESPACE` 或 `Config.DefaultNamespace` 为
`GetConfigDefault` / `GetAllConfigsDefault` 提供默认 namespace。Go 还提供 net/http
`Middleware` 与无 Gin 编译依赖的 `GinMiddleware`；默认不预热，只有显式配置
`PrefetchPaths(...)` 的精确路径才预热默认 namespace。完整 API 见包注释与
[`sdk/go/example`](../sdk/go/example)。

JSON 配置用 `GetConfigJSON`（动态）/ `GetConfigStaticJSON`（全量值）读。从 v0.17.0 起它们
按版本缓存解码结果，大 JSON（例如 100 KB 以上、每秒读上百次）不会每次都重新解码：

```go
var cfg PromptCfg // 传零值才走缓存
err := client.GetConfigJSON(ctx, abctx, "my-app", "prompt_cfg", &cfg)
```

同一版本只解码一次，之后每次读把缓存结果深拷贝进 `out`，`out` 归调用方，可以修改。
解码进结构体比解码进 `map[string]any` 快得多（约 100 KB 时约 30 µs 对 110 µs，不缓存约 360 µs）。
`*out` 预先填了值（例如默认值）时，照旧每次 `json.Unmarshal` 并保留合并语义，不走缓存。
类型里有自定义 `UnmarshalJSON` / `UnmarshalText`（`time.Time`、`json.RawMessage` 除外）时也不走缓存，
想要缓存就把校验放到读取之后，而不是写在 `UnmarshalJSON` 里。
缓存挂在 SDK 本地快照上，快照被替换（这个 namespace 有发布、下线、实验或白名单变更）后，
在用的版本会再解码一次。

## 6. Python 接入

```python
import os
from tipsy_ab_config import Config, init

client = await init(Config(
    namespaces=["my-app"],
    config_service_addr=os.environ["CONFIG_SERVICE_ADDR"],
    abtest_service_addr=os.environ["ABTEST_SERVICE_ADDR"],
    token=os.environ["TIPSY_TOKEN"],
    # transport="http",
))

ctx = client.new_abtest_context(
    experiment_hash_id="user-123",
    user_attrs={"country": "JP", "vip": True},
)
value = await client.get_config(ctx, "my-app", "feature_x", "off")
all_values = await client.get_all_configs(ctx, "my-app")
static_value = client.get_config_static("my-app", "feature_x", "off")
```

Python 的 `token_provider` 是 async callable，当前在初始化时调用并缓存结果。HTTP 模式需要
`httpx`：按当前安装方式加入 `http` extra。`AbtestMiddleware` 支持 ASGI/FastAPI，用
`contextvars` 保存请求级上下文；
默认不预热，`prefetch_paths` 是精确路径白名单。完整安装、middleware 与排障说明见
[Python README](../sdk/python/README.md)。

## 7. Java 接入

```java
try (TipsyAbConfigClient client = TipsyAbConfigClient.create(Config.builder()
        .namespaces("my-app")
        .configServiceAddr(System.getenv("CONFIG_SERVICE_ADDR"))
        .abtestServiceAddr(System.getenv("ABTEST_SERVICE_ADDR"))
        .token(System.getenv("TIPSY_TOKEN"))
        // .transport(Transport.HTTP)
        .build())) {

    AbtestContext abctx = client.newAbtestContext(
            "user-123", Map.of("country", "JP", "vip", true));
    String value = client.getConfig(abctx, "my-app", "feature_x", "off");
    Map<String, String> all = client.getAllConfigs(abctx, "my-app");
    String staticValue = client.getConfigStatic("my-app", "feature_x").orElse("off");
}
```

Java 使用 SLF4J，动态 token 类型为 `TokenProvider`。它不提供 servlet/Spring 自动集成；
请求跨线程 fan-out 时应显式传递 `AbtestContext`。纯 JDK web helper 只适用于其文档标明的
thread-per-request 范围。完整 Maven、地址和 API 说明见
[Java README](../sdk/java/README.md)。

## 8. API 语义

| 能力 | Go | Python | Java |
|---|---|---|---|
| 单 key 动态解析 | `GetConfig` | `get_config` | `getConfig` |
| 整个 namespace 动态解析 | `GetAllConfigs` | `get_all_configs` | `getAllConfigs` |
| 纯缓存 full-release 读 | `GetConfigStatic` | `get_config_static` | `getConfigStatic` |
| 原始实验结果 | `GetExperimentResult` | `get_experiment_result` | `getExperimentResult` |
| 默认 namespace 变体 | `*Default` | `*_default` | `*Default` |

### 动态配置优先级

`GetConfig` 系列的顺序为实验/灰度命中、full release、调用方 default。get-all 使用相同
解析，但没有逐 key default；无命中且无 full release 的 key 不返回，空字符串仍是合法值。
三语言返回新 map，调用方可以修改。

解析出的 namespace 必须属于初始化订阅集合。未提供显式或默认 namespace 时返回
`NamespaceRequired` 类错误；解析到未订阅 namespace 时返回 `NamespaceNotSubscribed`
类错误。已订阅但尚无快照时 get-all 返回空 map。

### AbtestContext、prefetch 与 trace_id

每个入站请求或异步任务创建一个上下文，并在整个调用链复用。并发首次读取会合并为同一
namespace 的一次实验拉取。显式 prefetch 非阻塞且幂等，适合与其他 I/O 重叠；不要在
所有网络请求入口无条件预热。

`trace_id` 是调用方可选的关联标识。未提供时 SDK 生成 UUID；同一个上下文的实验请求共享
该值。中间件优先复用 `X-Trace-Id`，其次 `X-Request-Id`。它只用于关联日志/请求，不改变
分桶或配置解析。

#### 按 uid + 条件复用 AbtestContext（请求级缓存）

一个请求里不同读取点要用不同的条件（user attrs）时，不必自己在请求上维护多个上下文：
在请求入口装一个 AbtestContext 缓存，各读取点用 uid 和条件向 SDK 要上下文。同一请求内
uid 和条件相同的读取拿到同一个上下文，共用它按 namespace 记忆的实验结果（每个 namespace
至多一次 `GetExperimentResult`）；条件不同的读取各有各的上下文、各发各的请求，互不替换。
SDK 不合并条件。

Go：

```go
ctx = tipsyabconfig.WithAbtestContextCache(ctx) // 或 WithAbtestContextCacheTraceID(ctx, traceID)

abctx := client.AbtestContextFor(ctx, uid, map[string]any{"country": "JP"})
value, err := client.GetConfig(ctx, abctx, "my-app", "feature_x", "off")
// 别处以相同 uid + 条件调用，拿到的是同一个 abctx
```

用 `GinMiddleware` 时，gin handler 里要传 `c.Request.Context()`（或开启 gin 的
`ContextWithFallback`），不要直接传 `*gin.Context`：gin 默认不把 `Value` 委托给请求 ctx，
传 `c` 会找不到中间件装在请求上的缓存，每次都新建上下文（不报错，但不复用）。

```go
abctx := client.AbtestContextFor(c.Request.Context(), uid, attrs)
```

Python：

```python
from tipsy_ab_config import abtest_context_cache

with abtest_context_cache(trace_id=trace_id) as cache:   # 也可 async with；trace_id 可省略
    ctx = client.abtest_context_for("user-123", {"country": "JP"})
    value = await client.get_config(ctx, "my-app", "feature_x", "off")
```

Java（显式传递缓存；`AbtestContextHolder` 的线程绑定只适用于请求不离开处理线程的场合）：

```java
AbtestContextCache cache = new AbtestContextCache(); // 或 new AbtestContextCache(traceId)
AbtestContext abctx = client.abtestContextFor(cache, "user-123", Map.of("country", "JP"));
String value = client.getConfig(abctx, "my-app", "feature_x", "off");

// 线程绑定的可选便利：AbtestContextHolder.setCache(cache) / getCache()，
// AbtestContextHolder.clear() 同时清掉上下文和缓存
```

规则：

- **安装**：Go `WithAbtestContextCache` 返回带缓存的子 ctx，之后从它派生的 ctx 都找到同一个
  缓存；ctx 上已有缓存时原样返回，第二次给的 trace id 不生效。Python `abtest_context_cache()`
  设置 `ContextVar`，已有缓存时沿用，asyncio 子任务共用同一个缓存。Java 的缓存是普通对象，
  由调用方创建并随请求传递，传 `null` 时每次新建。
- **没装缓存**：`AbtestContextFor` / `abtest_context_for` 每次新建一个上下文，与手工
  `NewAbtestContext` 相同。
- **trace_id**：一个缓存里建出来的所有上下文共用缓存的 trace id（安装时给定，未给时生成 UUID）。
- **"条件相同"按发给服务端的内容判断**：每一项按发 RPC 时的规则转成线上的值，转不了的项
  （如 slice / list）丢弃，再按键名比较。于是空条件的各种写法（Go `nil` 与空 map、Python `None`
  与 `{}`、Java `null` 与空 `Map`）相同；整数的不同类型值相同即相同（Go `int` / `int32` /
  `int64`，Java `Integer` / `Long` / `Short` / `Byte`）；浮点按转成 64 位后的位模式比较
  （`0.0` 与 `-0.0` 视为不同；`float32(0.5)` 与 `float64(0.5)` 相同，`float32(0.1)` 与 `0.1` 不同）；键的顺序无关。
  整数、浮点、字符串、布尔互不相同：`1`、`1.0`、`"1"`、`true` 是四种不同的条件（Python 的
  `True` 与 `1` 也不同）。
- **条件存副本**：缓存建的上下文保存条件 map 的浅拷贝，调用之后修改自己的 map 不影响它；
  用修改后的 map 再取会得到另一个上下文。上下文绑定创建它的 client，两个 client 不共用。
- **SDK 自带中间件自动装缓存**：Go `Middleware` / `GinMiddleware`、Python `AbtestMiddleware`、
  Java `HttpServerSupport.wrap` 用解析出的 trace id 装缓存，`UserProvider` 正常返回时挂到请求上的
  上下文就从缓存取，所以处理函数里以相同 uid + 条件取到的就是中间件挂的那个；`UserProvider`
  为空或出错时照旧挂空上下文，空上下文不放进缓存。Go、Python 中间件遇到请求上原先已有缓存时
  沿用它（及其 trace id）；Java `HttpServerSupport.wrap` 每个请求新建缓存。
  Python `Client.abtest_scope(...)` 例外：每次新装一个只在块内生效的缓存，`trace_id` 参数照旧生效。
- **Go：缓存建的上下文的实验请求不跟随请求取消**：它们在 `context.WithoutCancel(安装缓存时的 ctx)`
  下发出，保留该 ctx 上的值，但不继承它的取消和截止时间，只受 `AbtestTimeout`（默认 1.5 秒）
  限制；读取时传给 `GetConfig*` 的 ctx 照旧只管这次调用等多久。所以请求结束后，在
  `context.WithoutCancel(r.Context())` 上做的收尾读取仍能拿到真实的实验结果。中间件挂的上下文
  也是缓存建的，同样适用（请求中途取消时，进行中的实验请求最多多跑到 `AbtestTimeout`）。
- **缓存要按请求或按任务安装**：缓存不设上限、不淘汰，随持有它的 ctx / 上下文存活；不要装在进程级
  长寿命的 ctx 上。比请求活得久的任务（Go 从请求 ctx 用 `context.WithoutCancel` 派生的后台任务、
  Python 在请求里 `create_task` 起的长期任务）会一直沿用请求的缓存，条目只增不减、实验结果不刷新；
  这类任务要用全新的 ctx / 上下文（Go 从 `context.Background()` 起，需要时在它上面装缓存；在已带缓存的
  ctx 上再装不会换新），或直接用 `NewAbtestContext`（Python `new_abtest_context`）。

#### 只按 uid 取上下文（`AbtestContextForUID`）

有的读取点只有 uid，拿不到别的读取点用的条件（例如同一请求里，主链路已经带条件读过某个
namespace，另一处只想读同一个 namespace 里的 key）。这类读取用 `AbtestContextForUID` 向请求缓存
借一个上下文，不比较条件：

| | Go | Python | Java |
|---|---|---|---|
| 按 uid 取 | `client.AbtestContextForUID(ctx, uid)` | `client.abtest_context_for_uid(uid)` | `client.abtestContextForUid(cache, uid)` |

```go
abctx := client.AbtestContextForUID(ctx, uid) // gin handler 里传 c.Request.Context()
value, err := client.GetConfig(ctx, abctx, "my-app", "feature_x", "off")
```

```python
ctx = client.abtest_context_for_uid("user-123")
value = await client.get_config(ctx, "my-app", "feature_x", "off")
```

```java
AbtestContext abctx = client.abtestContextForUid(cache, "user-123"); // cache 为 null 时每次新建
String value = client.getConfig(abctx, "my-app", "feature_x", "off");
```

> **适用约束**：返回的上下文可能带着别的读取点的条件，实验请求就是按那份条件发出的。所以它只适用于
> **不按条件准入、只按 uid 比例或白名单分组**的实验：这类实验的分组结果与条件无关，借哪个上下文
> 结果都一样。按条件准入的实验必须用 `AbtestContextFor`（`abtest_context_for` /
> `abtestContextFor`）并传自己的条件。

规则：

- **缓存里已有这个 uid 的上下文**（本 client 建的）：返回最先建的那个，不管它带什么条件；同一请求内
  之后每次调用都返回它，后来为这个 uid 再建的上下文（包括空条件的）不会顶替它。不新建，不发请求。
- **缓存里没有这个 uid 的上下文**：按「uid + 空条件」建一个并放进缓存；之后以空条件调用
  `AbtestContextFor`，或再次调用 `AbtestContextForUID`，拿到的都是它。并发的首次调用拿到同一个。
- **没装缓存**（Java 传 `null`）：每次新建一个空条件的上下文，与 `NewAbtestContext(ctx, uid, nil)`
  （`new_abtest_context(uid)` / `newAbtestContext(uid, null)`）相同，不报错。
- **client 隔离**：别的 client 在同一个缓存里为这个 uid 建的上下文不会被返回。
- **无身份 uid**：uid 为 `""` 或 `"0"` 时，返回的上下文读取时不发实验请求，与现有的无身份短路一致；
  Python 的 `None`、Java 的 `null` 先当作 `""`。
- **Go：判断 ctx 上有没有缓存**：`tipsyabconfig.HasAbtestContextCache(ctx)` 在 ctx（或它的上游 ctx）
  装了缓存时返回 `true`，没装或 ctx 为 `nil` 时返回 `false`，不建任何东西。没有缓存时想走另一条
  路（例如用 `NewAbtestContextWithTraceID` 带上业务 trace id）可以先用它判断。

#### 只装缓存的中间件

`Middleware` / `GinMiddleware`、`AbtestMiddleware`、`HttpServerSupport.wrap` 要一个 `UserProvider`，
在入口就建好上下文。uid 要到处理函数里才知道，或者 trace id 不在请求头上时，改用只装缓存的中间件：
它只在请求上装一个空缓存，然后调用下一个处理器。它不调用 `UserProvider`，不建上下文，不往请求上
挂上下文，不预取，不发请求。处理函数里用 `AbtestContextFor` / `AbtestContextForUID` 取上下文，它们
都来自这个缓存，带它的 trace id。

| | Go | Python | Java |
|---|---|---|---|
| net/http | `CacheMiddleware(traceID)` | — | — |
| gin 形态 | `GinCacheMiddleware(gc, traceID)` | — | — |
| ASGI / FastAPI | — | `AbtestContextCacheMiddleware(app, trace_id_func=None)` | — |
| JDK HttpServer | — | — | `HttpServerSupport.wrapCache(traceId, next)` |

Go（两个都是包级函数，`traceID` 的类型是 `func(*http.Request) string`）：

```go
// net/http
handler := tipsyabconfig.CacheMiddleware(func(r *http.Request) string {
	return r.Header.Get("X-Trace-Id")
})(mux)

// gin：*gin.Context 的 Request 是字段不是方法，不能直接当 GinLikeContext 传，
// 要在自己的代码里包一层（SDK 不依赖 gin，所以不自带）：
type ginAdapter struct{ c *gin.Context }

func (a ginAdapter) Request() *http.Request     { return a.c.Request }
func (a ginAdapter) SetRequest(r *http.Request) { a.c.Request = r }
func (a ginAdapter) Set(k string, v any)        { a.c.Set(k, v) }

// trace id 存在 gin 的键值表里时，用闭包从 gc 取。
engine.Use(func(gc *gin.Context) {
	tipsyabconfig.GinCacheMiddleware(ginAdapter{gc}, func(*http.Request) string {
		return gc.GetString("trace")
	})
	gc.Next()
})

// handler 里（gin 传 c.Request.Context()）
abctx := client.AbtestContextFor(r.Context(), uid, attrs)
shared := client.AbtestContextForUID(r.Context(), uid)
```

Python：

```python
from tipsy_ab_config.fastapi_middleware import AbtestContextCacheMiddleware

app.add_middleware(
    AbtestContextCacheMiddleware,
    trace_id_func=lambda request: request.headers.get("X-Trace-Id"),  # 可省略；也可以是 async 函数
)

# handler 里
ctx = client.abtest_context_for(uid, attrs)
shared = client.abtest_context_for_uid(uid)
```

Java：

```java
server.createContext("/chat", HttpServerSupport.wrapCache(
        exchange -> exchange.getRequestHeaders().getFirst("X-Trace-Id"),
        exchange -> {
            AbtestContextCache cache = AbtestContextHolder.getCache();
            AbtestContext abctx = client.abtestContextFor(cache, uid, attrs);
            AbtestContext shared = client.abtestContextForUid(cache, uid);
            // ...
        }));
```

规则：

- **trace id 由调用方的函数给出**：函数为空，返回空串（Python `None`、Java `null`），或者 panic /
  抛异常（记一条 WARN）时，由 SDK 生成 UUID，请求照常处理。这类中间件不读 `X-Trace-Id` /
  `X-Request-Id`，要用请求头就在函数里自己读。Python 的 `trace_id_func(request)` 收到 Starlette
  `Request`，返回值可等待时会被 `await`。Go 的这两个函数不属于某个 `Client`，WARN 记到
  `slog.Default()`。
- **Python 只对 HTTP 请求生效**：`AbtestContextCacheMiddleware` 对 WebSocket 等非 `http` 的 scope
  直接放行，不装缓存。WebSocket 处理函数里要用缓存，就自己用
  `with abtest_context_cache(trace_id=...)` 按消息或按任务装。
- **请求上原先已有缓存**：Go、Python 沿用它（连同已有的上下文和 trace id，函数给的 trace id 不生效）；
  Java `wrapCache` 每个请求新建缓存。
- **请求结束后**：Python 复位 `ContextVar`（缓存是它装的才复位）；Java 在 `finally` 里
  `AbtestContextHolder.clear()`。Go 的缓存随请求 ctx 存活。
- **其余规则同上一节**：缓存建的上下文共用缓存的 trace id；Go 的实验请求不跟随请求取消；gin handler
  里取缓存要传 `c.Request.Context()`；Java 的缓存绑定在处理线程上，fan-out 时显式传递。

### 原始实验结果

`GetExperimentResult` 系列直接返回 proto 响应，不读取本地配置缓存，不合成配置 value，
也不自动上报曝光。重要字段：

- `config_flat_kv`: config key 名到 `config_version.id`；
- `custom_flat_kv`: 历史 custom 实验的 arbitrary JSON 参数（已废弃，字段保留，退役后的服务端不再填充）；
- `groups[].params_versions`: 每个命中实验组的 key 到 version id；
- `gray_hits[].key_versions`: 按 gray release 分组的 key 到 version id；
- `exposures`: 仅为 wire compatibility 保留，新服务端不填充。

所有 wire 上的 int64 version 都是全局唯一的 `config_version.id`，不是每个 key 内的语义
`version_no`。

### custom_params 废弃与兼容

三语言统一将 `custom_params` 标记为废弃，保留协议字段和公共 API。Go 的
`ExperimentTypeCustomParams` 使用 `Deprecated:` 注释，Java 的
`ExperimentType.CUSTOM_PARAMS` 使用 `@Deprecated`；Python 在公共方法文档中提示，
不增加运行时 warning。原始结果公共方法仍适用于 config 查询。

以下为服务端 custom 运行时退役后（配套服务端 PR #103）的契约；以目标环境实际部署版本为准。
SDK 升级本身不启用服务端退役，也不改写请求类型。

| 类型 | wire 值 | 退役后的服务端行为 |
|---|---:|---|
| `UNSPECIFIED` | 0 | 省略类型仍原样发送 0；退役后的服务端按 CONFIG_VERSION(1) 计算并返回 config/gray；combo 参与事实按 config 请求记录 |
| `CONFIG_VERSION` | 1 | 新接入显式选用，读取 config 实验与灰度结果 |
| `CUSTOM_PARAMS` | 2 | 枚举保留；显式请求返回 gRPC `FailedPrecondition`，HTTP 400 |
| `ALL` | 3 | 只返回 config 实验与灰度结果，不填充 custom 字段 |

`GetConfig` / `get_config` / `getConfig` 以及 get-all/prefetch 继续显式请求
`CONFIG_VERSION`，保留实验/灰度 → full release → default 的解析顺序。SDK 升级
不改变省略类型时的请求，也不移除 custom 枚举、请求/响应字段或公共方法；新旧 SDK
读取 config 的协议保持一致。需要 raw config 结果时，显式传 Go
`ExperimentTypeConfigVersion`、Python `EXPERIMENT_TYPE_CONFIG_VERSION` 或 Java
`ExperimentType.CONFIG_VERSION`，示例见根 README 及各语言 README。

退役前的旧服务端仍将 0/2 作为 custom 查询，ALL 返回两类结果。退役后 0 等同 CONFIG_VERSION，结果及上报均按 config 处理。这个默认语义变化由服务端
部署生效，SDK 不改写 wire 值。服务端全量升级前，原始 config 查询必须显式传 1，
避免旧实例将 0 当作 custom 查询；新接入也建议始终显式指定 CONFIG_VERSION。
原始结果接口不提供 `GetConfig` 的配置默认值回退，显式类型 2 的错误会返回/抛给调用方。
在已确认无活跃 custom 数据和类型 2 调用的环境，可以一次部署入口收口及运行时退役；
数据库表和触发器收尾另行执行。新旧 SDK 显式读取 config 的协议相同。

Go staticcheck 会对废弃镜像枚举报告 `SA1019`；Java `-Xlint:deprecation -Werror`
可能因 `@Deprecated` 引用失败。应迁移为显式 config 查询；仅用于兼容测试的引用可按
项目规范局部抑制告警。Python 本次仅提供文档提示，不新增运行时 warning。

### int64 与 JSON

JavaScript/JSON 消费者不能安全地把任意 int64 当作 Number。管理接口、自动化脚本或其他
非 protojson 客户端处理 ID/version 时应使用字符串或 bigint-safe parser，避免超过
`2^53-1` 后精度丢失。

## 9. 当前实现中待人工核实的偏差

### Python TokenProvider 不能持续轮换

- **设计预期**：三语言的 TokenProvider 都能为短 TTL token 提供动态轮换能力。
- **代码事实**：Go 的 provider 在每个 RPC 获取 token，Java 的 provider 在每个 gRPC/HTTP
  请求获取 token；Python 仅在初始化时调用 async provider 一次，之后 interceptor 与 HTTP
  transport 读取私有 `_TokenCache` 的缓存值，client 没有公开 refresh API 或后台刷新任务。
- **影响**：Python 长生命周期进程若只配置短 TTL `token_provider`，初始化时取得的 token
  过期后不能通过 provider 自动更新；当前应由宿主在 token 有效期内重建 client，或使用能
  覆盖进程寿命的部署方 token。
- **证据**：[`client.py` 的 `_TokenCache` 与初始化路径](../sdk/python/tipsy_ab_config/client.py)、
  [`Go tokenSource`](../sdk/go/tipsyabconfig/sdk.go)、
  [`Java TokenSource`](../sdk/java/tipsy-abconfig/src/main/java/io/github/lightspeedintelligence/abconfig/TokenSource.java)。

该差异没有明确的语言能力或兼容原因，需要人工确认应补 Python 轮换实现，还是把 Python
`token_provider` 的产品契约收窄为“异步初始化取 token”。本次仅记录事实，不修改实现。

## 10. 运行与可观测性

- client 是进程级对象，可并发复用；进程退出时调用 `Close` / `aclose` / `close`。
- Go/Java 的 `Health`/`health` 暴露最近 PullAll、Subscribe 和启动空缓存状态。HTTP 模式的
  SubscribeConnected 始终为 false，LastSubscribeErr 为空，这是 transport 语义，不是故障。
  Python 当前以日志与 `Metrics` 暴露后台状态，没有同名 health snapshot。
- Go/Java 的 background error callback 在 SDK 后台执行路径上同步调用，应保持轻量、非阻塞；
  Python 当前没有对应 callback 配置项。
- `StartupFailOpen=false` 是默认值。只有宿主明确能承受空缓存时才开启 fail-open，并对
  `StartupCacheEmpty` 和后台错误告警。

## 11. 排障

| 现象 | 检查项 |
|---|---|
| 初始化参数错误 | namespaces、ConfigService 地址、secretKey/Token/TokenProvider、transport 与 URL scheme |
| 启动 PullAll 失败 | service token 签名/有效期/namespace 权限、DNS/TLS、服务端可达性 |
| NamespaceRequired | 未传 ns，且未配置 `PROJECT_DEFAULT_NAMESPACE` 或语言对应 override |
| NamespaceNotSubscribed | ns 不在初始化订阅列表 |
| 动态配置总是 default | 快照是否含 key；full release/实验状态；user id/attrs 与 admission；版本是否已进入快照 |
| gRPC Subscribe 不连接 | token、DNS、TLS/SNI、L7 proxy 是否支持长流；同时查看周期 PullAll 是否健康 |
| HTTP 变更不立即生效 | HTTP 不 Subscribe；检查 PullInterval 和周期 PullAll 健康状态 |
| Python import 报 grpc 版本错误 | 安装 `grpcio>=1.66.2,<2` 并更新旧 lockfile |
| 401/403 | 是否误用了 Console 会话 token；JWT namespace 是否包含目标 ns；token 是否过期；secretKey 模式：值是否与平台 `TIPSY_SERVICE_SECRET` 一致、平台是否已升级支持 `SecretKey` scheme（部署顺序，§3.1） |
| 值对应到错误版本 | wire 值是 `config_version.id`，不要当作 `version_no` |

DEV 环境联调见[无凭证联调模板](dev-http-token.md)。远端 endpoint 和 token 均由该环境部署方
提供；本文不声明任何远端环境当前在线。
