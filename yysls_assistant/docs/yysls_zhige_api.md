# 燕云十六声微信小程序「止戈」接口文档

> 抓包来源：微信 PC 版小程序 `wx3f78b6f96e5992f4`（Reqable 实时抓包，2026-12-07）  
> Base URL：`https://s3.game.163.com/7540694694f2dddc`  
> 鉴权方式：所有接口均通过 Query 参数传递 `access_token=<JWT>`  
> 通用响应壳：`{"status": true, "success": true, "code": 200, "msg": "成功", "data": ...}`

---

## 1. 获取赛季列表（核心前置）
- **接口**：`GET /game/zhige/seasons`
- **Query 参数**：
  - `access_token`：必填
- **响应示例**：
```json
{
  "status": true,
  "success": true,
  "code": 200,
  "msg": "成功",
  "data": [
    {
      "seasonId": 16,
      "name": "南吕相和·下赛季",
      "startTs": 1793912400000,
      "endTs": 1798232399999,
      "isCurrent": true
    }
  ]
}
```
- **字段说明**：
  - `seasonId`：赛季 ID，供总览、趋势、战绩接口传参
  - `name`：赛季名称
  - `startTs` / `endTs`：赛季起止时间戳（毫秒）
  - `isCurrent`：是否为当前赛季

---

## 2. 止戈赛季总览
- **接口**：`GET /game/zhige/overview`
- **Query 参数**：
  - `access_token`：必填
  - `seasonId`：赛季 ID（如 `16`）
  - `gameMode`：玩法模式 ID（已全部抓包确认）：
    - `1001` = 论剑（论剑·排位）
    - `1002` = 争锋
    - `1005` = 群策
    - `1003` = 演武
    - `1004` = 天下争鸣
- **响应示例（当前赛季无对局样本）**：
```json
{
  "status": true,
  "success": true,
  "code": 200,
  "msg": "成功",
  "data": {
    "maxGrade": 0,
    "maxSmallGrade": 0,
    "maxScore": 0,
    "maxWuwoScore": 0,
    "currentGrade": 0,
    "currentSmallGrade": 0,
    "currentScore": 0,
    "currentWuwoScore": 0,
    "gameCount": 0,
    "winRate": 0.0,
    "latest10WinRate": 0.0,
    "mvpCount": 0,
    "rank": null,
    "ownWuxueTop1": null,
    "opponentWuxueTop3": [],
    "hasData": false
  }
}
```
- **字段说明**：
  - `maxGrade` / `maxSmallGrade` / `maxScore` / `maxWuwoScore`：赛季最高大段位、小段位、积分、无我分
  - `currentGrade` / `currentSmallGrade` / `currentScore` / `currentWuwoScore`：当前大段位、小段位、积分、无我分
  - `gameCount`：赛季总对局数
  - `winRate`：总胜率
  - `latest10WinRate`：近 10 场胜率
  - `mvpCount`：MVP 次数
  - `rank`：排名（无上榜时为 `null`）
  - `ownWuxueTop1`：自己最常用武学 TOP1（待非空样本确认结构）
  - `opponentWuxueTop3`：对手最常见武学 TOP3（待非空样本确认结构）
  - `hasData`：是否有对局数据

---

## 3. 近期趋势（折线图）
- **接口**：`GET /game/zhige/trend`
- **Query 参数**：
  - `access_token`：必填
  - `seasonId`：赛季 ID（如 `16`）
  - `gameMode`：玩法模式 ID（如 `1001`）
  - `dimension`：统计维度（已全部抓包确认）：
    - `10` = 近10场
    - `30` = 近30场
    - `7d` = 近7天
    - `season` = 赛季
- **响应示例（空样本）**：
```json
{
  "status": true,
  "success": true,
  "code": 200,
  "msg": "成功",
  "data": {
    "points": []
  }
}
```

---

## 4. 战绩明细列表（分页）
- **接口**：`GET /game/zhige/records`
- **Query 参数**：
  - `access_token`：必填
  - `seasonId`：赛季 ID（如 `16`）
  - `gameMode`：玩法模式 ID（如 `1001`）
  - `pageNum`：页码，从 `1` 开始
  - `pageSize`：每页条数，默认 `10`
- **响应示例（空样本）**：
```json
{
  "status": true,
  "success": true,
  "code": 200,
  "msg": "成功",
  "data": {
    "seasonId": 16,
    "gameMode": 1001,
    "total": 0,
    "pageNum": 1,
    "pageSize": 10,
    "expandable": true,
    "records": []
  }
}
```

---

## 5. 高光时刻
- **接口**：`GET /game/zhige/highlight`
- **Query 参数**：
  - `access_token`：必填
- **响应示例（空样本）**：
```json
{
  "status": true,
  "success": true,
  "code": 200,
  "msg": "成功",
  "data": []
}
```

---

## 6. 辅助状态接口
- **止戈红点**：`GET /game/zhige/red-dot?access_token=...`
  - 响应：`{"data": {"visible": false}}`
- **刷新弹窗提示**：`GET /game/zhige/popup?access_token=...`
  - 响应：`{"data": {"showRefreshPopup": false}}`

---

## 7. 官方通用段位对照表（论剑/争锋/群策/演武/天下争鸣共用）
> 9 个大段各分 3 小段（`smallGrade`: `1`=一段、`2`=二段、`3`=三段），3000 分以上为「无我」（无小段）。

| `grade` | 段位名称 | 一段 (`1`) | 二段 (`2`) | 三段 (`3`) |
| :---: | :---: | :---: | :---: | :---: |
| `1` | 出鞘 | 0 ~ 50 | 50 ~ 120 | 120 ~ 200 |
| `2` | 仗剑 | 200 ~ 300 | 300 ~ 400 | 400 ~ 500 |
| `3` | 游刃 | 500 ~ 600 | 600 ~ 700 | 700 ~ 800 |
| `4` | 开山 | 800 ~ 900 | 900 ~ 1000 | 1000 ~ 1100 |
| `5` | 断水 | 1100 ~ 1200 | 1200 ~ 1300 | 1300 ~ 1400 |
| `6` | 斩风 | 1400 ~ 1500 | 1500 ~ 1600 | 1600 ~ 1700 |
| `7` | 流云 | 1700 ~ 1800 | 1800 ~ 1920 | 1920 ~ 2040 |
| `8` | 藏锋 | 2040 ~ 2160 | 2160 ~ 2280 | 2280 ~ 2400 |
| `9` | 飞花 | 2400 ~ 2550 | 2550 ~ 2700 | 2700 ~ 3000 |
| `10` | 无我 | 3000 以上（无我积分制） | — | — |

---

## 8. 关联变更备注
- `GET /game/regional/data` 响应体新增字段：`data.zhige`（无数据时为 `null`）。

## 待补充项（待有对局记录的测试账号抓包后补齐）
1. `gameMode` 全部模式枚举（如论剑排位 `1001`、觉障林等其他模式）。
2. `dimension` 全部趋势维度枚举（如 `10` 之外的近 20 场 / 全赛季等）。
3. `overview` 中 `ownWuxueTop1`、`opponentWuxueTop3`、段位数字 (`Grade` / `SmallGrade`) 到段位名称的映射。
4. `trend.points[]`、`records.records[]`、`highlight[]` 的完整非空字段结构，以及单场战绩展开详情接口（如有）。
