"""
核心积分计算、去重状态机、人工复核审计留痕与家长汇总重算引擎。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from member_points.matcher import (
    evaluate_message_against_templates,
    extract_student_and_grade,
)
from member_points.models import (
    ActionType,
    AuditLogEntry,
    CheckinRecord,
    CheckinStatus,
    DedupScope,
    ManualStatus,
    MediaItem,
    ParentProfile,
    ParentRoomSummary,
    RawMessage,
    RoomConfig,
)
from member_points.repository import PointsRepository

TZ_SH = ZoneInfo("Asia/Shanghai")

DEFAULT_ACTION_POINTS: dict[str, int] = {
    ActionType.SHUOTI: 10,
    ActionType.MEIRIYISHI: 5,
    ActionType.LIVE_SHARE: 10,
    ActionType.LIVE_REVIEW: 15,
    ActionType.UNKNOWN: 0,
}

DEFAULT_ACTION_DEDUP_SCOPE: dict[str, str] = {
    ActionType.SHUOTI: DedupScope.PER_VIDEO,
    ActionType.MEIRIYISHI: DedupScope.DAILY,
    ActionType.LIVE_SHARE: DedupScope.LIVE_SESSION,
    ActionType.LIVE_REVIEW: DedupScope.LIVE_SESSION,
}


def is_unverified_sender_id(sender_id: str) -> bool:
    s = (sender_id or "").strip()
    if not s:
        return True
    low = s.lower()
    return low in ("unknown", "anonymous") or low.startswith("unverified:")


def build_summary_title(
    *,
    msg_time: datetime,
    room_name: str,
    action_type: str,
    effective_status: str,
    effective_points: int,
) -> str:
    """生成飞书《积分明细表》第一列可读摘要（用于汇总表双向关联胶囊展示）。"""
    local_dt = msg_time.astimezone(TZ_SH)
    ts_str = local_dt.strftime("%m-%d %H:%M")
    rname = (room_name or "未知群").strip()
    act_label = ActionType.label(action_type)
    if effective_status == CheckinStatus.VALID:
        score_str = f"+{effective_points}分"
    else:
        score_str = f"{CheckinStatus.label(effective_status)}(0分)"
    return f"{ts_str}｜{rname}｜{act_label}｜{score_str}"


def build_base_dedup_key(
    *,
    parent_id: str,
    action_type: str,
    dedup_scope: str,
    biz_date: date,
    live_session_id: int | None,
    matched_template_id: int | None = None,
    primary_msgid: str,
) -> str | None:
    if not action_type or action_type == ActionType.UNKNOWN:
        return None
    if dedup_scope == DedupScope.PER_VIDEO:
        return f"{parent_id}|{action_type}|{biz_date.isoformat()}|vid:{primary_msgid}"
    if dedup_scope == DedupScope.PER_MESSAGE:
        return f"{parent_id}|{action_type}|msg:{primary_msgid}"
    if dedup_scope == DedupScope.LIVE_SESSION:
        # 评论确认：直播一天最多一场、一周1~3场；按场次ID或该场直播专属模板ID跨群跨天去重
        if live_session_id is not None:
            session_part = f"session:{live_session_id}"
        elif matched_template_id is not None:
            session_part = f"tpl:{matched_template_id}"
        else:
            session_part = f"date:{biz_date.isoformat()}"
        return f"{parent_id}|{action_type}|{session_part}"
    return f"{parent_id}|{action_type}|{biz_date.isoformat()}"


class PointsEngine:
    """
    积分业务状态机：
    - 严格使用企微唯一账号 ID 跨群合并家长档案；无法确认唯一 ID 时隔离进待核验；
    - 机器识别列 (auto_*) 与人工复核列 (manual_*) 物理隔离；
    - 任何状态或分值变更均写入不可变审计日志表，并同步刷新家长当日/本周/本月/累计积分。
    """

    def __init__(self, repo: PointsRepository) -> None:
        self.repo = repo

    def upsert_parent_from_message(
        self,
        msg: RawMessage,
        room: RoomConfig,
    ) -> tuple[ParentProfile, bool]:
        """
        根据消息更新或创建家长主档。
        返回 (ParentProfile, identity_unverified)。
        """
        unverified = is_unverified_sender_id(msg.sender_id)
        parent_id = (
            f"unverified:{msg.room_id}:{msg.msgid}"
            if unverified
            else msg.sender_id.strip()
        )

        parent = self.repo.get_parent(parent_id)
        if parent is None:
            parent = ParentProfile(parent_id=parent_id)

        changed = False
        wx_name = (msg.sender_wx_name or "").strip()
        group_nick = (msg.sender_group_nick or "").strip()

        if wx_name and wx_name != parent.wx_nickname:
            if parent.wx_nickname and parent.wx_nickname not in parent.nickname_history:
                parent.nickname_history.append(parent.wx_nickname)
            parent.wx_nickname = wx_name
            changed = True
        if wx_name and wx_name not in parent.nickname_history:
            parent.nickname_history.append(wx_name)
            changed = True

        if group_nick and parent.group_nicknames.get(msg.room_id) != group_nick:
            parent.group_nicknames[msg.room_id] = group_nick
            changed = True

        if msg.room_id and msg.room_id not in parent.joined_room_ids:
            parent.joined_room_ids.append(msg.room_id)
            changed = True

        rname = (msg.room_name or room.room_name).strip()
        if rname and rname not in parent.joined_room_names:
            parent.joined_room_names.append(rname)
            changed = True

        student, grade = extract_student_and_grade(
            msg.text_content, group_nick, room.grade_hint
        )
        if student and not parent.student_name:
            parent.student_name = student
            changed = True
        if grade and not parent.grade:
            parent.grade = grade
            changed = True

        if changed or parent.feishu_summary_record_id is None:
            parent.feishu_need_sync = True
            self.repo.save_parent(parent)

        return parent, unverified

    def evaluate_and_record_checkin(
        self,
        *,
        msg: RawMessage,
        room: RoomConfig,
        parent: ParentProfile,
        identity_unverified: bool,
        extra_media: list[MediaItem] | None = None,
        related_msgids: list[str] | None = None,
        existing_record: CheckinRecord | None = None,
        reference_date: date | None = None,
    ) -> CheckinRecord | None:
        """
        对单条（或时间窗合并后的）消息执行模板匹配、去重判定、落库及家长积分重算。
        若判定为普通闲聊（非打卡候选）且无 existing_record，返回 None。
        """
        templates = self.repo.list_active_templates()
        all_media = list(existing_record.media_attachments) if existing_record else []
        seen_sdk_ids = {m.sdkfileid for m in all_media if m.sdkfileid}
        for item in [*(msg.media_items or []), *(extra_media or [])]:
            if not item.sdkfileid or item.sdkfileid not in seen_sdk_ids:
                all_media.append(item)
                if item.sdkfileid:
                    seen_sdk_ids.add(item.sdkfileid)

        combined_text = (
            msg.text_content.strip()
            if msg.text_content.strip()
            else (existing_record.raw_text if existing_record else "")
        )
        videos_attached = [m for m in all_media if m.media_type == "video"]

        eval_res = evaluate_message_against_templates(
            text=combined_text,
            has_media=len(all_media) > 0,
            has_video=len(videos_attached) > 0,
            has_image=any(item.media_type == "image" for item in all_media),
            room_type=room.room_type,
            biz_date=msg.biz_date,
            templates=templates,
        )

        if not eval_res.is_candidate and existing_record is None:
            return None

        tpl = eval_res.matched_template
        action_type = eval_res.action_type
        activity_title = (tpl.title if tpl and tpl.title else ActionType.label(action_type))
        live_session_id = tpl.live_session_id if tpl else None
        dedup_scope = (
            tpl.dedup_scope
            if tpl
            else DEFAULT_ACTION_DEDUP_SCOPE.get(action_type, DedupScope.DAILY)
        )
        primary_msgid = existing_record.primary_msgid if existing_record else msg.msgid

        dedup_key = build_base_dedup_key(
            parent_id=parent.parent_id,
            action_type=action_type,
            dedup_scope=dedup_scope,
            biz_date=msg.biz_date,
            live_session_id=live_session_id,
            matched_template_id=tpl.id if tpl else None,
            primary_msgid=primary_msgid,
        )

        auto_status = eval_res.candidate_status
        auto_points = eval_res.candidate_points
        auto_reason = eval_res.reason

        # 跨群身份无法确认时，强制进入待核验，不自动计分
        if identity_unverified:
            auto_status = CheckinStatus.PENDING_REVIEW
            auto_points = 0
            auto_reason = "跨群家长唯一账号ID无法确认，待人工核验"
        elif action_type == ActionType.SHUOTI and dedup_scope == DedupScope.PER_VIDEO and tpl is not None:
            # 按视频个数统计（说题打卡 v102 规则）：发几个新视频算几次；重复发同一视频或重复发无视频话术记为重复
            exclude_id = existing_record.id if existing_record else None
            prior_same_day = [
                r
                for r in self.repo.list_checkins_for_parent(parent.parent_id)
                if r.biz_date == msg.biz_date
                and r.action_type == action_type
                and r.effective_status == CheckinStatus.VALID
                and (exclude_id is None or r.id != exclude_id)
            ]
            used_video_keys: set[str] = set()
            for pr in prior_same_day:
                for vm in pr.media_attachments:
                    if vm.media_type == "video":
                        vkey = (vm.md5 or vm.sdkfileid).strip()
                        if vkey:
                            used_video_keys.add(vkey)

            if eval_res.matched_char_count >= tpl.min_match_chars:
                new_video_keys: list[str] = []
                for vm in videos_attached:
                    vkey = (vm.md5 or vm.sdkfileid).strip()
                    if vkey and vkey not in used_video_keys and vkey not in new_video_keys:
                        new_video_keys.append(vkey)
                    elif not vkey:
                        new_video_keys.append(f"anon_vid_{len(new_video_keys)}")

                if new_video_keys:
                    auto_status = CheckinStatus.VALID
                    auto_points = len(new_video_keys) * tpl.points_value
                    auto_reason = (
                        f"按有效说题视频数计分：{len(new_video_keys)}个视频 × {tpl.points_value}分"
                        if len(new_video_keys) > 1
                        else ""
                    )
                elif videos_attached:
                    auto_status = CheckinStatus.DUPLICATE
                    auto_points = 0
                    auto_reason = "该说题视频文件今日已计过分，同一视频重复发送记为重复"
                elif prior_same_day:
                    auto_status = CheckinStatus.DUPLICATE
                    auto_points = 0
                    auto_reason = "今日已有有效说题打卡，重复发送模板话术且无新视频，记为重复"
                else:
                    auto_status = CheckinStatus.PENDING_REVIEW
                    auto_points = 0
                    auto_reason = "已命中说题打卡话术，尚未收到说题视频，待合并或人工核验"
        elif auto_status == CheckinStatus.VALID and dedup_key is not None:
            occupied = self.repo.find_valid_checkin_by_dedup_key(
                dedup_key,
                exclude_checkin_id=existing_record.id if existing_record else None,
            )
            if occupied is not None:
                auto_status = CheckinStatus.DUPLICATE
                auto_points = 0
                auto_reason = f"同一计分周期内已有有效打卡(记录#{occupied.id})，本条记为重复"

        display_nick = (
            msg.sender_group_nick.strip()
            or msg.sender_wx_name.strip()
            or parent.wx_nickname
        )
        rname = (msg.room_name or room.room_name).strip()

        if existing_record is None:
            effective_status = auto_status
            effective_points = auto_points if effective_status == CheckinStatus.VALID else 0
            summary_title = build_summary_title(
                msg_time=msg.msg_time,
                room_name=rname,
                action_type=action_type,
                effective_status=effective_status,
                effective_points=effective_points,
            )
            rec = CheckinRecord(
                id=None,
                summary_title=summary_title,
                parent_id=parent.parent_id,
                display_nickname=display_nick,
                student_name_snapshot=parent.student_name,
                grade_snapshot=parent.grade,
                room_id=msg.room_id,
                room_name=rname,
                biz_date=msg.biz_date,
                live_session_id=live_session_id,
                msg_time=msg.msg_time,
                primary_msgid=primary_msgid,
                related_msgids=list(related_msgids or []),
                raw_text=combined_text,
                media_attachments=all_media,
                action_type=action_type,
                activity_title=activity_title,
                matched_template_id=tpl.id if tpl else None,
                matched_template_text=tpl.template_text if tpl else "",
                matched_substring=eval_res.matched_substring,
                matched_char_count=eval_res.matched_char_count,
                auto_status=auto_status,
                auto_points=auto_points,
                auto_reason=auto_reason,
                manual_status=ManualStatus.NONE,
                dedup_key=dedup_key,
                effective_status=effective_status,
                effective_points=effective_points,
                feishu_need_sync=True,
            )
            rec = self.repo.save_checkin(rec)
        else:
            rec = existing_record
            old_eff_status = rec.effective_status
            old_eff_points = rec.effective_points

            rec.raw_text = combined_text
            rec.media_attachments = all_media
            for rmid in related_msgids or []:
                if rmid and rmid != rec.primary_msgid and rmid not in rec.related_msgids:
                    rec.related_msgids.append(rmid)

            rec.action_type = action_type
            rec.activity_title = activity_title
            rec.live_session_id = live_session_id
            rec.matched_template_id = tpl.id if tpl else None
            rec.matched_template_text = tpl.template_text if tpl else ""
            rec.matched_substring = eval_res.matched_substring
            rec.matched_char_count = eval_res.matched_char_count
            rec.auto_status = auto_status
            rec.auto_points = auto_points
            rec.auto_reason = auto_reason
            if rec.manual_status == ManualStatus.NONE:
                rec.dedup_key = dedup_key
                rec.effective_status = auto_status
                rec.effective_points = (
                    auto_points if auto_status == CheckinStatus.VALID else 0
                )
            rec.summary_title = build_summary_title(
                msg_time=rec.msg_time,
                room_name=rec.room_name,
                action_type=rec.action_type,
                effective_status=rec.effective_status,
                effective_points=rec.effective_points,
            )
            rec.feishu_need_sync = True
            rec = self.repo.save_checkin(rec)

            if (old_eff_status, old_eff_points) != (rec.effective_status, rec.effective_points):
                self.repo.append_audit_log(
                    AuditLogEntry(
                        id=None,
                        checkin_id=rec.id or 0,
                        parent_id=rec.parent_id,
                        change_source="rule_recalc",
                        old_effective_status=old_eff_status,
                        new_effective_status=rec.effective_status,
                        old_effective_points=old_eff_points,
                        new_effective_points=rec.effective_points,
                        old_manual_status=rec.manual_status,
                        new_manual_status=rec.manual_status,
                        reason="合并短时间窗分条消息后自动重判",
                    )
                )

        self.recalculate_parent_summary(
            parent.parent_id, reference_date=reference_date or msg.biz_date
        )
        return rec

    def apply_manual_review(
        self,
        *,
        checkin_id: int,
        manual_status: str,
        manual_points: int | None = None,
        reason: str = "",
        operator_name: str = "运营人工",
        operator_id: str = "",
        operated_at: datetime | None = None,
        reference_date: date | None = None,
    ) -> CheckinRecord:
        """
        处理运营在飞书多维表格（或后台）提交的人工复核裁决：
        1. 绝不修改机器列 (auto_*)，只更新人工列 (manual_*) 与生效列 (effective_*)；
        2. 自动处理同一去重键冲突退位 / 释放卡位后的顺位补位；
        3. 追加写入不可变审计日志表 point_audit_logs，并回写可读历史流水文本；
        4. 自动重算该家长汇总积分并标记飞书待同步。
        """
        rec = self.repo.get_checkin_by_id(checkin_id)
        if rec is None:
            raise ValueError(f"未找到积分明细记录 checkin_id={checkin_id}")

        now_dt = operated_at or datetime.now(TZ_SH)
        old_eff_status = rec.effective_status
        old_eff_points = rec.effective_points
        old_manual_status = rec.manual_status

        base_dedup = (
            rec.dedup_key.split("|manual_override:")[0]
            if rec.dedup_key
            else build_base_dedup_key(
                parent_id=rec.parent_id,
                action_type=rec.action_type,
                dedup_scope=DEFAULT_ACTION_DEDUP_SCOPE.get(rec.action_type, DedupScope.DAILY),
                biz_date=rec.biz_date,
                live_session_id=rec.live_session_id,
                matched_template_id=rec.matched_template_id,
                primary_msgid=rec.primary_msgid,
            )
        )

        target_eff_status = rec.effective_status
        target_eff_points = rec.effective_points
        target_dedup_key = base_dedup

        if manual_status == ManualStatus.APPROVED:
            pts = (
                manual_points
                if (manual_points is not None and manual_points > 0)
                else (
                    rec.auto_points
                    if rec.auto_points > 0
                    else DEFAULT_ACTION_POINTS.get(rec.action_type, 10)
                )
            )
            if base_dedup is not None:
                conflict = self.repo.find_valid_checkin_by_dedup_key(
                    base_dedup, exclude_checkin_id=rec.id
                )
                if conflict is not None:
                    if conflict.manual_status == ManualStatus.NONE:
                        # 人工通过优先于机器自动占坑，将旧自动记录退为重复
                        self._demote_conflict_to_duplicate(
                            conflict, f"同周期记录#{rec.id}经人工复核通过，本条自动退为重复", now_dt
                        )
                    else:
                        # 若已存在另一条人工确认有效的记录，使用独立人工豁免键共存
                        target_dedup_key = f"{base_dedup}|manual_override:{rec.id}"
            target_eff_status = CheckinStatus.VALID
            target_eff_points = pts

        elif manual_status == ManualStatus.ADJUSTED:
            pts = int(manual_points or 0)
            if pts > 0:
                if base_dedup is not None:
                    conflict = self.repo.find_valid_checkin_by_dedup_key(
                        base_dedup, exclude_checkin_id=rec.id
                    )
                    if conflict is not None:
                        target_dedup_key = f"{base_dedup}|manual_override:{rec.id}"
                target_eff_status = CheckinStatus.VALID
                target_eff_points = pts
            else:
                target_eff_status = CheckinStatus.REJECTED
                target_eff_points = 0

        elif manual_status == ManualStatus.REJECTED:
            target_eff_status = CheckinStatus.REJECTED
            target_eff_points = 0

        elif manual_status == ManualStatus.NONE:
            # 撤销人工干预，恢复为机器初判
            if rec.auto_status == CheckinStatus.VALID and base_dedup is not None:
                conflict = self.repo.find_valid_checkin_by_dedup_key(
                    base_dedup, exclude_checkin_id=rec.id
                )
                if conflict is not None:
                    target_eff_status = CheckinStatus.DUPLICATE
                    target_eff_points = 0
                else:
                    target_eff_status = CheckinStatus.VALID
                    target_eff_points = rec.auto_points
            else:
                target_eff_status = rec.auto_status
                target_eff_points = (
                    rec.auto_points if rec.auto_status == CheckinStatus.VALID else 0
                )
        else:
            raise ValueError(f"未知的 manual_status: {manual_status!r}")

        rec.manual_status = manual_status
        rec.manual_points = manual_points
        rec.manual_reason = (reason or "").strip()
        rec.manual_operator_id = (operator_id or "").strip()
        rec.manual_operator_name = (operator_name or "运营人工").strip()
        rec.manual_updated_at = now_dt
        rec.dedup_key = target_dedup_key
        rec.effective_status = target_eff_status
        rec.effective_points = target_eff_points
        rec.summary_title = build_summary_title(
            msg_time=rec.msg_time,
            room_name=rec.room_name,
            action_type=rec.action_type,
            effective_status=rec.effective_status,
            effective_points=rec.effective_points,
        )
        rec.feishu_need_sync = True
        rec = self.repo.save_checkin(rec)

        # 写入不可变审计日志并刷新历史流水摘要文本
        self.repo.append_audit_log(
            AuditLogEntry(
                id=None,
                checkin_id=rec.id or 0,
                parent_id=rec.parent_id,
                change_source="feishu_manual",
                old_effective_status=old_eff_status,
                new_effective_status=rec.effective_status,
                old_effective_points=old_eff_points,
                new_effective_points=rec.effective_points,
                old_manual_status=old_manual_status,
                new_manual_status=rec.manual_status,
                reason=rec.manual_reason,
                operator_id=rec.manual_operator_id,
                operator_name=rec.manual_operator_name,
                created_at=now_dt,
            )
        )
        rec.audit_history_text = self._build_audit_history_text(rec.id or 0)
        rec = self.repo.save_checkin(rec)

        # 如果原本占坑的有效记录被人工驳回，检查同周期是否有因重复被压制的候选可自动递补
        if (
            old_eff_status == CheckinStatus.VALID
            and rec.effective_status != CheckinStatus.VALID
            and base_dedup is not None
        ):
            self._promote_next_duplicate_if_eligible(base_dedup, now_dt)

        self.recalculate_parent_summary(
            rec.parent_id, reference_date=reference_date or rec.biz_date
        )
        return rec

    def handle_message_revoke(
        self,
        *,
        target_msgid: str,
        revoke_msgid: str,
        revoked_at: datetime,
        reference_date: date | None = None,
    ) -> CheckinRecord | None:
        """家长撤回群消息后自动联动回滚积分（若该记录已被运营人工锁死则保留人工结论并留痕）。"""
        revoked = self.repo.mark_raw_message_revoked(target_msgid, revoke_msgid, revoked_at)
        rec = self.repo.get_checkin_by_message(target_msgid)
        if rec is None:
            return None

        old_eff_status = rec.effective_status
        old_eff_points = rec.effective_points
        base_dedup = rec.dedup_key

        if rec.primary_msgid == target_msgid:
            rec.auto_status = CheckinStatus.REJECTED
            rec.auto_points = 0
            rec.auto_reason = "家长已撤回原群消息"
        else:
            # 分条发送的直播截图撤回后，只有仍有其他未撤回图片时才保留机器计分。
            if rec.action_type not in (ActionType.LIVE_SHARE, ActionType.LIVE_REVIEW) or revoked is None:
                return None
            revoked_images = {
                item.sdkfileid for item in revoked.media_items if item.media_type == "image"
            }
            if not revoked_images:
                return None
            remaining_images: set[str] = set()
            for msgid in (rec.primary_msgid, *rec.related_msgids):
                raw = self.repo.get_raw_message(msgid)
                if raw is not None and not raw.is_revoked:
                    remaining_images.update(
                        item.sdkfileid for item in raw.media_items if item.media_type == "image"
                    )
            rec.media_attachments = [
                item for item in rec.media_attachments
                if item.media_type != "image"
                or item.sdkfileid not in revoked_images
                or item.sdkfileid in remaining_images
            ]
            if not any(item.media_type == "image" for item in rec.media_attachments):
                rec.auto_status = CheckinStatus.PENDING_REVIEW
                rec.auto_points = 0
                rec.auto_reason = "直播截图已撤回，待补充或人工核验"

        if rec.manual_status == ManualStatus.NONE:
            rec.effective_status = rec.auto_status
            rec.effective_points = rec.auto_points if rec.auto_status == CheckinStatus.VALID else 0
            rec.summary_title = build_summary_title(
                msg_time=rec.msg_time,
                room_name=rec.room_name,
                action_type=rec.action_type,
                effective_status=rec.effective_status,
                effective_points=rec.effective_points,
            )

        rec.feishu_need_sync = True
        rec = self.repo.save_checkin(rec)

        self.repo.append_audit_log(
            AuditLogEntry(
                id=None,
                checkin_id=rec.id or 0,
                parent_id=rec.parent_id,
                change_source="wecom_revoke",
                old_effective_status=old_eff_status,
                new_effective_status=rec.effective_status,
                old_effective_points=old_eff_points,
                new_effective_points=rec.effective_points,
                old_manual_status=rec.manual_status,
                new_manual_status=rec.manual_status,
                reason=f"原消息被发送者撤回 (revoke_msgid={revoke_msgid})",
                operator_name="系统自动(撤回联动)",
                created_at=revoked_at,
            )
        )
        rec.audit_history_text = self._build_audit_history_text(rec.id or 0)
        rec = self.repo.save_checkin(rec)

        if (
            old_eff_status == CheckinStatus.VALID
            and rec.effective_status != CheckinStatus.VALID
            and base_dedup is not None
        ):
            self._promote_next_duplicate_if_eligible(base_dedup, revoked_at)

        self.recalculate_parent_summary(
            rec.parent_id, reference_date=reference_date or rec.biz_date
        )
        return rec

    def _demote_conflict_to_duplicate(
        self, conflict: CheckinRecord, reason: str, now_dt: datetime
    ) -> None:
        old_s, old_p = conflict.effective_status, conflict.effective_points
        conflict.auto_status = CheckinStatus.DUPLICATE
        conflict.auto_points = 0
        conflict.auto_reason = reason
        conflict.effective_status = CheckinStatus.DUPLICATE
        conflict.effective_points = 0
        conflict.summary_title = build_summary_title(
            msg_time=conflict.msg_time,
            room_name=conflict.room_name,
            action_type=conflict.action_type,
            effective_status=conflict.effective_status,
            effective_points=conflict.effective_points,
        )
        conflict.feishu_need_sync = True
        self.repo.save_checkin(conflict)
        self.repo.append_audit_log(
            AuditLogEntry(
                id=None,
                checkin_id=conflict.id or 0,
                parent_id=conflict.parent_id,
                change_source="rule_recalc",
                old_effective_status=old_s,
                new_effective_status=conflict.effective_status,
                old_effective_points=old_p,
                new_effective_points=conflict.effective_points,
                reason=reason,
                operator_name="系统去重协调",
                created_at=now_dt,
            )
        )
        conflict.audit_history_text = self._build_audit_history_text(conflict.id or 0)
        self.repo.save_checkin(conflict)

    def _promote_next_duplicate_if_eligible(self, dedup_key: str, now_dt: datetime) -> None:
        if self.repo.find_valid_checkin_by_dedup_key(dedup_key) is not None:
            return
        candidates = self.repo.list_checkins_by_dedup_key(dedup_key)
        for cand in candidates:
            if (
                cand.manual_status == ManualStatus.NONE
                and cand.auto_status == CheckinStatus.DUPLICATE
            ):
                raw = self.repo.get_raw_message(cand.primary_msgid)
                if raw is not None and raw.is_revoked:
                    continue
                if cand.action_type in (ActionType.LIVE_SHARE, ActionType.LIVE_REVIEW) and not any(
                    item.media_type == "image" for item in cand.media_attachments
                ):
                    continue
                pts = DEFAULT_ACTION_POINTS.get(cand.action_type, 10)
                if cand.matched_template_id is not None:
                    for t in self.repo.list_active_templates():
                        if t.id == cand.matched_template_id:
                            pts = t.points_value
                            break
                old_s, old_p = cand.effective_status, cand.effective_points
                cand.auto_status = CheckinStatus.VALID
                cand.auto_points = pts
                cand.auto_reason = "前序占坑记录被撤回或驳回，本条顺位递补生效"
                cand.effective_status = CheckinStatus.VALID
                cand.effective_points = pts
                cand.summary_title = build_summary_title(
                    msg_time=cand.msg_time,
                    room_name=cand.room_name,
                    action_type=cand.action_type,
                    effective_status=cand.effective_status,
                    effective_points=cand.effective_points,
                )
                cand.feishu_need_sync = True
                self.repo.save_checkin(cand)
                self.repo.append_audit_log(
                    AuditLogEntry(
                        id=None,
                        checkin_id=cand.id or 0,
                        parent_id=cand.parent_id,
                        change_source="rule_recalc",
                        old_effective_status=old_s,
                        new_effective_status=cand.effective_status,
                        old_effective_points=old_p,
                        new_effective_points=cand.effective_points,
                        reason=cand.auto_reason,
                        operator_name="系统自动递补",
                        created_at=now_dt,
                    )
                )
                cand.audit_history_text = self._build_audit_history_text(cand.id or 0)
                self.repo.save_checkin(cand)
                break

    def _build_audit_history_text(self, checkin_id: int) -> str:
        logs = self.repo.list_audit_logs_for_checkin(checkin_id)
        lines: list[str] = []
        for lg in logs:
            ts = (
                lg.created_at.astimezone(TZ_SH).strftime("%m-%d %H:%M")
                if lg.created_at
                else ""
            )
            who = lg.operator_name or lg.change_source
            old_lbl = CheckinStatus.label(lg.old_effective_status or "")
            new_lbl = CheckinStatus.label(lg.new_effective_status)
            old_p = lg.old_effective_points if lg.old_effective_points is not None else 0
            reason_part = f"（原因：{lg.reason}）" if lg.reason else ""
            lines.append(
                f"[{ts}] {who}：{old_lbl}({old_p}分) → {new_lbl}({lg.new_effective_points}分){reason_part}"
            )
        return "\n".join(lines)

    def recalculate_parent_summary(
        self, parent_id: str, *, reference_date: date | None = None
    ) -> ParentProfile:
        """
        全量重算指定家长的各项有效打卡次数、分项积分、当日/本周/本月/累计总积分与来源摘要。
        """
        parent = self.repo.get_parent(parent_id)
        if parent is None:
            parent = ParentProfile(parent_id=parent_id)

        ref_date = reference_date or datetime.now(TZ_SH).date()
        ref_iso_year, ref_iso_week, _ = ref_date.isocalendar()

        records = self.repo.list_checkins_for_parent(parent_id)
        valid_records = [
            r for r in records if r.effective_status == CheckinStatus.VALID and r.effective_points > 0
        ]

        shuoti_c = shuoti_p = 0
        meiri_c = meiri_p = 0
        share_c = share_p = 0
        review_c = review_p = 0
        today_p = week_p = month_p = total_p = 0
        last_dt: datetime | None = None
        source_lines: list[str] = []

        for r in valid_records:
            pts = r.effective_points
            total_p += pts
            if r.action_type == ActionType.SHUOTI:
                shuoti_c += max(1, pts // 10)
                shuoti_p += pts
            elif r.action_type == ActionType.MEIRIYISHI:
                meiri_c += 1
                meiri_p += pts
            elif r.action_type == ActionType.LIVE_SHARE:
                share_c += 1
                share_p += pts
            elif r.action_type == ActionType.LIVE_REVIEW:
                review_c += 1
                review_p += pts

            if r.biz_date == ref_date:
                today_p += pts
            ry, rw, _ = r.biz_date.isocalendar()
            if (ry, rw) == (ref_iso_year, ref_iso_week):
                week_p += pts
            if (r.biz_date.year, r.biz_date.month) == (ref_date.year, ref_date.month):
                month_p += pts

            if last_dt is None or r.msg_time > last_dt:
                last_dt = r.msg_time

            # 对齐需求文档第 2 节示例格式：“说题打卡群｜说题打卡｜10分”
            source_lines.append(
                f"{r.room_name or r.room_id}｜{ActionType.label(r.action_type)}｜{pts}分"
            )

        parent.shuoti_count = shuoti_c
        parent.shuoti_points = shuoti_p
        parent.meiriyishi_count = meiri_c
        parent.meiriyishi_points = meiri_p
        parent.live_share_count = share_c
        parent.live_share_points = share_p
        parent.live_review_count = review_c
        parent.live_review_points = review_p

        parent.today_points = today_p
        parent.week_points = week_p
        parent.month_points = month_p
        parent.total_points = total_p
        # 展示最近 50 条有效来源明细，避免超长
        parent.points_source_summary = "\n".join(source_lines[-50:])
        parent.last_checkin_at = last_dt
        parent.feishu_need_sync = True

        self.repo.save_parent(parent)
        self._recalculate_parent_room_summaries(
            parent, records, ref_date=ref_date
        )
        return parent

    def backfill_parent_room_summaries(
        self, *, reference_date: date | None = None
    ) -> dict[str, int]:
        """基于现有 checkin_records 全量回填分群家长积分汇总（不改动家长总表与明细表同步状态）。"""
        ref_date = reference_date or datetime.now(TZ_SH).date()
        parent_ids = self.repo.list_parent_ids_with_checkins()
        total_rows = 0
        scored_rows = 0
        for pid in parent_ids:
            parent = self.repo.get_parent(pid) or ParentProfile(parent_id=pid)
            records = self.repo.list_checkins_for_parent(pid)
            summaries = self._recalculate_parent_room_summaries(
                parent, records, ref_date=ref_date
            )
            total_rows += len(summaries)
            scored_rows += sum(1 for s in summaries if s.total_points > 0)
        return {
            "parents_scanned": len(parent_ids),
            "parent_room_rows": total_rows,
            "scored_parent_room_rows": scored_rows,
        }

    def _recalculate_parent_room_summaries(
        self,
        parent: ParentProfile,
        records: list[CheckinRecord],
        *,
        ref_date: date,
    ) -> list[ParentRoomSummary]:
        """按 (家长, 群) 粒度独立重算每个群内获得的积分，绝不混入其他群积分。"""
        ref_iso_year, ref_iso_week, _ = ref_date.isocalendar()
        existing_by_room = {
            s.room_id: s
            for s in self.repo.list_parent_room_summaries_for_parent(parent.parent_id)
        }
        room_ids = sorted(
            {r.room_id for r in records if r.room_id} | set(existing_by_room.keys())
        )
        if not room_ids:
            return []

        active_rooms = self.repo.get_active_rooms()
        out: list[ParentRoomSummary] = []

        for rid in room_ids:
            room_records = [r for r in records if r.room_id == rid]
            valid_room_records = [
                r
                for r in room_records
                if r.effective_status == CheckinStatus.VALID and r.effective_points > 0
            ]
            existing = existing_by_room.get(rid)

            shuoti_c = shuoti_p = 0
            meiri_c = meiri_p = 0
            share_c = share_p = 0
            review_c = review_p = 0
            today_p = week_p = month_p = total_p = 0
            last_dt: datetime | None = None
            source_lines: list[str] = []

            for r in valid_room_records:
                pts = r.effective_points
                total_p += pts
                if r.action_type == ActionType.SHUOTI:
                    shuoti_c += max(1, pts // 10)
                    shuoti_p += pts
                elif r.action_type == ActionType.MEIRIYISHI:
                    meiri_c += 1
                    meiri_p += pts
                elif r.action_type == ActionType.LIVE_SHARE:
                    share_c += 1
                    share_p += pts
                elif r.action_type == ActionType.LIVE_REVIEW:
                    review_c += 1
                    review_p += pts

                if r.biz_date == ref_date:
                    today_p += pts
                ry, rw, _ = r.biz_date.isocalendar()
                if (ry, rw) == (ref_iso_year, ref_iso_week):
                    week_p += pts
                if (r.biz_date.year, r.biz_date.month) == (ref_date.year, ref_date.month):
                    month_p += pts

                if last_dt is None or r.msg_time > last_dt:
                    last_dt = r.msg_time

                local_ts = r.msg_time.astimezone(TZ_SH).strftime("%m-%d %H:%M")
                source_lines.append(
                    f"{local_ts}｜{ActionType.label(r.action_type)}｜+{pts}分"
                )

            room_name = next(
                (r.room_name.strip() for r in reversed(room_records) if r.room_name.strip()),
                "",
            )
            if not room_name and existing and existing.room_name:
                room_name = existing.room_name
            if not room_name and rid in active_rooms:
                room_name = active_rooms[rid].room_name

            group_nick = (parent.group_nicknames.get(rid) or "").strip()
            if not group_nick:
                group_nick = next(
                    (
                        r.display_nickname.strip()
                        for r in reversed(room_records)
                        if r.display_nickname.strip()
                    ),
                    "",
                )
            display_nickname = group_nick or parent.wx_nickname or parent.parent_id

            need_sync = bool(
                total_p > 0
                or (existing is not None and existing.feishu_room_summary_record_id is not None)
            )
            summary = ParentRoomSummary(
                parent_id=parent.parent_id,
                room_id=rid,
                room_name=room_name,
                display_nickname=display_nickname,
                wx_nickname=parent.wx_nickname,
                student_name=parent.student_name,
                grade=parent.grade,
                shuoti_count=shuoti_c,
                shuoti_points=shuoti_p,
                meiriyishi_count=meiri_c,
                meiriyishi_points=meiri_p,
                live_share_count=share_c,
                live_share_points=share_p,
                live_review_count=review_c,
                live_review_points=review_p,
                today_points=today_p,
                week_points=week_p,
                month_points=month_p,
                total_points=total_p,
                points_source_summary="\n".join(source_lines[-50:]),
                last_checkin_at=last_dt,
                feishu_room_summary_record_id=(
                    existing.feishu_room_summary_record_id if existing else None
                ),
                feishu_need_sync=need_sync,
                feishu_synced_at=existing.feishu_synced_at if existing else None,
            )
            self.repo.save_parent_room_summary(summary)
            out.append(summary)

        return out

    def refresh_stale_period_summaries(
        self, *, reference_date: date | None = None
    ) -> int:
        """
        跨天/跨周自动滚动检查：
        对当前 today_points > 0 或 week_points > 0 的家长（及分群积分行）按最新自然日 (reference_date) 校验周期积分；
        仅当周期积分确实发生变化（如过零点后昨日的“当日积分”应归零、周一过零点后上周的“本周积分”应归零）时，
        才落库并置 feishu_need_sync=True，平时无变化不产生任何多余飞书 API 调用。
        """
        ref_date = reference_date or datetime.now(TZ_SH).date()
        ref_iso_year, ref_iso_week, _ = ref_date.isocalendar()
        candidates = self.repo.list_parents_with_period_points()
        refreshed = 0
        records_cache: dict[str, list[CheckinRecord]] = {}

        for parent in candidates:
            records = self.repo.list_checkins_for_parent(parent.parent_id)
            records_cache[parent.parent_id] = records
            valid_records = [
                r
                for r in records
                if r.effective_status == CheckinStatus.VALID and r.effective_points > 0
            ]
            today_p = 0
            week_p = 0
            month_p = 0
            for r in valid_records:
                pts = r.effective_points
                if r.biz_date == ref_date:
                    today_p += pts
                ry, rw, _ = r.biz_date.isocalendar()
                if (ry, rw) == (ref_iso_year, ref_iso_week):
                    week_p += pts
                if (r.biz_date.year, r.biz_date.month) == (ref_date.year, ref_date.month):
                    month_p += pts

            if (
                today_p != parent.today_points
                or week_p != parent.week_points
                or month_p != parent.month_points
            ):
                parent.today_points = today_p
                parent.week_points = week_p
                parent.month_points = month_p
                parent.feishu_need_sync = True
                self.repo.save_parent(parent)
                refreshed += 1

        room_candidates = self.repo.list_parent_rooms_with_period_points()
        for summary in room_candidates:
            records = records_cache.get(summary.parent_id)
            if records is None:
                records = self.repo.list_checkins_for_parent(summary.parent_id)
                records_cache[summary.parent_id] = records
            valid_room_records = [
                r
                for r in records
                if r.room_id == summary.room_id
                and r.effective_status == CheckinStatus.VALID
                and r.effective_points > 0
            ]
            today_p = 0
            week_p = 0
            month_p = 0
            for r in valid_room_records:
                pts = r.effective_points
                if r.biz_date == ref_date:
                    today_p += pts
                ry, rw, _ = r.biz_date.isocalendar()
                if (ry, rw) == (ref_iso_year, ref_iso_week):
                    week_p += pts
                if (r.biz_date.year, r.biz_date.month) == (ref_date.year, ref_date.month):
                    month_p += pts

            if (
                today_p != summary.today_points
                or week_p != summary.week_points
                or month_p != summary.month_points
            ):
                summary.today_points = today_p
                summary.week_points = week_p
                summary.month_points = month_p
                summary.feishu_need_sync = True
                self.repo.save_parent_room_summary(summary)
                refreshed += 1

        return refreshed
