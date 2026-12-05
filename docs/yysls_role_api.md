# 《燕云十六声》微信小程序数据工具接口与静态配置开发文档

> 整理日期：2026-12-03  
> 适用范围：燕云十六声官方微信小程序（AppID：`wx3f78b6f96e5992f4`，项目代号：`h72`）角色数据工具模块。  
> 本文档已对个人敏感信息（`access_token`、账号邮箱等）脱敏，仅用于本地开发参考。

---

## 一、认证方式与通用请求头

- **业务接口 Host**：`https://s3.game.163.com`
- **接口路径前缀**：`/7540694694f2dddc/`
- **鉴权方式**：通过 URL Query 参数 `access_token=<JWT>` 传递（可用 `token_tool/dist/YYSLSTokenHelper.exe` 在本机获取）。
- **Token 结构**：标准 JWT（HS256），有效期约 60 天，Payload（Base64URL 解码）示例：
  ```json
  {
    "sub": "{\"authId\": 8308042, \"loginType\": \"WEIXIN_MINIPROGRAM\", \"projectCode\": \"h72\", \"uuid\": \"...\"}",
    "iat": 1796277739,
    "exp": 1801461739,
    "iss": "netease"
  }
  ```
- **建议通用请求头**：
  ```http
  Host: s3.game.163.com
  Content-Type: application/json
  Accept: */*
  Referer: https://servicewechat.com/wx3f78b6f96e5992f4/445/page-frame.html
  User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781 MiniProgramEnv/Windows WindowsWechat/WMPF
  ```
- **通用响应外层格式**：
  ```json
  {
    "status": true,
    "success": true,
    "code": 200,
    "msg": "成功",
    "data": {}
  }
  ```

---

## 二、业务接口明细

### 1. 角色面板与备战核心接口（最核心）

- **地址**：`GET https://s3.game.163.com/7540694694f2dddc/game/regional/data?access_token=<JWT>&isInterior=true`
- **作用**：一次性返回角色名片、等级、在线时长、最高/当前造诣、风华值、各区域探索分、当前备战（主副武学、4 心法、8 奇术、11 件装备及完整调律/定音词条）、强化等级、体力/心力/不肝、五维属性、完整战斗面板及各类增伤。

#### 核心字段说明（`data`）

| 分类 | 字段名 | 类型 | 示例值 | 含义与换算公式 |
| --- | --- | --- | --- | --- |
| **名片基础** | `roleId` | string | `"0070866266"` | 角色 ID |
| | `roleName` | string | `"雪赋流云"` | 角色昵称 |
| | `level` | int | `100` | 角色等级 |
| | `roleAvatar` | string | `"71042"` | 头像 ID → 查 `head_s.json` |
| | `bg` | int | `4` | 名片背景 ID → 查 `name_card_bg.txt` |
| | `customizeBg` | string\|null | `null` | 自定义背景 URL（如有） |
| | `school` | int | `2` | 门派 ID → 查 `base_school.txt`（`2=梨园`） |
| | `clubName` | string | `"青山同雪"` | 所属百业名称 |
| | `clubId` | string | `"..."` | 所属百业 ID |
| | `bodyType` | int | `1` | 角色体型 |
| | `createTime` | int | `1735306346` | 创角时间戳（秒） |
| | `loginTime` | int | `1796216096` | 最近登录时间戳（秒） |
| | `onlineTime` | int | `2142689` | 累计游戏时长（秒），展示公式：`round(onlineTime / 3600, 1)` → `595.2h` |
| | `roleBaseInfoVo.crDay` | int | `707` | 已游历天数（`已游历707天`） |
| | `roleBaseInfoVo.createRoleDate` | string | `"2024-12-27"` | 创角日期字符串 |
| | `fashionScore` | int | `23433` | 风华值 → 按 `fashion_level.txt` 匹配风华称号（如 `≥20000` 为 `云霓`） |
| | `maxXiuWeiKungFu` | int | `57495` | 最高武林造诣，展示公式：`f"{val / 10000:.3f}鹅"` → `5.750鹅` |
| | `xiuWeiKungFu` | int | `57495` | 当前备战武林造诣，同上换算为鹅值 |
| **区域探索分** | `scores58` ~ `scores67` | int | 见下表 | 各大区探索度总分（见下表） |
| **双武学** | `kongfuMain` | int | `20901` | 主武学 ID → 查 `kongfu.txt`（`天志垂象`） |
| | `kongMainLevel` | int | `100` | 主武学等级 |
| | `kongfuSub` | int | `20703` | 副武学 ID → 查 `kongfu.txt`（`千机索天`） |
| | `kongSubLevel` | int | `100` | 副武学等级 |
| **心法** | `passiveSlots` | int[] | `[601, 81, 602, 603]` | 4 个装备的心法 ID（按槽位顺序）→ 查 `xinfa.txt` |
| | `xinfaInfo` | dict | `{"601": {"rank": 6}}` | 各心法重数 `rank`（0~6 重） |
| **奇术** | `battleQs` | dict | `{"1": 38, ..., "8": 103}` | 8 个备战奇术槽位（1~4 左组、5~8 右组）→ 查 `qishu.txt` |
| | `battleQsLevel` | dict | `{"38": 6, ..., "103": 4}` | 各奇术 ID 对应重数 |
| **装备与强化** | `wearEquips` | dict | `{"1": 1102080, ...}` | 11 个部位槽位装备 ID → 查 `equip.txt` / `equip_name.txt` |
| | `wearEquipsDetailed` | dict | 见下方详述 | 11 个装备槽位的详细基础属性、调律词条、定音与套装 |
| | `slot2lv` | list | `[[1, 105], [10, 105], ...]` | 各装备槽位的武库/叠音强化等级 |

#### 区域探索分字段对照（已知部分）

| 字段 | 示例值 | 对应区域 |
| --- | --- | --- |
| `scores67` | `8440` | 未央城 |
| `scores62` | `19949` | 江南 |
| `scores66` | `5242` | 青州 |
| `scores64` | `9375` | 开封皇宫 |
| `scores58` / `59` / `60` / `61` | `14580` / `20751` / `15538` / `19254` | 其余 4 个大区（清河、开封、河西、不见山等） |

#### 装备槽位号对照（`wearEquips` / `wearEquipsDetailed`）

| 槽位 Key | 部位说明 | 示例装备 ID & 名称 |
| --- | --- | --- |
| `1` | 主武器 | `1102080` 沧海动岳 |
| `2` | 副武器 | `1102078` 沧海鸣镖 |
| `3` | 冠 / 头饰 | `1102061` 寒江雪冠 |
| `4` | 甲 / 胸甲 | `1102062` 寒江雪甲 |
| `5` | 胫甲 / 下装 | `1102064` 寒江雪缚袴 |
| `8` | 腕甲 / 护腕 | `1102063` 寒江雪披膊 |
| `9` | 玦 / 配饰 | `1102067` 观澜牙玦 |
| `10` | 环 / 戒指 | `1102065` 沧海云珑 |
| `11` | 佩 / 玉佩 | `1102066` 沧海辟邪 |
| `21` | 弓箭 / 远程 | `1102068` 观澜连环·穿杨 |
| `105` | 特殊槽位 | `2402001` |

#### 单件装备详情结构（`wearEquipsDetailed[slot]`）

```json
{
  "no": "1102080",
  "exVo": {
    "toneExp": 780,
    "toneDeterMin": 320701,
    "retoned": 5,
    "legacyOriginNo": 1102080,
    "durability": 27,
    "suffix": 56,
    "baseAttrs": {
      "MIN_W_ATK": 114,
      "MAX_W_ATK": 265
    },
    "baseAffixes": [
      { "equipmentDetails": [11613001, 131.224, 0.94, 3, true] },
      { "equipmentDetails": [320701, 19.2, 0.9896, 3, true] }
    ]
  }
}
```

- `suffix`：套装 ID → 查 `equip_suit.txt`（如 `56 = 撼天`）
- `toneDeterMin`：定音词条 ID → 查 `equip_dingyin.txt`（如 `320701 = 外功穿透`）
- `baseAttrs`：装备基础属性，Key 查 `equip_prop.txt`
- `baseAffixes[i].equipmentDetails` 5 元组说明：
  - `[0]`：词条 ID（先查 `equip_tiaolv.txt`，查不到则查 `equip_dingyin.txt`）
  - `[1]`：词条实际数值（使用对应字典中的 `value_show_form` 如 `{0:.1f}` / `{0:.1%}` 格式化）
  - `[2]`：满值百分比（`0.94` = 94% 满值）
  - `[3]`：词条品质等级（如 `3` = 金色品质）
  - `[4]`：是否激活生效（`true` / `false`）

#### 体力 / 心力 / 战斗面板子对象（同属 `[128]`）

- **`merge1Vo`（日常资源）**：
  - `tiliVal` / `tiliMaxVal`：当前体力 / 体力上限（如 `908 / 2500`）
  - `xinliVal` / `xinliMaxVal`：当前心力 / 心力上限（如 `170 / 600`）
  - `buganVal` / `buganLastTime`：不肝（么玉）数值及更新时间
- **`fiveDimVo`（五维）**：
  - `con`（体）、`str`（力）、`agi`（敏）、`bas`（势）、`cri`（劲/会心相关）
- **`xiuWeiAttrV2Vo`（完整战斗属性）**：
  - `hpMax`（最大气血）、`minWAtk` / `maxWAtK`（最小/最大外功攻击）、`wdef`（外功防御）
  - `acr`（精准率）、`cri`（会心率）、`bash`（会意率）、`directCriProb`（直接会心率）、`directBashProb`（直接会意率）
  - `minProAtkA~E` / `maxProAtkA~E`（各流派属性攻击，如鸣金/裂石/牵丝/破竹等）、`minActiveProAtk` / `maxActiveProAtk`（生效属性攻）
- **`damageIncreaseVo`（增伤与穿透）**：
  - `wAtkPen`（外功穿透）、`proPenShow`（属性穿透）
  - `allDamageScale`（全伤害增伤）、`bossTargetDmgUp`（首领增伤）、`playerTargetDmgUp`（玩家增伤）
  - 各武器增伤：`jianDamageScale`（剑）、`qiangDamageScale`（枪）、`sanEffectiveEffectUp`（伞）、`shanEffectiveEffectUp`（扇）、`modaoDamageScale`（陌刀）、`shuangdaoDamageScale`（双刀）、`lianrenDamageScale`（链刃）、`hengdaoDamageScale`（横刀）、`shoujiaDamageScale`（手甲）、`wulingguDamageScale`（无名/鼓）

---

### 2. 区域探索度明细接口

- **地址**：`GET https://s3.game.163.com/7540694694f2dddc/game/regional/explorationV2?access_token=<JWT>`
- **作用**：返回 8 个一级大区的各项探索完成率及 62 个三级子区域的采集计数。
- **关键字段**：
  - `data.firstRegionCollect`：键为一级大区 ID（`"1", "2", "5", "8", "10", "12", "13", "14"`），内部按分类键（`"1", "2", "3", "5", "6", "7", "8"`）给出 `{"total": "总数", "cur": "当前数", "per": "完成率 0~1"}`。
  - `data.exploreThirdRegionCollect`：键为子区域序号，值为 `{收集物类型ID: 已采集数量}`。

---

### 3. 造诣（鹅值）历史与里程碑接口

- **地址**：`GET https://s3.game.163.com/7540694694f2dddc/game/regional/data/goose?access_token=<JWT>&timeDate=1&isMine=false`
- **关键字段**：
  - `data.dataToolVoList`：近 8 天造诣变化列表 `[{"date": "20261126", "goose": 56833}, ...]`
  - `data.arrivalDateV2`：各档位鹅值首次达成日期 `{"0.2": "20241227", "5.0": "20260914", "5.5": "20261016", ...}`

---

### 4. 用户基础信息与验活接口

- **地址**：`GET https://s3.game.163.com/7540694694f2dddc/user/info?access_token=<JWT>`
- **作用**：校验 `access_token` 是否有效，获取绑定角色基本信息（`roleInfoVo.roleId`、`roleName`、`roleAvatar`、`serverId`、`pid`）、连续签到天数 `topSign`、积分 `topIntegral`。

---

### 5. 其他辅助接口（可选）

- `GET /7540694694f2dddc/dataShare/likeList?access_token=<JWT>`：名片访客与点赞统计
- `GET /7540694694f2dddc/dataShare/applyList?access_token=<JWT>&type=0`：数据共享申请列表
- `POST /7540694694f2dddc/post/postList?access_token=<JWT>`：小程序社区帖子列表
- `GET /7540694694f2dddc/integral/cumulative/fig?access_token=<JWT>` & `/integral/calendar/fig`：签到与积分日历

---

## 三、官网静态配置字典表（共 14 张）

所有 ID 到中文名、高清图标 URL、格式化模板的映射均公开托管在官网 CDN，支持直接 HTTP GET 拉取，无需 `access_token`：

- **统一前缀**：`https://www.yysls.cn/res/config/data/`

| 文件名 | 格式 | 条目数 | 核心字段示例 | 用途 |
| --- | --- | --- | --- | --- |
| `head_s.json` | `{"data": "..."}` | 729 | `id`, `pic_url` | 角色头像 ID → 头像 URL |
| `name_card_bg.txt` | 混淆文本 | 69 | `id`, `name`, `pic_url` | 名片背景 ID → 背景名与图片 URL |
| `base_school.txt` | 混淆文本 | 12 | `id`, `name`, `menpai_pic_url`, `menpai_name_pic_url` | 门派 ID → 门派名与图标 |
| `fashion_level.txt` | 混淆文本(List) | 13 | `id`, `score`, `name`, `icon_url` | 风华值档位 → 风华称号（如 `20000→云霓`）与图标 |
| `kongfu.txt` | 混淆文本 | 35 | `id`, `name`, `pic_url`, `liupai_pic_url`, `liupai_name`, `weapon_type` | 武学 ID → 武学名、流派名、武器类型与图标 |
| `xinfa.txt` | 混淆文本 | 65 | `id`, `name`, `icon_url`, `bg_icon_url`, `liupai_pic_url`, `type_name` | 心法 ID → 心法名、流派（如 `破竹鸢`/`通用`）与图标 |
| `qishu.txt` | 混淆文本 | 62 | `id`, `name`, `pic_url`, `type_name` | 奇术 ID → 奇术名、类型与图标 |
| `equip.txt` | 混淆文本 | 1650 | `id`, `name`, `icon_url`, `long_icon_url`, `star` | 装备 ID → 装备名、星级与方/长图标 |
| `equip_name.txt` | 混淆文本 | 1551 | `id`, `name`, `equip_level`, `skip` | 装备名称与装备等级 |
| `equip_suit.txt` | 混淆文本 | 89 | `id`, `name`, `short`, `type_name` | 套装 ID → 套装名与简称 |
| `equip_prop.txt` | 混淆文本 | 203 | `id`, `prop_name_cn`, `prop_name_en`, `show_class_attrs_form` | 属性英文键 → 中文名与数值格式 |
| `equip_tiaolv.txt` | 混淆文本 | 2978 | `id`, `affix_des`, `value_show_form`, `show_plus` | 调律词条 ID → 词条描述与数值格式 |
| `equip_dingyin.txt` | 混淆文本 | 2883 | `id`, `affix_des`, `value_show_form` | 定音词条 ID → 定音描述与数值格式 |
| `area_level.txt` | 混淆文本(List) | 166 | `first_region`, `second_region`, `third_region`, `jh_percent_limit` | 区域一/二/三级归属关系 |

### 通用解码算法（Python）

编码原理：`JSON 字符串` → `Base64` → 每 99 字符后插入 1 位随机数字（并在整体末尾补 1 位）→ 整体倒序（`.json` 后缀外层多包一层 `{"data": "..."}`）。

```python
import base64
import json


def decode_yysls_config(raw: str):
    """解码 www.yysls.cn/res/config/data/ 下的任意 .txt / .json 静态配置表"""
    s = raw.strip()
    if s.startswith("{"):
        obj = json.loads(s)
        if isinstance(obj, dict) and isinstance(obj.get("data"), str):
            s = obj["data"].strip()
        else:
            return obj
    # 1. 去掉开头 1 位干扰字符并反转还原正向序列
    rev = s[1:][::-1]
    # 2. 移除每 100 位中的第 100 位干扰字符
    b64 = "".join(ch for i, ch in enumerate(rev) if (i + 1) % 100 != 0)
    return json.loads(base64.b64decode(b64).decode("utf-8"))
```

---

## 四、风华值等级速查（`fashion_level.txt`）

| 档位 ID | 所需风华值 | 称号 |
| --- | --- | --- |
| 1 | 0 | 蒹葭 |
| 2 | 800 | 浑玉 |
| 3 | 2,000 | 如琢 |
| 4 | 5,000 | 琼影 |
| 5 | 10,000 | 渊雅 |
| 6 | 20,000 | 云霓 |
| 7 | 30,000 | 星华 |
| 8 | 50,000 | 流霰 |
| 9 | 70,000 | 骊光 |
| 10 | 90,000 | 昭明 |
| 11 | 120,000 | 宵晖 |
| 12 | 150,000 | 画堂春 |
| 13 | 200,000 | 瑶台月 |

---

## 五、开发注意事项

1. **缓存静态表**：官网 14 张配置表体积总计不到 2MB，且缓存头 `max-age=300`，建议本地缓存并按天或按需拉取刷新，不要每次查询角色都重复下载全部 14 张表。
2. **图片防盗链与下载**：配置表中的图片域名多为 `h72.fp.ps.netease.com` 或 `yysls.fp.ps.netease.com`，可直接通过 HTTPS 下载并做本地图标缓存，渲染角色面板长图时响应可控制在 1 秒以内。
3. **Token 有效期提醒**：可直接解析 JWT 中的 `exp` 字段提醒用户提前使用 `token_tool/dist/YYSLSTokenHelper.exe` 刷新 Token，避免过期后接口报错。
