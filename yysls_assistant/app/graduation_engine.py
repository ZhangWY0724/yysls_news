from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.game_configs import EQUIP_SLOT_NAMES, game_configs, resolve_liupai_label
from app.sheet_eval import CompiledWorkbook, load_compiled_workbook

MODELS_DIR = Path(__file__).resolve().parent / "graduation_models"
DEFAULT_DECAY_K_120 = 0.6577  # 120 阶面板折算系数（已与官方小程序面板零误差校准）
CHENGYIN_CAP = 0.94  # 120 阶调律承音最高满度 94%
MAIN_EQUIP_SLOTS = ("1", "2", "3", "4", "5", "8", "10", "11")
ATTACK_EQUIP_SLOTS = ("1", "2", "10", "11")
DEFENSE_EQUIP_SLOTS = ("3", "4", "5", "8")

# 游戏 equip_suit.json 套装名 -> 计算器内简称归一化
SUIT_NAME_ALIASES: dict[str, str] = {
    "烟柳重重": "烟柳",
}

# 已支持全 13 大流派注册表（key 为 kongfu.json 中的 liupai_name 简称）
SUPPORTED_LIUPAI: dict[str, dict[str, str]] = {
    "虹": {"full_name": "鸣金·虹", "model_file": "mingjin_hong_120.json.gz"},
    "影": {"full_name": "鸣金·影", "model_file": "mingjin_ying_120.json.gz"},
    "霆": {"full_name": "鸣金·霆", "model_file": "mingjin_ting_120.json.gz"},
    "威": {"full_name": "裂石·威", "model_file": "lieshi_wei_120.json.gz"},
    "钧": {"full_name": "裂石·钧", "model_file": "lieshi_jun_120.json.gz"},
    "霄": {"full_name": "裂石·霄", "model_file": "lieshi_xiao_120.json.gz"},
    "玉": {"full_name": "牵丝·玉", "model_file": "qiansi_yu_120.json.gz"},
    "霖": {"full_name": "牵丝·霖", "model_file": "qiansi_lin_120.json.gz"},
    "翊": {"full_name": "牵丝·翊", "model_file": "qiansi_yi_120.json.gz"},
    "风": {"full_name": "破竹·风", "model_file": "pozhu_feng_120.json.gz"},
    "尘": {"full_name": "破竹·尘", "model_file": "pozhu_chen_120.json.gz"},
    "鸢": {"full_name": "破竹·鸢", "model_file": "pozhu_yuan_120.json.gz"},
    "樽": {"full_name": "破竹·樽", "model_file": "pozhu_zun_120.json.gz"},
}

# 120 阶满值调律词条原始参考（用于单条满值词条边际收益估算）
AFFIX_FULL_120 = {
    "min_w": 160.4,
    "max_w": 160.4,
    "elem_max": 90.8,
    "elem_min": 90.8,
    "boss_raw": 0.0678,
    "all_wu_raw": 0.0648,
    "weapon_raw": 0.1295,
    "qishu_raw": 0.1295,
    "bash_shi": 0.014,
}

# 武器增伤接口字段 -> 调律词条中文名映射
WEAPON_FIELD_TO_TIAOLV: dict[str, str] = {
    "shoujiaDamageScale": "手甲武学增伤",
    "lianrenDamageScale": "绳镖武学增伤",
    "shuangdaoDamageScale": "双刀武学增伤",
    "sanEffectiveEffectUp": "伞武学增伤",
    "shanEffectiveEffectUp": "扇武学增伤",
    "wulingguDamageScale": "舞绫鼓武学增伤",
    "modaoDamageScale": "陌刀武学增伤",
    "hengdaoDamageScale": "横刀武学增伤",
    "qiangDamageScale": "枪武学增伤",
    "jianDamageScale": "剑武学增伤",
    "panlonggunDamageScale": "盘龙棍武学增伤",
}

ELEMENT_ATTR_FIELDS: dict[str, tuple[str, str, int]] = {
    "鸣金": ("minProAtkA", "maxProAtkA", 3),
    "裂石": ("minProAtkB", "maxProAtkB", 4),
    "牵丝": ("minProAtkC", "maxProAtkC", 5),
    "破竹": ("minProAtkE", "maxProAtkE", 6),
}


class UnsupportedLiupaiError(Exception):
    """当前角色流派尚未接入毕业率计算模型"""

    def __init__(self, current_liupai: str, supported: list[str]) -> None:
        self.current_liupai = current_liupai
        self.supported = supported
        super().__init__(
            f"当前备战流派为「{current_liupai}」，暂未接入毕业率计算模型。\n"
            f"目前已支持 {len(supported)} 大流派：{'、'.join(supported)}"
        )


def load_liupai_workbook(liupai_key: str) -> CompiledWorkbook:
    info = SUPPORTED_LIUPAI[liupai_key]
    return load_compiled_workbook(MODELS_DIR / info["model_file"])


def detect_role_liupai(data: dict[str, Any]) -> tuple[str, str, str, str]:
    """
    识别角色当前备战流派。
    返回: (流派主简称如 '鸢', 流派完整名如 '破竹·鸢', 主武学名, 副武学名)
    """
    kf_main = game_configs.get_kongfu(data.get("kongfuMain"))
    kf_sub = game_configs.get_kongfu(data.get("kongfuSub"))
    main_lp = str(kf_main.get("liupai_name") or "").strip()
    sub_lp = str(kf_sub.get("liupai_name") or "").strip()
    main_name = str(kf_main.get("name") or "")
    sub_name = str(kf_sub.get("name") or "")

    full_label = resolve_liupai_label(main_lp, sub_lp)
    key = main_lp if (main_lp and main_lp == sub_lp) else (main_lp or sub_lp)
    return key, full_label, main_name, sub_name


def get_grade_badge(grad_rate_pct: float) -> tuple[str, str, tuple[int, int, int]]:
    """根据毕业率百分比返回 (等级代码, 古风称号, 主题色RGB)"""
    if grad_rate_pct >= 98.0:
        return "EX", "登峰造极", (184, 54, 48)
    if grad_rate_pct >= 94.0:
        return "SSS", "宗师大成", (186, 128, 30)
    if grad_rate_pct >= 90.0:
        return "SS", "臻于圆满", (176, 118, 36)
    if grad_rate_pct >= 85.0:
        return "S", "炉火纯青", (56, 128, 118)
    if grad_rate_pct >= 78.0:
        return "A", "游刃有余", (62, 116, 168)
    if grad_rate_pct >= 70.0:
        return "B", "渐入佳境", (108, 112, 134)
    return "C", "初窥门径", (132, 126, 118)


def _match_dingyin_cell(desc: str, dingyin_specs: list[dict[str, Any]]) -> str | None:
    """根据定音中文描述匹配对应流派的定音单元格（如 B20 / B21 / B22）"""
    for spec in dingyin_specs:
        for kw in spec.get("keywords") or []:
            if kw in desc:
                return str(spec["cell"])
    return None


def _scan_equips_generic(data: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    """
    通用 8 件主战斗装备扫描器（适配全部 10 个流派）：
    1) 动态反推当前阶数折算系数 k；
    2) 识别全部 4 件套套装（自动归一化 烟柳重重->烟柳，并优先匹配流派相关套装）；
    3) 累加当前流派专属定音原始值、未满 100% 增量，以及所有未满 94% 承音调律增量；
    4) 生成待补满承音/定音清单。
    """
    wear_detail = data.get("wearEquipsDetailed") or {}
    dmg = data.get("damageIncreaseVo") or {}
    dingyin_specs: list[dict[str, Any]] = meta.get("dingyin_cells") or []

    raw_pen_dy_sum = 0.0
    raw_dingyin_by_cell: dict[str, float] = {str(d["cell"]): 0.0 for d in dingyin_specs}
    delta_dingyin_by_cell: dict[str, float] = {str(d["cell"]): 0.0 for d in dingyin_specs}

    raw_all_wu_sum = 0.0
    raw_boss_sum = 0.0
    raw_weapon_sums: dict[str, float] = {}

    atk_suit_counts: dict[str, int] = {}
    def_suit_counts: dict[str, int] = {}
    tiaolv_count = 0
    gold_count = 0
    ratio_sum = 0.0
    unfinished_items: list[dict[str, Any]] = []

    deltas: dict[str, float] = {
        "min_w": 0.0,
        "max_w": 0.0,
        "min_mj": 0.0,
        "max_mj": 0.0,
        "min_ls": 0.0,
        "max_ls": 0.0,
        "min_qs": 0.0,
        "max_qs": 0.0,
        "min_pz": 0.0,
        "max_pz": 0.0,
        "min_wx": 0.0,
        "max_wx": 0.0,
        "acr_raw": 0.0,
        "cri_raw": 0.0,
        "bash_raw": 0.0,
        "min_stat_delta": 0.0,
        "shi_stat_delta": 0.0,
        "jin_stat_delta": 0.0,
        "all_wu_raw": 0.0,
        "boss_raw": 0.0,
        "w1_raw": 0.0,
        "w2_raw": 0.0,
        "qishu_dt_raw": 0.0,
        "qishu_qt_raw": 0.0,
        "pen_dy_raw": 0.0,
    }

    w1_field = str(meta.get("weapon1_field") or "")
    w2_field = str(meta.get("weapon2_field") or "")
    w1_tiaolv = WEAPON_FIELD_TO_TIAOLV.get(w1_field, "")
    w2_tiaolv = WEAPON_FIELD_TO_TIAOLV.get(w2_field, "")

    for slot in MAIN_EQUIP_SLOTS:
        det = wear_detail.get(slot)
        if not isinstance(det, dict):
            continue
        ex = det.get("exVo") or {}
        slot_cn = EQUIP_SLOT_NAMES.get(slot, f"槽位{slot}")

        s_info = game_configs.get_suit(ex.get("suffix"))
        raw_sname = str(s_info.get("name") or "").strip()
        sname = SUIT_NAME_ALIASES.get(raw_sname, raw_sname)
        if sname:
            if slot in ATTACK_EQUIP_SLOTS:
                atk_suit_counts[sname] = atk_suit_counts.get(sname, 0) + 1
            elif slot in DEFENSE_EQUIP_SLOTS:
                def_suit_counts[sname] = def_suit_counts.get(sname, 0) + 1

        tone_dy_id = str(ex.get("toneDeterMin") or "")
        for af in ex.get("baseAffixes") or []:
            arr = af.get("equipmentDetails") or []
            if len(arr) < 4:
                continue
            aid, aval, ratio, quality = arr[0], float(arr[1]), float(arr[2]), int(arr[3])
            is_tone_dy = bool(tone_dy_id) and str(aid) == tone_dy_id
            desc, val_str, is_dy = game_configs.format_affix(aid, aval, force_dingyin=is_tone_dy)

            if is_dy:
                if "外功穿透" in desc:
                    raw_pen_dy_sum += aval
                    if 0.01 < ratio < 0.9999:
                        add_v = max(0.0, (aval / ratio) - aval)
                        deltas["pen_dy_raw"] += add_v
                        unfinished_items.append(
                            {
                                "slot": slot_cn,
                                "desc": f"[定音]{desc}",
                                "ratio_pct": round(ratio * 100.0, 1),
                                "target_pct": 100.0,
                                "cur_str": val_str,
                                "is_dingyin": True,
                            }
                        )
                else:
                    dy_cell = _match_dingyin_cell(desc, dingyin_specs)
                    if dy_cell:
                        raw_dingyin_by_cell[dy_cell] = raw_dingyin_by_cell.get(dy_cell, 0.0) + aval
                        if 0.01 < ratio < 0.9999:
                            add_v = max(0.0, (aval / ratio) - aval)
                            delta_dingyin_by_cell[dy_cell] = delta_dingyin_by_cell.get(dy_cell, 0.0) + add_v
                            short_des = desc.split("·", 1)[-1] if "·" in desc else desc
                            unfinished_items.append(
                                {
                                    "slot": slot_cn,
                                    "desc": f"[定音]{short_des}",
                                    "ratio_pct": round(ratio * 100.0, 1),
                                    "target_pct": 100.0,
                                    "cur_str": val_str,
                                    "is_dingyin": True,
                                }
                            )
                continue

            # 普通调律词条
            tiaolv_count += 1
            if quality >= 3:
                gold_count += 1
            ratio_sum += ratio * 100.0

            if desc == "全武学增效":
                raw_all_wu_sum += aval
            elif desc == "对首领单位增伤":
                raw_boss_sum += aval
            elif desc in WEAPON_FIELD_TO_TIAOLV.values() or desc in ("伞武学增效", "扇武学增效"):
                raw_weapon_sums[desc] = raw_weapon_sums.get(desc, 0.0) + aval

            if 0.01 < ratio < CHENGYIN_CAP - 1e-4:
                add_v = max(0.0, (aval / ratio) * CHENGYIN_CAP - aval)
                unfinished_items.append(
                    {
                        "slot": slot_cn,
                        "desc": desc,
                        "ratio_pct": round(ratio * 100.0, 1),
                        "target_pct": 94.0,
                        "cur_str": val_str,
                        "is_dingyin": False,
                    }
                )
                if desc == "最小外功攻击":
                    deltas["min_w"] += add_v
                elif desc == "最大外功攻击":
                    deltas["max_w"] += add_v
                elif desc == "最小鸣金攻击":
                    deltas["min_mj"] += add_v
                elif desc == "最大鸣金攻击":
                    deltas["max_mj"] += add_v
                elif desc == "最小裂石攻击":
                    deltas["min_ls"] += add_v
                elif desc == "最大裂石攻击":
                    deltas["max_ls"] += add_v
                elif desc == "最小牵丝攻击":
                    deltas["min_qs"] += add_v
                elif desc == "最大牵丝攻击":
                    deltas["max_qs"] += add_v
                elif desc == "最小破竹攻击":
                    deltas["min_pz"] += add_v
                elif desc == "最大破竹攻击":
                    deltas["max_pz"] += add_v
                elif desc == "最小无相攻击":
                    deltas["min_wx"] += add_v
                elif desc == "最大无相攻击":
                    deltas["max_wx"] += add_v
                elif desc == "精准率":
                    deltas["acr_raw"] += add_v
                elif desc == "会心率":
                    deltas["cri_raw"] += add_v
                elif desc == "会意率":
                    deltas["bash_raw"] += add_v
                elif desc == "敏":
                    deltas["min_stat_delta"] += add_v
                elif desc == "势":
                    deltas["shi_stat_delta"] += add_v
                elif desc == "劲":
                    deltas["jin_stat_delta"] += add_v
                elif desc == "全武学增效":
                    deltas["all_wu_raw"] += add_v
                elif desc == "对首领单位增伤":
                    deltas["boss_raw"] += add_v
                elif w1_tiaolv and (desc == w1_tiaolv or (w1_tiaolv.endswith("增伤") and desc == w1_tiaolv[:-2] + "增效")):
                    deltas["w1_raw"] += add_v
                elif w2_tiaolv and (desc == w2_tiaolv or (w2_tiaolv.endswith("增伤") and desc == w2_tiaolv[:-2] + "增效")):
                    deltas["w2_raw"] += add_v
                elif desc == "全奇术增伤":
                    deltas["qishu_dt_raw"] += add_v
                    deltas["qishu_qt_raw"] += add_v
                elif "单体" in desc and "奇术增伤" in desc:
                    deltas["qishu_dt_raw"] += add_v
                elif "群体" in desc and "奇术增伤" in desc:
                    deltas["qishu_qt_raw"] += add_v

    # 动态反推折算系数 k
    decay_k = DEFAULT_DECAY_K_120
    w_pen_panel = float(dmg.get("wAtkPen") or 0.0)
    # 注意部分心法（征人归/凝神章）会加 5.1 外穿导致 wAtkPen > raw_pen_dy_sum * 0.756，因此优先用不受心法干扰的武器/全武/首领增伤反推，再回退外穿
    k_candidates: list[float] = []
    if w1_tiaolv and raw_weapon_sums.get(w1_tiaolv, 0.0) > 0.005 and float(dmg.get(w1_field) or 0.0) > 0.001:
        k_candidates.append(float(dmg[w1_field]) / raw_weapon_sums[w1_tiaolv])
    if raw_all_wu_sum > 0.005 and float(dmg.get("allDamageScale") or 0.0) > 0.001:
        k_candidates.append(float(dmg["allDamageScale"]) / raw_all_wu_sum)
    if raw_boss_sum > 0.005 and float(dmg.get("bossTargetDmgUp") or 0.0) > 0.001:
        k_candidates.append(float(dmg["bossTargetDmgUp"]) / raw_boss_sum)
    if raw_pen_dy_sum > 1.0 and w_pen_panel > 1.0:
        k_candidates.append(w_pen_panel / raw_pen_dy_sum)

    for cand in k_candidates:
        if 0.50 <= cand <= 1.05:
            decay_k = cand
            break

    # 识别生效 4 件套（优先匹配该流派默认攻装/防具套装，其次取 4 件攻装套装）
    active_atk_suits = [s for s, c in atk_suit_counts.items() if c >= 4]
    active_def_suits = [s for s, c in def_suit_counts.items() if c >= 4]
    all_4suits = active_atk_suits + active_def_suits
    suit_default = str(meta.get("suit_default") or "")
    # 按优先级选出最有意义的套装填入 G2
    known_formula_suits = {"撼天", "时雨", "烟柳", "裁云", "浣花", "连星", "倾觞", "燕归", "断岳", "飞隼", "寒芒", "玉斗", "流火"}
    active_suit = "其他"
    if suit_default and suit_default in all_4suits:
        active_suit = suit_default
    else:
        for s in all_4suits:
            if s in known_formula_suits:
                active_suit = s
                break
        if active_suit == "其他" and active_atk_suits:
            active_suit = active_atk_suits[0]

    return {
        "decay_k": decay_k,
        "active_suit": active_suit,
        "all_4suits": all_4suits,
        "raw_pen_dy_sum": raw_pen_dy_sum,
        "raw_dingyin_by_cell": raw_dingyin_by_cell,
        "eff_dingyin_by_cell": {c: v * decay_k for c, v in raw_dingyin_by_cell.items()},
        "delta_dingyin_by_cell": delta_dingyin_by_cell,
        "tiaolv_count": tiaolv_count,
        "gold_count": gold_count,
        "avg_ratio_pct": (ratio_sum / tiaolv_count) if tiaolv_count > 0 else 0.0,
        "unfinished_items": unfinished_items,
        "deltas": deltas,
    }


def _extract_xinfa_names(data: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for pid in data.get("passiveSlots") or []:
        info = game_configs.get_xinfa(pid)
        n = str(info.get("name") or "").strip()
        if n:
            names.append(n)
    return names


def _detect_xinfa_cells(
    xinfa_names: list[str],
    meta: dict[str, Any],
    data: dict[str, Any],
    scan: dict[str, Any],
) -> tuple[dict[str, str], str]:
    """
    将玩家装备的心法自动映射到 Excel 的心法/开关单元格（如 E22 / E24 / F18 / F19）。
    返回: ({'E22': '三穷致知', ...}, 简短可读心法摘要)
    """
    cell_vals: dict[str, str] = {}
    used_names: set[str] = set()
    readable: list[str] = []
    xf_set = set(xinfa_names)

    # 裂石·钧 双模式自动识别（陌刀 vs 唐刀）
    if meta.get("mode_cell"):
        dmg = data.get("damageIncreaseVo") or {}
        heng_dmg = float(dmg.get("hengdaoDamageScale") or 0.0)
        mo_dmg = float(dmg.get("modaoDamageScale") or 0.0)
        dy_paisheng = scan["raw_dingyin_by_cell"].get("B20", 0.0)
        dy_xuli = scan["raw_dingyin_by_cell"].get("B21", 0.0)
        mode = "唐刀" if (dy_paisheng > dy_xuli or (dy_paisheng == dy_xuli and heng_dmg > mo_dmg)) else "陌刀"
        cell_vals[str(meta["mode_cell"])] = mode
        readable.append(f"{mode}模式")

    # 牵丝·玉 额外断石开关 F19
    if meta["key"] == "玉":
        cell_vals["F19"] = "√" if "断石之构" in xf_set else "×"

    for slot in meta.get("xinfa_slots") or []:
        cell = str(slot["cell"])
        if "toggle_xinfa" in slot:
            tname = str(slot["toggle_xinfa"])
            has_it = tname in xf_set
            cell_vals[cell] = "√" if has_it else "×"
            if has_it:
                readable.append(tname)
            continue

        opts: list[str] = list(slot.get("options") or [])
        matched = None
        for opt in opts:
            if opt in xf_set and opt not in used_names:
                matched = opt
                break
        if matched is None:
            for opt in opts:
                if opt in xf_set:
                    matched = opt
                    break
        if matched:
            cell_vals[cell] = matched
            used_names.add(matched)
            readable.append(matched)
        else:
            cell_vals[cell] = "其他"
            readable.append("其他心法")

    # 鸣金·虹等以套装作为对比组合的流派，自动将当前套装写入 G2 便于高亮匹配
    if not (meta.get("xinfa_slots") or []) and any("G2" in (c.get("cells") or {}) for c in (meta.get("xinfa_combos") or [])):
        cell_vals["G2"] = str(scan.get("active_suit") or "其他")
        readable.append(f"{cell_vals['G2']}套装")

    summary = " + ".join(readable) if readable else (" + ".join(xinfa_names[:2]) if xinfa_names else "未知心法")
    return cell_vals, summary


def _parse_cell_key(ref: str, sheet: str = "期望") -> tuple[str, str, int]:
    col = "".join(ch for ch in ref if ch.isalpha()).upper()
    row = int("".join(ch for ch in ref if ch.isdigit()))
    return (sheet, col, row)


def _build_overrides_from_panel(
    wb: CompiledWorkbook,
    meta: dict[str, Any],
    panel: dict[str, Any],
    xinfa_cells: dict[str, str],
    *,
    base_xinfa_cells: dict[str, str],
) -> dict[tuple[str, str, int], Any]:
    """
    将标准化面板字典 + 心法单元格映射为 CompiledWorkbook 的覆盖字典。
    最关键机制：对于表格中本身带公式的 B11(直接会心) / D2(外功穿透) / B7,C7(无相)，
    切换心法时自动用「原表公式在目标心法与当前心法的差值」叠加到玩家当前面板值上，
    实现 10 个流派 100% 自动联动、零硬编码！
    """
    ov: dict[tuple[str, str, int], Any] = {}
    er = int(meta["element_row"])

    # 先写入基础套装，再写入心法/模式/套装对比单元格（允许套装横评覆盖 G2）
    ov[("期望", "G", 2)] = panel["suit"]
    for cref, cval in xinfa_cells.items():
        ov[_parse_cell_key(cref)] = cval

    # 计算心法切换对表内公式格 (B11/D2/B7/C7) 的自动联动差值
    delta_dc = 0.0
    delta_wpen = 0.0
    delta_wx_min = 0.0
    delta_wx_max = 0.0
    if xinfa_cells != base_xinfa_cells:
        exp_ast = wb.sheets_ast.get("期望") or {}
        base_ov = {_parse_cell_key(k): v for k, v in base_xinfa_cells.items()}
        targ_ov = {_parse_cell_key(k): v for k, v in xinfa_cells.items()}
        # 只需要轻量单格求值，极快
        s_base = wb.create_session(base_ov)
        s_targ = wb.create_session(targ_ov)
        if ("B", 11) in exp_ast:
            delta_dc = float(s_targ.get_cell("期望", "B", 11)) - float(s_base.get_cell("期望", "B", 11))
        if ("D", 2) in exp_ast:
            delta_wpen = float(s_targ.get_cell("期望", "D", 2)) - float(s_base.get_cell("期望", "D", 2))
        if ("B", 7) in exp_ast:
            delta_wx_min = float(s_targ.get_cell("期望", "B", 7)) - float(s_base.get_cell("期望", "B", 7))
        if ("C", 7) in exp_ast:
            delta_wx_max = float(s_targ.get_cell("期望", "C", 7)) - float(s_base.get_cell("期望", "C", 7))

    # 写入基础面板数值
    ov[("期望", "B", 2)] = panel["min_w"]
    ov[("期望", "C", 2)] = panel["max_w"]
    ov[("期望", "D", 2)] = max(0.0, panel["w_pen"] + delta_wpen)

    ov[("期望", "B", 3)] = panel["min_mj"]
    ov[("期望", "C", 3)] = panel["max_mj"]
    ov[("期望", "B", 4)] = panel["min_ls"]
    ov[("期望", "C", 4)] = panel["max_ls"]
    ov[("期望", "B", 5)] = panel["min_qs"]
    ov[("期望", "C", 5)] = panel["max_qs"]
    ov[("期望", "B", 6)] = panel["min_pz"]
    ov[("期望", "C", 6)] = panel["max_pz"]
    ov[("期望", "D", er)] = panel["elem_pen"]

    ov[("期望", "B", 7)] = max(0.0, panel["min_wx"] + delta_wx_min)
    ov[("期望", "C", 7)] = max(0.0, panel["max_wx"] + delta_wx_max)

    ov[("期望", "B", 8)] = panel["acr"]
    ov[("期望", "B", 9)] = panel["cri"]
    ov[("期望", "B", 10)] = panel["bash"]
    ov[("期望", "B", 11)] = max(0.0, panel["direct_cri"] + delta_dc)
    ov[("期望", "B", 12)] = panel["direct_bash"]

    ov[("期望", "B", 15)] = panel["all_wu"]
    ov[("期望", "B", 16)] = panel["boss_dmg"]
    ov[("期望", "B", 17)] = panel["w1_dmg"]
    ov[("期望", "B", 18)] = panel["w2_dmg"]

    if meta.get("qishu_mode") == "split_cells":
        ov[("期望", "B", 19)] = panel["qishu_dt"]
        ov[("期望", "B", 20)] = panel["qishu_qt"]
    else:
        ov[("期望", "B", 19)] = panel["qishu_dt"]

    for cell_ref, eff_val in (panel.get("dingyin_vals") or {}).items():
        ov[_parse_cell_key(cell_ref)] = eff_val

    return ov


def _eval_adps_grad(
    wb: CompiledWorkbook,
    meta: dict[str, Any],
    panel: dict[str, Any],
    xinfa_cells: dict[str, str],
    *,
    base_xinfa_cells: dict[str, str],
    with_rdps: bool = False,
) -> dict[str, float]:
    ov = _build_overrides_from_panel(wb, meta, panel, xinfa_cells, base_xinfa_cells=base_xinfa_cells)
    sess = wb.create_session(ov)
    adps = float(sess.get_cell("期望", "I", 12))
    grad = float(sess.get_cell("期望", "I", 16))
    out = {"adps": adps, "grad_rate": grad, "rdps": 0.0, "zhenqi_ratio": 0.0}
    if with_rdps:
        out["rdps"] = float(sess.get_cell("期望", "I", 14))
        zq_cell = str(meta.get("zhenqi_cell") or "")
        if zq_cell:
            try:
                out["zhenqi_ratio"] = float(sess.get_ref(zq_cell, "期望"))
            except Exception:
                out["zhenqi_ratio"] = 0.0
    return out


@dataclass
class GraduationReport:
    liupai_key: str
    liupai_full_name: str
    version_label: str
    main_kongfu_name: str
    sub_kongfu_name: str
    active_suit: str
    xinfa_names: list[str]
    xinfa_summary: str
    recommended_combo_label: str
    benchmark_adps: float
    decay_k: float
    tiaolv_count: int
    gold_count: int
    avg_ratio_pct: float
    # 核心结果
    current_adps: float
    current_rdps: float
    current_grad_pct: float
    current_zhenqi_pct: float
    has_zhenqi_ratio: bool
    grade_code: str
    grade_title: str
    grade_color: tuple[int, int, int]
    # 承音拉满潜力（94%承音+100%定音）
    full94_adps: float
    full94_rdps: float
    full94_grad_pct: float
    full94_gain_pct: float
    # 竞速标准心法参考
    is_best_xinfa: bool
    best_cur_grad_pct: float
    best_cur_adps: float
    best_full94_grad_pct: float
    # 心法矩阵（2~4 组）
    xinfa_matrix: list[dict[str, Any]] = field(default_factory=list)
    # 属性对照基准条
    benchmark_bars: list[dict[str, Any]] = field(default_factory=list)
    # 个性化单条满值词条边际收益榜
    marginal_gains: list[dict[str, Any]] = field(default_factory=list)
    # 未满承音/定音清单
    unfinished_items: list[dict[str, Any]] = field(default_factory=list)
    # 调律诊断建议
    diagnostics: list[str] = field(default_factory=list)


def _extract_panel_dict(data: dict[str, Any], meta: dict[str, Any], scan: dict[str, Any]) -> dict[str, Any]:
    attr = data.get("xiuWeiAttrV2Vo") or {}
    dmg = data.get("damageIncreaseVo") or {}
    w1_f = str(meta.get("weapon1_field") or "")
    w2_f = str(meta.get("weapon2_field") or "")

    all_qs = float(dmg.get("allSkillQsAdd") or 0.0)
    qs_dt = float(dmg.get("skillQsDtAddShow") or 0.0) + all_qs
    qs_qt = float(dmg.get("skillQsQtAddShow") or 0.0) + all_qs

    return {
        "min_w": float(attr.get("minWAtk") or 0.0),
        "max_w": float(attr.get("maxWAtK") or 0.0),
        "w_pen": float(dmg.get("wAtkPen") or 0.0),
        "min_mj": float(attr.get("minProAtkA") or 0.0),
        "max_mj": float(attr.get("maxProAtkA") or 0.0),
        "min_ls": float(attr.get("minProAtkB") or 0.0),
        "max_ls": float(attr.get("maxProAtkB") or 0.0),
        "min_qs": float(attr.get("minProAtkC") or 0.0),
        "max_qs": float(attr.get("maxProAtkC") or 0.0),
        "min_pz": float(attr.get("minProAtkE") or 0.0),
        "max_pz": float(attr.get("maxProAtkE") or 0.0),
        "elem_pen": float(dmg.get("proPenShow") or 0.0),
        "min_wx": float(attr.get("minActiveProAtk") or 0.0),
        "max_wx": float(attr.get("maxActiveProAtk") or 0.0),
        "acr": float(attr.get("acr") or 0.0),
        "cri": float(attr.get("cri") or 0.0),
        "bash": float(attr.get("bash") or 0.0),
        "direct_cri": float(attr.get("directCriProb") or 0.0),
        "direct_bash": float(attr.get("directBashProb") or 0.0),
        "all_wu": float(dmg.get("allDamageScale") or 0.0),
        "boss_dmg": float(dmg.get("bossTargetDmgUp") or 0.0),
        "w1_dmg": float(dmg.get(w1_f) or 0.0) if w1_f else 0.0,
        "w2_dmg": float(dmg.get(w2_f) or 0.0) if w2_f else 0.0,
        "qishu_dt": qs_dt,
        "qishu_qt": qs_qt,
        "dingyin_vals": dict(scan["eff_dingyin_by_cell"]),
        "suit": scan["active_suit"],
    }


def _build_full94_panel(cur: dict[str, Any], scan: dict[str, Any]) -> dict[str, Any]:
    p = dict(cur)
    p["dingyin_vals"] = dict(cur["dingyin_vals"])
    d = scan["deltas"]
    k = scan["decay_k"]

    p["min_w"] += d["min_w"] + d["min_stat_delta"] * 0.9 + d["jin_stat_delta"] * 0.22
    p["max_w"] += d["max_w"] + d["shi_stat_delta"] * 0.9 + d["jin_stat_delta"] * 1.36
    p["min_mj"] += d["min_mj"]
    p["max_mj"] += d["max_mj"]
    p["min_ls"] += d["min_ls"]
    p["max_ls"] += d["max_ls"]
    p["min_qs"] += d["min_qs"]
    p["max_qs"] += d["max_qs"]
    p["min_pz"] += d["min_pz"]
    p["max_pz"] += d["max_pz"]
    p["min_wx"] += d["min_wx"]
    p["max_wx"] += d["max_wx"]

    p["w_pen"] += d["pen_dy_raw"] * k
    for c_ref, add_dy in scan["delta_dingyin_by_cell"].items():
        p["dingyin_vals"][c_ref] = p["dingyin_vals"].get(c_ref, 0.0) + add_dy * k

    p["all_wu"] += d["all_wu_raw"] * k
    p["boss_dmg"] += d["boss_raw"] * k
    p["w1_dmg"] += d["w1_raw"] * k
    p["w2_dmg"] += d["w2_raw"] * k
    p["qishu_dt"] += d["qishu_dt_raw"] * k
    p["qishu_qt"] += d["qishu_qt_raw"] * k

    p["acr"] = min(1.05, p["acr"] + d["acr_raw"] * k)
    p["cri"] = min(0.80, p["cri"] + d["cri_raw"] * k + d["min_stat_delta"] * 0.00027)
    p["bash"] = min(0.40, p["bash"] + d["bash_raw"] * k + d["shi_stat_delta"] * 0.0001375)
    return p


def _combo_cells(combo: dict[str, Any], base_xinfa_cells: dict[str, str]) -> dict[str, str]:
    out = dict(base_xinfa_cells)
    if "cells" in combo:
        for k, v in combo["cells"].items():
            out[str(k)] = str(v)
    else:
        if "third" in combo:
            out["E22"] = str(combo["third"])
        if "fourth" in combo:
            out["E24"] = str(combo["fourth"])
    return out


def evaluate_graduation(data: dict[str, Any]) -> GraduationReport:
    """对 /game/regional/data 角色快照执行全流派通用毕业率完整评估"""
    lp_key, lp_full, main_kf, sub_kf = detect_role_liupai(data)
    if lp_key not in SUPPORTED_LIUPAI:
        supported_names = [v["full_name"] for v in SUPPORTED_LIUPAI.values()]
        raise UnsupportedLiupaiError(lp_full, supported_names)

    wb = load_liupai_workbook(lp_key)
    meta = wb.meta
    bm = meta["benchmark"]
    elem_name = str(meta["element"])
    _, _, er = ELEMENT_ATTR_FIELDS[elem_name]
    elem_min_key = {3: "min_mj", 4: "min_ls", 5: "min_qs", 6: "min_pz"}[er]
    elem_max_key = {3: "max_mj", 4: "max_ls", 5: "max_qs", 6: "max_pz"}[er]

    scan = _scan_equips_generic(data, meta)
    xinfa_names = _extract_xinfa_names(data)
    cur_xf_cells, xf_summary = _detect_xinfa_cells(xinfa_names, meta, data, scan)

    cur_panel = _extract_panel_dict(data, meta, scan)
    full94_panel = _build_full94_panel(cur_panel, scan)

    # 1. 当前实战与全 94% 承音+满定音主评估（含 RDPS 与真气比例）
    cur_res = _eval_adps_grad(wb, meta, cur_panel, cur_xf_cells, base_xinfa_cells=cur_xf_cells, with_rdps=True)
    f94_res = _eval_adps_grad(wb, meta, full94_panel, cur_xf_cells, base_xinfa_cells=cur_xf_cells, with_rdps=True)

    cur_grad_pct = cur_res["grad_rate"] * 100.0
    f94_grad_pct = f94_res["grad_rate"] * 100.0
    grade_code, grade_title, grade_color = get_grade_badge(cur_grad_pct)

    # 2. 心法组合横评（按该流派内置的 2~4 套常见竞速组合）
    xinfa_matrix: list[dict[str, Any]] = []
    rec_combo_cells = dict(cur_xf_cells)
    rec_combo_label = xf_summary
    best_cur_grad_pct = cur_grad_pct
    best_cur_adps = cur_res["adps"]
    best_full94_grad_pct = f94_grad_pct
    is_best_xinfa = False

    for combo in meta.get("xinfa_combos") or []:
        t_cells = _combo_cells(combo, cur_xf_cells)
        is_cur = all(cur_xf_cells.get(k) == v for k, v in t_cells.items())
        is_rec = bool(combo.get("rec"))

        if is_cur:
            rc_grad, rc_adps, rf_grad = cur_grad_pct, cur_res["adps"], f94_grad_pct
        else:
            rc = _eval_adps_grad(wb, meta, cur_panel, t_cells, base_xinfa_cells=cur_xf_cells, with_rdps=False)
            rf = _eval_adps_grad(wb, meta, full94_panel, t_cells, base_xinfa_cells=cur_xf_cells, with_rdps=False)
            rc_grad, rc_adps, rf_grad = rc["grad_rate"] * 100.0, rc["adps"], rf["grad_rate"] * 100.0

        row = {
            "label": str(combo["label"]),
            "cur_grad_pct": rc_grad,
            "cur_adps": rc_adps,
            "full94_grad_pct": rf_grad,
            "is_current": is_cur,
            "is_recommended": is_rec,
        }
        xinfa_matrix.append(row)
        if is_rec:
            rec_combo_cells = t_cells
            rec_combo_label = str(combo["label"])
            best_cur_grad_pct = rc_grad
            best_cur_adps = rc_adps
            best_full94_grad_pct = rf_grad
            is_best_xinfa = is_cur

    # 若出现非推荐心法实测更高（如玩家带了特殊组合），保持以表内推荐组合为参照
    # 3. 核心面板 vs 100% 理论毕业基准对照条（按流派自动定制标签）
    is_bm_small_w = (bm["min_w"] + 240.0) >= (bm["max_w"] + 480.0)
    is_cur_small_w = (cur_panel["min_w"] + 240.0) >= (cur_panel["max_w"] + 480.0)
    is_bash_build = bm["bash"] >= 0.30  # 如鸣金·霆会意大外流

    cur_elem_max = cur_panel[elem_max_key] + cur_panel["max_wx"]
    bm_elem_max = bm["max_elem"] + bm["max_wx"]

    # 汇总当前流派主要增伤区（全武 + 首领 + 主副武器 + 奇术[如基准含奇术增]）
    has_bm_qishu = bm["qishu_dt"] > 0.01
    cur_dmg_sum = cur_panel["all_wu"] + cur_panel["boss_dmg"] + cur_panel["w1_dmg"] + cur_panel["w2_dmg"] + (cur_panel["qishu_dt"] if has_bm_qishu else 0.0)
    bm_dmg_sum = bm["all_wu"] + bm["boss_dmg"] + bm["w1_dmg"] + bm["w2_dmg"] + (bm["qishu_dt"] if has_bm_qishu else 0.0)

    benchmark_bars: list[dict[str, Any]] = [
        {
            "name": "最小外功" if is_bm_small_w else "最大外功",
            "cur_str": f"{cur_panel['min_w']:.1f}" if is_bm_small_w else f"{cur_panel['max_w']:.1f}",
            "bm_str": f"{bm['min_w']:.1f}" if is_bm_small_w else f"{bm['max_w']:.1f}",
            "ratio": (cur_panel["min_w"] / max(1.0, bm["min_w"])) if is_bm_small_w else (cur_panel["max_w"] / max(1.0, bm["max_w"])),
            "tag": "小外顶大外" if is_cur_small_w else "大外主攻",
        },
        {
            "name": "外功穿透",
            "cur_str": f"{cur_panel['w_pen']:.1f}",
            "bm_str": f"{bm['w_pen']:.1f}",
            "ratio": cur_panel["w_pen"] / max(1.0, bm["w_pen"]),
            "tag": f"{elem_name}穿{cur_panel['elem_pen']:.0f}",
        },
        {
            "name": f"{elem_name}+无相上限",
            "cur_str": f"{cur_elem_max:.0f}",
            "bm_str": f"{bm_elem_max:.0f}",
            "ratio": cur_elem_max / max(1.0, bm_elem_max),
            "tag": f"{elem_name}{cur_panel[elem_max_key]:.0f}+无相{cur_panel['max_wx']:.0f}",
        },
    ]

    # 防具定音对照条（牵丝霖无防具增伤定音则略过）
    dy_specs = meta.get("dingyin_cells") or []
    if dy_specs:
        # 多定音槽位（破竹风轻击+老鼠 / 裂石钧派生+蓄力）取合计或主定音
        cur_dy_sum = sum(cur_panel["dingyin_vals"].values())
        bm_dy_sum = sum((bm.get("dingyin_bm") or {}).values()) or 0.3206
        raw_dy_sum = sum(scan["raw_dingyin_by_cell"].values())
        dy_title = dy_specs[0]["label"] if len(dy_specs) == 1 else f"{dy_specs[0]['label'][:2]}/{dy_specs[1]['label'][:2]}定音"
        benchmark_bars.append(
            {
                "name": f"{dy_title}(生效)",
                "cur_str": f"{cur_dy_sum*100:.2f}%",
                "bm_str": f"{bm_dy_sum*100:.2f}%",
                "ratio": cur_dy_sum / max(0.01, bm_dy_sum),
                "tag": f"原始{raw_dy_sum*100:.1f}%×{scan['decay_k']:.3f}",
            }
        )

    benchmark_bars.append(
        {
            "name": "精准率",
            "cur_str": f"{cur_panel['acr']*100:.2f}%",
            "bm_str": f"{min(1.0, bm['acr'])*100:.1f}%",
            "ratio": min(1.05, cur_panel["acr"] / max(0.5, min(1.0, bm["acr"]))),
            "tag": "已满百" if cur_panel["acr"] >= 0.9995 else f"差{(1.0-cur_panel['acr'])*100:.2f}%",
        }
    )

    if is_bash_build:
        benchmark_bars.append(
            {
                "name": "会意 + 直接会意",
                "cur_str": f"{cur_panel['bash']*100:.1f}+{cur_panel['direct_bash']*100:.1f}%",
                "bm_str": f"{bm['bash']*100:.1f}+{bm['direct_bash']*100:.1f}%",
                "ratio": (min(0.4, cur_panel["bash"]) + cur_panel["direct_bash"]) / max(0.05, min(0.4, bm["bash"]) + bm["direct_bash"]),
                "tag": "会意40%满" if cur_panel["bash"] >= 0.3995 else "未满40%",
            }
        )
    else:
        benchmark_bars.append(
            {
                "name": "会心 + 直接会心",
                "cur_str": f"{cur_panel['cri']*100:.1f}+{cur_panel['direct_cri']*100:.1f}%",
                "bm_str": f"{bm['cri']*100:.1f}+{bm['direct_cri']*100:.1f}%",
                "ratio": (min(0.8, cur_panel["cri"]) + cur_panel["direct_cri"]) / max(0.1, min(0.8, bm["cri"]) + bm["direct_cri"]),
                "tag": "黄字80%满" if cur_panel["cri"] >= 0.7995 else "未满80%",
            }
        )

    w1_short = str(meta.get("weapon1_label") or "武1").removesuffix("增")
    w2_short = str(meta.get("weapon2_label") or "武2").removesuffix("增")
    main_w_ch, main_w_val = (
        (w2_short[0], cur_panel["w2_dmg"]) if (bm["w1_dmg"] < 0.005 and bm["w2_dmg"] > 0.005) else (w1_short[0], cur_panel["w1_dmg"])
    )
    dmg_tag = (
        f"首{cur_panel['boss_dmg']*100:.1f} 奇{cur_panel['qishu_dt']*100:.1f}"
        if has_bm_qishu
        else f"全{cur_panel['all_wu']*100:.1f} 首{cur_panel['boss_dmg']*100:.1f} {main_w_ch}{main_w_val*100:.1f}"
    )
    benchmark_bars.append(
        {
            "name": "增伤乘区合计",
            "cur_str": f"{cur_dmg_sum*100:.2f}%",
            "bm_str": f"{bm_dmg_sum*100:.2f}%",
            "ratio": cur_dmg_sum / max(0.01, bm_dmg_sum),
            "tag": dmg_tag,
        }
    )

    # 4. 个性化单条 120 阶满值词条边际收益榜（同时算当前心法 & 推荐心法）
    k = scan["decay_k"]
    g_cur_base = cur_res["grad_rate"]
    g_rec_base = best_cur_grad_pct / 100.0

    # 按流派动态选择最关心的 10 个词条（包含溢出项用于诊断提醒）
    cand_items: list[tuple[str, str, float]] = [
        (f"{w1_short}增伤(满条)" if not has_bm_qishu else "奇术增伤(满条)", "w1_dmg" if not has_bm_qishu else "qishu_dt", AFFIX_FULL_120["weapon_raw"] * k),
        ("首领增伤(满条)", "boss_dmg", AFFIX_FULL_120["boss_raw"] * k),
        ("最小外功(+160.4)", "min_w", AFFIX_FULL_120["min_w"]),
        ("最大外功(+160.4)", "max_w", AFFIX_FULL_120["max_w"]),
        ("全武增效(满条)", "all_wu", AFFIX_FULL_120["all_wu_raw"] * k),
        (f"最大{elem_name}/无相(+90.8)", elem_max_key, AFFIX_FULL_120["elem_max"]),
        (f"最小{elem_name}(+90.8)", elem_min_key, AFFIX_FULL_120["elem_min"]),
        ("精准补满", "acr", max(0.0, 1.0 - cur_panel["acr"])),
        ("会意/势(+1.4%会意)", "bash", AFFIX_FULL_120["bash_shi"]),
        ("黄字会心(+5%生效)", "cri", 0.05),
    ]
    # 若副武器在基准中也有占比（如双刀+绳镖、伞+扇、拳甲+双刀），把全武换成副武或保留最关键项
    if bm["w2_dmg"] > 0.01 and not has_bm_qishu:
        cand_items.insert(1, (f"{w2_short}增伤(满条)", "w2_dmg", AFFIX_FULL_120["weapon_raw"] * k))
        cand_items = cand_items[:10]

    marginal_gains: list[dict[str, Any]] = []
    for cname, fkey, dv in cand_items:
        if cname == "精准补满" and dv < 0.0005:
            dc_pct, dr_pct, status = 0.0, 0.0, "已满"
        else:
            pc = dict(cur_panel)
            pc[fkey] = pc[fkey] + dv
            if fkey == "qishu_dt" and meta.get("qishu_mode") == "split_cells":
                pc["qishu_qt"] = pc["qishu_qt"] + dv
            dc_pct = (_eval_adps_grad(wb, meta, pc, cur_xf_cells, base_xinfa_cells=cur_xf_cells)["grad_rate"] - g_cur_base) * 100.0
            if is_best_xinfa:
                dr_pct = dc_pct
            else:
                dr_pct = (_eval_adps_grad(wb, meta, pc, rec_combo_cells, base_xinfa_cells=cur_xf_cells)["grad_rate"] - g_rec_base) * 100.0

            if abs(dc_pct) < 0.005 and abs(dr_pct) < 0.005:
                status = "已溢出"
            elif dr_pct < -0.01 or dc_pct < -0.01:
                status = "推荐负收益" if dr_pct < -0.01 else "负收益"
            else:
                status = ""

        marginal_gains.append(
            {
                "name": cname,
                "cur_gain_pct": dc_pct,
                "ds_gain_pct": dr_pct,
                "status": status,
            }
        )
    marginal_gains.sort(key=lambda x: (x["cur_gain_pct"], x["ds_gain_pct"]), reverse=True)

    # 5. 智能调律诊断建议
    diagnostics: list[str] = []
    if not is_best_xinfa:
        diff_xf = best_cur_grad_pct - cur_grad_pct
        if diff_xf > 0.2:
            diagnostics.append(
                f"当前心法为「{xf_summary}」，切换竞速推荐「{rec_combo_label}」可直接提升 +{diff_xf:.2f}% 至 {best_cur_grad_pct:.2f}%。"
            )
    if f94_grad_pct - cur_grad_pct >= 0.05:
        cnt_u = len(scan["unfinished_items"])
        diagnostics.append(
            f"身上有 {cnt_u} 条未满承音/定音，全部拉满（94%承音+满定音）可白赚 +{f94_grad_pct - cur_grad_pct:.2f}% 至 {f94_grad_pct:.2f}%。"
        )
    if is_cur_small_w:
        diagnostics.append(
            f"已触发「小外顶大外」机制，最大外功词条收益归零（0.00%）；调律优先堆最小外功、{w1_short}/首领增伤与最大{elem_name}。"
        )
    elif not is_bm_small_w:
        diagnostics.append(
            f"当前流派「{meta['full_name']}」以大外功为主攻方向，最小外功与最大外功均有效，优先补齐高收益增伤与大外功。"
        )

    if is_bash_build:
        if cur_panel["bash"] >= 0.3995:
            diagnostics.append("黄字会意已顶满 40.0% 上限，继续堆普通会意不再提升，可转向最大外功与增伤。")
        else:
            diagnostics.append(f"会意流派当前会意率 {cur_panel['bash']*100:.1f}%（上限 40.0%），优先拉满会意与大外功。")
    elif cur_panel["cri"] >= 0.7995:
        diagnostics.append(
            "黄字会心已顶满 80.0% 上限，继续堆会心词条不增加会心率；精准"
            + ("已满百无需再补。" if cur_panel["acr"] >= 0.9995 else f"仅差 {(1.0-cur_panel['acr'])*100:.2f}% 满百，拉满承音即可补齐。")
        )
    elif cur_panel["acr"] < 0.9995:
        diagnostics.append(f"精准率当前 {cur_panel['acr']*100:.2f}%，差 {(1.0-cur_panel['acr'])*100:.2f}% 满百，补满可消除擦伤损失。")

    suit_def = str(meta.get("suit_default") or "")
    if suit_def and scan["active_suit"] != suit_def:
        diagnostics.append(f"当前识别套装为「{scan['active_suit']}」，{meta['full_name']} 120 阶竞速标配为 4 件「{suit_def}」。")

    return GraduationReport(
        liupai_key=lp_key,
        liupai_full_name=str(meta["full_name"]),
        version_label=str(meta["version"]),
        main_kongfu_name=main_kf,
        sub_kongfu_name=sub_kf,
        active_suit=scan["active_suit"],
        xinfa_names=xinfa_names,
        xinfa_summary=xf_summary,
        recommended_combo_label=rec_combo_label,
        benchmark_adps=float(bm["excel_adps"]),
        decay_k=scan["decay_k"],
        tiaolv_count=scan["tiaolv_count"],
        gold_count=scan["gold_count"],
        avg_ratio_pct=scan["avg_ratio_pct"],
        current_adps=cur_res["adps"],
        current_rdps=cur_res["rdps"],
        current_grad_pct=cur_grad_pct,
        current_zhenqi_pct=cur_res["zhenqi_ratio"] * 100.0,
        has_zhenqi_ratio=bool(meta.get("zhenqi_cell")),
        grade_code=grade_code,
        grade_title=grade_title,
        grade_color=grade_color,
        full94_adps=f94_res["adps"],
        full94_rdps=f94_res["rdps"],
        full94_grad_pct=f94_grad_pct,
        full94_gain_pct=max(0.0, f94_grad_pct - cur_grad_pct),
        is_best_xinfa=is_best_xinfa,
        best_cur_grad_pct=best_cur_grad_pct,
        best_cur_adps=best_cur_adps,
        best_full94_grad_pct=best_full94_grad_pct,
        xinfa_matrix=xinfa_matrix,
        benchmark_bars=benchmark_bars,
        marginal_gains=marginal_gains,
        unfinished_items=scan["unfinished_items"],
        diagnostics=diagnostics[:4],
    )
