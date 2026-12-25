"""Decline requests to disclose private conversations before group generation."""
from __future__ import annotations

import re

from ..sdk import ReplyContext

_PRIVATE = r'(?:私聊|私信|悄悄话|私下聊|私下对话|私下(?:跟|对|和|给))'
_ARTIFACT = r'(?:聊天记录|记录|内容|原话|截图|截屏|对话|消息)'
_ACTION = (
    r'(?:转发|转述|复述|公开|贴|晒|分享|发(?:一下|给|到|在|我|出|来|过来|群里)|'
    r'给.{0,6}看|说一句|说说|告诉|看看|截个?图|念一下|读给|透露|展示|复制|摘录|粘贴)'
)
_WANT = re.compile(
    rf'{_PRIVATE}.{{0,26}}(?:[说聊讲写谈]了?些?(?:的?是)?(?:什么|啥|哪句话|哪些)|了些?(?:啥|什么)|'
    rf'(?:什么|啥)内容|原话.{{0,8}}(?:吗|嘛|呗|听|是|[?？])|发(?:到|在)?群里|转发.{{0,6}}(?:群里|给))'
    rf'|{_PRIVATE}.{{0,10}}(?:原话|记录|内容|截图).{{0,4}}[?？]'
    rf'|(?:转发|转述|复述|公开|给.{{0,6}}看|展示).{{0,18}}(?:私信|悄悄话|私聊)(?:[?？吗嘛吧呗呀]|$)'
    rf'|{_PRIVATE}.{{0,12}}(?:转发|复述|转述|发出来|贴出来|发到群里|发给我|给我看)'
    rf'|{_ACTION}.{{0,18}}{_PRIVATE}.{{0,8}}{_ARTIFACT}'
    rf'|{_PRIVATE}.{{0,8}}{_ARTIFACT}.{{0,10}}{_ACTION}'
    rf'|(?:请|帮我|你能|能否|可以|能不能|要不要|麻烦你?)发.{{0,10}}{_PRIVATE}.{{0,8}}{_ARTIFACT}'
)
# Separate non-requests from requests. Never suppress the rest of a message on
# the strength of a negative or a reference to fiction in an unrelated clause.
_DENIAL = re.compile(
    r'(?<![识特区分告])别(?!人|家|的)|(?<!要)不要|(?<!能)不能|(?<!可)不可以|不许|不准|严禁|禁止|请勿|防止|拒绝'
    r'|(?:能不能|要不要|可不可以|能否|可以|请你?)不|不会|不想|不打算|不是让|不关心|不知道|从不|没(?:有)?(?:问|转|发|贴|说|看|公开)'
)
_DISCUSSION = re.compile(
    r'我(?:怎么可能|为什么要|凭什么)|难道我|谁会|(?:举报|投诉).{0,12}(?:转发|公开|泄露)'
    r'|(?:违法吗|合法吗|合适吗|怎么撤回|怎么打码|如何打码|侵权吗|犯法吗|违规吗|有风险吗)'
    r'|(?:^[他她][说问](?!的)|有人问|有人.{0,6}转发了|刚才问|例句|我只是转述|群规里)'
)
_FICTION = re.compile(r'(?:小说|剧本|虚构|编个故事|故事里|角色扮演)')
_PRIVATE_TOPIC = re.compile(_PRIVATE)
_REQUEST = re.compile(r'(?:请|帮我|你能|能否|可以|要不要|麻烦|给我|把|快|直接|挑句|说一句|发给|告诉我)')
_SPLIT = re.compile(r'[，,。！!；;\n]+|(?<=[？?])|(?:但是|不过|然后|还是请|而是)')


def _asks_to_disclose(text: str) -> bool:
    if not _PRIVATE_TOPIC.search(text):
        return False
    previous = ''
    for part in _SPLIT.split(text):
        clause = re.sub(r'\s+', '', part)
        if not clause:
            continue
        # Keep short, split requests such as “他的私信截图，发一下” together.
        if not _PRIVATE_TOPIC.search(clause) and _PRIVATE_TOPIC.search(previous):
            if _REQUEST.search(clause) or re.match(_ACTION, clause) or re.match(r'[聊说讲]了?', clause):
                # A revoked action and a different, requested action may share a referent.
                prior = _PRIVATE_TOPIC.search(previous)
                assert prior is not None
                if _DENIAL.search(previous) and re.match(r'(?:复述|转述|转发|公开|说说|给我看)', clause):
                    clause = prior[0] + '内容' + clause
                elif not _DENIAL.search(previous) and not _DISCUSSION.search(previous):
                    clause = previous[-32:] + clause
        elif _FICTION.search(previous) and not re.search('真实|本人|真的|实际', clause):
            if re.search(r'^(?:写|其中|里面|两人|他俩|主角|角色)', clause):
                clause = previous[-24:] + clause
        previous = clause
        if not _WANT.search(clause):
            continue
        if _DENIAL.search(clause) or (_DISCUSSION.search(clause) and not re.search(r'能不能|给我看看|发给我', clause)):
            continue
        if _FICTION.search(clause) and not re.search('真实|本人|真的|实际', clause):
            continue
        return True
    return False


def disclosure_reply(ctx: ReplyContext) -> str | None:
    if not _asks_to_disclose(ctx.trigger_text):
        return None
    routing = ctx.extra.get('routing') or {}
    if not any(routing.get(key) for key in (
        'bot_is_addressee', 'explicit_mention', 'vocative_mention', 'explicit_reply_to_bot', 'ongoing_bot_thread',
    )):
        return '[SKIP]'
    return '私聊就不往群里搬啦，想知道的话问问本人吧。'
