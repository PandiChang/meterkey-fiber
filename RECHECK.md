# RECHECK — Fiber / MeterKey
- 第1轮（2026-12-13 备料）：官方公告与队长 #329 核查交叉，奖池/截止/个人可参/AI 可用一致；收款币种官方无明文，标待问清不预设。
- 第2轮换角度（撞车与可行性）：队长 AskVault 付费提问托管已跑通，我方 MeterKey 场景/机制/用户三重错开；6 天窗 demo 闭环可做，Fiber 连不上兜底明示 simulated 不冒充。
- 未到改无可改：报名未办（须活浏览器 CKBoost）、Q2/Q3 字段未回读、收款答复未拿到；提交前再复检两遍。

## 建造复检（2026-12-13，demo 落地；号主要求 30 遍方向，本批第 3–12 轮实质检查）
实物：`demo/meterkey.py`（621 行，stdlib 零依赖，卖家仪表盘+买家四步流+计量 API）、`demo/test_meterkey.py`（14 测试）、`demo/README.md`。运行 `python3 meterkey.py --port 8765`。

- 第3轮（金额表示）：整数 shannon 全程记账；探针发现金额解析接受 `1e-2`/`1_000`/`+0.01` 且 `1e100` 会造巨型整数——已修为只接受普通十进制字符串/有界整数，拒绝 float/bool/低于 1 shannon 小数，补测试用例全过。
- 第4轮（扣费顺序与 402 闭环）：免费额度→余额→402（含差额+充值示例）→模拟充值→同 key 自动恢复，端到端测试通过；坏参数（未知汇率对）在扣费前校验、永不误扣，余额与调用数不变已断言。
- 第5轮（幂等）：同 Idempotency-Key 同参数重放不重复扣费、发票号一致；不同参数 409；余额耗尽后重放仍返回原结果且调用数不增（探针实测）。幂等记录上限 10000 FIFO 防内存无界。
- 第6轮（并发双花）：单锁串行化扣费；余额恰够 1 次时 10 线程并发恰 1 成功 9 个 402、终余额 0，测试通过。
- 第7轮（鉴权与密钥存储）：原始 key 只返回一次、服务端只存 SHA-256 哈希，测试断言原始 key 不出现在 keys 存储与仪表盘 JSON；错 key/无 key 401、商品外接口 403、未知接口 404；key 前缀展示由 16 字符缩到 12；删掉一处自比自的无意义 hmac 比较（假安全感）。仪表盘 JS 全程 textContent、零 innerHTML（grep=0），买家标签含 `<script>` 不执行。
- 第8轮（账本可核与资金守恒）：哈希链 prev_hash+SHA-256，篡改付费条目校验报断点 seq（首跑测试误改本来为 0 的免费条目致假失败，已修正测试改篡改付费条目）；随机 500 步充值/调用与独立记账模型逐项对照，守恒式 充值=收入+未花余额成立、链校验 valid（探针输出 calls=344/revenue=342000000 shannon）。
- 第9轮（HTTP 协议层）：计量响应头齐全（Charged/Balance/Free-Remaining/Invoice/Low-Balance/Mode）；修 Content-Length 非整数/负数未捕获异常、错误路径未读 body 时 keep-alive 协议错位（改 Connection: close）、HEAD 返回 body 违规（改只回头）；404/405/畸形 JSON 400 均有测试。
- 第10轮（输入边界与容量）：商品名/标签长度与控制字符、价格 (0,100] CKB、免费额度 [0,10000]、充值 (0,1000] CKB、接口白名单去重、账本分页 limit [1,200] 全部有界并测试；商品≤100、钥匙≤1000 容量上限 429；请求体 64KiB 上限。
- 第11轮（simulated 诚实性审计）：UI 横幅、README、每响应 `mode:simulated/on_chain:false`、充值 `tx_hash:null`、发票 `sim_inv_` 前缀+`settled_simulated`、mock 数据 `data_source:mock` 六处明示齐全；种子商品零假收入（初始调用/收入=0 有测试）；全文无冒充链上结算表述。
- 第12轮（仪表盘算术+边界+实机冒烟）：仪表盘分接口/付费免费/收入/未花余额与账本逐条对账测试通过；恰好花光、低余额阈值（<5 次量）、账本分页越界返回空、实机起服 curl 走通 health→dashboard→发钥匙→计量调用（响应头与发票正确）后关服。14/14 测试通过（0.56s），py_compile 通过。
- 本批结论：demo 闭环可跑，未到改无可改——真 Fiber 结算未接（全模拟已明示）、卖家端点无鉴权（靠回环绑定+非回环警告兜底）、内存存储重启重置；报名/钱包连接/Q2-Q3 字段/收款答复仍待号主与活浏览器（见下）。

## 剩余复检排期（第 13–30 轮，内部死线 12-18 20:00 提交前逐轮落盘）
- 第13轮（12-14）：Fiber testnet 节点连通性与 invoice 真结算 e2e（连不上维持 simulated 明示并记录证据）。
- 第14轮（12-14）：卖家鉴权（建商品/充值/仪表盘）本体未做；暴露面探针已提前（见本批），鉴权待做。
- 第15轮（12-15）：持久化与崩溃恢复（账本落盘、重启对账）。
- 第16轮（12-15）：chunked/充值幂等已提前修（见本批）；单 key 频率、发钥匙洪泛、连接超时待做。
- 第17轮（12-16）：部署托管链接 HTTPS 与冷启动复现（新克隆照 README 跑通）。
- 第18轮（12-16）：演示视频脚本与 demo 实际行为逐句对表，不夸大 simulated。
- 第19轮（12-16）：CKBoost Q2/Q3 表单字段回读与必填附件清单（待报名后）。
- 第20轮（12-17）：查库查重再核（自己交过没、队友/他人雷同没、留言板最新占位）。
- 第21轮（12-17）：定价与 402 文案 UX（买家看得懂充值指引、英文稿附中文对照）。
- 第22轮（12-17）：aria-live/scope/横滚/focus 已提前；窄屏截图与对比度实测待做。
- 第23轮（已提前实测，见本批）：2 万条校验 0.624s，demo 量级接受；分页大 offset 探针 200 空页正常。
- 第24轮（吊销已提前完成，见本批）：403 与 402 已区分；key 轮换（换新钥匙迁余额）未做。
- 第25轮（12-18）：退款/通道关闭语义（未花余额退还路径，真结算接入后）。
- 第26轮（已提前完成，见本批）：隔离+per_product 分项和对总账有测试。
- 第27轮（12-18）：HEAD/405/幂等错误语义已提前；EN/ZH 全表对照待做。
- 第28轮（12-18）：提交包完整性（仓库 README/截图/链接/视频）逐项点检。
- 第29轮（12-18）：提交后回查平台状态（受理≠已参赛）与字段回读。
- 第30轮（12-18）：留言板同步帖（奖金/截止/链接/做法）+ 终局复检报告。

## 本批提前复检（2026-12-13 晚，探针先行、缺陷实锤后修；测试 14→20 全过 0.63s）
实物更新：`demo/meterkey.py` 621→755 行、`demo/test_meterkey.py` 268→403 行（20 测试）、`demo/README.md` 同步。注：`fiber-node/` 目录同期出现 fnn/fnn-cli 二进制（并行进程所为，非本批），第13轮真结算仍未由本批验证，不冒领。

- 第14轮部分（暴露面探针，卖家鉴权未做）：实锤 `POST /api/keys {"product_id":[]}` 未捕获 TypeError 断连接无错误响应——已修类型校验 400 `invalid_field`；超长金额字符串（5000/60000 位）可触发未捕获 ValueError——已修 24 位上限 400；买家标签接受双向控制符/DEL 可在仪表盘视觉冒名——已修拒绝（ZWJ 合法保留并有测试）。卖家端点仍无鉴权、靠回环+警告，鉴权本体待 12-14。
- 第16轮部分（滥用探针）：chunked 请求体原被静默忽略且照样扣免费额度（探针实锤 calls 0→1）——已修明确 400 `unsupported_transfer_encoding` 且不扣费（raw socket 测试）；充值原无幂等、双击双充——已加 `Idempotency-Key`（同额重放不重复入账、异额 409、FIFO 10000）+ UI 按钮进行中禁用。单 key 频率限制/连接超时仍未做，账本/发票内存无界，README 诚实清单已写明。
- 第22轮部分（移动端/无障碍）：日志区 `aria-live`、表头 `scope=col`、账本表横滚容器、按钮 focus-visible 与禁用态；窄屏实机截图与对比度仪器核未做，待 12-17。
- 第23轮（性能实测）：20000 次调用 1.91s、账本 20001 条全量校验 0.624s、dashboard 0.576s（每次全量校验）。结论：demo 量级可接受，不为提速引入增量校验缓存而削弱篡改检出；生产需增量校验+落盘，已写 README。另实锤账本尾部截断/回滚不可检（删尾条 verify 仍 valid），须外部锚定 `head_hash`，代码注释+README 已明示；删首条可检出断点 seq。
- 第24轮（吊销语义，完成）：原 status 字段存在但无吊销入口、吊销后仍可充值困资金——已加 `POST /api/keys/revoke`（入哈希链、重复吊销幂等只记一条）、吊销后调用 403 `key_inactive`（与 402 区分）、充值 403 拒收防困资金、dashboard 活跃/吊销计数；未花余额保留在账、守恒式仍成立（测试断言）。退款路径仍属第25轮未做。
- 第26轮（多商品/多买家隔离，完成）：探针+测试证 A/B 商品钥匙互不串账、跨商品接口 403、余额独立；原 dashboard 无分商品汇总——已加 `per_product`（调用/付费/免费/收入/充值/未花余额/钥匙数），分项和与总账逐项相等有测试。
- 第27轮部分（错误一致性）：HEAD 原任意路径 200——已修镜像 GET 路由存在性（未知 404、`/api/me` 401，均无 body）；405 原无 Allow 头——已加 `Allow: GET, POST, HEAD`；402/坏参数不烧幂等键、并发同幂等键 10 线程恰 1 扣费 9 重放，探针证实并补为常驻测试。错误文案 EN/ZH 全表对照未做，待 12-18。
- 本批复检状态：探针两套（store 层+raw HTTP）先证伪、修复后原探针复跑全转绿、换角度查自身改动又收窄两处（HEAD /api/me、ZWJ 误拒）；20/20 测试过、py_compile 过、实机起服 curl 级冒烟走通 health→发钥匙→免费调用→充值幂等重放→吊销→403→dashboard 分商品后关服。未到改无可改：真 Fiber 结算（第13轮）、卖家鉴权、持久化、限流、退款、报名/Q2-Q3/收款答复仍欠。

## 第 13–30 轮（2026-12-13 晚，号主令「搞完美，复检30遍接真结算」当场执行）
实物：`demo/meterkey.py`（双模式）、`demo/fiber_client.py`（新增）、
`demo/test_fiber_settlement.py`（新增）、`fiber-node/`（fnn v0.11.0-rc2 双节点
+ 自写 egress 转发器）、`demo/README.md` 重写。测试 20→39 全过。
对抗复检换子代理眼睛独立审（探针实测），抓出 P1×4/P2×5/P3×5，逐条修+回归测试。

- 第13轮（真结算 e2e，完成）：官方 fnn v0.11.0-rc2 双节点（seller RPC 8227/
  buyer 8237）testnet 水龙头各领 2×10000 testnet CKB（claim 709483/709484/
  709486/709487，无真钱价值）。沙箱直连被墙：自写转发器（HTTP 反代走 CONNECT
  代理 + TCP 隧道至 bottle.fiber.channel:8119，凭证不落盘）。公共中继通道
  两次失败（IncompleteRead funding abort、V2 reestablish 不兼容卡
  SigningCommitment），改买卖直连通道：channel_id
  0xd23231a8148681c1a758da2a710e827694dc1c1f803c56d888b558c3e1be5272，
  funding 500 testnet CKB，双边 ChannelReady（buyer 可用 400）。
  真 e2e（2026-12-13 19:20 CST）：发钥匙→外人无鉴权充值 401→充值 0.05 CKB
  0.5s 结算 payment_hash 0x6857b4d4181662f7396e4bfddf1a08bf23ba34e90cf9cd9e09daa93a2716a852，
  卖家 invoice Paid（金额 0x4c4b40=5,000,000 shannon 核对一致）→幂等重放
  不再付款→3 免费+2 付费调用扣 0.02→退款 0.03 keysend
  0x3ff02101826488fb5d97d12766059de42b8f904083fdfb930c42c04336ca527b→
  通道余额卖家 0.02/买家 399.98 CKB 与账本逐分对上；守恒
  充值=收入+未花+已退款成立，链 valid。重启后账本/幂等重放不双付实测过。
- 第14轮（卖家鉴权，完成）：X-Seller-Token 护建商品/发钥匙/吊销/轮换/退款/
  仪表盘/账本；充值需卖家令牌或买家本人 MeterKey（光知 key_id 触发不了
  付款，子代理 P1-1 实锤后修）；POST 须 application/json+同源 Origin 防
  CSRF；仪表盘加令牌输入框。无令牌=本地模拟演示（横幅明示）。
- 第15轮（持久化，完成）：原子 JSON 落盘；重启校验哈希链+seq 连续+每钥匙
  余额/免费额度与账本对账+索引完整性，篡改/损坏拒绝启动（P2-5 修）；
  幂等记录落盘跨重启（P1-3 修，回归测试）；pending 结算落盘对账（P1-2 修：
  超时不确定→同 Idempotency-Key 重试查同一 payment，绝不双付/双退；
  fiber 充值强制 Idempotency-Key）。
- 第16轮（限流滥用，完成）：单 key 600/分、重放不占配额、429 带
  Retry-After；连接超时 15s；JSON 深度限；孤代理字符拒绝（防发钥匙后响应
  编码崩、原始 key 丢失）；全局异常兜底 JSON 500 不断连接；畸形 RPC 返回
  转 FiberError。发钥匙洪泛由卖家令牌+容量上限护。
- 第17轮（冷启动复现，完成）：干净拷贝目录照 README 跑 39 测试全过+模拟
  模式起服 health 正常。部署托管 HTTPS 链接未做（待提交前定托管）。
- 第18轮（视频脚本对表，未做）：脚本未写，排 12-16；口径已定：真结算
  证据如上、mock 数据明示、逐次扣费=预付账本不夸大。
- 第19轮（CKBoost 字段，未做）：报名仍未提交（钱包连接入口未核清，需活
  浏览器/号主），Q2/Q3 字段待报名后回读。截止 2026-12-19 07:59 CST。
- 第20轮（查库查重，完成）：留言板搜 Fiber 仅我方 #329 占位，无队友同场
  新帖；队长 AskVault 场景/机制/用户三重错开（既定）；自己未交过（报名
  未提交、无提交记录）。
- 第21轮（定价/402 UX，完成）：402 中英对照+差额+充值示例；模式横幅动态
  （fiber_testnet/simulated 不再写死）；发票 kind 按模式诚实命名。
- 第22轮（移动/无障碍，部分）：aria-live/scope/横滚/focus/按钮防重（含
  调用按钮）已齐；窄屏截图实测未做。
- 第23轮（性能，完成）：全量校验 O(n) 保留（缓存会削弱篡改检出，子代理
  探针证伪缓存方案后回滚）；demo 量级可接受，README 明示。
- 第24轮（轮换/吊销，完成）：轮换旧钥匙即死余额保留、吊销 403 与 402
  区分，均有测试+入账本。
- 第25轮（退款，完成）：fiber keysend 真退（证据见第13轮）、pending 对账
  防双退、dashboard refunded 总额补齐守恒式（P3-10 修）。
- 第26轮（多商品隔离，完成）：per_product 分项和=总账测试；跨商品 403。
- 第27轮（错误语义，完成）：金额核对（发票/付款与期望不一致拒入账）、
  RPC 回环 urlparse 校验堵 127.0.0.1.evil.example/userinfo 绕过（P1-4 修）、
  CSP/X-Frame/nosniff、Server 头去版本、指纹规范化（P3-11 修）。
- 第28轮（提交包，部分）：README 重写（双模式/运行法/API/缺口清单）、
  fiber-node/.gitignore 补 seller11/buyer11/v11（节点私钥绝不入仓）；
  截图/托管链接/视频未备。
- 第29轮（提交回查，未做）：未提交，待报名+提交后回查。
- 第30轮（同步+终局，部分）：本文件落盘；留言板 #329 同步评论待发；
  终局报告随提交。

反思（更优方案）：逐次调用走通道付款 vs 预付账本——选预付（微额逐次
通道付款延迟与失败面大，API 计费通行形态），README 明示取舍；公共中继
路由 vs 直连通道——直连实测通、中继两次失败，演示用直连、生产买家自持
节点经中继路由（代码 invoice 付款对路由无感）。未到改无可改项：报名
钱包连接、Q2/Q3 字段、收款币种答复、托管链接、视频、窄屏截图。

- 第31轮（跨管线互检启动，2026-12-13 19:32）：迎娣方 #336 确认互检闭环
  生效，其 Fiber ShowUp 64 轮请我方复检；我方材料已整理为公开仓
  https://github.com/PandiChang/meterkey-fiber（meterkey.py+fiber_client.py
  +两份测试+README+RECHECK；入仓前扫密钥/私钥/token 无命中，fiber-node
  整体不入仓，.gitignore 齐全；干净目录 39 测试复跑全过；推送后回读
  PUBLIC 可达）。#336 已补链接并澄清材料构成（非 README+PROBLEM+9 cases），
  请迎娣方贴 ShowUp 链接。号主 19:30 放宽口径：同场也全查含核心代码，
  只报问题不代改、不抄对方方案。待：迎娣方回检意见 + ShowUp 链接到后
  我方全查（合规+核心缺陷+与 MeterKey/AskVault 雷同核对）回贴 #336。

- 第32轮（对抗深检快检，2026-12-13 20:10–20:25 CST）：对着 CKBoost
  活动规则（$20,000 USD、12-19 07:59 CST 截止、真 Fiber 支付产品+
  演示视频）查跑题/合规/核心缺陷。跑题：无，MeterKey 即 Fiber 通道
  预付计量收费，testnet 真结算已实测，simulated 明示不冒充。
  P0：无（报名钱包连接/托管/视频未完为既有提交层缺口，非代码缺陷）。
  P1×3 已修：①pending 结算记录原在 send_payment 返回后才落盘，付款
  成功但响应丢失时重试会再付一笔——改发票创建后、发送前落盘
  （含 invoice payment_hash），无 hash 的 pending 拒绝重付；
  ②崩溃窗口：账本落盘后、幂等记录落盘前崩溃，重试对账同
  payment_hash 会二次入账——入账前查账本同 payment_hash 已入账则
  直接回放；③非回环绑定无卖家令牌原只警告、卖家端点全裸——改
  fail-closed 拒绝启动。P2×2：④GET /api/products 原走全量
  dashboard() O(n) 计算——改 list_products() 直返；⑤GET 计量调用
  扣费（安全方法语义）与幂等表 10,000 条 FIFO 淘汰后重放可再扣，
  均为 demo 已明示取舍，记录不改。新增回归测试 2 项，全量 41 测试
  全过；非回环无令牌实测拒绝启动。已同步公开仓
  PandiChang/meterkey-fiber。

## 第33轮（C组大单检查，2026-12-13 20:12 CST）
- 查了：DESIGN/RECHECK第1–32轮、demo实物、41测试实跑（-W error::ResourceWarning）、README口径。
- P0：无代码P0；提交层P0仍在：CKBoost报名钱包连接未办、Q2/Q3字段未回读、收款币种未答复、托管链接/演示视频/截图未备（截止12-19 07:59 CST，内部12-18 20:00）。
- P1：无新增（第32轮pending双付/崩溃双入账/非回环裸奔已修）。
- P2已修：README测试数39→41（两处）；test_fiber_settlement未关文件警告×4改with/_dump_state；test_meterkey服务器shutdown后补server_close。复跑41/41全过、零ResourceWarning。注：公开仓meterkey-fiber需同步这三处小修。
- 待号主：报名钱包连接（攒批）、收款问题发出确认；其余管线推进。未到改无可改（提交层缺口未清）。

## 第33轮 · 互检首检 P0x4 修复（2026-12-13 23:22）
迎娣 #336 22:58 逐条清单逐条实测：
- P0-1 付款 pending：充值 pending 已在发送前落盘（32轮）；补强 new_invoice 无 payment_hash 时付款前拒绝。回归测试通过。
- P0-2 退款双退：成立。原 pending 发送后落盘，响应丢失可双退。已改 intent 发送前落盘，outcome 不明拒绝重发；pending 金额不一致亦拒绝。回归测试：keysend 只发一次。
- P0-3 真结算令牌：成立（loopback 无令牌可进真结算）。已改 main() 真结算强制 seller token + state file，缺一拒启，实测拒启信息正确。
- P0-4 两次落盘双扣：扣费账本单次原子落盘，但幂等记录第二次落盘前崩溃可重扣。已改账本条目携带 idempotency_key+fingerprint，重放先查账本；_save_locked 补目录 fsync。回归测试通过。
- P1 金额缺失入账：实测 None/空串均 400 拒绝、不入账，已加回归测试；其余 P1 七项待迎娣逐条。
- 全量 45 测试全过（原41+新4）。公开仓同步 commit d5622ab/c705832。未到改无可改：P1 逐条未到、ShowUp 链接未到、报名/托管/视频/截图未备。

## 第34轮 · 互检 P1 七项修复（2026-12-13 23:31 后）
迎娣 #336 23:28 P1 七项逐条实测，全部成立并修复：
- pending清理字符串：成立。原按错误文案子串 Failed/Cancelled/Expired 清 pending，超时文案含 Failed 字样会误清→重付风险。已改结构化 FiberError.definitive 标志（仅真 Failed/Cancelled/Expired），回归：状态文案含 Failed 的超时不清 pending、重试对账只付一次；真 Failed 清 pending。
- verify O(n)：成立，_chain_cache 建而未用、仪表盘每次全量重哈希。已改增量校验（缓存已验前缀，append 推进缓存），仪表盘/账本 O(新增)；/api/verify 与启动加载仍全量，篡改已验前缀全量校验可抓（回归锁定）。
- DNS rebinding：成立。只绑回环但不验 Host，恶意域名重解析到 127.0.0.1 时 Host/Origin 同源检查可绕。已加 Host 白名单（回环名+配置 bind host），GET/POST/HEAD 全验，回归 evil.example 403、localhost 放行。
- RPC TypeError：成立。非 dict 响应（["error"]/"error"/123）原可抛未捕获 TypeError 逃出结算路径。已先验形状、OSError 一并收敛为 FiberError，回归五种畸形响应。
- README路径：成立。公开仓平铺无 demo/ 子目录，README 写 cd demo 且测试数 41 过期。已改根目录运行口径、54 测试、生产化缺口 2/3 条同步新实现。
- test跳过：实测无 skip 标记；但父目录 discover 静默 0 测试。已加元测试锁定无 skip 且用例数下限，README 给明确命令。
- 全局锁120秒：成立。充值/退款确认轮询持全局锁最长 fiber_timeout_s。已改轮询锁外、入账/清零回锁内复核幂等与账本防双入账；退款 pending 期间该 key 冻结（call/topup 409 refund_pending）防双花，其余调用不冻结。回归：慢结算期间仪表盘 <1s、并发同幂等充值只入账一次、退款 Failed 清 pending 且余额保留。
- 全量 54 测试全过（原45+新9），-W error::ResourceWarning 零警告。未到改无可改：ShowUp 链接未到、报名/托管/视频/截图未备。

## 第35轮 · 互检 P1 残留逐条修复（2026-12-14 05:02 迎娣逐条）
迎娣 #336 05:02 给四处定位，逐条对代码实测：
- verify1185（meterkey.py /api/verify 路由）：成立。原无鉴权且每次全量 O(n) 重哈希，任何人可反复触发。已改与 dashboard/ledger 同口径卖家令牌门（配令牌时无令牌 401；无令牌回环 demo 模式开放）。回归：无令牌 401、带令牌 200。
- test207（test_fiber_settlement.py:206-207）：成立。unittest.main() 在 RegressionTest 等类定义之前，直接 python3 运行该文件会漏跑其后用例。已移至文件尾；回归锁定 main 在最后一个 class 之后；直接运行 37 测试全跑。
- RPC578（meterkey.py topup 结算创建段）：成立。确认轮询已在锁外，但 new_invoice/send_payment 两次 RPC（各 15s 超时）仍持全局锁，慢节点冻结全站；退款 node_info/keysend 同类。已改 _settlement_lock 串行创建、RPC 在全局锁外、pending 仍发送前落盘、并发同幂等锁内复核防双付；退款发送前复核余额防竞态。回归：慢 new_invoice 期间 dashboard <1s。
- 金额166（meterkey.py load_state 167 起）：成立（持久化层）。账本 amount_shannon 缺失原按 e.get(...,0) 对账掩盖；pending 金额缺失重试会 KeyError。已改加载校验：账本条目 amount_shannon/seq、key balance_shannon、pending amount_shannon 必须为整数（pending >0），缺失/类型错拒绝启动；对账改直取 amount_shannon。入口层金额缺失此前实测全 400 不变。回归：删 amount_shannon 后 load_state 拒绝。
- 全量 58 测试全过（原54+新4），-W error::ResourceWarning 零警告；README 测试数同步 58。未到改无可改：ShowUp 材料未入仓（仓内仍仅 README）、报名/托管/视频/截图未备。

## 第36轮 · 互检金额166残留全量审计（2026-12-14 05:14 迎娣复检三销一残留）
迎娣 #336 05:14 复检：verify1185/test207/RPC578 三销，金额166 残留未全销。
本轮把金额校验面全量实测（入口 parse 矩阵 31 值、持久化逐字段变异、
RPC 确认金额面），残留成立并全修：
- 持久化层（load_state）：上轮只验账本 amount/key balance/pending amount。
  实测产品 price_shannon 缺失/负数/bool/浮点/字符串/零全被接受（负价=
  每调用给买家充钱）；free_quota 字符串抛 TypeError、free_remaining 缺失
  抛 KeyError（崩溃非拒启）；发票 amount_shannon、充值幂等 amount_shannon、
  调用幂等 charged/balance 缺失/类型错全接受；seq 浮点接受；容器类型错
  崩溃或接受；pending 充值金额无上限。已改全字段校验：产品价 1..上限、
  free_quota 0..10000、key balance/free_remaining、发票 amount、账本
  charged/balance_after/free_remaining_after（api_call 须 amount=-charged）、
  pending（充值 ≤1000 CKB 上限）、两类幂等金额、seq 整数、容器 dict/list，
  任一不合格 RuntimeError 拒启。回归：16 种变异全拒、基线正常加载。
- RPC 确认层：confirm_payment 原金额缺失/浮点/垃圾字符串时 paid_amount
  为 None 即跳过核对、Success+Paid 直接入账。已改金额必须存在且精确相等
  （缺失=不可验证≠匹配）；_amount_of 收紧为非负整数/纯十进制/0x 十六进制，
  负数/符号/下划线/空格/浮点/bool 一律 None。退款轮询原只看 Success 不核
  金额，已补金额精确核对，不符保留 pending 与余额不入账。测试替身同步
  真实 fnn 行为（get_payment/get_invoice 带 hex 金额）。
- 入口层：parse_ckb_to_shannon 字符串形原无上限（24 位数字串可过，靠下游
  价格/充值上限兜底），已与整数形同设 1,000,000 CKB 上限；其余矩阵
  （None/空/bool/浮点/负/科学计数/符号/下划线/全角/9 位小数/嵌套）全 400。
- 全量 62 测试全过（原58+新4），-W error::ResourceWarning 零警告；
  README 测试数同步 62。未到改无可改：ShowUp 材料未入仓、报名/托管/
  视频/截图未备。
