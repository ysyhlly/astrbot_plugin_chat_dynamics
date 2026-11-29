"""Optional, cached expression adaptation. Never calls a model or sends a message."""
import inspect
import json
import re
from copy import deepcopy

from . import dynamics_learning as bridge
from .scene_learning import labels, report

GUIDANCE = '''expression_style是本群已审查的表达习惯，明确允许你在自己的性格内采用这些说话形式，而不只是描述对方。
保留身份、立场和自身喜恶；安静或温和不等于必须严肃、完整、正式。日常闲聊可以短句、碎句、省略、语气词、轻吐槽，自然收住。
结合本轮具体内容，少复述、少无必要总结和建议、少习惯性反问；不是每句都缩短或装俏皮。不得照搬示例的事实或经历。
示例是加工过的写法参考，不是固定台词。不要连续使用同一个口头禅、开头、结尾或相同句式；没有相称的梗就不用梗。
认真求助、倾诉、纠正和明确边界优先；保留必要信息、代码和格式。语义不明时只调整措辞，不擅自添加玩笑。'''


def _supports_expression_style(caps):
    return 'expression_style_v2' in caps or 'expression_style_v1' in caps


def _accepts_persona_id(source, method_name='get_expression_style_context'):
    try:
        caps = source.learning_capabilities().get('capabilities', [])
        if 'expression_style_v2' in caps:
            return True
    except Exception:
        pass
    fn = getattr(source, method_name, None)
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters
        return 'persona_id' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (ValueError, TypeError):
        return False


def _persona_identity_matches(packet, scope):
    p_pid = str(packet.get('persona_id') or '').strip()
    s_pid = str(scope.get('persona_id') or '').strip()
    if p_pid and s_pid:
        return p_pid == s_pid
    return packet.get('persona') == scope.get('persona')


def corrections(query):
    if any(mark in query for mark in ('“', '”', '「', '」', '"', '?', '？')):
        return []
    first = re.split(r'[，,。！!\n]', query.strip(), maxsplit=1)[0].strip()
    groups = [({'太正式', '太正式了', '你太正式了', '太正经了', '别这么正经', '别那么正式'}, '这轮直接用自然口语回应。不解释或评价自己刚才的口吻，不宣布调整计划。'),
              ({'别解释', '不用解释', '不用解释这么多', '别说那么多'}, '停止展开当前说明，只需简短接住，不扩大成拒绝说话。'),
              ({'别每次都问', '不要老问', '别老反问', '不用每次都问'}, '本轮不追加习惯性追问。无需解释、安抚或保证以后如何。'),
              ({'不要老用这个词', '别老用这个词'}, '这轮换个说法。不重复该词，不自责、不解释，也不声称永久记住；不编造具体禁词。')]
    return [instruction for phrases, instruction in groups if first in phrases]


def validate(packet, scope):
    if (not isinstance(packet, dict) or packet.get('schema_version') != 1 or ':GroupMessage:' not in scope['scope']
            or packet.get('scope') != scope.get('scope') or packet.get('member') != scope.get('member')
            or not _persona_identity_matches(packet, scope)):
        raise ValueError('invalid expression identity')
    rows = packet.get('items')
    if not isinstance(rows, list) or len(rows) > 1 or len(json.dumps(packet, ensure_ascii=False, allow_nan=False)) > 4000:
        raise ValueError('expression budget exceeded')
    for r in rows:
        if (not isinstance(r, dict) or r.get('category') != 'expression_style' or r.get('member') != ''
                or r.get('source_umo') != scope['scope'] or not isinstance(r.get('source_id'), str)
                or type(r.get('revision')) is not int or r['revision'] < 1 or not isinstance(r.get('value'), dict)
                or not isinstance(r.get('selection'), dict) or not isinstance(r.get('source_uids'), list)
                or r.get('provenance_complete') is not True):
            raise ValueError('invalid expression item')
    if packet.get('versions') != [r['source_id'] for r in rows]:
        raise ValueError('invalid expression versions')
    return deepcopy(packet)


def current(source, packet):
    try:
        caps = source.learning_capabilities().get('capabilities', [])
        if not _supports_expression_style(caps):
            return False
        scope = {k: packet[k] for k in ('scope', 'persona', 'member')}
        if packet.get('persona_id'):
            scope['persona_id'] = str(packet['persona_id'])
        if not packet.get('items'):
            return True
        row = packet['items'][0]
        frozen = {k: row[k] for k in ('source_id', 'revision', 'selection')}
        call_kwargs = {k: scope[k] for k in ('scope', 'persona', 'member')}
        if scope.get('persona_id') and _accepts_persona_id(source):
            call_kwargs['persona_id'] = scope['persona_id']
        latest = validate(source.get_expression_style_context(**call_kwargs, frozen=frozen), scope)
        return latest['items'] == packet['items']
    except Exception:
        return False


def prepare(prompt, runtime, item):
    capture = bridge.capture_for(runtime, item)
    if capture is None or getattr(item, 'private_direct', False):
        return prompt
    host, source = capture.host(), capture.source()
    try:
        caps = source.learning_capabilities().get('capabilities', []) if source is not None else []
        if host is None or source is None or bridge.provider(host) is not source or not _supports_expression_style(caps):
            return prompt
        payload = json.loads(prompt)
        if payload.get('response_plan', {}).get('action') not in {'reply', 'acknowledge', 'close', 'clarify'}:
            return prompt
        if not getattr(capture, 'expression_prepared', False):
            capture.expression_prepared = True
            persona_id = str(getattr(capture, 'persona_id', '') or '').strip()
            call_scope = dict(capture.scope)
            validate_scope = dict(capture.scope)
            if persona_id:
                validate_scope['persona_id'] = persona_id
                if _accepts_persona_id(source):
                    call_scope['persona_id'] = persona_id
            packet = validate(source.get_expression_style_context(**call_scope,
                scene=labels(payload.get('turn_signals') or payload.get('interaction_understanding') or {}), action=payload['response_plan']['action'], query=capture.query), validate_scope)
            trace = {k: capture.scope[k] for k in ('scope', 'persona', 'member')}
            if persona_id:
                trace['persona_id'] = persona_id
            trace['turn_id'] = capture.base['turn_id']
            capture.expression_packet = {**packet, 'trace': trace, 'corrections': corrections(capture.query)}
            report(source, {**trace, 'stage': 'selected', 'refs': [{k:r[k] for k in ('source_id', 'revision', 'category')} for r in packet['items']]})
        return bridge.augment_reply(prompt, runtime, item)
    except Exception:
        return prompt


def budget_examples(profiles, scenes, styles):
    """Up to 3 rotated examples across channels, without mutating frozen input/guards."""
    profiles, scenes, styles = deepcopy(profiles), deepcopy(scenes), deepcopy(styles)
    budget = 3
    seen = set()
    def distinct(values, key, limit):
        selected = []
        for v in values:
            if not isinstance(v, dict):
                continue
            signature = str(v.get(key, '')).strip()
            if signature and signature not in seen and len(selected) < limit:
                seen.add(signature)
                selected.append(v)
        return selected
    if styles:
        # expression_style_v2 dynamically rotates 2-3 scene-matched samples per turn; preserve up to 3.
        limit = 3
        for row in styles:
            examples = distinct(row['value'].get('examples', []), 'text', min(limit, budget))
            row['value']['examples'] = examples
            if 'rotated_sample_ids' in row['value']:
                row['value']['rotated_sample_ids'] = [
                    str(v.get('sample_id') or v.get('id') or '')
                    for v in examples
                    if v.get('sample_id') or v.get('id')
                ]
            budget -= len(examples)
    for row in scenes:
        row['value']['examples'] = distinct(row['value'].get('examples', []), 'response', budget)
        budget -= len(row['value']['examples'])
    kept = []
    for row in profiles:
        if row.get('category') == 'expression_example':
            signature = str(row.get('value', {}).get('expression', '')).strip()
            if budget <= 0 or signature in seen:
                continue
            seen.add(signature)
            budget -= 1
        kept.append(row)
    return kept, scenes, styles
