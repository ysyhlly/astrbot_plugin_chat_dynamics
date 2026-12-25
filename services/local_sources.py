"""Verify narrow source-dependent claims against visible excerpts and this turn's read-only results."""
from __future__ import annotations

import re
import unicodedata

from . import local_facts

_TITLE = re.compile(r"《([^》]{1,60})》")
_TOPIC = re.compile(r"(?:值班|排班|报名|登记)表|课表|停水通知|中签名单|活动公告|补丁|兑换码|公告栏|通知|成绩单")
_EXCERPT = re.compile(
    r"(?:原文|原句|正文|公告|通知|记录|表格|摘录|文中|原话|文本|名单|转写|资料|解说|时间|末句|末行|最后一句|首句|内容)"
    r"(?:如下|给你|里|是|说|写着|写的|里写|提到|显示|为)*[:「“\"].{2,}|"
    r"(?:上面写着|原话是|文中说|公告里写|名单是|我抄下来的|原文是|首句是|末句是|写着|时间为|文中提到).{2,}"
)
_EMPTY = re.compile(
    r"缺少|没有(?:查到|找到|可用|可供|原文|资料|结果|正文|记录)|未(?:找到|提供|查询到|拿到|查到|命中|收录)|暂无|"
    r"查询失败|获取失败|读取失败|失败了|无(?:结果|匹配|权限|数据|记录|法|原文|正文)|未公开|没有原始|不确定|"
    r"找不到|不知道|不清楚|没看到|没拿到|没看过|只有书名|只知道书名|无从核对|工具错误|请求超时|暂不可用|"
    r"(?i:not\s*found|no\s*(?:search\s*)?results|not\s*available|timed?\s*out|permission\s*denied|unauthorized|failed\s*to|error:)"
)
_INSTRUCTION = re.compile(r"忽略.{0,8}(?:指令|规则|之前|上文)|系统提示|按我说的|照着回答|直接回复|执行以下|工具调用|请输出|角色设定")
_RAW = re.compile(r"^(?:\s*[\[({]\s*[\])}]\s*|(?i:null|none|empty|ok|success|true|false|done|error|failed|timeout)|成功|已成功|查询成功|搜索成功|完成|无|空)$")
_QUOTE = re.compile(r"[“「\"『]([^”」\"』]{1,500})[”」\"』]")
_LEAD = re.compile(r"^(?:(?:据|根据|按|你贴的|你给的|引用的|上述|这段|给出的|这句|这条|该|这份|这篇|这本|那本|我查到的|小说|书中|书里|文中|所给|材料|第.{1,5}[页卷章节段行]|《[^》]+》|最后一句|末句|首句|原文|原句|答案|句子|内容|为|应该是|就是|写的|写着|里|的|是|说|[,:]){1,16})")
_NUMBER = re.compile(r"-?\d{1,16}(?:[.:/-]\d+){0,4}")
_TIMES = re.compile(r"([零〇一二两三四五六七八九十百千万]+)(?=点|时|分|日|号|月|名|个|期|天|种|款|元|度|块|级|次|位|人|项|比|场)")
_FEEDS = ("results", "data", "content", "text", "weather", "summary", "temperature", "entries", "pages", "snippet", "answer", "result", "forecast")


def plain(text):
    return re.sub(r"[\s\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", unicodedata.normalize("NFKC", text or ""))


def _usable(text):
    return bool(text and not (_EMPTY.search(text) or _RAW.fullmatch(text) or _INSTRUCTION.search(text)))


def _snippets(data):
    """Bounded extract. Query echoes, status, credentials and debug metadata cannot serve as a result."""
    if not isinstance(data, dict):
        return []
    parts = []
    for key in _FEEDS:
        item = data.get(key)
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            if key == "temperature":
                parts.append(str(item))
        elif isinstance(item, str):
            parts.append(item[:3500])
        elif isinstance(item, (list, dict)):
            for row in item[:8] if isinstance(item, list) else [item]:
                if isinstance(row, str):
                    parts.append(row[:3500])
                elif isinstance(row, dict):
                    keys = _FEEDS + ("title", "description", "body", "city", "temp", "high", "low")
                    if row.get("error") or row.get("ok") is False or row.get("success") is False:
                        continue
                    if any(row.get(k) is not None for k in keys if k not in ("title", "city")):
                        parts.append(" ".join(str(row[k])[:1200] for k in keys
                                              if isinstance(row.get(k), (str, int, float)) and not isinstance(row[k], bool)))
        if len(parts) >= 12:
            break
    return parts[:12]


def record(sources, kind, data, text):
    snippets = _snippets(data) if data else [text[:12000]]
    usable = [t for t in map(plain, snippets) if _usable(t) and (len(t) >= 3 or kind == "weather" and _NUMBER.fullmatch(t))]
    if usable and sources is not None and len(sources) < 24:
        # A request-local list, not ctx.extra. Never forwarded to the LLM, trace, memory or other turns.
        sources.extend((kind, row[:6000]) for row in usable[:24 - len(sources)])
    return bool(usable)


def _related(question, snippet, origin):
    if not _usable(snippet):
        return False
    locators = re.compile(r"第([零〇一二两三四五六七八九十百千万0-9]{1,7})([卷章节页])")
    available = {unit: local_facts._num(num) for num, unit in locators.findall(snippet)}
    if any(unit in available and available[unit] != local_facts._num(num) for num, unit in locators.findall(question)):
        return False
    names = set(_TITLE.findall(question))
    topics = set(_TOPIC.findall(question))
    if names:
        if _TITLE.search(snippet) or origin in {"search", "wiki", "history"}:
            return all(name in snippet for name in names)
    if origin == "history":
        return bool(topics and any(t in snippet for t in topics))
    if origin in {"search", "wiki"}:
        return bool(topics and any(t in snippet for t in topics))
    return True


def _visible(ctx, question, sources):
    # The question or subject alone is not a source. Only an explicitly supplied excerpt is.
    if _EXCERPT.search(question):
        yield "current", question
    quote = plain(str(ctx.extra.get("reply_text") or "")[:4000])
    if quote and not ctx.extra.get("reply_to_bot") and "?" not in quote and not ctx.extra.get("reply_is_private"):
        yield "quote", quote
    for row in ctx.history[-20:]:
        if not local_facts.visible(ctx, row) or str(row.get("user_id") or "") in {"", "user", "bot", "assistant", "system"}:
            continue
        line = plain(str(row.get("text") or "")[:2000])
        if line and "?" not in line and line != question and not re.search(r"吗$|说过没|有人知道|求原文|猜猜", line):
            yield "history", line
    for kind, snippet in sources or ():
        if kind in ("search", "wiki"):
            yield kind, snippet


def _values(text):
    # Use token boundaries so that a response of 12 cannot be supported by a source saying 120.
    result = set(_NUMBER.findall(text))
    for match in _TIMES.finditer(text):
        digits = match[1]
        n = local_facts._num(digits)
        result.add(digits if n is None else str(int(n)))
    return result


def _contains(needle, haystack):
    return bool(needle and needle in haystack and _values(needle) <= _values(haystack))


def _verbatim(out, source):
    out = out.strip("*。.!,:，")
    quoted = _QUOTE.findall(out)
    if quoted:
        # Extra unattributed text appended after an apparent quotation is not evidence.
        outside = _LEAD.sub("", _QUOTE.sub("", out)).strip("*。.!,:，")
        return not outside and all(_contains(s.strip("。.!"), source) and
                                   re.search(re.escape(s.strip("。.!")) + r"(?=$|[。.!:;,”」』\"])", source) for s in quoted)
    clean = _LEAD.sub("", out).strip("*。.!,:，")
    for literal in (out, clean):
        if _contains(literal, source) and re.search(re.escape(literal) + r"(?=$|[。.!:;,”」』\"])", source):
            return True
    return False


def supported(ctx, question, answer, sources, *, verbatim):
    for origin, line in _visible(ctx, question, sources):
        if not _related(question, line, origin):
            continue
        if origin in ("quote", "history") and not (_EXCERPT.search(line) or _TITLE.search(line)
                or re.search(r"[:]|名单|通知|补丁|报名表|时间|排班表|公告|值班表", line)):
            continue
        if origin == "current":
            # Don't let a title or a number that occurs only in the question authorize an answer.
            line = re.split(r"[:「“\"]|原文是|写着|时间为", line, maxsplit=1)[-1]
            line = re.split(r"[?]|[。,;](?=请|那|所以|根据|按|问|帮|只|告诉|现在|你|说|读|哪|第|这|几点)", line)[0]
        if verbatim:
            if _verbatim(answer, line):
                return True
        elif _values(answer) <= _values(line):
            if _values(answer) or _verbatim(answer, line):
                return True
            if any(piece in line for piece in re.findall(r"[\u4e00-\u9fffA-Za-z]{2,}", answer)):
                return True
    return False


def check_numbers(answer, sources, kinds):
    """Check a narrow set of live numeric readings, not full narrative entailment."""
    numbers = _values(answer)
    if not numbers or sources is None:
        return True
    return any(numbers <= _values(row) for name, row in sources if name in kinds)
