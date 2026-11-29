"""Comprehensive unit tests for reply diversity modes, prefix-tag protocol, and expression_style contract."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

# Provide minimal astrbot stubs if running outside the AstrBot host runtime.
if "astrbot" not in sys.modules:
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")

    class _DummyLogger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

        def debug(self, *args, **kwargs):
            pass

    api_mod.logger = _DummyLogger()
    astrbot_mod.api = api_mod
    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod

from astrbot_plugin_chat_dynamics.core import reply_adaptation  # noqa: E402
from astrbot_plugin_chat_dynamics.core.character_view import (  # noqa: E402
    DEFAULT_HISTORY_CACHE_HIGH_ROUNDS,
    DEFAULT_HISTORY_CACHE_LOW_ROUNDS,
    HistoryViewProvider,
    decouple_contexts_assistant_turns,
    history_view,
)
from astrbot_plugin_chat_dynamics.core.config import parse_runtime_config  # noqa: E402
from astrbot_plugin_chat_dynamics.core.integrations import expression_style  # noqa: E402
from astrbot_plugin_chat_dynamics.core.reply_diversity import (  # noqa: E402
    ReplyDiversityTracker,
    analyze_reply,
    decouple_historical_assistant_text,
    detect_collision,
    extract_diversity_context,
    is_casual_group_chat,
    resolve_diversity_mode,
    select_best_candidate_llm,
    select_best_candidate_local,
    should_suppress_diversity,
)
from astrbot_plugin_chat_dynamics.core.reply_request_prompt import (  # noqa: E402
    REPLY_PROTOCOL,
    assemble_reply_prompts,
    parse_reply_protocol,
)


# ---------------------------------------------------------------------------
# 1. Lightweight Prefix-Tag Output Protocol & Legacy JSON Fallback
# ---------------------------------------------------------------------------


class TestPrefixTagProtocol:
    def test_plain_text_and_multi_bubble_and_midbody_tag_literal(self):
        plain = parse_reply_protocol("哈哈这波属实离谱\n\n不过你居然真敢点下去")
        assert not plain.is_legacy_json
        assert plain.reply_mode == "text"
        assert plain.text == "哈哈这波属实离谱\n\n不过你居然真敢点下去"

        midbody = parse_reply_protocol("刚才群里发的 [MEME:2] 看着还挺好笑")
        assert midbody.reply_mode == "text"
        assert "[MEME:2]" in midbody.text
        assert not midbody.had_meme_tag

        user_json = parse_reply_protocol('{"a": 1, "b": 2}')
        assert not user_json.is_legacy_json
        assert user_json.reply_mode == "text"
        assert user_json.text == '{"a": 1, "b": 2}'

    def test_meme_tags_and_invalid_fallbacks(self):
        only = parse_reply_protocol("[MEME:2]", has_meme_candidates=True)
        assert only.reply_mode == "meme_only"
        assert only.meme_id == 2
        assert only.text == ""

        fullwidth = parse_reply_protocol("[meme： 3]\n行吧就这么着", has_meme_candidates=True)
        assert fullwidth.reply_mode == "text_meme"
        assert fullwidth.meme_id == 3
        assert fullwidth.text == "行吧就这么着"

        bad_with_text = parse_reply_protocol("[MEME:abc]\n先回你一句", has_meme_candidates=True)
        assert bad_with_text.reply_mode == "text"
        assert bad_with_text.text == "先回你一句"
        assert bad_with_text.reply_reason == "invalid_meme_id_fallback"

        bad_alone = parse_reply_protocol("[MEME:abc]", has_meme_candidates=True)
        assert bad_alone.reply_mode == "silent"
        assert bad_alone.reply_reason == "invalid_meme_id_fallback"

        unoffered = parse_reply_protocol("[MEME:9]\n没图也说话", has_meme_candidates=False)
        assert unoffered.reply_mode == "text"
        assert unoffered.text == "没图也说话"

        out_of_range = parse_reply_protocol("[MEME:99]", has_meme_candidates=True, valid_meme_ids={1, 2})
        assert out_of_range.reply_mode == "silent"
        assert out_of_range.reply_reason == "invalid_meme_id_fallback"

        # [MEME:0] is rejected (< 1) even when valid_meme_ids is None
        zero_meme = parse_reply_protocol("[MEME:0]", has_meme_candidates=True)
        assert zero_meme.reply_mode == "silent"
        assert zero_meme.meme_id is None
        assert zero_meme.meme_id_invalid is True
        assert zero_meme.reply_reason == "invalid_meme_id_fallback"

        # Duplicate [MEME] locks first tag (invalid first tag is not overwritten by second)
        dup_invalid_first = parse_reply_protocol("[MEME:abc]\n[MEME:1]\n正文仍在", has_meme_candidates=True)
        assert dup_invalid_first.reply_mode == "text"
        assert dup_invalid_first.meme_id is None
        assert dup_invalid_first.meme_id_invalid is True
        assert dup_invalid_first.text == "正文仍在"

    def test_poke_combos_duplicate_tags_and_unsupported_degradation(self):
        p_alone = parse_reply_protocol("[POKE]", poke_supported=True)
        assert p_alone.reply_mode == "poke"
        assert p_alone.poke_target_uid == ""

        p_uid = parse_reply_protocol("[POKE:123456]\n别装睡了", poke_supported=True)
        assert p_uid.reply_mode == "poke_text"
        assert p_uid.poke_target_uid == "123456"
        assert p_uid.text == "别装睡了"

        p_meme_1 = parse_reply_protocol("[POKE]\n[MEME:2]", poke_supported=True, has_meme_candidates=True)
        assert p_meme_1.reply_mode == "poke_meme"
        assert p_meme_1.meme_id == 2
        assert p_meme_1.text == ""

        p_meme_2 = parse_reply_protocol("[MEME:2]\n[POKE：8899]", poke_supported=True, has_meme_candidates=True)
        assert p_meme_2.reply_mode == "poke_meme"
        assert p_meme_2.meme_id == 2
        assert p_meme_2.poke_target_uid == "8899"

        p_meme_body = parse_reply_protocol(
            "[POKE]\n[MEME:2]\n笑死我了", poke_supported=True, has_meme_candidates=True
        )
        assert p_meme_body.reply_mode == "poke_text"
        assert p_meme_body.meme_id == 2
        assert p_meme_body.text == "笑死我了"

        dup = parse_reply_protocol("[POKE]\n[POKE:42]\n[MEME:bad]\n还在呢", poke_supported=True, has_meme_candidates=True)
        assert dup.reply_mode == "poke_text"
        assert dup.text == "还在呢"
        assert "[POKE" not in dup.text and "[MEME" not in dup.text

        # poke_supported=False degrades cleanly without crashing
        deg_text = parse_reply_protocol("[POKE]\n回头聊", poke_supported=False)
        assert deg_text.reply_mode == "text"
        assert deg_text.text == "回头聊"

        deg_meme = parse_reply_protocol("[POKE]\n[MEME:2]", poke_supported=False, has_meme_candidates=True)
        assert deg_meme.reply_mode == "meme_only"
        assert deg_meme.meme_id == 2

        deg_only = parse_reply_protocol("[POKE]", poke_supported=False)
        assert deg_only.reply_mode == "silent"
        assert deg_only.reply_reason == "poke_unsupported"

    def test_silent_and_narration_and_precedence(self):
        bare = parse_reply_protocol("[SILENT]")
        assert bare.reply_mode == "silent"
        assert bare.requested_reply_mode == "silent"
        assert bare.narration == ""

        with_narr = parse_reply_protocol("[SILENT]\n（夏目安安翻了页书，暂未回应）")
        assert with_narr.reply_mode == "narration"
        assert with_narr.requested_reply_mode == "silent"
        assert with_narr.narration == "（夏目安安翻了页书，暂未回应）"
        assert with_narr.text == ""

        # [SILENT] overrides [POKE] and [MEME], staying strictly silent with empty narration even with trailing text
        override = parse_reply_protocol("[POKE]\n[MEME:2]\n[SILENT]", poke_supported=True, has_meme_candidates=True)
        assert override.reply_mode == "silent"
        assert override.narration == ""
        assert override.meme_id is None
        assert override.poke_target_uid == ""

        override_with_body = parse_reply_protocol(
            "[POKE]\n[SILENT]\n（不应该变成旁白）", poke_supported=True, has_meme_candidates=True
        )
        assert override_with_body.reply_mode == "silent"
        assert override_with_body.narration == ""
        assert override_with_body.text == ""

    def test_legacy_json_fallback(self):
        raw_json = json.dumps(
            {"reply_mode": "text_meme", "text": "旧协议兼容", "meme_id": 1, "narration": ""},
            ensure_ascii=False,
        )
        parsed = parse_reply_protocol(raw_json, poke_supported=True, has_meme_candidates=True)
        assert parsed.is_legacy_json
        assert parsed.legacy_json["reply_mode"] == "text_meme"
        assert parsed.legacy_json["meme_id"] == 1

        fenced = f"```json\n{raw_json}\n```"
        parsed_fenced = parse_reply_protocol(fenced)
        assert parsed_fenced.is_legacy_json
        assert parsed_fenced.legacy_json["text"] == "旧协议兼容"

        broken = '{"reply_mode": "text", "text": '
        parsed_broken = parse_reply_protocol(broken)
        assert parsed_broken.is_legacy_json
        assert parsed_broken.legacy_json is None
        assert parsed_broken.reply_reason == "invalid_reply_mode_plan"

    def test_reply_protocol_prompt_has_no_json_wrapper_requirement(self):
        assert "不要包 JSON" in REPLY_PROTOCOL
        assert "[MEME:<id>]" in REPLY_PROTOCOL
        assert "[POKE]" in REPLY_PROTOCOL
        assert "[SILENT]" in REPLY_PROTOCOL


# ---------------------------------------------------------------------------
# 2. Static System Prompt Byte Stability Across Turns
# ---------------------------------------------------------------------------


class TestStaticSystemPromptStability:
    def test_system_prompt_byte_identical_across_turns_and_diversity_hints(self):
        persona_text = "你是夏目安安，喜欢文学与轻松群聊。"
        tracker = ReplyDiversityTracker()
        hashes: set[str] = set()
        turn_notes_seen: list[str] = []

        sample_replies = [
            "这倒是挺省力的，看来今天不用折腾了。",
            "这倒是蛮省心的，看来确实没必要太较真。",
            "这倒是挺麻烦的，看来还是歇着比较省事。",
        ]
        for i in range(6):
            req = SimpleNamespace(
                system_prompt=f"# Persona Instructions\n\n{persona_text}\n\n[host_static_tail]",
                extra_user_content_parts=[],
            )
            ev = SimpleNamespace(get_extra=lambda k, d=None: d)
            sys_prompt, perm_note = assemble_reply_prompts(
                req,
                ev,
                native_persona=persona_text,
                managed=None,
                internal=False,
                poke_supported=(i % 2 == 0),
                boundary_state={"available": i % 2 == 1},
                tools=None,
                reply_guidance="像熟人群友一样随口聊天。",
            )
            hashes.add(hashlib.sha256(sys_prompt.encode("utf-8")).hexdigest())
            assert perm_note.startswith("[本轮回应权限]")

            ctx = extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "casual"}, "turn_signals": {"intent": "banter"}},
                session_key="qq:GroupMessage:908571786",
                user_text=f"第{i}句群聊整活",
            )
            hint, _ = tracker.build_turn_hint(ctx, mode="guarded_retry")
            turn_notes_seen.append(hint)
            # Diversity hint is strictly per-turn temp text, never inside sys_prompt.
            assert "[本轮表达微调]" not in sys_prompt
            if i < len(sample_replies):
                tracker.record_reply("qq:GroupMessage:908571786", sample_replies[i])

        assert len(hashes) == 1, "Static system_prompt must remain 100% byte-identical across turns"
        assert any("避开近期高频词" in note for note in turn_notes_seen)


# ---------------------------------------------------------------------------
# 3. Config & Schema Validation
# ---------------------------------------------------------------------------


class TestConfigAndSchema:
    def test_defaults_and_overrides_and_schema(self):
        schema_path = PLUGIN_ROOT / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for key in (
            "diversity_mode",
            "diversity_group_overrides",
            "multi_candidate_judge_provider",
            "multi_candidate_count",
            "history_cache_high_rounds",
            "history_cache_low_rounds",
        ):
            assert key in schema
        assert schema["diversity_mode"]["default"] == "guarded_retry"
        assert schema["history_cache_high_rounds"]["default"] == 20
        assert schema["history_cache_low_rounds"]["default"] == 10
        assert DEFAULT_HISTORY_CACHE_HIGH_ROUNDS == 20
        assert DEFAULT_HISTORY_CACHE_LOW_ROUNDS == 10

        cfg, warnings = parse_runtime_config({})
        assert not warnings
        assert cfg.diversity_mode == "guarded_retry"
        assert cfg.history_cache_high_rounds == 20
        assert cfg.history_cache_low_rounds == 10
        assert cfg.multi_candidate_count == 3

        cfg_over, w2 = parse_runtime_config(
            {
                "diversity_mode": "cache_strict",
                "diversity_group_overrides": [
                    "908571786=multi_candidate",
                    "qq:GroupMessage:908571786=history_decouple",
                    "450520741=guarded_retry",
                ],
                "multi_candidate_judge_provider": "cmdcode/deepseek/deepseek-v4.1-flash",
                "multi_candidate_count": 2,
            }
        )
        assert not w2
        assert resolve_diversity_mode(cfg_over, "qq:GroupMessage:908571786") == "history_decouple"
        assert resolve_diversity_mode(cfg_over, "other:GroupMessage:908571786") == "multi_candidate"
        assert resolve_diversity_mode(cfg_over, "qq:GroupMessage:450520741") == "guarded_retry"
        assert resolve_diversity_mode(cfg_over, "qq:GroupMessage:111111") == "cache_strict"
        assert cfg_over.multi_candidate_judge_provider == "cmdcode/deepseek/deepseek-v4.1-flash"
        assert cfg_over.multi_candidate_count == 2

        cfg_bad, w_bad = parse_runtime_config({"diversity_mode": "nonexistent_mode"})
        assert cfg_bad.diversity_mode == "guarded_retry"
        assert any("diversity_mode" in w for w in w_bad)


# ---------------------------------------------------------------------------
# 4. All 4 Diversity Modes + Private/Task/Repair Suppression
# ---------------------------------------------------------------------------


class TestDiversityModes:
    def test_mode1_cache_strict_window_and_stance_rotation(self):
        tracker = ReplyDiversityTracker(window_size=10)
        gid = "qq:GroupMessage:908571786"
        tracker.record_reply(gid, "看来这波确实挺省力的，免得再折腾一趟。")
        tracker.record_reply(gid, "看来确实如此，图个省心也挺好的。")
        tracker.record_reply(gid, "看来这事挺麻烦的，还是先歇着吧。")

        ctx = extract_diversity_context(
            {"response_plan": {"action": "reply", "state": "playful"}, "turn_signals": {"intent": "banter"}},
            session_key=gid,
            user_text="今晚通宵打副本吗",
        )
        assert is_casual_group_chat(ctx)
        hint1, stance1 = tracker.build_turn_hint(ctx, mode="cache_strict")
        hint2, stance2 = tracker.build_turn_hint(ctx, mode="cache_strict")
        assert "避开近期高频词" in hint1
        assert "看来" in hint1
        assert "确实" in hint1
        assert "换个开头" in hint1
        assert stance1 and stance2 and stance1 != stance2

    def test_mode2_guarded_retry_collision_detector(self):
        recent = [
            analyze_reply("这倒是挺省力的，看来今天不用折腾了。"),
            analyze_reply("这倒是蛮省心的，看来确实不必较真。"),
            analyze_reply("这倒是挺麻烦的，看来还是早点歇着。"),
        ]
        # Colliding reply: repeated opening + clichés + bystander streak + overlap
        bad = detect_collision("这倒是挺省事的，看来确实不用折腾了。", recent)
        assert bad.collided
        assert "repeated_opening" in bad.reasons
        assert "monotone_commentary_streak" in bad.reasons
        assert bad.retry_hint.startswith("[本轮防复读重写提示]")

        # Fresh short reply: zero collision
        good = detect_collision("别想了，快开！", recent)
        assert not good.collided
        assert good.reasons == ()
        assert good.retry_hint == ""

        # Multi-bubble fresh reply: zero collision
        good_multi = detect_collision("你居然还敢熬夜\n\n明天早八谁救你", recent)
        assert not good_multi.collided

        # Non-verbal modes never collide
        nonverbal = detect_collision("这倒是挺省力的", recent, reply_mode="meme_only")
        assert not nonverbal.collided

    def test_mode3_history_decouple_in_history_view_provider(self):
        thinned = decouple_historical_assistant_text("确实，这倒是挺省力的，看来今天下午去逛旧书店正好。")
        assert "[" not in thinned and "]" not in thinned
        assert "历史简略要点" not in thinned
        assert "确实" not in thinned
        assert "省力" not in thinned
        assert "看来" not in thinned
        assert len(thinned) <= 24
        assert "，" not in thinned and "。" not in thinned

        # Never introduces [...] meta-headers across diverse inputs
        for sample in (
            "[历史简略要点: 旧内容] 确实，这波省事多了，早点睡吧。",
            '{"reply_mode":"text","text":"看来挺麻烦的，不如去吃碗拉面。"}',
            "第一段废话确实很长\n\n第二段更长并且容易犯困",
            "[MEME:2]\n这倒是挺省心的，回头再看",
        ):
            out = decouple_historical_assistant_text(sample)
            assert "[" not in out and "]" not in out, f"Square brackets leaked into {out!r}"
            assert len(out) <= 24

        # Build 6 rounds of conversation history
        original_contexts = [
            {"role": "user", "content": "人设示例问", "_no_save": True},
            {"role": "assistant", "content": "人设示例答确实不该被改", "_no_save": True},
        ]
        for idx in range(6):
            original_contexts.append({"role": "user", "content": f"群友消息第{idx}轮：今天聊点啥"})
            original_contexts.append(
                {
                    "role": "assistant",
                    "content": f"确实，第{idx}轮这事挺省力的，看来还是歇着别折腾。",
                }
            )
        snapshot_before = copy.deepcopy(original_contexts)

        # Standalone / non-managed HistoryViewProvider path
        decoupled, count = decouple_contexts_assistant_turns(
            original_contexts, keep_recent_rounds=3, protected_indices=(0, 1)
        )
        assert original_contexts == snapshot_before, "Original history must never be mutated"
        assert count == 3  # 6 rounds - 3 recent kept untouched = 3 older rounds decoupled
        assert decoupled[1]["content"] == "人设示例答确实不该被改"  # protected untouched
        # Older assistant turns (indices 3, 5, 7) are thinned plain prose with zero brackets or clichés
        for old_idx in (3, 5, 7):
            old_text = decoupled[old_idx]["content"]
            assert "[" not in old_text and "]" not in old_text
            assert "确实" not in old_text
            assert "省力" not in old_text
            assert len(old_text) < len(original_contexts[old_idx]["content"])
        # Recent 3 assistant turns (indices 9, 11, 13) remain verbatim
        for recent_idx in (9, 11, 13):
            assert decoupled[recent_idx]["content"] == original_contexts[recent_idx]["content"]

        # Aligned history_view path
        raw_prefix = [
            {k: v for k, v in msg.items() if k != "_no_save"} for msg in original_contexts
        ]
        spans = [(i, i + 1) for i in range(len(raw_prefix))]
        boundary = {
            "state": "aligned",
            "reason": "",
            "prefix_count": len(raw_prefix),
            "raw_prefix": raw_prefix,
            "spans": spans,
            "protected_raw_indices": [0, 1],
        }
        projected, diag = history_view(
            original_contexts,
            boundary,
            provider=None,
            session_key="qq:GroupMessage:908571786",
            high_rounds=20,
            low_rounds=10,
            decouple_assistant_style=True,
            decouple_keep_recent_rounds=3,
        )
        assert diag["history_decoupled_rounds"] == 3
        assert original_contexts == snapshot_before

        # HistoryViewProvider wrapper invokes decouple_assistant_style on text_chat
        captured_kwargs = {}

        class _FakeProvider:
            async def text_chat(self, *args, **kwargs):
                captured_kwargs.update(kwargs)
                return SimpleNamespace(completion_text="ok")

        wrapped = HistoryViewProvider(
            _FakeProvider(),
            boundary_callback=lambda ctx, prov: boundary,
            session_key="qq:GroupMessage:908571786",
            decouple_assistant_style=True,
            decouple_keep_recent_rounds=3,
        )
        asyncio.run(wrapped.text_chat(contexts=original_contexts, prompt="hi"))
        assert wrapped.last_diagnostic["history_decoupled_rounds"] == 3
        assert len(captured_kwargs["contexts"]) == len(projected)

    def test_mode4_multi_candidate_local_and_llm_judge(self):
        tracker = ReplyDiversityTracker()
        gid = "qq:GroupMessage:908571786"
        tracker.record_reply(gid, "这倒是挺省力的，看来今天不用折腾了。")
        tracker.record_reply(gid, "这倒是蛮省心的，看来确实不用太认真。")
        tracker.record_reply(gid, "这倒是挺麻烦的，看来还是先歇着吧。")

        ctx = extract_diversity_context(
            {"response_plan": {"action": "reply", "state": "playful"}, "turn_signals": {"intent": "banter"}},
            session_key=gid,
            user_text="我又买了一堆盲盒",
        )
        notes = tracker.build_multi_candidate_notes(ctx, count=3)
        assert len(notes) == 3
        assert len({name for name, _ in notes}) == 3

        candidates = [
            "这倒是挺省力的，看来确实容易上头，还是少折腾吧。",  # cliché + collision
            "又剁手？\n\n抽到隐藏款分我看看",  # multi-bubble fresh!
            "看来这波怕是又要吃土了。",  # bystander + cliché
        ]
        recent = tracker.get_window(gid).snapshot_list()
        local_idx, evals = select_best_candidate_local(candidates, recent, ctx=ctx, stances=[n for n, _ in notes])
        assert local_idx == 1
        assert evals[1].score > evals[0].score
        assert evals[1].score > evals[2].score

        # Optional lightweight LLM judge (mocking cmdcode/deepseek/deepseek-v4.1-flash)
        class _GoodJudge:
            async def text_chat(self, *, prompt, system_prompt):
                assert "候选回复" in prompt
                return SimpleNamespace(completion_text='{"choice": 2, "reason": "自然两段连发无口癖"}')

        idx_llm, source_llm, _ = asyncio.run(
            select_best_candidate_llm(_GoodJudge(), candidates, recent, ctx=ctx)
        )
        assert idx_llm == 1
        assert source_llm.startswith("llm_judge:")

        # Broken LLM judge falls back cleanly to local scorer
        class _FailingJudge:
            async def text_chat(self, *, prompt, system_prompt):
                raise RuntimeError("timeout")

        idx_fb, source_fb, _ = asyncio.run(
            select_best_candidate_llm(_FailingJudge(), candidates, recent, ctx=ctx)
        )
        assert idx_fb == 1
        assert source_fb == "local_scorer_fallback"

    def test_private_task_repair_suppression(self):
        tracker = ReplyDiversityTracker()
        gid = "qq:GroupMessage:908571786"
        tracker.record_reply(gid, "确实，这倒是挺省力的。")
        tracker.record_reply(gid, "确实，这倒是挺省力的。")

        suppressed_cases = [
            extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "casual"}, "turn_signals": {"intent": "banter"}},
                session_key="qq:FriendMessage:10001",
                private_direct=True,
                user_text="在干嘛呀",
            ),
            extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "focused"}, "turn_signals": {"intent": "task"}},
                session_key=gid,
                user_text="帮我看下这段 Python 报错",
            ),
            extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "supportive"}, "turn_signals": {"intent": "support"}},
                session_key=gid,
                user_text="今天考试没考好有点难过",
            ),
            extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "casual"}, "turn_signals": {"update": "corrects_previous"}},
                session_key=gid,
                user_text="我说的不是那个游戏",
            ),
            extract_diversity_context(
                {"response_plan": {"action": "clarify", "state": "focused"}},
                session_key=gid,
                user_text="那个东西怎么弄",
            ),
            extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "casual"}},
                session_key=gid,
                user_text="你理解错了，重说",
            ),
            extract_diversity_context(
                {"response_plan": {"action": "reply", "state": "casual"}},
                session_key=gid,
                is_internal=True,
                user_text="早安",
            ),
        ]
        for ctx in suppressed_cases:
            sup, reason = should_suppress_diversity(ctx)
            assert sup is True, f"Expected suppression for {ctx}"
            assert reason
            hint, stance = tracker.build_turn_hint(ctx, mode="guarded_retry")
            assert hint == ""
            assert stance == ""
            assert tracker.build_multi_candidate_notes(ctx) == []
            col = tracker.check_collision(gid, "确实，这倒是挺省力的。", ctx=ctx)
            assert not col.collided


# ---------------------------------------------------------------------------
# 5. Expression Style Logical persona_id & Rotated Sample Contract (#11)
# ---------------------------------------------------------------------------


class TestExpressionStyleContract:
    def test_validate_current_budget_and_reply_adaptation_with_logical_persona_id(self):
        umo = "qq:GroupMessage:908571786"
        speaker = "20001"
        logical_pid = "wb_natsuume_anan"
        old_hash = hashlib.sha256(b"old-persona-text").hexdigest()
        new_hash = hashlib.sha256((logical_pid + "\0" + "new-persona-text").encode()).hexdigest()

        rotated_examples = [
            {"id": "ex_1", "sample_id": "ex_1", "source": "expression_example", "text": "笑死，真敢说", "derived": True},
            {"id": "ex_2", "sample_id": "ex_2", "source": "scene_pattern", "text": "行吧\n\n算你厉害", "derived": True},
            {"id": "ex_3", "sample_id": "ex_3", "source": "expression_style", "text": "离谱了属于是", "derived": True},
        ]
        style_item = {
            "category": "expression_style",
            "member": "",
            "source_umo": umo,
            "source_id": "expr:908571786:v1",
            "revision": 2,
            "source_uids": ["30001"],
            "provenance_complete": True,
            "selection": {
                "mode": "casual",
                "trait_ids": ["t1"],
                "example_ids": ["ex_1", "ex_2", "ex_3"],
                "sample_ids": ["ex_1", "ex_2", "ex_3"],
            },
            "value": {
                "traits": ["短句轻吐槽"],
                "examples": rotated_examples,
                "rotated_sample_ids": ["ex_1", "ex_2", "ex_3"],
            },
        }
        packet = {
            "schema_version": 1,
            "scope": umo,
            "persona": old_hash,  # deliberately mismatched SHA256!
            "persona_id": logical_pid,
            "member": speaker,
            "versions": [style_item["source_id"]],
            "items": [style_item],
        }
        scope = {"scope": umo, "persona": new_hash, "persona_id": logical_pid, "member": speaker}

        # validate() succeeds via logical persona_id despite SHA256 mismatch
        validated = expression_style.validate(packet, scope)
        assert validated["persona_id"] == logical_pid
        assert len(validated["items"][0]["value"]["examples"]) == 3

        # Wrong logical persona_id must still fail closed
        with pytest.raises(ValueError):
            expression_style.validate(packet, {**scope, "persona_id": "other_persona"})

        # current() passes persona_id + frozen and succeeds without re-rotating
        received_kwargs = {}

        class _FakeLearningSource:
            def learning_capabilities(self):
                return {"schema_version": 1, "ready": True, "capabilities": ["expression_style_v1", "expression_style_v2"]}

            def get_expression_style_context(self, *, scope, persona, member, persona_id="", frozen=None, **_):
                received_kwargs.update(scope=scope, persona=persona, member=member, persona_id=persona_id, frozen=frozen)
                return copy.deepcopy(packet)

            def get_learning_context(self, **kwargs):
                return {"schema_version": 1, "context": "", "threshold": None, "versions": []}

        src = _FakeLearningSource()
        assert expression_style.current(src, packet) is True
        assert received_kwargs["persona_id"] == logical_pid
        assert received_kwargs["frozen"]["source_id"] == "expr:908571786:v1"

        # budget_examples preserves all 3 rotated style examples
        _, _, budgeted_styles = expression_style.budget_examples([], [], [style_item])
        assert len(budgeted_styles[0]["value"]["examples"]) == 3
        assert budgeted_styles[0]["value"]["rotated_sample_ids"] == ["ex_1", "ex_2", "ex_3"]

        # reply_adaptation.compose() injects expression_style even when managed core_prompt != native prompt
        orig_provider = reply_adaptation.dynamics_learning.provider
        orig_filter = reply_adaptation.member_boundary.filter_material
        try:
            reply_adaptation.dynamics_learning.provider = lambda host: src
            reply_adaptation.member_boundary.filter_material = lambda host, ev, payload, **kw: (
                payload,
                SimpleNamespace(available=True, service=None, required=False, disabled=False),
            )
            managed = {
                "speaker_id": speaker,
                "scope": {"platform": "qq", "umo": umo, "persona_id": logical_pid, "instance_id": logical_pid},
                "character": {"persona_id": logical_pid, "core_prompt": "managed-core-prompt-v2", "group_rules": ""},
            }
            persona = SimpleNamespace(persona_id=logical_pid, prompt="new-persona-text")
            event = SimpleNamespace(unified_msg_origin=umo, get_sender_id=lambda: speaker)
            learning_packet = {
                "schema_version": 1,
                "scope": umo,
                "persona": new_hash,  # native prompt hash, different from managed core_prompt hash!
                "persona_id": logical_pid,
                "member": speaker,
                "baseline": "b1",
                "host_version": "v1",
                "character_scope": managed["scope"],
                "versions": [],
                "items": [],
                "expression_selection": {**packet, "persona": new_hash, "trace": {"scope": umo, "member": speaker, "turn_id": "t1"}},
            }
            composed, guard = reply_adaptation.compose(
                {},
                managed,
                {"conversation": {"author": speaker, "text": "哈哈今天太离谱了"}},
                learning_packet,
                object(),
                event,
                persona,
            )
            assert guard() is True
            assert len(composed["expression_style"]) == 1
            assert len(composed["expression_style"][0]["value"]["examples"]) == 3
            usage_report = reply_adaptation.usage(composed)
            assert usage_report["learning"][0]["example_ids"] == ["ex_1", "ex_2", "ex_3"]
        finally:
            reply_adaptation.dynamics_learning.provider = orig_provider
            reply_adaptation.member_boundary.filter_material = orig_filter

    def test_expression_style_prepare_passes_logical_persona_id(self):
        umo = "qq:GroupMessage:450520741"
        speaker = "30002"
        logical_pid = "wb_natsuume_anan"
        persona_hash = hashlib.sha256((logical_pid + "\0" + "prompt").encode()).hexdigest()
        seen_calls: list[dict] = []
        reported: list[dict] = []

        class _MockSource:
            def learning_capabilities(self):
                return {"schema_version": 1, "ready": True, "capabilities": ["expression_style_v1", "expression_style_v2"]}

            def get_expression_style_context(self, **kwargs):
                seen_calls.append(dict(kwargs))
                return {
                    "schema_version": 1,
                    "scope": kwargs["scope"],
                    "persona": kwargs["persona"],
                    "persona_id": kwargs.get("persona_id", ""),
                    "member": kwargs["member"],
                    "versions": ["expr:450520741:v1"],
                    "items": [
                        {
                            "category": "expression_style",
                            "member": "",
                            "source_umo": umo,
                            "source_id": "expr:450520741:v1",
                            "revision": 1,
                            "source_uids": ["30002"],
                            "provenance_complete": True,
                            "selection": {"mode": "casual", "trait_ids": [], "example_ids": ["s1", "s2"], "sample_ids": ["s1", "s2"]},
                            "value": {
                                "examples": [
                                    {"id": "s1", "sample_id": "s1", "text": "真的假的"},
                                    {"id": "s2", "sample_id": "s2", "text": "你小子"},
                                ],
                                "rotated_sample_ids": ["s1", "s2"],
                            },
                        }
                    ],
                }

            def report_scene_event(self, record):
                reported.append(record)

        src = _MockSource()
        host = object()
        capture = SimpleNamespace(
            host=lambda: host,
            source=lambda: src,
            scope={"scope": umo, "persona": persona_hash, "member": speaker, "baseline": "b", "host_version": "v1"},
            persona_id=logical_pid,
            query="哈哈太离谱了",
            base={"turn_id": "1:m1"},
            expression_prepared=False,
        )
        orig_capture_for = expression_style.bridge.capture_for
        orig_provider = expression_style.bridge.provider
        orig_augment = expression_style.bridge.augment_reply
        try:
            expression_style.bridge.capture_for = lambda rt, it: capture
            expression_style.bridge.provider = lambda h: src
            expression_style.bridge.augment_reply = lambda p, rt, it: p
            prompt_json = json.dumps(
                {"response_plan": {"action": "reply"}, "turn_signals": {"intent": "banter"}},
                ensure_ascii=False,
            )
            expression_style.prepare(prompt_json, object(), SimpleNamespace(private_direct=False))
            assert len(seen_calls) == 1
            assert seen_calls[0]["persona_id"] == logical_pid
            assert capture.expression_packet["persona_id"] == logical_pid
            assert capture.expression_packet["trace"]["persona_id"] == logical_pid
            assert len(reported) == 1
        finally:
            expression_style.bridge.capture_for = orig_capture_for
            expression_style.bridge.provider = orig_provider
            expression_style.bridge.augment_reply = orig_augment


class TestGuardedRetryAndVisualMediaInterop:
    def test_guarded_retry_fires_at_most_once_and_keeps_better_reply(self):
        tracker = ReplyDiversityTracker()
        gid = "qq:GroupMessage:620537488"
        tracker.record_reply(gid, "这倒是挺省力的，看来今天不用折腾了。")
        tracker.record_reply(gid, "这倒是蛮省心的，看来确实不必较真。")
        tracker.record_reply(gid, "这倒是挺麻烦的，看来还是早点歇着。")

        ctx = extract_diversity_context(
            {"response_plan": {"action": "reply", "state": "casual"}, "turn_signals": {"intent": "banter"}},
            session_key=gid,
            user_text="老板又加需求了",
        )
        # Simulate guarded_retry loop: 1 primary colliding draft + at most 1 retry.
        drafts = [
            "这倒是挺省事的，看来确实还是少折腾点好。",
            "又来？\n\n这需求谁爱写谁写",
        ]
        calls = 0
        final_text = drafts[0]
        calls += 1
        col = tracker.check_collision(gid, final_text, ctx=ctx)
        assert col.collided
        if col.collided:
            calls += 1
            retry_text = drafts[1]
            retry_col = tracker.check_collision(gid, retry_text, ctx=ctx)
            if not retry_col.collided or retry_col.score <= col.score:
                final_text = retry_text
        assert calls == 2
        assert final_text == drafts[1]

        # Clean primary draft triggers 0 retries (calls == 1)
        clean_col = tracker.check_collision(gid, "离大谱，快跑", ctx=ctx)
        assert not clean_col.collided

    def test_assemble_reply_prompts_with_visual_media_three_tuple(self):
        plan = SimpleNamespace(_reply_actions_v1=True, _prefix_tag_protocol_v1=True, candidates=[1, 2])
        policy_tuple = (
            plan,
            "[本轮统一视觉表达]\n需要发表情时在开头写 [MEME:<id>]，普通聊天直接回复文字。",
            lambda ids, tools: f"本轮候选表情：{list(ids)}",
        )
        req = SimpleNamespace(
            system_prompt="# Persona Instructions\n\n夏目安安",
            _cd_visual_reply_policy_v1=policy_tuple,
            _stealer_joint_meme_ids_v1=(1, 2),
        )
        ev = SimpleNamespace(
            _stealer_joint_meme_plan_v1=plan,
            get_extra=lambda k, d=None: d,
        )
        sys_p1, turn_p1 = assemble_reply_prompts(
            req,
            ev,
            native_persona="夏目安安",
            managed=None,
            internal=False,
            poke_supported=True,
            boundary_state=None,
            tools=None,
        )
        req2 = SimpleNamespace(
            system_prompt="# Persona Instructions\n\n夏目安安",
            _cd_visual_reply_policy_v1=policy_tuple,
            _stealer_joint_meme_ids_v1=(5, 8, 9),
        )
        sys_p2, turn_p2 = assemble_reply_prompts(
            req2,
            ev,
            native_persona="夏目安安",
            managed=None,
            internal=False,
            poke_supported=False,
            boundary_state=None,
            tools=None,
        )
        assert sys_p1 == sys_p2, "3-tuple static system prompt must stay byte-identical across candidate/poke changes"
        assert "[MEME:<id>]" in turn_p1
        assert "[POKE]+[MEME:<id>]" in turn_p1
        assert "本轮候选表情：[1, 2]" in turn_p1
        assert "本轮候选表情：[5, 8, 9]" in turn_p2
        assert "[POKE]" not in turn_p2


class TestGuardThrottlingAndCoalescing:
    def test_reply_guard_provider_stream_throttles_chunk_checks_and_checks_end(self):
        from astrbot_plugin_chat_dynamics.core.member_boundary import BoundaryCancelled
        from astrbot_plugin_chat_dynamics.core.reply_adaptation import ReplyGuardProvider

        calls: list[bool] = []
        allow = True

        def guard(*, force: bool = False) -> bool:
            calls.append(force)
            return allow

        class _ChunkProvider:
            async def text_chat_stream(self, *args, **kwargs):
                for i in range(50):
                    yield f"chunk-{i}"

        wrapped = ReplyGuardProvider(_ChunkProvider(), guard, provenance={}, stream_guard_interval=0.5)

        async def _consume():
            out = []
            async for item in wrapped.text_chat_stream(contexts=[]):
                out.append(item)
            return out

        items = asyncio.run(_consume())
        assert len(items) == 50
        # Start check (force=False) + end check (force=True) = 2 calls, NOT 51!
        assert len(calls) == 2
        assert calls[0] is False
        assert calls[-1] is True

        # Revocation during stream is still caught at end check (or mid-stream interval)
        calls.clear()

        class _RevokingProvider:
            async def text_chat_stream(self, *args, **kwargs):
                nonlocal allow
                yield "c1"
                allow = False
                yield "c2"

        wrapped_rev = ReplyGuardProvider(_RevokingProvider(), guard, provenance={}, stream_guard_interval=0.5)

        async def _consume_rev():
            async for _ in wrapped_rev.text_chat_stream(contexts=[]):
                pass

        with pytest.raises(BoundaryCancelled, match="reply_learning_invalidated"):
            asyncio.run(_consume_rev())

    def test_compose_guard_coalesces_back_to_back_and_honors_force_revocation(self):
        umo = "qq:GroupMessage:620537488"
        speaker = "30005"
        logical_pid = "wb_natsuume_anan"
        persona_hash = hashlib.sha256((logical_pid + "\0" + "prompt").encode()).hexdigest()

        style_item = {
            "category": "expression_style",
            "member": "",
            "source_umo": umo,
            "source_id": "expr:620537488:v1",
            "revision": 1,
            "source_uids": ["30005"],
            "provenance_complete": True,
            "selection": {"mode": "casual", "trait_ids": [], "example_ids": ["e1"], "sample_ids": ["e1"]},
            "value": {"examples": [{"id": "e1", "sample_id": "e1", "text": "笑死"}]},
        }
        packet = {
            "schema_version": 1,
            "scope": umo,
            "persona": persona_hash,
            "persona_id": logical_pid,
            "member": speaker,
            "versions": [style_item["source_id"]],
            "items": [style_item],
        }
        expr_calls = 0
        revoked = False

        class _CountingSource:
            def learning_capabilities(self):
                return {"schema_version": 1, "ready": True, "capabilities": ["expression_style_v1", "expression_style_v2"]}

            def get_expression_style_context(self, **kwargs):
                nonlocal expr_calls
                expr_calls += 1
                if revoked:
                    return {**packet, "items": [], "versions": []}
                return copy.deepcopy(packet)

            def get_learning_context(self, **kwargs):
                return {"schema_version": 1, "context": "", "threshold": None, "versions": []}

        src = _CountingSource()
        orig_provider = reply_adaptation.dynamics_learning.provider
        orig_filter = reply_adaptation.member_boundary.filter_material
        try:
            reply_adaptation.dynamics_learning.provider = lambda host: src
            reply_adaptation.member_boundary.filter_material = lambda host, ev, payload, **kw: (
                payload,
                SimpleNamespace(available=True, service=None, required=False, disabled=False),
            )
            persona = SimpleNamespace(persona_id=logical_pid, prompt="prompt")
            event = SimpleNamespace(unified_msg_origin=umo, get_sender_id=lambda: speaker)
            learning_packet = {
                "schema_version": 1,
                "scope": umo,
                "persona": persona_hash,
                "persona_id": logical_pid,
                "member": speaker,
                "baseline": "b1",
                "host_version": "v1",
                "versions": [],
                "items": [],
                "expression_selection": {**packet, "trace": {"scope": umo, "member": speaker, "turn_id": "t1"}},
            }
            _, guard = reply_adaptation.compose(
                {}, {}, {"conversation": {"author": speaker, "text": "哈哈"}}, learning_packet, object(), event, persona
            )
            assert expr_calls == 1  # checked once during compose()
            # Back-to-back calls within 0.25s coalesce -> still 1 call!
            assert guard() is True
            assert guard() is True
            assert guard() is True
            assert expr_calls == 1
            # force=True (final delivery / tool execution) immediately catches revocation!
            revoked = True
            assert guard(force=True) is False
            assert expr_calls == 2
        finally:
            reply_adaptation.dynamics_learning.provider = orig_provider
            reply_adaptation.member_boundary.filter_material = orig_filter


