"""
打卡模板匹配与学生/群属性识别引擎。

核心能力：
1. 连续相同汉字子串匹配 (Longest Common Chinese Substring)，自动忽略标点、空格、数字及模板占位符 x/X。
2. 关键词 + 有效汉字字数匹配（支持“直播心得／笔记／好评文字”自由文本识别）。
3. 从打卡正文、群昵称或群名中自动提取【年级】与【学生姓名】。
4. 根据群名称自动推断群类型（说题打卡群 / 每日一识年级群 / 综合群）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from member_points.models import (
    ActionType,
    ActivityTemplate,
    CheckinStatus,
    RoomConfig,
    RoomType,
)

_CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fff]+")

_GRADE_RE = re.compile(
    r"((?:[一二三四五六七八九]|[1-9])年级|初[一二三]|高[一二三]|小[一二三四五六])"
)

_GRADE_NORMALIZE: dict[str, str] = {
    "1年级": "一年级",
    "2年级": "二年级",
    "3年级": "三年级",
    "4年级": "四年级",
    "5年级": "五年级",
    "6年级": "六年级",
    "7年级": "七年级",
    "8年级": "八年级",
    "9年级": "九年级",
    "小一": "一年级",
    "小二": "二年级",
    "小三": "三年级",
    "小四": "四年级",
    "小五": "五年级",
    "小六": "六年级",
}

_STUDENT_AFTER_GRADE_RE = re.compile(
    r"(?:(?:[一二三四五六七八九1-9])年级|初[一二三]|高[一二三]|小[一二三四五六])"
    r"[\s\-_·:：，,、]*([\u4e00-\u9fff]{2,4}?)同学"
)
_STUDENT_STANDALONE_RE = re.compile(
    r"(?:^|[，,。；;！!\s｜|])([\u4e00-\u9fff]{2,4}?)同学(?=已分享|[，,。；;\s]|说题|打卡|$)"
)
_INVALID_STUDENT_NAMES = frozenset(
    {"各位", "全体", "所有", "这位", "那位", "其他", "每个", "每位", "咱们", "家里", "宝贝"}
)

# 疑似打卡意图线索词：用于区分“群内日常闲聊（如谢谢/收到）”与“尝试打卡但字数不足5字的未通过记录”
_CHECKIN_INTENT_CUE_RE = re.compile(
    r"(打卡|说题|每日一识|小知识问答|第[一二三四五六七八九十\d]+天|第\d+题|已分享|分享记录|直播心得|直播笔记|听课笔记|听课心得|以至千里|日积跬步)"
)


def extract_chinese(text: str) -> str:
    """提取纯汉字序列（剔除标点、空白、数字、英文字母如模板占位符 x/X）。"""
    if not text:
        return ""
    return "".join(_CHINESE_CHAR_RE.findall(text))


def longest_common_chinese_substring(message_text: str, template_text: str) -> str:
    """
    计算消息与模板之间的最长连续相同汉字子串。
    时间复杂度 O(N*M)，常规群消息长度下耗时 < 0.2ms。
    """
    s1 = extract_chinese(message_text)
    s2 = extract_chinese(template_text)
    if not s1 or not s2:
        return ""

    n = len(s2)
    prev = [0] * (n + 1)
    best_len = 0
    best_end_s1 = 0

    for i, ch1 in enumerate(s1, start=1):
        curr = [0] * (n + 1)
        for j, ch2 in enumerate(s2, start=1):
            if ch1 == ch2:
                val = prev[j - 1] + 1
                curr[j] = val
                if val > best_len:
                    best_len = val
                    best_end_s1 = i
        prev = curr

    if best_len == 0:
        return ""
    return s1[best_end_s1 - best_len : best_end_s1]


def has_checkin_intent(text: str) -> bool:
    """判断未达标文本是否带有打卡意图（避免把普通闲聊“收到/谢谢”塞进待核验明细表）。"""
    if not text:
        return False
    return bool(_CHECKIN_INTENT_CUE_RE.search(text))


def extract_student_and_grade(
    text: str,
    group_nickname: str = "",
    room_grade_hint: str = "",
) -> tuple[str, str]:
    """
    从打卡文本与群昵称中提取 (student_name, grade)。
    提取不到时返回空串，绝不强行编造。
    """
    combined_sources = [text or "", group_nickname or ""]

    grade = ""
    for src in combined_sources:
        m_grade = _GRADE_RE.search(src)
        if m_grade:
            raw_g = m_grade.group(1)
            grade = _GRADE_NORMALIZE.get(raw_g, raw_g)
            break
    if not grade and room_grade_hint:
        grade = _GRADE_NORMALIZE.get(room_grade_hint, room_grade_hint)

    student = ""
    for src in combined_sources:
        m1 = _STUDENT_AFTER_GRADE_RE.search(src)
        if m1 and m1.group(1) not in _INVALID_STUDENT_NAMES:
            student = m1.group(1)
            break
        m2 = _STUDENT_STANDALONE_RE.search(src)
        if m2 and m2.group(1) not in _INVALID_STUDENT_NAMES:
            student = m2.group(1)
            break

    return student, grade


def infer_room_config_from_name(room_id: str, room_name: str) -> RoomConfig:
    """按群名称自动归类群类型并提取群默认年级。"""
    nm = (room_name or "").strip()
    m_grade = _GRADE_RE.search(nm)
    grade_hint = _GRADE_NORMALIZE.get(m_grade.group(1), m_grade.group(1)) if m_grade else ""

    if "说题" in nm or "做学霸" in nm:
        rtype = RoomType.SHUOTI
    elif "每日一识" in nm or grade_hint:
        rtype = RoomType.MEIRIYISHI
    else:
        rtype = RoomType.GENERAL

    return RoomConfig(
        room_id=room_id.strip(),
        room_name=nm,
        room_type=rtype,
        grade_hint=grade_hint,
        is_active=True,
    )


@dataclass
class MatchEvaluation:
    is_candidate: bool             # 是否应生成积分明细记录（False 表示普通闲聊，仅留存在 raw_messages）
    action_type: str
    matched_template: ActivityTemplate | None
    matched_substring: str
    matched_char_count: int
    candidate_status: str          # valid | pending_review | rejected (去重前初判状态)
    candidate_points: int
    reason: str


def evaluate_message_against_templates(
    *,
    text: str,
    has_media: bool,
    has_video: bool = False,
    has_image: bool = False,
    room_type: str,
    biz_date: date,
    templates: list[ActivityTemplate],
) -> MatchEvaluation:
    """
    将单条（或短时间窗合并后的）群消息与当前生效模板集合进行匹配评估。

    规则对齐最新需求文档 (v102)：
    - 说题打卡：10分/次，按照视频个数进行统计（需匹配话术 + 含视频附件；无视频进待核验或重复）；
    - 每日一识：5分/次，每位家长每天最多计1次；
    - 直播分享：10分/次，家长在群内发送截图及话术，同一场次最多计1次（需匹配话术 + 图片附件）；
    - 直播心得：15分/次，按有效直播场次计分，同一场次最多计1次，同样需要图片证明；
    - 纯发图片/视频无匹配文字 -> 进入 pending_review（不自动计分）；
    - 有打卡意图或部分重合但不足阈值（不足5字） -> 进入 rejected/pending_review（不自动计分）；
    - 普通日常闲聊 -> is_candidate=False（仅存 raw_messages，不污染积分明细表）。
    """
    applicable: list[ActivityTemplate] = []
    for tpl in templates:
        if not tpl.is_active:
            continue
        if tpl.applicable_room_types and room_type not in tpl.applicable_room_types:
            continue
        if tpl.valid_date_start and biz_date < tpl.valid_date_start:
            continue
        if tpl.valid_date_end and biz_date > tpl.valid_date_end:
            continue
        applicable.append(tpl)

    clean_text = (text or "").strip()
    msg_chinese = extract_chinese(clean_text)

    best_tpl: ActivityTemplate | None = None
    best_sub = ""
    best_count = 0
    best_passed = False

    for tpl in applicable:
        sub = ""
        cnt = 0
        if tpl.template_text.strip():
            sub = longest_common_chinese_substring(clean_text, tpl.template_text)
            cnt = len(sub)

        # 支持关键词识别（如直播心得/笔记/好评）
        if tpl.keywords and clean_text:
            hit_kws = [kw for kw in tpl.keywords if kw and kw in clean_text]
            if hit_kws:
                kw_cnt = len(msg_chinese)
                if kw_cnt > cnt:
                    cnt = kw_cnt
                    sub = f"[关键词:{hit_kws[0]}] {msg_chinese[:30]}"

        passed = cnt >= max(1, tpl.min_match_chars)
        # 优先选达标模板；同为达标或同为未达标时选匹配字数更多、分值更高者
        if (
            best_tpl is None
            or (passed and not best_passed)
            or (passed == best_passed and (cnt, tpl.points_value) > (best_count, best_tpl.points_value))
        ):
            best_tpl = tpl
            best_sub = sub
            best_count = cnt
            best_passed = passed

    # 1. 达标命中模板
    if best_tpl is not None and best_passed:
        if best_tpl.action_type == ActionType.SHUOTI and best_tpl.require_media and not has_video:
            return MatchEvaluation(
                is_candidate=True,
                action_type=best_tpl.action_type,
                matched_template=best_tpl,
                matched_substring=best_sub,
                matched_char_count=best_count,
                candidate_status=CheckinStatus.PENDING_REVIEW,
                candidate_points=0,
                reason="已命中说题打卡话术，但未附带说题视频，待合并或人工核验",
            )

        if best_tpl.action_type in (ActionType.LIVE_SHARE, ActionType.LIVE_REVIEW) and not has_image:
            return MatchEvaluation(
                is_candidate=True,
                action_type=best_tpl.action_type,
                matched_template=best_tpl,
                matched_substring=best_sub,
                matched_char_count=best_count,
                candidate_status=CheckinStatus.PENDING_REVIEW,
                candidate_points=0,
                reason="文字已命中直播模板，但缺少图片截图证明，待补充或人工核验",
            )

        if best_tpl.require_media and not has_media:
            return MatchEvaluation(
                is_candidate=True,
                action_type=best_tpl.action_type,
                matched_template=best_tpl,
                matched_substring=best_sub,
                matched_char_count=best_count,
                candidate_status=CheckinStatus.PENDING_REVIEW,
                candidate_points=0,
                reason="文字已命中模板，但缺少要求附带的截图或视频，待核验",
            )

        return MatchEvaluation(
            is_candidate=True,
            action_type=best_tpl.action_type,
            matched_template=best_tpl,
            matched_substring=best_sub,
            matched_char_count=best_count,
            candidate_status=CheckinStatus.VALID,
            candidate_points=best_tpl.points_value,
            reason="",
        )

    # 2. 纯图片/视频（或带少量文字的图片/视频）但未达模板阈值 -> 待核验
    if has_media and not clean_text:
        inferred_action = (
            ActionType.SHUOTI
            if (room_type == RoomType.SHUOTI or (has_video and room_type == RoomType.GENERAL))
            else (ActionType.MEIRIYISHI if room_type == RoomType.MEIRIYISHI else ActionType.UNKNOWN)
        )
        return MatchEvaluation(
            is_candidate=True,
            action_type=inferred_action,
            matched_template=None,
            matched_substring="",
            matched_char_count=0,
            candidate_status=CheckinStatus.PENDING_REVIEW,
            candidate_points=0,
            reason="仅发送图片或视频、无匹配打卡文字，待人工核验",
        )

    # 3. 带有打卡意图、或附带媒体、或与模板存在部分连续重合(>=4字)但不足阈值 -> 标记未通过/待核验保留在明细表
    if has_media or best_count >= 4 or has_checkin_intent(clean_text):
        need_chars = best_tpl.min_match_chars if best_tpl is not None else 5
        act = best_tpl.action_type if best_tpl is not None else (
            ActionType.SHUOTI
            if room_type == RoomType.SHUOTI
            else (ActionType.MEIRIYISHI if room_type == RoomType.MEIRIYISHI else ActionType.UNKNOWN)
        )
        status = CheckinStatus.PENDING_REVIEW if has_media else CheckinStatus.REJECTED
        return MatchEvaluation(
            is_candidate=True,
            action_type=act,
            matched_template=best_tpl if best_count > 0 else None,
            matched_substring=best_sub if best_count > 0 else "",
            matched_char_count=best_count,
            candidate_status=status,
            candidate_points=0,
            reason=f"与模板连续匹配字数不足（当前匹配{best_count}字，要求≥{need_chars}字）",
        )

    # 4. 普通群聊消息（如“收到”、“谢谢周老师”）-> 不进入积分明细表
    return MatchEvaluation(
        is_candidate=False,
        action_type=ActionType.UNKNOWN,
        matched_template=None,
        matched_substring="",
        matched_char_count=best_count,
        candidate_status=CheckinStatus.REJECTED,
        candidate_points=0,
        reason="普通群聊非打卡消息",
    )
