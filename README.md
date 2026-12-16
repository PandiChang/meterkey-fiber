# MeterKey — pay-per-call API metering, prepaid over Fiber

给 API 服务商的按次收费钥匙：买家先经 Fiber 支付通道预充值，每次调用
自动扣微额，免费额度先行，余额不足返回 HTTP 402 并给出充值指引，充值后
自动恢复；卖家仪表盘实时看调用数、收入、热门接口与逐条可核的哈希链账本。

Hosted interface（静态托管界面，截图+58s 视频+运行说明，simulated/mock 明示）：
https://pandichang.github.io/meterkey-fiber/
Video：https://pandichang.github.io/meterkey-fiber/demo-meterkey-58s.mp4

## Two settlement modes / 两种结算模式（明示）

- **`fiber_testnet`（真结算）**：充值经真实 Fiber testnet 支付通道结算——
  卖家 fnn 节点开 invoice，买家 fnn 节点付款，**仅当付款 Success 且卖家
  invoice 状态 Paid（金额核对一致）才入账**。逐次调用扣费是对预付余额的
  本地哈希链账本（通道注资在链上、通道内付款在链下，故计量条目
  `on_chain: false`）。testnet CKB 无真钱价值。
- **`simulated`（默认，未接节点）**：余额/充值/发票全是本地账本，什么都不
  结算；响应带 `mode: "simulated"`、`tx_hash: null`，绝不冒充链上。

两种模式下天气/汇率都是 mock 数据并标注 `data_source: "mock"`；每响应带
`mode` 字段与 `X-MeterKey-Mode` 头，仪表盘横幅按模式动态显示。

## Run / 运行

```bash
# 在仓库根目录（文件平铺，无子目录）
# 模拟模式（零配置）
python3 meterkey.py --port 8765
# 真 Fiber testnet 结算（需两个本地 fnn 节点，见下）
METERKEY_FIBER_BUYER_RPC=http://127.0.0.1:8237 \
METERKEY_FIBER_SELLER_RPC=http://127.0.0.1:8227 \
METERKEY_SELLER_TOKEN=<choose-a-token> \
METERKEY_STATE_FILE=./meterkey-state.json \
python3 meterkey.py --port 8765
# open http://127.0.0.1:8765/
python3 -m unittest test_meterkey test_fiber_settlement   # 70 tests
```

Python 3.10+，零第三方依赖。默认只绑 `127.0.0.1`。设
`METERKEY_SELLER_TOKEN` 后：建商品/发钥匙/吊销/轮换/退款/仪表盘/账本需
`X-Seller-Token` 头；充值需卖家令牌**或**买家自己的 MeterKey（与 key_id
匹配），光知道 key_id 触发不了付款。fiber 模式充值**必须**带
`Idempotency-Key`：结果不确定（超时/崩溃）时同 key 重试先对账同一笔付款，
绝不盲目再付一笔。状态文件原子落盘，重启校验哈希链+余额对账+序号连续，
篡改拒绝启动（哈希链无密钥，状态文件须按数据库保护）。

### Fiber 节点（testnet）

官方 fnn（`nervosnetwork/fiber` releases，v0.11.0-rc2 实测）：买卖双方各
一个节点，testnet 水龙头领水（faucet.nervos.org），双方建通道
（`open_channel --funding-amount 50000000000` = 500 testnet CKB）或经公共
中继 bottle.fiber.channel 路由。RPC 只允许回环地址（客户端强制校验，
含 `127.0.0.1.evil.example` 一类绕过拒绝）。

## API

| Method & path | 说明 |
|---|---|
| `GET /` | 仪表盘 + 买家体验流（HTML，模式横幅动态） |
| `GET /health` | 健康检查 |
| `GET /api/dashboard` | 卖家汇总：调用/付费/免费/收入/充值/退款/未花余额/分接口/分商品/链校验（卖家令牌） |
| `GET /api/products` | 商品列表（种子：0.01 CKB/次，3 次免费，weather+fx） |
| `POST /api/products` | 建商品（卖家令牌） |
| `POST /api/keys` | 发钥匙（设令牌时卖家专属）→ 原始 key 只返回一次，只存 SHA-256 |
| `POST /api/topup` | 充值 `{key_id, amount_ckb:"0.05"}`；fiber 模式真结算+必带 Idempotency-Key |
| `POST /api/keys/revoke` / `rotate` | 吊销 / 轮换钥匙（卖家令牌，入账本） |
| `POST /api/refund` | 退未花余额（卖家令牌；fiber 模式 keysend 回买家节点，Success 才清零） |
| `GET/POST /api/call/weather` `fx` | 计量调用（mock 数据）；`Authorization: Bearer <key>` |
| `GET /api/me` | 查余额/免费额度/可付次数 |
| `GET /api/ledger?limit=&offset=` | 账本分页（卖家令牌） |
| `GET /api/verify` | 哈希链完整性校验（含 head_hash 供外部锚定） |

计量响应头：`X-MeterKey-Charged-Shannon` / `-Balance-Shannon` /
`-Free-Remaining` / `-Invoice` / `-Low-Balance` / `-Mode`。

## 计费与安全语义（已测，70 测试）

- 金额全程整数 shannon；只接受普通十进制字符串/整数，拒 float/科学计数/
  下划线/亚 shannon。先扣免费额度再扣余额；坏请求扣费前校验永不误扣。
- 402 含差额与充值示例（中英对照）；充值后同 key 自动恢复。
- 幂等：同 key 同（规范化）参数重放不重复扣/充，跨重启仍有效；异参 409。
- 并发单锁串行化：余额够一次时 10 并发恰 1 成功；同幂等并发恰 1 笔。
- 守恒：`充值 = 收入 + 未花余额 + 已退款`。
- 单 key 限流 600/分钟（重放与 402 不占配额，429 带 Retry-After）；POST 须
  `application/json`、同源 Origin 校验（防 CSRF）；连接超时 15s；
  chunked 明确 400；请求体 64KiB；CSP/X-Frame-Options/nosniff。
- 结算不确定性：pending 结算记录落盘，重试对账同一 payment_hash；
  退款同理。pending 只在结构化 definitive（Failed/Cancelled/Expired）
  时清理，不看错误文案子串。金额核对不一致拒绝入账。
- Host 头只接受回环名（防 DNS rebinding）；RPC 畸形响应一律 FiberError。

## 生产化缺口（诚实清单）

1. 逐次扣费是预付余额账本，不是逐次通道付款（设计取舍：微额逐次上
   通道延迟/费用不划算；预付+计量是 API 计费的通行形态）。
2. 结算确认轮询在锁外（不冻结其他调用）；退款 pending 期间该 key 冻结防双花。生产仍应队列化。
3. 仪表盘/账本增量校验（只验新增条目），/api/verify 与启动仍全量 O(n)；状态全量重写落盘，量大需真数据库。
4. 买家节点由服务方托管演示（生产应买家自持节点/钱包付 invoice）。
5. 无 TLS/多租户/发票过期清理；绑非回环务必设卖家令牌+反代 TLS。
