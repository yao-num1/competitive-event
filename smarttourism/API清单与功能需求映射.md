# SmartTourism API 清单与功能需求映射

## 统计口径

- Flask 路由规则总数：**115 条**（不含 `/static/<path:filename>`）
- 业务 API：**107 条**
- API 唯一路径：**99 个**（同一路径支持多个方法时按多条接口计）
- 页面 / PWA / 分享页：**8 条**

## 按功能域统计

| 功能域 | 接口条数 | 唯一路径 |
|---|---:|---:|
| 页面 / PWA / 分享页 | 8 | 8 |
| 系统配置与运维 | 17 | 15 |
| 营销 / 热点 / 文创 | 17 | 16 |
| 账号与个人中心 | 12 | 12 |
| 数字名片 | 3 | 3 |
| 智能对话与会话记忆 | 16 | 14 |
| 社区攻略 | 8 | 7 |
| 客群画像与匹配 | 3 | 3 |
| 知识库与导入 | 7 | 7 |
| 行程规划与分享 | 8 | 6 |
| 地图与定位 | 10 | 10 |
| 商城与票务交易 | 6 | 6 |

## 页面 / PWA / 分享页（8 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| GET | `/` | 主应用入口：返回首页 SPA |
| GET | `/admin` | 运维概览面板（零依赖内联页面，每 5 秒自刷新）。 |
| GET | `/digital-card.html` | 数字名片公开访问页 |
| GET | `/m` | 移动端 H5 页面 |
| GET | `/manifest.json` | PWA 应用清单 |
| GET | `/map` | 独立地图页面 |
| GET | `/s/<token>` | 公开只读页：不需要登录，按 token 访问，访问数 +1。 |
| GET | `/sw.js` | Service worker 必须从根路径提供，才能拿到 / 作用域。 |

## 系统配置与运维（17 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| GET | `/api/admin/ops` | 运维指标 JSON：请求量/错误率/各接口耗时/最近错误 + 记忆与缓存运行态。 |
| GET | `/api/ark/config` | 查询火山方舟生图配置（不返回明文 Key，便于运维核对当前生效的模型/尺寸） |
| POST | `/api/ark/config` | 保存 / 清除火山方舟 API Key |
| GET | `/api/config` | 获取当前配置（不返回 key） |
| POST | `/api/config` | 保存配置 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/ops/dashboard` | 首页今日运营看板：聚合真实业务数据、授权热点、灵感库和票务产品。 |
| GET | `/api/ops/itineraries` | 运营图谱：最近行程选择器。 |
| GET | `/api/ops/knowledge-graph` | 运营知识图谱：最近行程的 POI/日/交通/数据源关系 + LangGraph 流程。 |
| GET | `/api/ops/plan-stats` | 规划链路运行态（仅本机/管理员）：便于判断是否该启用更重的链路。 |
| POST | `/api/ops/task` | 任务事件上报：accepted / started / done / saved / failed。 |
| GET | `/api/ops/tasks` | 任务看板 JSON：按任务类型统计 漏斗/成功率/平均耗时。仅本机或管理员可读。 |
| GET | `/api/plugins` | 列出所有插件及其状态 |
| POST | `/api/plugins/<plugin_name>/trigger` | 手动触发指定插件 |
| POST | `/api/plugins/config` | 保存插件配置（如高德Key等） |
| GET | `/api/providers` | 列出支持的模型供应商 |
| GET | `/api/stats` | 获取统计看板数据 |

## 营销 / 热点 / 文创（17 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/ark/generate` | 调用火山方舟 Seedream 生成文创海报 / 产品图 / 博客配图，下载到本地 static 后返回可访问地址。 |
| POST | `/api/contents` | 创建营销素材 |
| GET | `/api/contents/<content_id>` | 获取营销素材详情 |
| POST | `/api/creative` | 文创产品创意赋能独立接口 — 文化元素、IP合规、产品梯度、海报联动 |
| POST | `/api/flyai/hot-intro` | 查询灵感橱窗卡对应 POI 的飞猪简介与评分。 |
| POST | `/api/flyai/price` | 查询单个 POI 的飞猪展示价（门票/房价/人均）。 |
| GET | `/api/inspire/image` | 灵感卡片配图：按主题懒生成 AI 概念图并落盘缓存。 |
| GET | `/api/local/cities` | 全国地级市清单（按省分组），给「在地素材」地区选择用。 |
| GET | `/api/local/resources` | 按城市 / 类型查询在地资源（特产 / 习俗 / 非遗 / 景区），供营销从业者选题参考。 |
| GET/POST | `/api/market/hot-inspirations` | 聚合市场热点：默认只读缓存池，`refresh=1` 时才调用 TikHub 实时抓取（手动更新）。 |
| POST | `/api/marketing` | 创收增效型营销生成接口 — 内容、渠道、转化、合规闭环 |
| GET | `/api/portal/hot-showcase` | 首页「热门灵感橱窗」。 |
| POST | `/api/recommend/cards` | 对话结尾推荐卡片接口：景点 → 美食 → 酒店（飞猪 > 高德 > 本地知识库） |
| GET | `/api/social/hotspots` | 通过官方/授权渠道获取抖音、小红书文旅热点数据。 |
| GET | `/api/xhs/notes` | 查询文旅平台灵感库。仅返回链接、摘要、标签等合规元数据。 |
| POST | `/api/xhs/notes` | 导入一条平台灵感元数据。 |
| GET | `/api/xhs/notes/<note_id>` | 查询单条平台灵感详情。 |

## 账号与个人中心（12 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| GET | `/api/auth/captcha` | 生成图片验证码：返回 captcha_id + 原始 SVG（前端自行转 data URI 显示） |
| POST | `/api/auth/login` | 用户登录：账号 + 密码 + 图片验证码 |
| POST | `/api/auth/logout` | 退出登录 |
| GET | `/api/auth/me` | 获取当前登录用户 |
| POST | `/api/auth/register` | 用户注册：用户名 + 账号 + 密码 + 图片验证码，注册成功自动登录 |
| GET | `/api/export/mine` | 导出当前账号自己的全部业务数据（题面要求的「数据安全导出」）。 |
| POST | `/api/user/booking` | 保存个人预订 |
| POST | `/api/user/clear` | 清空个人数据 |
| POST | `/api/user/item` | 删除个人中心的单条记录（目前只有行程走服务端存储）。 |
| POST | `/api/user/itinerary` | 保存个人行程 |
| POST | `/api/user/order` | 保存个人订单 |
| GET | `/api/user/profile` | 个人中心资料 |

## 数字名片（3 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/cards` | 保存一张文创数字名片，返回短 id 与访问路径 |
| GET | `/api/cards/<cid>` | 读取名片数据；id 只含 [a-z0-9]，校验不合法直接 404 |
| GET | `/api/network-info` | 返回本机局域网 IPv4 列表，供数字名片把 localhost 二维码换成局域网地址 |

## 智能对话与会话记忆（16 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/chat` | 对话接口 |
| POST | `/api/chat/stop` | 停止正在进行的流式生成：置位该路的取消标志，由服务端自己停下并收尾落库。 |
| DELETE | `/api/conversations/<conv_id>` | 清除对话历史（内存+SQLite+会话摘要+已确认事实） |
| POST | `/api/feedback` | 给某条 agent 答复点赞/点踩；rating 传空或 cancel 表示取消这一票。 |
| GET/DELETE | `/api/memory` | 长期记忆的透明可控入口：GET 查看当前用户记住了什么，DELETE 全部清除。 |
| DELETE | `/api/memory/<memory_id>` | 删除单条长期记忆（用户说「别记这个」时前端调用）。 |
| POST | `/api/memory/recall` | 调试用：看某一问句会召回哪些长期记忆及其打分因子。 |
| POST | `/api/sessions` | 创建新会话 |
| GET | `/api/sessions` | 列出用户的所有会话（含标题/条数/末条摘要，供历史对话列表使用） |
| GET | `/api/sessions/<session_id>` | 获取会话信息 |
| DELETE | `/api/sessions/<session_id>` | 删除整条会话（含其消息）。不可恢复，所以按 user_id 匹配才删； |
| GET | `/api/sessions/<session_id>/itineraries` | 列出会话的所有行程 |
| GET | `/api/sessions/<session_id>/messages` | 拉取会话历史消息（附带当前用户在这些答复上投过的票，回放时反馈状态不丢） |
| PUT | `/api/sessions/<session_id>/summary` | 更新会话历史摘要 |
| PUT | `/api/sessions/<session_id>/title` | 会话改名。只允许动自己名下的会话；属用户数据写操作，DB 故障要如实报错而不是假装成功 |
| POST | `/api/voice/recognize` | 语音识别接口：接收浏览器录制的音频（form-data: audio），返回识别文字 |

## 社区攻略（8 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| GET | `/api/community/posts` | 社区帖子列表：真实浏览/收藏数，附当前用户是否收藏。 |
| POST | `/api/community/posts` | 发布一条攻略。作者取登录用户名；游客显示“游客xxxx”。 |
| DELETE | `/api/community/posts/<post_id>` | 只允许作者删除自己的帖子。 |
| POST | `/api/community/posts/<post_id>/admin-delete` | 管理员下架帖子：软删并关闭该帖举报。 |
| POST | `/api/community/posts/<post_id>/favorite` | 收藏开关：返回最新收藏数与当前状态，前端不再自己加减计数。 |
| POST | `/api/community/posts/<post_id>/report` | 举报帖子：同一用户重复举报只保留一条，不公开举报人。 |
| POST | `/api/community/posts/<post_id>/view` | 浏览数 +1（打开详情时调用）。 |
| GET | `/api/community/reports` | 举报队列：仅本机或管理员 token。 |

## 客群画像与匹配（3 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| GET | `/api/crowds` | 列出所有客群 |
| GET | `/api/crowds/<crowd_id>` | 获取客群详情 |
| POST | `/api/match` | 客群匹配 |

## 知识库与导入（7 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/import` | 导入外部内容（链接或文本） |
| PUT | `/api/import/<source_id>` | 更新导入记录状态 |
| GET | `/api/knowledge/documents` | 知识库文档列表 |
| DELETE | `/api/knowledge/documents/<doc_id>` | 删除知识库文档 |
| POST | `/api/knowledge/import` | 上传文档并解析为知识图谱实体/关系；原文保留，可追溯。 |
| GET | `/api/travel/cities` | 查询本地全国城市基础库 |
| GET | `/api/travel/pois` | 查询本地全国文旅 POI 知识库 |

## 行程规划与分享（8 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/itineraries` | 创建行程方案 |
| GET | `/api/itineraries/<itinerary_id>` | 获取行程详情 |
| PUT | `/api/itineraries/<itinerary_id>` | 更新行程（前端拖拽回存） |
| POST | `/api/plan` | 场景智能型行程规划接口 — 画像驱动、多偏好平衡、消费转化、异常兜底 |
| POST | `/api/plan/stop` | 停止指定 plan_id 的深度规划；未命中返回 200（可能已自然结束）。 |
| POST | `/api/share/plan` | 把一份已生成的行程变成只读分享链接（默认 30 天）。 |
| GET | `/api/share/plan/<token>` | 查看只读分享行程 |
| DELETE | `/api/share/plan/<token>` | 取消行程分享 |

## 地图与定位（10 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/map/around` | 周边搜索 |
| POST | `/api/map/direction` | 路线规划 |
| POST | `/api/map/direction-proxy` | 路线规划代理 - 调用高德 Web Service API direction 接口 |
| POST | `/api/map/geocode` | 地理编码代理 — 使用 Web 服务 Key 调用高德地理编码 API |
| GET | `/api/map/ip-location` | IP定位 |
| GET | `/api/map/key` | 获取高德 JS API Key 与安全码（前端地图使用） |
| POST | `/api/map/poi-photos` | 获取 POI 详情（含照片）- 调用高德 POI 详情 API |
| POST | `/api/map/poi-search` | POI 搜索（含照片）- 调用高德 POI 搜索 API |
| POST | `/api/map/regeo` | 逆地理编码：坐标转地址 |
| GET | `/api/my-location` | 通过后端代理获取用户真实IP位置，避免前端CORS限制 |

## 商城与票务交易（6 条）

| 方法 | 路径 | 对应功能需求 |
|---|---|---|
| POST | `/api/shop/coupon/claim` | 购买成功后发放礼物 10% 优惠券 |
| GET | `/api/shop/coupons` | 查询我的优惠券（登录用户 / 默认游客） |
| GET | `/api/shop/products` | 景区特色礼物商品列表，支持关键词 / 分类过滤 |
| POST | `/api/shop/search_goods` | 方案A：调用本地大模型（Ollama）动态生成景区特色商品（虚拟演示数据） |
| POST | `/api/tickets/order` | 门票 / 酒店购买下单 — 需登录 |
| GET | `/api/tickets/products` | 门票/酒店商品列表 |
