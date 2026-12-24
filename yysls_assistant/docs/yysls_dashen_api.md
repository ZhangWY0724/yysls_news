# 《燕云十六声》网易大神 PVE 战报接口与双源分工文档

> 整理日期：2026-12-14  
> 适用范围：`yysls_assistant` 网易大神 Web 扫码登录通道（`appKey: h72`）。

---

## 一、双数据源严格分工原则

本小助手采用**双通道严格隔离**架构，同一 QQ 可独立绑定或同时绑定两套通道，互不混用、互不兜底：

| 通道 | 绑定指令与数据表 | 职责范围 |
| :--- | :--- | :--- |
| **微信小程序通道** | `/绑定 <token>` → `bindings` 表（`app/yysls_api.py`） | `/面板` `/装备` `/属性` `/毕业率` `/体力` `/心力` `/鹅` `/探索` `/止戈`（含 5 模式）`/top` `/刷新` 及定时巡检提醒 |
| **网易大神通道** | `/扫码绑定`（仅私聊）→ `dashen_bindings` 表（`app/dashen_api.py`） | **PVE 秘境战报与累计充值查询**：`/pve` `/侠境` `/试剑`（不带编号默认出记录列表，带编号出单场双 Boss 整场合图、本人输出/治疗剖析、伤害构成、技能明细 Top 8 与全队 5/10 人榜）；`/充值` `/累计充值`（强制仅限私聊、不支持 `@他人`） |

> 若仅扫码绑定了网易大神而未绑定小程序 Token，查询 `/面板` `/装备` `/体力` 等小程序功能仍会提示先绑定小程序，不使用大神数据拼凑不完整面板。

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
