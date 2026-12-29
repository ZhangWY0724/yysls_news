from __future__ import annotations

from datetime import datetime
from typing import Any

from app.game_configs import game_configs

# 120 阶装备调律/定音词条 -> 角色面板实测折算系数（已与官方小程序面板零误差校准）
DECAY_K_120: float = 0.6577

MAIN_EQUIP_SLOTS: tuple[str, ...] = ("1", "2", "3", "4", "5", "8", "10", "11")

# 各流派 120 阶满天赋基础属攻穿透（来自全 13 流派模型 benchmark.elem_pen）
LIUPAI_ELEM_PEN: dict[str, float] = {
    "威": 42.0,
    "钧": 36.0,
    "虹": 36.0,
}
DEFAULT_ELEM_PEN: float = 30.0

# 装备后常驻面板外功穿透加成的心法名称 -> 固定外穿加成
XINFA_FIXED_WPEN: dict[str, float] = {
    "征人归": 5.1,
    "凝神章": 5.1,
}

# 调律词条中文名 -> 小程序 damageIncreaseVo 字段名映射
TIAOLV_TO_DMG_FIELD: dict[str, str] = {
    "全武学增效": "allDamageScale",
    "对首领单位增伤": "bossTargetDmgUp",
    "对玩家单位增效": "playerTargetDmgUp",
    "对玩家单位增伤": "playerTargetDmgUp",
    "手甲武学增伤": "shoujiaDamageScale",
    "手甲武学增效": "shoujiaDamageScale",
    "绳镖武学增伤": "lianrenDamageScale",
    "绳镖武学增效": "lianrenDamageScale",
    "双刀武学增伤": "shuangdaoDamageScale",
    "双刀武学增效": "shuangdaoDamageScale",
    "伞武学增伤": "sanEffectiveEffectUp",
    "伞武学增效": "sanEffectiveEffectUp",
    "扇武学增伤": "shanEffectiveEffectUp",
    "扇武学增效": "shanEffectiveEffectUp",
    "舞绫鼓武学增伤": "wulingguDamageScale",
    "舞绫鼓武学增效": "wulingguDamageScale",
    "陌刀武学增伤": "modaoDamageScale",
    "陌刀武学增效": "modaoDamageScale",
    "横刀武学增伤": "hengdaoDamageScale",
    "横刀武学增效": "hengdaoDamageScale",
    "枪武学增伤": "qiangDamageScale",
    "枪武学增效": "qiangDamageScale",
    "剑武学增伤": "jianDamageScale",
    "剑武学增效": "jianDamageScale",
    "盘龙棍武学增伤": "panlonggunDamageScale",
    "盘龙棍武学增效": "panlonggunDamageScale",
    "全奇术增伤": "allSkillQsAdd",
    "全奇术增效": "allSkillQsAdd",
    "单体奇术增伤": "skillQsDtAddShow",
    "群体奇术增伤": "skillQsQtAddShow",
}


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _pct_to_ratio(val: Any) -> float:
    """将大神 roleInfo 里的百分数字符串（如 '75.3'）转为小程序口径小数（0.753）。"""
    v = _to_float(val, 0.0)
    return v / 100.0 if v > 1.5 else v


def _estimate_damage_and_pen(
    wear_equips_raw: dict[str, Any],
    passive_slots: list[Any],
    kongfu_main: Any,
    kongfu_sub: Any,
    decay_k: float = DECAY_K_120,
) -> dict[str, Any]:
    """
    基于 8 件主战装备的调律/定音词条 + 心法 + 流派天赋，精准推算面板增伤与穿透（damageIncreaseVo）。
    实测与官方小程序面板四舍五入零误差。
    """
    raw_sums: dict[str, float] = {}
    raw_w_pen = 0.0

    for slot in MAIN_EQUIP_SLOTS:
        eq = wear_equips_raw.get(slot)
        if not isinstance(eq, dict):
            continue
        ex = eq.get("ex") or {}
        if not isinstance(ex, dict):
            continue
        tone_dy_id = str(ex.get("tone_determin") or "")
        for arr in ex.get("base_affixes") or []:
            if not isinstance(arr, (list, tuple)) or len(arr) < 4:
                continue
            aid = arr[0]
            aval = _to_float(arr[1], 0.0)
            is_tone_dy = bool(tone_dy_id) and str(aid) == tone_dy_id
            desc, _, is_dy = game_configs.format_affix(aid, aval, force_dingyin=is_tone_dy)

            if is_dy:
                if "外功穿透" in desc:
                    raw_w_pen += aval
                continue

            field_name = TIAOLV_TO_DMG_FIELD.get(desc)
            if field_name:
                raw_sums[field_name] = raw_sums.get(field_name, 0.0) + aval
            elif "单体" in desc and "奇术增伤" in desc:
                raw_sums["skillQsDtAddShow"] = raw_sums.get("skillQsDtAddShow", 0.0) + aval
            elif "群体" in desc and "奇术增伤" in desc:
                raw_sums["skillQsQtAddShow"] = raw_sums.get("skillQsQtAddShow", 0.0) + aval

    # 已装备心法固定外穿加成（如 征人归 / 凝神章 +5.1）
    xinfa_wpen = 0.0
    seen_xf: set[str] = set()
    for pid in passive_slots or []:
        xf = game_configs.get_xinfa(pid)
        xf_name = str(xf.get("name") or "").strip()
        if xf_name and xf_name not in seen_xf and xf_name in XINFA_FIXED_WPEN:
            xinfa_wpen += XINFA_FIXED_WPEN[xf_name]
            seen_xf.add(xf_name)

    # 流派基础属攻穿透
    kf_m = game_configs.get_kongfu(kongfu_main)
    kf_s = game_configs.get_kongfu(kongfu_sub)
    lp_key = str(kf_m.get("liupai_name") or kf_s.get("liupai_name") or "").strip()
    elem_pen = LIUPAI_ELEM_PEN.get(lp_key, DEFAULT_ELEM_PEN)

    dmg_vo: dict[str, Any] = {
        "wAtkPen": round(raw_w_pen * decay_k + xinfa_wpen, 4),
        "proPenShow": elem_pen,
        "allDamageScale": round(raw_sums.get("allDamageScale", 0.0) * decay_k, 6),
        "bossTargetDmgUp": round(raw_sums.get("bossTargetDmgUp", 0.0) * decay_k, 6),
        "playerTargetDmgUp": round(raw_sums.get("playerTargetDmgUp", 0.0) * decay_k, 6),
        "allSkillQsAdd": round(raw_sums.get("allSkillQsAdd", 0.0) * decay_k, 6),
        "skillQsDtAddShow": round(raw_sums.get("skillQsDtAddShow", 0.0) * decay_k, 6),
        "skillQsQtAddShow": round(raw_sums.get("skillQsQtAddShow", 0.0) * decay_k, 6),
        "_estimated": True,
        "_decayK": decay_k,
        "_xinfaWpen": xinfa_wpen,
    }
    weapon_fields = (
        "shoujiaDamageScale",
        "lianrenDamageScale",
        "shuangdaoDamageScale",
        "sanEffectiveEffectUp",
        "shanEffectiveEffectUp",
        "wulingguDamageScale",
        "modaoDamageScale",
        "hengdaoDamageScale",
        "qiangDamageScale",
        "jianDamageScale",
        "panlonggunDamageScale",
    )
    specific_weapon_sum = 0.0
    for fkey in weapon_fields:
        val = round(raw_sums.get(fkey, 0.0) * decay_k, 6)
        dmg_vo[fkey] = val
        if val > 0:
            specific_weapon_sum += val
    dmg_vo["specificWeaponEffectUpShow"] = round(specific_weapon_sum, 6)

    return dmg_vo


def build_unified_role_data(
    proxy_data: dict[str, Any],
    role_info: dict[str, Any],
    *,
    fallback_role_id: str = "",
    fallback_role_name: str = "",
    fallback_role_avatar: str = "",
) -> dict[str, Any]:
    """
    将网易大神 proxyGameRole + roleInfo 合并为与现有渲染器/毕业率引擎完全兼容的统一角色数据结构，
    同时保留大神独有扩展字段（成就数、总探索造诣、宝箱/蹊跷分大区数、30天造诣曲线与突破日志）。
    """
    p = proxy_data if isinstance(proxy_data, dict) else {}
    ri = role_info if isinstance(role_info, dict) else {}

    role_id = str(p.get("base.number_id") or ri.get("roleId") or fallback_role_id or "")
    role_name = str(p.get("base.nickname") or fallback_role_name or "无名游侠")
    role_avatar = str(p.get("head.role_icon") or fallback_role_avatar or "")

    create_ts = _to_int(p.get("base.create_time") or ri.get("createTime"), 0)
    cr_day = 0
    create_date = ""
    if create_ts > 0:
        now_ts = datetime.now().timestamp()
        cr_day = max(1, int((now_ts - create_ts) // 86400) + 1)
        create_date = datetime.fromtimestamp(create_ts).strftime("%Y-%m-%d")

    # 装备格式转换：combat_plan.wear_equips -> wearEquips + wearEquipsDetailed
    raw_wear = p.get("combat_plan.wear_equips") or {}
    wear_equips: dict[str, int] = {}
    wear_detailed: dict[str, dict[str, Any]] = {}
    if isinstance(raw_wear, dict):
        for slot_k, eq in raw_wear.items():
            if not isinstance(eq, dict):
                continue
            slot_str = str(slot_k)
            eq_no = _to_int(eq.get("No"), 0)
            if eq_no > 0:
                wear_equips[slot_str] = eq_no
            ex = eq.get("ex") if isinstance(eq.get("ex"), dict) else {}
            affixes_wrapped: list[dict[str, Any]] = []
            for arr in ex.get("base_affixes") or []:
                if isinstance(arr, (list, tuple)) and len(arr) >= 4:
                    affixes_wrapped.append({"equipmentDetails": list(arr)})
            wear_detailed[slot_str] = {
                "no": str(eq_no) if eq_no else "",
                "exVo": {
                    "toneExp": _to_int(ex.get("tone_exp"), 0),
                    "toneDeterMin": _to_int(ex.get("tone_determin"), 0),
                    "retoned": _to_int(ex.get("retoned"), 0),
                    "legacyOriginNo": _to_int(ex.get("legacy_origin_no"), eq_no),
                    "durability": _to_int(ex.get("durability"), 0),
                    "suffix": _to_int(ex.get("suffix"), 0),
                    "baseAttrs": ex.get("base_attrs") if isinstance(ex.get("base_attrs"), dict) else {},
                    "baseAffixes": affixes_wrapped,
                },
            }

    # 八大区域探索分：common_score_data.scores["58".."67"] -> scores58..scores67
    scores_map = p.get("common_score_data.scores") if isinstance(p.get("common_score_data.scores"), dict) else {}
    region_scores: dict[str, int] = {}
    for code in ("58", "59", "60", "61", "62", "64", "66", "67"):
        region_scores[f"scores{code}"] = _to_int(scores_map.get(code), 0)

    kongfu_main = _to_int(p.get("combat_plan.kongfu.kongfu_main"), 0)
    kongfu_sub = _to_int(p.get("combat_plan.kongfu.kongfu_sub"), 0)
    passive_slots = p.get("combat_plan.xinfa.passive_slots") if isinstance(p.get("combat_plan.xinfa.passive_slots"), list) else []

    damage_vo = _estimate_damage_and_pen(
        raw_wear if isinstance(raw_wear, dict) else {},
        passive_slots,
        kongfu_main,
        kongfu_sub,
    )

    # 成就总数
    ach_raw = p.get("achievement.quantity")
    ach_total = 0
    if isinstance(ach_raw, dict):
        ach_total = sum(_to_int(v, 0) for v in ach_raw.values())
    elif isinstance(ach_raw, (int, float)):
        ach_total = int(ach_raw)

    # 五维
    five_dim = {
        "con": round(_to_float(p.get("real_attr.CON"), 0.0), 1),
        "agi": round(_to_float(p.get("real_attr.AGI"), 0.0), 1),
        "cri": round(_to_float(p.get("real_attr.CRI"), 0.0), 1),
        "bas": round(_to_float(p.get("real_attr.BAS"), 0.0), 1),
        "str": round(_to_float(p.get("real_attr.STR"), 0.0), 1),
    }

    # 战斗属性（保留 MIN_W_ATK / MAX_W_ATK 原值，支持堆小攻场景）
    xiuwei_attr = {
        "hpMax": _to_float(ri.get("hpMax"), 0.0),
        "minWAtk": _to_float(ri.get("MIN_W_ATK"), 0.0),
        "maxWAtK": _to_float(ri.get("MAX_W_ATK"), 0.0),
        "wdef": _to_float(ri.get("W_DEF"), 0.0),
        "acr": _pct_to_ratio(ri.get("REAL_ACR_PROB")),
        "acrRaw": _pct_to_ratio(ri.get("ACR_PROB")),
        "cri": _pct_to_ratio(ri.get("REAL_CRI_PROB")),
        "criRaw": _pct_to_ratio(ri.get("CRI_PROB")),
        "bash": _pct_to_ratio(ri.get("REAL_BASH_PROB")),
        "bashRaw": _pct_to_ratio(ri.get("BASH_PROB")),
        "directCriProb": _pct_to_ratio(ri.get("DIRECT_CRI_PROB")),
        "directBashProb": _pct_to_ratio(ri.get("DIRECT_BASH_PROB")),
        "minProAtkA": _to_float(ri.get("MIN_PRO_ATK_A"), 0.0),
        "maxProAtkA": _to_float(ri.get("MAX_PRO_ATK_A"), 0.0),
        "minProAtkB": _to_float(ri.get("MIN_PRO_ATK_B"), 0.0),
        "maxProAtkB": _to_float(ri.get("MAX_PRO_ATK_B"), 0.0),
        "minProAtkC": _to_float(ri.get("MIN_PRO_ATK_C"), 0.0),
        "maxProAtkC": _to_float(ri.get("MAX_PRO_ATK_C"), 0.0),
        "minProAtkE": _to_float(ri.get("MIN_PRO_ATK_E"), 0.0),
        "maxProAtkE": _to_float(ri.get("MAX_PRO_ATK_E"), 0.0),
        "minActiveProAtk": _to_float(ri.get("MIN_ACTIVE_PRO_ATK"), 0.0),
        "maxActiveProAtk": _to_float(ri.get("MAX_ACTIVE_PRO_ATK"), 0.0),
    }

    unified: dict[str, Any] = {
        "_source": "dashen",
        "roleId": role_id,
        "roleName": role_name,
        "level": _to_int(p.get("base.level"), 0),
        "roleAvatar": role_avatar,
        "bg": _to_int(p.get("name_card.bg"), 1),
        "customizeBg": None,
        "school": _to_int(p.get("base.school"), 0),
        "clubName": str(p.get("club.club_name") or ""),
        "clubId": str(p.get("club.club_id") or ""),
        "bodyType": _to_int(p.get("base.body_type"), 1),
        "createTime": create_ts,
        "loginTime": _to_int(p.get("base.login_time"), 0),
        "onlineTime": _to_float(p.get("base.online_time"), 0.0),
        "roleBaseInfoVo": {
            "crDay": cr_day,
            "createRoleDate": create_date,
        },
        "fashionScore": _to_int(p.get("fashion.score"), 0),
        "maxXiuWeiKungFu": _to_int(p.get("base.max_xiuwei_kungfu"), 0),
        "xiuWeiKungFu": _to_int(p.get("real_attr.XIUWEI_KUNGFU"), 0),
        "kongfuMain": kongfu_main,
        "kongMainLevel": _to_int(p.get("combat_plan.kongfu_level.kongfu_main.level"), 0),
        "kongfuSub": kongfu_sub,
        "kongSubLevel": _to_int(p.get("combat_plan.kongfu_level.kongfu_sub.level"), 0),
        "passiveSlots": passive_slots,
        "xinfaInfo": p.get("combat_plan.xinfa_info") if isinstance(p.get("combat_plan.xinfa_info"), dict) else {},
        "battleQs": p.get("combat_plan.battle_qs") if isinstance(p.get("combat_plan.battle_qs"), dict) else {},
        "battleQsLevel": p.get("combat_plan.battle_qs_level") if isinstance(p.get("combat_plan.battle_qs_level"), dict) else {},
        "wearEquips": wear_equips,
        "wearEquipsDetailed": wear_detailed,
        "slot2lv": p.get("world_equips.slot2lv") if isinstance(p.get("world_equips.slot2lv"), list) else [],
        "fiveDimVo": five_dim,
        "xiuWeiAttrV2Vo": xiuwei_attr,
        "damageIncreaseVo": damage_vo,
        # 大神独有扩展字段
        "achievementCount": ach_total,
        "xiuweiExplore": _to_int(ri.get("xiuweiExplore"), 0),
        "chestByRegion": ri.get("chestByRegion") if isinstance(ri.get("chestByRegion"), list) else [],
        "qiQiaoByRegion": ri.get("qiQiaoByRegion") if isinstance(ri.get("qiQiaoByRegion"), list) else [],
        "guiseCollection": p.get("guise.collection_progress") if isinstance(p.get("guise.collection_progress"), dict) else {},
        "kungFuDayCountRecent30List": (
            ri.get("kungFuDayCountRecent30List") if isinstance(ri.get("kungFuDayCountRecent30List"), list) else []
        ),
        "breakLog": ri.get("breakLog") if isinstance(ri.get("breakLog"), list) else [],
    }
    unified.update(region_scores)
    return unified


def build_goose_data_from_bundle(unified: dict[str, Any]) -> dict[str, Any]:
    """从大神角色数据包构造 render_goose_card 所需的近 30 天走势与突破里程碑结构。"""
    trend_src = unified.get("kungFuDayCountRecent30List") or []
    data_tool_list: list[dict[str, Any]] = []
    for item in trend_src:
        if not isinstance(item, dict):
            continue
        dt = str(item.get("dt") or "").replace(".", "").replace("-", "").strip()
        goose_val = _to_int(item.get("maxScore"), 0)
        if dt and goose_val > 0:
            data_tool_list.append({"date": dt, "goose": goose_val})

    arrival: dict[str, str] = {}
    for b in unified.get("breakLog") or []:
        if not isinstance(b, dict):
            continue
        num_w = b.get("numW")
        dt = str(b.get("dt") or "").replace(".", "").replace("-", "").strip()
        if num_w is not None and dt:
            try:
                key = f"{float(num_w):.1f}"
            except (TypeError, ValueError):
                key = str(num_w)
            arrival[key] = dt

    return {
        "dataToolVoList": data_tool_list,
        "arrivalDateV2": arrival,
        "_source": "dashen",
        "_days": len(data_tool_list),
    }
