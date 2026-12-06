"""Feishu adapter seam: key the discussion before batching, and send into a real topic.

The official class stays responsible for connection, auth, and transport. If the
methods this file overrides disappear, registration must fail instead of silently
keeping the stock topic behavior.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from types import SimpleNamespace
from typing import Any, Optional

from gateway.platforms.base import SendResult
from hermes_constants import get_hermes_home
from plugins.platforms.feishu.adapter import FeishuAdapter

from . import cards, replies
from .routing import (
    InboundDecision, TopicStore, is_server_thread_id, sender_id_from_get_response,
    sender_is_this_bot, thread_fields_from_response,
)

logger = logging.getLogger(__name__)

REQUIRED_SEAMS = ("_dispatch_inbound_event", "_admit", "_send_raw_message")

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
_AUDIO_EXTS = {".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac"}


def _tr(key: str, default: str, **kwargs: Any) -> str:
    try:
        from agent.i18n import t
        value = t(key, **kwargs)
        if value and value != key:
            return value
    except Exception:
        pass
    return default.format(**kwargs) if kwargs else default


class TopicSendRefusal:
    """A failed send result that never falls through to a top-level create."""

    def __init__(self, message: str):
        self.code = "lark_topic_send_refused"
        self.msg = message
        self.data = None

    def success(self) -> bool:
        return False


def missing_seams(adapter_cls: type) -> list[str]:
    return [name for name in REQUIRED_SEAMS if not callable(getattr(adapter_cls, name, None))]


class LarkTopicAdapter(FeishuAdapter):
    def _is_interactive_operator_authorized(self, open_id: str) -> bool:
        """Shared-machine execution and software updates require a team admin."""
        if not open_id:
            return False
        root = get_hermes_home() / "lark-access"
        try:
            config = json.loads((root / "config.json").read_text())
            return open_id in config.get("admins", [])
        except (OSError, ValueError, AttributeError):
            return False

    def __init__(self, config: Any, *, store: Optional[TopicStore] = None):
        super().__init__(config)
        self._topics = store or TopicStore(get_hermes_home() / "lark-topics" / "topics.json")
        logger.info("[LarkTopics] topic adapter ready")
        self._inbound_routes: dict[str, InboundDecision] = {}
        self._context_prefixes: dict[str, str] = {}
        self._speaker_claims: dict[str, str] = {}
        self._approval_action_lock = threading.Lock()
        self._settled_approval_cards: dict[tuple[Any, str], dict[str, Any]] = {}

    def _supports_card_transport(self) -> bool:
        return (
            getattr(self, "_client", None) is not None
            and callable(getattr(self, "_feishu_send_with_retry", None))
        )

    @staticmethod
    def _build_patch_message_body(*, content: str) -> Any:
        try:
            from lark_oapi.api.im.v1 import PatchMessageRequestBody
            return PatchMessageRequestBody.builder().content(content).build()
        except Exception:
            return SimpleNamespace(content=content)

    @staticmethod
    def _build_patch_message_request(message_id: str, request_body: Any) -> Any:
        try:
            from lark_oapi.api.im.v1 import PatchMessageRequest
            return PatchMessageRequest.builder().message_id(message_id).request_body(request_body).build()
        except Exception:
            return SimpleNamespace(message_id=message_id, request_body=request_body)

    async def _send_card_message(
        self, chat_id: str, card: dict[str, Any], *, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
    ) -> SendResult:
        if not getattr(self, "_client", None):
            return SendResult(success=False, error="Not connected")
        try:
            response = await self._feishu_send_with_retry(
                chat_id=chat_id,
                msg_type="interactive",
                payload=json.dumps(card, ensure_ascii=False),
                reply_to=reply_to,
                metadata=metadata,
            )
            return self._finalize_send_result(response, "send card failed")
        except Exception as exc:
            logger.warning("[LarkTopics] Card send error: %s", exc, exc_info=True)
            return SendResult(success=False, error=str(exc))

    async def _patch_card_message(self, message_id: str, card: dict[str, Any]) -> SendResult:
        if not getattr(self, "_client", None):
            return SendResult(success=False, error="Not connected")
        if not message_id:
            return SendResult(success=False, error="Missing message_id")
        try:
            payload = json.dumps(card, ensure_ascii=False)
            body = self._build_patch_message_body(content=payload)
            request = self._build_patch_message_request(message_id, body)
            response = await self._run_blocking(self._client.im.v1.message.patch, request)
            result = self._finalize_send_result(response, "patch card failed")
            if result.success and not getattr(result, "message_id", None):
                result.message_id = message_id
            return result
        except Exception as exc:
            logger.warning("[LarkTopics] Failed to patch card %s: %s", message_id, exc, exc_info=True)
            return SendResult(success=False, error=str(exc))

    @staticmethod
    def _is_topic_refusal(result: SendResult) -> bool:
        return isinstance(getattr(result, "raw_response", None), TopicSendRefusal)

    async def _send_single_card_or_fallback(
        self, chat_id: str, chunk: str, *, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
    ) -> SendResult:
        card = cards.build_reply_card(chunk, force=True)
        if card is not None:
            result = await self._send_card_message(chat_id, card, reply_to=reply_to, metadata=metadata)
            if result.success or self._is_topic_refusal(result):
                return result
            logger.warning("[LarkTopics] Reply card rejected (%s); falling back to post/text", result.error)
        return await super().send(chat_id, chunk, reply_to=reply_to, metadata=metadata)

    async def _send_formatted(
        self, chat_id: str, content: str, *, reply_to: Optional[str], metadata: Optional[dict[str, Any]],
    ) -> SendResult:
        if not self._supports_card_transport():
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata)
        formatted = self.format_message(content or "")
        if not cards.should_use_reply_card(formatted):
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata)
        limit = int(getattr(self, "MAX_MESSAGE_LENGTH", 0) or 8000)
        chunks = cards.split_reply_for_cards(formatted, max_chars=limit)
        if not chunks:
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata)
        last_result = SendResult(success=False, error="Empty reply")
        for chunk in chunks:
            last_result = await self._send_single_card_or_fallback(
                chat_id, chunk, reply_to=reply_to, metadata=metadata,
            )
            if not last_result.success:
                return last_result
        return last_result

    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:
        if not getattr(self, "_client", None):
            return SendResult(success=False, error="Not connected")
        try:
            approval_id = next(self._approval_counter)
            title = _tr("gateway.exec_approval.header", "⚠️ 需要执行审批")
            if callable(getattr(self, "_ea_deadline_line", None)):
                deadline_text = self._ea_deadline_line().strip()
            else:
                deadline_text = "超时未操作将自动拒绝。"
            card_actions = [
                (label, self._EA_CARD_ACTIONS[choice], style)
                for label, choice, style in prompt.actions
            ]
            card = cards.build_exec_approval_card(
                title=title,
                command=str(getattr(prompt, "command", "") or ""),
                reason=str(getattr(prompt, "description", "") or ""),
                deadline_text=deadline_text,
                actions=card_actions,
                approval_id=approval_id,
                smart_denied=bool(getattr(prompt, "smart_denied", False)),
            )
            result = await self._send_interactive_card(
                prompt.chat_id, card, prompt.metadata, "send_exec_approval failed",
                state_map=self._approval_state, state_id=approval_id, session_key=prompt.session_key,
            )
            if result.success:
                state = self._approval_state.get(approval_id)
                if state is not None:
                    state.update({
                        "command": str(getattr(prompt, "command", "") or ""),
                        "reason": str(getattr(prompt, "description", "") or ""),
                        "prompt_text": str(getattr(prompt, "text", "") or ""),
                    })
            return result
        except Exception as exc:
            logger.warning("[LarkTopics] send_exec_approval failed: %s", exc)
            return SendResult(success=False, error=str(exc))

    async def _send_interactive_card(
        self, chat_id: str, card: dict[str, Any], metadata: Optional[dict[str, Any]], failure_message: str, *,
        state_map: dict[int, dict[str, str]], state_id: int, session_key: str,
    ) -> SendResult:
        is_approval = state_map is self._approval_state
        request_id = str((metadata or {}).get("exec_approval_request_id", "") or "")
        if is_approval and not request_id:
            logger.warning("[LarkTopics] refusing an approval card without one pending request id")
            return SendResult(success=False, error="approval request id is missing")
        result = await super()._send_interactive_card(
            chat_id, card, metadata, failure_message,
            state_map=state_map, state_id=state_id, session_key=session_key,
        )
        if is_approval and result.success:
            thread_id = str((metadata or {}).get("thread_id", "") or "")
            state = state_map.get(state_id)
            if state is not None:
                state.update({
                    "request_id": request_id,
                    "thread_id": thread_id,
                })
        return result

    @staticmethod
    def _expired_approval_card(
        *, command: str = "", reason: str = "", prompt_text: str = "",
    ) -> dict[str, Any]:
        return cards.build_expired_approval_card(
            command=command, reason=reason, prompt_text=prompt_text,
        )

    @staticmethod
    def _build_resolved_approval_card(
        *, choice: str, user_name: str, command: str = "", reason: str = "", prompt_text: str = "",
    ) -> dict[str, Any]:
        return cards.build_resolved_approval_card(
            choice=choice, user_name=user_name, command=command, reason=reason, prompt_text=prompt_text,
        )

    @staticmethod
    def _build_update_prompt_card(*, prompt: str, default: str, prompt_id: int) -> dict[str, Any]:
        return cards.build_update_prompt_card(
            title=_tr("platform.feishu.update_prompt.title", "确认更新"),
            prompt=prompt,
            default=default,
            prompt_id=prompt_id,
            yes_label=_tr("platform.feishu.update_prompt.answer_yes", "确认"),
            no_label=_tr("platform.feishu.update_prompt.answer_no", "取消"),
        )

    @staticmethod
    def _build_resolved_update_prompt_card(*, answer: str, user_name: str, prompt: str = "") -> dict[str, Any]:
        yes = answer == "y"
        word = _tr(
            "platform.feishu.update_prompt.word_yes" if yes else "platform.feishu.update_prompt.word_no",
            "已确认" if yes else "已取消",
        )
        title = _tr(
            "platform.feishu.update_prompt.answered_title",
            "{icon} {answer}",
            icon="✅" if yes else "❌",
            answer=word,
        )
        return cards.build_resolved_update_prompt_card(
            title=title, answer=answer, user_name=user_name, prompt=prompt,
        )

    async def send_update_prompt(
        self, chat_id: str, prompt: str, default: str = "", session_key: str = "",
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        if not getattr(self, "_client", None):
            return SendResult(success=False, error="Not connected")
        try:
            prompt_id = next(self._update_prompt_counter)
            card = self._build_update_prompt_card(prompt=prompt, default=default, prompt_id=prompt_id)
            result = await self._send_interactive_card(
                chat_id, card, metadata, "send_update_prompt failed",
                state_map=self._update_prompt_state, state_id=prompt_id, session_key=session_key,
            )
            if result.success:
                state = self._update_prompt_state.get(prompt_id)
                if state is not None:
                    state["prompt"] = str(prompt or "")
            return result
        except Exception as exc:
            logger.warning("[LarkTopics] send_update_prompt failed: %s", exc)
            return SendResult(success=False, error=str(exc))

    def _handle_update_prompt_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        prompt_id = action_value.get("update_prompt_id")
        if prompt_id is None:
            return self._card_response()
        state = self._update_prompt_state.get(prompt_id)
        if not state:
            return self._card_response()
        answer = str(action_value.get("hermes_update_prompt_action", "") or "").strip().lower()
        if answer not in {"y", "n"}:
            return self._card_response()
        checked = self._validate_card_action(event=event, state=state, label="update prompt", ident=prompt_id)
        if checked is None:
            return self._card_response()
        open_id, chat_id, user_name = checked
        saved_prompt = str(state.get("prompt", "") or "")
        coro = self._resolve_update_prompt(prompt_id, answer, user_name, open_id=open_id, chat_id=chat_id)
        if not self._submit_on_loop(loop, coro):
            return self._card_response()
        return self._card_response(
            self._build_resolved_update_prompt_card(answer=answer, user_name=user_name, prompt=saved_prompt)
        )

    def _handle_approval_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        approval_id = action_value.get("approval_id")
        choices = {
            "approve_once": "once", "approve_session": "session",
            "approve_always": "always", "deny": "deny",
        }
        choice = choices.get(action_value.get("hermes_action"))
        if approval_id is None or choice is None:
            return self._card_response(self._expired_approval_card())
        lock = getattr(self, "_approval_action_lock", None)
        if lock is None:
            lock = self._approval_action_lock = threading.Lock()
        with lock:
            callback_message_id = str(getattr(getattr(event, "context", None), "open_message_id", "") or "")
            settled = getattr(self, "_settled_approval_cards", {})
            if (approval_id, callback_message_id) in settled:
                return self._card_response(settled[(approval_id, callback_message_id)])
            state = self._approval_state.get(approval_id)
            if not state:
                return self._card_response(self._expired_approval_card())
            command = str(state.get("command", "") or "")
            reason = str(state.get("reason", "") or "")
            prompt_text = str(state.get("prompt_text", "") or "")
            expected_message_id = str(state.get("message_id", "") or "")
            if not expected_message_id or callback_message_id != expected_message_id:
                return self._card_response(
                    self._expired_approval_card(command=command, reason=reason, prompt_text=prompt_text)
                )
            checked = self._validate_card_action(
                event=event, state=state, label="approval", ident=approval_id,
            )
            if checked is None:
                return self._card_response()
            open_id, _chat_id, user_name = checked
            request_id = state.get("request_id", "")
            if not request_id:
                self._approval_state.pop(approval_id, None)
                return self._card_response(
                    self._expired_approval_card(command=command, reason=reason, prompt_text=prompt_text)
                )
            from tools.approval import resolve_gateway_approval
            count = resolve_gateway_approval(
                state.get("session_key", ""), choice, request_id=request_id,
            )
            self._approval_state.pop(approval_id, None)
            if count != 1:
                return self._card_response(
                    self._expired_approval_card(command=command, reason=reason, prompt_text=prompt_text)
                )
            resolved_card = self._build_resolved_approval_card(
                choice=choice, user_name=user_name, command=command, reason=reason, prompt_text=prompt_text,
            )
            if len(settled) >= 256:
                settled.pop(next(iter(settled)))
            settled[(approval_id, callback_message_id)] = resolved_card
            self._settled_approval_cards = settled
            logger.info(
                "Lark approval resolved request %s (choice=%s, user=%s)",
                request_id, choice, open_id,
            )
            return self._card_response(resolved_card)

    def _admit(self, sender: Any, message: Any):
        # @所有人 is a room broadcast. It must not wake the bot or continue a topic.
        # A separate @ of this bot in the same message still goes through.
        if self._everyone_only(message):
            return "everyone_not_mentioned"
        reason = super()._admit(sender, message)
        if reason != "group_policy_rejected":
            return reason
        chat_id = getattr(message, "chat_id", "") or ""
        sender_id = getattr(sender, "sender_id", None)
        if not self._allow_group_message(sender_id, chat_id, is_bot=_sender_is_bot(sender)):
            return reason
        if not self._require_mention_for(chat_id) or self._mentions_self(message):
            return reason
        if self._topics.allows_unmentioned(
            app_id=self._app_id or "",
            chat_id=chat_id,
            thread_id=getattr(message, "thread_id", None),
            parent_id=getattr(message, "parent_id", None),
            root_id=getattr(message, "root_id", None),
            sender_id=_sender_open_id(sender_id),
        ):
            return None
        # An unknown server topic is let through once. Processing then checks
        # whether it started from this bot, and later lines stay at this gate.
        if self._topics.needs_origin_check(self._app_id or "", chat_id, getattr(message, "thread_id", None)):
            return None
        return reason

    async def _process_inbound_message(
        self, *, data: Any, message: Any, sender_id: Any, chat_type: str, message_id: str, is_bot: bool = False,
    ) -> None:
        if self._everyone_only(message, chat_type=chat_type):
            logger.info("[LarkTopics] ignored a group @everyone that did not mention the bot")
            return
        sender = _sender_open_id(sender_id)
        mentioned = self._mentions_self(message)
        preview = _message_preview(message)
        chat_id = getattr(message, "chat_id", "") or ""
        thread_id = getattr(message, "thread_id", None)
        root_from_self = None
        if (
            not mentioned
            and not is_bot
            and self._topics.needs_origin_check(self._app_id or "", chat_id, thread_id)
        ):
            root_from_self = await self._thread_root_from_self(message)
        decision = self._topics.route_inbound(
            app_id=self._app_id or "",
            chat_id=chat_id,
            chat_type=chat_type,
            message_id=message_id,
            thread_id=thread_id,
            parent_id=getattr(message, "parent_id", None) or getattr(message, "upper_message_id", None),
            root_id=getattr(message, "root_id", None),
            sender_id=sender,
            mentioned=mentioned,
            is_bot=is_bot,
            mentions_other=self._mentions_other(message),
            text=preview,
            root_from_self=root_from_self,
        )
        self._inbound_routes[message_id] = decision
        if not decision.deliver:
            self._inbound_routes.pop(message_id, None)
            logger.info("[LarkTopics] kept a topic message without replying")
            return
        if (
            decision.discussion_key
            and _is_foreign_control(preview)
            and not self._topics.sender_is_active(self._app_id or "", chat_id, decision.discussion_key, sender)
        ):
            self._inbound_routes.pop(message_id, None)
            logger.info("[LarkTopics] ignored a control request from someone other than the current speaker")
            return
        if decision.context:
            self._context_prefixes[message_id] = decision.context
        if mentioned and sender and decision.discussion_key:
            self._speaker_claims[message_id] = sender
        try:
            await super()._process_inbound_message(
                data=data, message=message, sender_id=sender_id, chat_type=chat_type,
                message_id=message_id, is_bot=is_bot,
            )
        finally:
            self._inbound_routes.pop(message_id, None)

    async def _dispatch_inbound_event(self, event: Any) -> None:
        message_id = getattr(event, "message_id", "") or ""
        prefix = self._context_prefixes.pop(message_id, None)
        if prefix:
            current_text = getattr(event, "text", "") or ""
            event.text = f"{prefix}\n\n{current_text}" if current_text else prefix
        decision = self._inbound_routes.get(message_id)
        session_thread = decision.session_thread_id if decision is not None else None
        current = getattr(getattr(event, "source", None), "thread_id", None)
        if session_thread and session_thread != current:
            from gateway.session_identity import replace_source
            event.source = replace_source(event.source, thread_id=session_thread)
        await super()._dispatch_inbound_event(event)

    async def on_processing_start(self, event: Any) -> None:
        message_id = getattr(event, "message_id", "") or ""
        if message_id:
            replies.begin(message_id)
        await super().on_processing_start(event)

    async def on_processing_complete(self, event: Any, outcome: Any) -> None:
        message_id = getattr(event, "message_id", "") or ""
        outcome_name = str(getattr(outcome, "value", outcome) or "")
        turn = replies.current()
        if turn is not None:
            async with turn.lock:
                if outcome_name == "success" and not turn.delivered and turn.final_preview and turn.message_id:
                    chat_id = getattr(getattr(event, "source", None), "chat_id", "") or ""
                    result = await self._reuse_reply(
                        chat_id, turn.message_id, turn.final_preview, message_id,
                        {"thread_id": getattr(event.source, "thread_id", None), "notify": True}, final=True,
                    )
                    if not result.success:
                        logger.warning("[LarkTopics] final preview delivery failed: %s", result.error)
                text = replies.closing_text(message_id, outcome_name)
                if text and turn.message_id:
                    chat_id = getattr(getattr(event, "source", None), "chat_id", "") or ""
                    if turn.is_card:
                        result = await self._patch_card_message(
                            turn.message_id, cards.build_status_card(text, outcome_name),
                        )
                    else:
                        result = await super().edit_message(chat_id, turn.message_id, text, finalize=True)
                    if not result.success:
                        logger.warning("[LarkTopics] reply cleanup failed: %s", result.error)
        await super().on_processing_complete(event, outcome)

    async def send(
        self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        turn = replies.current()
        if turn is None:
            return await self._send_formatted(chat_id, content, reply_to=reply_to, metadata=metadata)
        return await replies.settle_on_cancel(self._send_locked(chat_id, content, reply_to, metadata))

    async def _send_locked(self, chat_id, content, reply_to, metadata) -> SendResult:
        turn = replies.current()
        async with turn.lock:
            return await self._send_turn_reply(chat_id, content, reply_to, metadata)

    async def _send_turn_reply(self, chat_id, content, reply_to, metadata) -> SendResult:
        decision = replies.decide_send(metadata)
        final = bool((metadata or {}).get("notify"))
        if decision == "create" and not final:
            limit = int(getattr(self, "MAX_MESSAGE_LENGTH", 0) or 0)
            clipped = replies.clip_progress(self.format_message(content or ""), limit)
            if self._supports_card_transport():
                result = await self._send_card_message(
                    chat_id, cards.build_progress_card(clipped), reply_to=reply_to, metadata=metadata,
                )
                if getattr(result, "success", False) and getattr(result, "message_id", None):
                    replies.note_created(str(result.message_id), is_card=True)
                    replies.current().visible_text = clipped
                    return result
                if self._is_topic_refusal(result):
                    return result
                logger.warning("[LarkTopics] Progress card create failed (%s); falling back to post/text", result.error)
            result = await super().send(chat_id, clipped, reply_to=reply_to, metadata=metadata)
            if getattr(result, "success", False) and getattr(result, "message_id", None):
                replies.note_created(str(result.message_id), is_card=False)
                replies.current().visible_text = clipped
            return result
        if decision == "ignore":
            turn = replies.current()
            return SendResult(success=True, message_id=turn.message_id if turn else None)
        if decision == "edit":
            turn = replies.current()
            return await self._reuse_reply(
                chat_id, turn.message_id or "", content, reply_to, metadata, final=final,
            )
        result = await self._send_formatted(chat_id, content, reply_to=reply_to, metadata=metadata)
        if getattr(result, "success", False) and getattr(result, "message_id", None):
            replies.note_created(str(result.message_id))
            replies.current().visible_text = content
            if final:
                replies.note_delivered()
        return result

    async def edit_message(
        self, chat_id: str, message_id: str, content: str, *, finalize: bool = False, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        turn = replies.current()
        if turn is None or turn.message_id != message_id:
            return await super().edit_message(chat_id, message_id, content, finalize=finalize)
        return await replies.settle_on_cancel(self._edit_locked(chat_id, message_id, content, finalize))

    async def _edit_locked(self, chat_id, message_id, content, finalize) -> SendResult:
        turn = replies.current()
        async with turn.lock:
            if replies.decide_edit(message_id) == "ignore":
                return SendResult(success=True, message_id=message_id)
            # A segment boundary also carries finalize=True; only the lifecycle
            # hook knows that the whole turn has finished.
            if finalize:
                turn.final_preview = content
            return await self._edit_progress(chat_id, message_id, content)

    async def _edit_progress(self, chat_id, message_id, content) -> SendResult:
        turn = replies.current()
        limit = int(getattr(self, "MAX_MESSAGE_LENGTH", 0) or 0)
        clipped = replies.clip_progress(self.format_message(content or ""), limit)
        if clipped == turn.visible_text or turn.progress_edits >= replies.MAX_PROGRESS_EDITS:
            return SendResult(success=True, message_id=message_id)
        # Count attempts too: a lost acknowledgement may still consume an edit.
        turn.progress_edits += 1
        if turn.is_card:
            result = await self._patch_card_message(message_id, cards.build_progress_card(clipped))
        else:
            result = await super().edit_message(chat_id, message_id, clipped)
        if result.success:
            turn.visible_text = clipped
        return result

    async def _reuse_reply(
        self, chat_id: str, message_id: str, content: str, reply_to: Optional[str],
        metadata: Optional[dict[str, Any]], *, final: bool,
    ) -> SendResult:
        formatted = self.format_message(content or "")
        limit = int(getattr(self, "MAX_MESSAGE_LENGTH", 0) or 0)
        if not final:
            return await self._edit_progress(chat_id, message_id, formatted)
        turn = replies.current()
        if turn.is_card:
            chunks = cards.split_reply_for_cards(formatted, max_chars=limit or 8000)
        else:
            chunks = replies.split_final(formatted, limit)
        if not chunks:
            return SendResult(success=False, error="Empty final reply")
        if turn.final_chunks and turn.final_chunks != chunks:
            return SendResult(success=False, error="Final reply changed during partial delivery")
        turn.final_chunks = chunks
        result = SendResult(success=True, message_id=message_id)
        if turn.next_final_chunk == 0:
            if turn.is_card:
                card0 = cards.build_reply_card(chunks[0], force=True)
                used_simple = False
                if card0 is None:
                    card0 = cards.build_simple_markdown_card(chunks[0])
                    used_simple = True
                result = await self._patch_card_message(message_id, card0)
                if not getattr(result, "success", False) and not used_simple:
                    logger.warning("[LarkTopics] Final card patch rejected (%s); retrying with simple card", result.error)
                    result = await self._patch_card_message(message_id, cards.build_simple_markdown_card(chunks[0]))
            else:
                result = await super().edit_message(chat_id, message_id, chunks[0], finalize=True)
            if not getattr(result, "success", False):
                return result
            turn.next_final_chunk = 1
        for chunk in chunks[turn.next_final_chunk:]:
            if turn.is_card:
                extra = await self._send_single_card_or_fallback(
                    chat_id, chunk, reply_to=reply_to, metadata=metadata,
                )
            else:
                extra = await super().send(chat_id, chunk, reply_to=reply_to, metadata=metadata)
            if not getattr(extra, "success", False):
                return extra
            turn.next_final_chunk += 1
        replies.note_delivered()
        if not getattr(result, "message_id", None):
            result.message_id = message_id
        return result

    async def _extract_message_content(self, message: Any):
        raw_type = getattr(message, "message_type", "") or ""
        raw_content = getattr(message, "content", "") or ""
        normalized = self._normalize(raw_type, raw_content, getattr(message, "mentions", None))
        expected = len(getattr(normalized, "image_keys", []) or []) + len(getattr(normalized, "media_refs", []) or [])
        text, inbound_type, media_urls, media_types, media_text_inlined, mentions = await super()._extract_message_content(message)
        note = replies.attachment_note(expected, len(media_urls))
        if note:
            text = f"{text}\n\n{note}" if text else note
        return text, inbound_type, media_urls, media_types, media_text_inlined, mentions

    def _start_session_processing(self, event: Any, session_key: str, **kwargs: Any) -> bool:
        message_id = getattr(event, "message_id", "") or ""
        sender = self._speaker_claims.pop(message_id, None)
        source = getattr(event, "source", None)
        thread_id = getattr(source, "thread_id", None)
        chat_id = getattr(source, "chat_id", None)
        if sender and thread_id and chat_id:
            self._topics.claim_speaker(self._app_id or "", chat_id, thread_id, sender)
        return super()._start_session_processing(event, session_key, **kwargs)

    def _mentions_self(self, message: Any) -> bool:
        if _addresses_everyone(message):
            return self._explicitly_mentions_bot(message)
        return super()._mentions_self(message)

    def _everyone_only(self, message: Any, chat_type: Optional[str] = None) -> bool:
        kind = chat_type if chat_type is not None else getattr(message, "chat_type", "p2p")
        if kind == "p2p":
            return False
        return _addresses_everyone(message) and not self._explicitly_mentions_bot(message)

    def _explicitly_mentions_bot(self, message: Any) -> bool:
        mentions = [
            item for item in (getattr(message, "mentions", None) or [])
            if not _mention_is_everyone(item)
        ]
        if mentions and self._message_mentions_bot(mentions):
            return True
        normalized = self._normalize(
            getattr(message, "message_type", "") or "",
            getattr(message, "content", "") or "",
            mentions,
        )
        return self._post_mentions_bot(normalized.mentions)

    def _mentions_other(self, message: Any) -> bool:
        """True when the message @s someone besides the bot. @ the bot as well still counts as calling the bot."""
        mentions = getattr(message, "mentions", None) or []
        if not mentions:
            return False
        try:
            bot = self._bot_identity()
        except Exception:
            bot = None
        for mention in mentions:
            mention_id = getattr(mention, "id", None)
            open_id = (getattr(mention_id, "open_id", None) or "").strip()
            user_id = (getattr(mention_id, "user_id", None) or "").strip()
            name = (getattr(mention, "name", None) or "").strip()
            if bot is not None and bot.matches(open_id=open_id, user_id=user_id, name=name):
                continue
            if open_id or user_id or name:
                return True
        return False

    async def _send_raw_message(
        self, *, chat_id: str, msg_type: str, payload: str, reply_to: Optional[str],
        metadata: Optional[dict[str, Any]],
    ) -> Any:
        plan = self._topics.plan_outbound(
            app_id=self._app_id or "",
            chat_id=chat_id,
            metadata_thread_id=(metadata or {}).get("thread_id"),
            reply_to=reply_to,
        )
        if plan.mode == "official":
            return await super()._send_raw_message(
                chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=reply_to, metadata=metadata,
            )
        if plan.mode == "fail" or (plan.mode == "reply_in_thread" and not plan.reply_to):
            logger.warning("[LarkTopics] refusing send without a topic anchor in chat %s", chat_id)
            return TopicSendRefusal(plan.error or "refusing top-level topic send")

        translated = dict(metadata or {})
        translated["thread_id"] = plan.thread_id
        # Both topic modes carry their own reply target. The caller's reply_to
        # may be a main-chat quote; using it would open a second topic.
        if plan.mode in ("server_thread", "reply_in_thread"):
            target_reply = plan.reply_to
        else:
            target_reply = reply_to
        response = await super()._send_raw_message(
            chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=target_reply, metadata=translated,
        )
        if plan.discussion_key and self._response_succeeded(response):
            await self._bind_send_result(chat_id, plan.discussion_key, response)
        return response

    async def _bind_send_result(self, chat_id: str, discussion_key: str, response: Any) -> None:
        message_id, thread_id, root_id = thread_fields_from_response(response)
        if not is_server_thread_id(thread_id) and message_id:
            looked_up_thread, looked_up_root = await self._lookup_server_topic(message_id)
            thread_id = thread_id or looked_up_thread
            root_id = root_id or looked_up_root
        if not is_server_thread_id(thread_id):
            logger.warning("[LarkTopics] send succeeded but no server topic id was returned")
            return
        bound = self._topics.bind_server_topic(
            app_id=self._app_id or "", chat_id=chat_id, discussion_key=discussion_key,
            message_id=message_id, thread_id=thread_id, root_id=root_id,
        )
        if not bound:
            logger.warning("[LarkTopics] refused to rebind discussion %s to a different topic", discussion_key)

    async def _thread_root_from_self(self, message: Any) -> Optional[bool]:
        """Whether the topic root was sent by this bot. A later reply is not the start."""
        root_id = str(getattr(message, "root_id", "") or "").strip()
        if not root_id or not self._client:
            return None
        try:
            request = self._build_get_message_request(root_id)
            response = await self._run_blocking(self._client.im.v1.message.get, request)
        except Exception:
            logger.warning("[LarkTopics] failed to read who started topic root %s", root_id, exc_info=True)
            return None
        if not self._response_succeeded(response):
            return None
        sender_id = sender_id_from_get_response(response)
        if not sender_id:
            return None
        return sender_is_this_bot(sender_id, self._app_id, getattr(self, "_bot_open_id", None))

    async def _lookup_server_topic(self, message_id: str) -> tuple[Optional[str], Optional[str]]:
        if not self._client or not message_id:
            return None, None
        try:
            request = self._build_get_message_request(message_id)
            response = await self._run_blocking(self._client.im.v1.message.get, request)
        except Exception:
            logger.warning("[LarkTopics] failed to read back topic ids for %s", message_id, exc_info=True)
            return None, None
        if not self._response_succeeded(response):
            return None, None
        _message_id, thread_id, root_id = thread_fields_from_response(response)
        return thread_id, root_id


async def standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[Any] = None,
    force_document: bool = False,
) -> dict[str, Any]:
    """Out-of-process delivery (cron / send_message) reusing Card 2.0 & topic routing."""
    from plugins.platforms.feishu import adapter as official

    if not await asyncio.to_thread(official._load_lark_oapi):
        return official.send_error("Feishu dependencies not installed. Run `hermes setup` to install Feishu support.")
    try:
        adapter = LarkTopicAdapter(pconfig)
        adapter._client = adapter._build_lark_client(official._sdk_domain(getattr(adapter, "_domain_name", "feishu")))
        metadata = {"thread_id": thread_id} if thread_id else None
        last_result = None
        if (message or "").strip():
            last_result = await adapter.send(chat_id, message, metadata=metadata)
            if not last_result.success:
                return official.send_error(f"Feishu send failed: {last_result.error}")
        for media_path, _is_voice in media_files or []:
            if not os.path.exists(media_path):
                return official.send_error(f"Media file not found: {media_path}")
            ext = os.path.splitext(media_path)[1].lower()
            if ext in _IMAGE_EXTS:
                sender = adapter.send_image_file
            elif ext in _VIDEO_EXTS:
                sender = adapter.send_video
            elif ext in _AUDIO_EXTS:
                sender = adapter.send_voice
            else:
                sender = adapter.send_document
            last_result = await sender(chat_id, media_path, metadata=metadata)
            if not last_result.success:
                return official.send_error(f"Feishu media send failed: {last_result.error}")
        if last_result is None:
            return official.send_error("No deliverable text or media remained after processing MEDIA tags")
        return {"success": True, "platform": "feishu", "chat_id": chat_id, "message_id": last_result.message_id}
    except Exception as exc:
        return official.send_error(f"Feishu send failed: {exc}")


def _sender_open_id(sender_id: Any) -> Optional[str]:
    if sender_id is None:
        return None
    if isinstance(sender_id, str):
        return sender_id.strip() or None
    for name in ("open_id", "user_id", "union_id"):
        value = getattr(sender_id, name, None)
        if value:
            return str(value).strip() or None
    return None


def _message_preview(message: Any) -> str:
    raw = getattr(message, "content", "") or ""
    if not isinstance(raw, str):
        return ""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return raw[:200]
    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
        return payload["text"][:200]
    return ""


_CONTROL_COMMANDS = ("/stop", "/approve", "/deny", "/new", "/reset")


def _is_foreign_control(text: str) -> bool:
    parts = (text or "").strip().split()
    while parts and parts[0].startswith("@"):
        parts.pop(0)
    if not parts:
        return False
    command = parts[0].split("@", 1)[0].lower()
    return any(command == name or command.startswith(name) for name in _CONTROL_COMMANDS)


def _mention_is_everyone(mention: Any) -> bool:
    if str(getattr(mention, "key", "") or "") == "@_all":
        return True
    mention_id = getattr(mention, "id", None)
    return isinstance(mention_id, str) and mention_id.strip() == "@_all"


def _addresses_everyone(message: Any) -> bool:
    """@_all is Lark's placeholder for @所有人. Typed words alone do not count."""
    raw = getattr(message, "content", "") or ""
    if isinstance(raw, str) and "@_all" in raw:
        return True
    mentions = getattr(message, "mentions", None) or []
    return any(_mention_is_everyone(item) for item in mentions)


def _sender_is_bot(sender: Any) -> bool:
    sender_type = str(getattr(sender, "sender_type", "") or "").lower()
    return sender_type == "app" or bool(getattr(sender, "is_bot", False))
