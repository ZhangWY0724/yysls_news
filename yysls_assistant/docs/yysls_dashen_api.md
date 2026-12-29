# 《燕云十六声》网易大神全功能接口与 Web 扫码通道文档

> 更新日期：2026-12-29  
> 适用范围：`yysls_assistant` 网易大神 Web 扫码登录单一主通道（`appKey: h72`）。

---

## 一、单一网易大神主通道架构

本小助手现已全面切换为**网易大神 Web 扫码单一通道**（`/扫码绑定` 或 `/绑定`，仅私聊），纯手机 30 秒即可完成授权，无需电脑端抓包工具，涵盖：
- 角色全景名片、装备与战斗属性、13 流派毕业率、近 30 日造诣趋势、五榜排行（造诣/风华/探索/毕业/累充）
- 八大区域探索总览（总探索造诣 + 探索分 + 宝箱/蹊跷）、止戈五模式汇总与单模式战绩
- 百业花名册（含全员鹅力、周活跃度、双武学）与**百业周报**（上周完整 / 本周实时）
- 侠境/试剑 PVE 秘境战报与私聊累计充值查询

> 历史微信小程序接口文档（`docs/yysls_role_api.md`、`docs/yysls_zhige_api.md`）及相关源码（`app/yysls_api.py`、`token_tool/` 等）仍完整留存仓库中作为归档参考；心力/体力查询与定时提醒功能已精简下线。

---

## 二、网易大神 Web 端扫码登录与三层凭证协议

模拟网易大神 Web 端（`product=godlike_web`，`GL-ClientType=60`），不依赖手机 App 动态签名（`ts/uf/ab/ef`），且与手机网易大神 App 及游戏客户端会话独立、**不会互踢**。

### 1. 扫码登录时序
1. **申请二维码 `uuid`**（JSONP）：
   `GET https://q.reg.163.com/qrcode/getqrcodeid/?product=godlike_web&callback=_jp<ts>`  
   解析 `json.loads(content)["l"]["i"]` 得到 `uuid`。
2. **拉取官方二维码 PNG**：
   `GET https://q.reg.163.com/qrcode/getGeneralUrlQrcode?uuid=<uuid>&size=200&url=https://ds.163.com&url2=https://ds.163.com&product=godlike_web`
3. **两阶段轮询（间隔 2s）**：
   - 等待扫码：`GET https://q.reg.163.com/qrcode/qrcodeauthstatus?product=godlike_web&uuid=<uuid>&callback=...`（`408`=未扫，`409`/`200`=已扫）
   - 等待手机确认：`GET https://q.reg.163.com/qrcode/qrcodeauth?product=godlike_web&uuid=<uuid>&newQrCode=1&callback=...`（`409`=待确认，`200`=已确认）
4. **兑换 `.163.com` 登录 Cookie**：
   `GET https://q.reg.163.com/qrcode/qrcodeSetCookie?product=godlike_web&uuid=<uuid>&url=https://ds.163.com&url2=https://ds.163.com&callback=...`  
   下发 `NTES_YD_SESS`、`S_INFO`、`P_INFO`。
5. **兑换大神 Web 会话并定位角色**：
   - `GET https://inf.ds.163.com/v1/web/init/server/time` → 下发 `GL-XSRF-TOKEN`
   - `POST https://inf.ds.163.com/v1/web/base/login`（Body `{}`）→ 下发 `GOD_UUID`（30 天）+ `JSESSIONID`
   - `POST https://inf.ds.163.com/v1/web/role-list-query/getBindList`（Body `{}`）→ 过滤 `appKey == "h72"` 提取 `uid`、`roleId`、`server`、`nick`、`icon`

### 2. Web 端唯一请求签名规则（`inf.ds.163.com`）
- `GL-ClientType`: `"60"`
- `GL-DeviceId`: 随机 32 位十六进制字符串
- `GL-X-XSRF-TOKEN`: Cookie 中的 `GL-XSRF-TOKEN`
- `GL-Uid`: Cookie 中的 `GOD_UUID`
- `GL-CheckSum`: `SHA1(compact_json_body + xsrf_token)`（40 位小写十六进制，`separators=(",", ":")`）

### 3. 三层凭证无感自动续期
1. **第 3 层 `reportToken`（`datamsapi.ds.163.com`）**：24h 有效，本地缓存 20h，过期或报错时自动重调 `getReportToken`。
2. **第 2 层大神 Web 会话（`GOD_UUID` / `JSESSIONID`）**：失效时自动用第 1 层 `.163.com` Cookie 重调 `/v1/web/base/login` 无感续期并回写数据库。
3. **第 1 层 URS 通行证（`NTES_YD_SESS` / `S_INFO`）**：真正失效时提示用户私聊 `/扫码绑定`。

---

## 三、PVE 战报业务接口明细

### 1. 换取周报/战报令牌
- **地址**：`POST https://inf.ds.163.com/v1/web/game/report/getReportToken`（需 `GL-CheckSum`）
- **Body**：`{"appKey":"h72","roleId":"<roleId>","server":"<server>","source":1,"type":"weekly"}`
- **返回**：`result.token`（`reportToken`）与 `result.day`（作为 `dts` 参数）

### 2. 侠境 / 试剑通关列表
- **地址**：`POST https://datamsapi.ds.163.com/v1/h72roletool/queryPveBattleList`（免 Cookie、免签名）
- **Body**：`{"token":"<reportToken>","server":"<server>","roleId":"<roleId>","uid":"<uid>","dts":"<dts>"}`
- **核心返回字段（`data`）**：
  - `xiajingPassCount`：侠境通关数
  - `clubXiajingPassCount`：百业侠境通关数
  - `weekReward`：本周奖励状态（`{"普通侠境": 0, "百业侠境": 0, "试剑": 0}`）
  - `records[]`：最近 20 场通关记录，每条包含：
    - `fbBattleId`（整场战报 ID，侠境双 Boss 共用同一 ID）
    - `fbName`（副本名，如 `斜月共潮生`、`沉棺泊梦`、`幽牙蛇影`）
    - `wanfa`（玩法分类：`普通侠境`、`百业侠境`、`试剑`）
    - `logtime`（通关时间字符串 `YYYY-MM-DD HH:MM:SS`）
    - `costTime`（整场总耗时秒数）

### 3. 单场战报全队与技能明细
- **地址**：`POST https://datamsapi.ds.163.com/v1/h72roletool/queryPveBattleDetail`（免 Cookie、免签名）
- **Body**：在通用 Body 基础上追加 `"battleId": "<fbBattleId>"`
- **核心返回字段（`data.bossGroups[]`）**：
  - 每个 Boss 一项（双 Boss 侠境/试剑含 2 项，同队连刷可能含多项）：
    - `fbBossName`（首领名）、`fbName`、`bossNo`、`costTime`（本 Boss 耗时秒）、`fbResult`
    - `members[]`（5 人或 10 人全队明细）：
      - 基础：`roleId`、`roleName`、`avatarId`、`wuxueIds`、`goose`、`xiuwei`
      - 统计：`dps`（秒伤）、`damage`（总伤）、`heal`（总治疗）、`injure`（总承伤）
      - 伤害构成 `damageTypeStats`：`CRI_DMG`（会心）、`BASH_DMG`（会意）、`ORD_DMG`（普通）、`ABR_DMG`（擦伤）；差值归入特殊/其他伤害
      - 治疗构成 `healTypeStats`：`CRI_HEAL`（会心治疗）、`ORD_DMG`（普通治疗）
      - 技能明细 `skillStats.damage[]` / `skillStats.heal[]`：每项含 `name`、`count`、`total`、`avg`、`min`、`max`、`percent`
      - 注：实测服务端返回的 `deadCnt` 恒定为 `0`，渲染层不展示阵亡列以避免误导。

### 4. 公开静态字典（免鉴权 GET）
- 流派组合字典：`https://s.166.net/config/ds_h72/liupai_data.json`（键如 `"20901-20703"` → `"破竹鸢"`）
- 武学字典：`https://s.166.net/config/ds_h72/kongfu_data.json`

---

## 四、累计充值金额查询（Web `gmSdkToken` + SOP 异步链路）

复用现有网易大神 Web 扫码登录态，无需额外抓包或 App 动态签名。

1. **换取 `gmSdkToken`**（需 `GL-CheckSum` 与 Web Cookie）
   - `POST https://inf.ds.163.com/v1/web/role/getGmsdkToken`
   - Body：`{"roleId":"<roleId>","server":"<server>","appKey":"h72"}`
   - 返回：`result.gmSdkToken`（JWT，官方有效期 2 小时，本地内存缓存 90 分钟）
2. **兑换 SOP 会话**（免 Cookie、免签名）
   - `GET https://game.16163.com/api/opd/sop/sopH5Tool/tokenIndex?application=god-gmsdk&profile=server&from=xiaoyi&sopId=682c299b7c8cf6078651b730&token=<gmSdkToken>`（禁自动重定向）
   - 从 `302` 响应头 `Location` 中提取 `sopSession`
3. **初始化上下文**
   - `POST https://turing.gameyw.netease.com/sop-api/api/out/context/initBySession`
   - Body：`{"sopSession":"<sopSession>"}` → 返回 `item.contextId` 与新 `item.sopSession`
4. **触发异步查询**
   - `POST https://turing.gameyw.netease.com/sop-api/api/out/context/process`
   - Body：`{"contextId":"<contextId>","sopSession":"<sopSession>","async":true,"inputPayload":null}`
5. **轮询结果**
   - `POST https://turing.gameyw.netease.com/sop-api/api/out/context/getAsyncProcessResultV2`
   - Body：`{"contextId":"<contextId>","sopSession":"<sopSession>"}`
   - 当 `item.status == "finish"` 时，从 `item.handlerResponseList[0].result.message` 去除 HTML 标签并提取金额（如 `367元`）。

> 隐私约束：`/充值`、`/累计充值` 仅限私聊触发，禁止群内查询或 `@他人` 查询，结果按 `ds_recharge` 缓存键遵循全局缓存 TTL（默认 30 分钟，支持附带 `刷新` 参数强制刷新）。


---

## 五、全量角色、探索、止戈、百业与周报接口（`datamsapi.ds.163.com/v1/h72roletool/`）

以下 5 个接口均直接复用上文 `getReportToken`（`type: "weekly"` 即可通用），免 Cookie、免 App 动态签名，通用入参：`{"token", "server", "roleId", "uid", "dts"}`。

### 1. 角色全量档案与装备词条：`POST /v1/h72roletool/proxyGameRole`
- **成功判断**：`success == true` 且 `data` 为对象（无 `code` 字段）。
- **核心返回字段（`data`）**：
  - 基础：`base.nickname`、`base.number_id`、`base.level`、`base.school`、`base.create_time`、`base.online_time`、`base.max_xiuwei_kungfu`、`real_attr.XIUWEI_KUNGFU`、`fashion.score`、`achievement.quantity`（成就数）、`club.club_name`、`club.club_id`、`head.role_icon`、`name_card.bg`
  - 五维：`real_attr.CON`（体）、`real_attr.AGI`（御）、`real_attr.CRI`（敏）、`real_attr.BAS`（势）、`real_attr.STR`（劲）
  - 备战：`combat_plan.kongfu.kongfu_main/sub`、`combat_plan.xinfa.passive_slots`、`combat_plan.xinfa_info`、`combat_plan.battle_qs`、`combat_plan.battle_qs_level`、`world_equips.slot2lv`
  - 装备与词条：`combat_plan.wear_equips[slot]`，内含 `No`、`ex.suffix`（套装）、`ex.tone_determin`（定音 ID）、`ex.base_affixes`（5 元组 `[词条ID, 数值, 满值%, 品质, 是否推荐]`，与小程序完全一致）
  - 探索分：`common_score_data.scores["58".."67"]`（八大区域探索分）

### 2. 战斗面板、探索采集与近 30 日造诣：`POST /v1/h72roletool/roleInfo`
- **成功判断**：`code == 0`。
- **核心返回字段（`data`）**：
  - 战斗面板：`hpMax`、`MIN_W_ATK`、`MAX_W_ATK`、`W_DEF`、`ACR_PROB` / `REAL_ACR_PROB`、`CRI_PROB` / `REAL_CRI_PROB` / `DIRECT_CRI_PROB`、`BASH_PROB` / `REAL_BASH_PROB` / `DIRECT_BASH_PROB`、`MIN/MAX_PRO_ATK_A~E`、`MIN/MAX_ACTIVE_PRO_ATK`
  - 探索统计：`xiuweiExplore`（总探索造诣）、`chestByRegion[]`（大区宝箱数）、`qiQiaoByRegion[]`（大区蹊跷数）
  - 造诣成长：`kungFuDayCountRecent30List[]`（近 30 天走势）、`breakLog[]`（突破鹅数里程碑）

### 3. 120 阶面板增伤与穿透推算规范（`app/dashen_adapter.py`）
- 网易大神接口不含小程序的 `damageIncreaseVo`，通过 8 件主战装备（槽位 `1,2,3,4,5,8,10,11`）调律/定音词条精准推算，已与官方小程序面板实测零误差校准：
  - **120 阶折算系数**：`DECAY_K_120 = 0.6577`
  - **外功穿透**：`4 件攻装外穿定音原始和 × 0.6577 + 心法固定外穿`（如 `征人归`、`凝神章` 各 `+5.1`）
  - **属攻穿透**：按流派取 120 阶满天赋基础值（裂石·威 `42.0`，裂石·钧 / 鸣金·虹 `36.0`，其余流派 `30.0`）
  - **全武学 / 首领 / 武器 / 奇术增伤**：对应调律词条原始和 × `0.6577`

### 4. 止戈 5 模式赛季战绩：`POST /v1/h72roletool/queryPvp`
- **返回**：`data` 为 5 元素数组，`type` 映射：`1=论剑`、`2=演武`、`3=争锋`、`5=天下争鸣`、`6=群策`。
- **单模式字段**：`startTime`、`endTime`、`highestLevel`、`matchNum`、`totalWinRate`、`recentWinRate`、`recentList[]`（近 10 场明细）、`dayCountList[]`（每日最高分曲线）。

### 5. 百业花名册与百业周报（`Origin: https://act8.ds.163.com`）
- **百业花名册**：`POST /v1/h72roletool/clubInfo`
  - 返回：`clubId`、`clubName`、`clubNumber`、`clubLevel`、`clubType`、`clubIcon`、`clubNotice.msg`、`memberNum`、`apprenticeNum`、`liveness`、`dailyFund`、`totalFund`、`currentRole`、`roster[]`（含每位成员的 `roleId`、`roleName`、`avatarId`、`post` 中文职位、`gooseNum`、`liveness`、`kongfuMain`、`kongfuSub`）。
- **百业周报**：`POST /v1/h72roletool/clubWeekReport`
  - 额外入参：`clubId`、`weekOffset`（`1`=上周完整版，`0`=本周实时版）。
  - 返回：`weekStartDt`、`weekEndDt`、`totalLiveness`、`totalInstanceCount` / `LastWeek`、`pveParticipants` / `LastWeek`、`activityRank[]`、`topBlackWorkers[]`、`pojunRank[]`、`bossRankList[]`（双 Boss 的 `damageRank` / `healRank` / `injureRank` 及 `currentUser`）。
