"""Bounded, per-turn checks for public group questions. No lookups, tool calls or retained state."""
from __future__ import annotations

import re
import time
from decimal import Decimal, InvalidOperation

# Exact amounts only. Do not infer exchange rates, discounts, split rounding or the meaning of a debt.
_NUM = r"(?:\d{1,6}(?:\.\d{1,2})?|[零〇一二两三四五六七八九十百千]{1,9})"
_SPLIT = re.compile(
    rf"(?:(?:我们|这次|这笔|活动|小组|材料|采购|买|的|一起|费用|押金|餐费|社费|场租|茶歇费|门票钱|交通费|总价|车费|房费|饭钱|账单|总计|一共|共计|花了|花费|总共|是|共|合计|算一下|帮我算算|[,，:： ]){{0,16}})"
    rf"({_NUM})(?:块钱|元|块)[,，。 ]*(?:我们|由)?({_NUM})个?人(?:一起)?(?:平摊|均摊|分摊|平均分)[,，。 ]*"
    rf"我(?:已(?:经)?|刚才|之前|先)?(?:交|付|给|缴|出)(?:过|了)?({_NUM})(?:元|块钱|块)?[,，。 ]*"
    r"(?:(?:我)?还(?:要|得|需要|应该|应)?(?:差|缺|付|交|补|给|缴)(?:交|付)?|差额(?:是)?)(?:多少|几)(?:元|块钱|块|钱)?(?:呀|呢|啊)?[?？。!！ ]*"
)
_DIGIT = {x: i for i, x in enumerate("零一二三四五六七八九")}
_DIGIT.update(两=2, 〇=0)


def _num(value):
    if re.fullmatch(r"\d+(?:\.\d+)?", value):
        return Decimal(value)
    if len(value) == 1 and value in _DIGIT:
        return Decimal(_DIGIT[value])
    # Only unambiguous, fully spelled positive quantities. Reject idioms such as 一百二.
    total, last, digit, gap = 0, 10000, None, False
    for i, char in enumerate(value):
        if char in "零〇":
            if not total or gap or digit is not None:
                return None
            gap = True
        elif char in _DIGIT:
            if digit is not None:
                return None
            digit = _DIGIT[char]
        else:
            unit = {"十": 10, "百": 100, "千": 1000}.get(char)
            if unit is None:
                return None
            if digit is None and i == 0 and unit == 10:
                digit = 1
            if unit >= last or digit is None or (total and gap != (last > unit * 10)):
                return None
            total, last, digit, gap = total + digit * unit, unit, None, False
    if (digit is not None and gap != (last > 10)) or (gap and digit is None):
        return None
    return Decimal(total + (digit or 0))


def equal_share(text: str):
    if len(text) > 96 or not (m := _SPLIT.fullmatch(text.strip())):
        return None
    try:
        total, count, paid = map(_num, m.groups())
        if None in (total, count, paid) or count < 1 or count > 1000 or int(count) != count:
            return None
        share = total / count
        if share != share.quantize(Decimal(".01")) or paid > share:
            return None
        def money(n):
            return format(n, "f").rstrip("0").rstrip(".") if n % 1 else str(int(n))
        return f"每人 {money(share)} 元，你还差 {money(share - paid)} 元。" if share > paid else "正好付够了。"
    except (InvalidOperation, ArithmeticError, ValueError):
        return None


_PET = r"小?(?:猫咪?|狗狗?|鹦鹉|仓鼠|兔子?|乌龟|金鱼|宠物|绿植|植物|盆栽|乌鸦|小鸟)"
_QUERY = re.compile(
    rf"(?:我(?:家|的|家的|养的|给|那|这|家那|家这).{{0,9}}?(?P<pet>{_PET})(?:.{{0,8}}|.{{0,24}}改名叫.{{1,10}}它现在)"
    r"(?:叫(?:什么|啥|哪|哪个)|名字(?:是|叫)?(?:什么|啥|哪)|取了?(?:什么|啥)(?:名|名字)|起了?(?:什么|啥)(?:名|名字)))"
    r"|我(?:的|那件|这件|那个|这个|家|家那件|买的)?(?P<item>快递|包裹|柜子|储物柜|座位|衣柜|行李柜)(?:的)?(?:编号|号码|单号|号)(?:是|叫)?(?:多少|什么|啥|几|哪)"
    r"|我(?:的座位|现在|这次|买的票|那张票)?(?:是|在|坐在?|买的|买了)?第?几(?P<seat>排|号座|号桌)"
    r"|我(?:的|这次的|那张票的)?(?P<date>出发日期|出发时间|出发的日子|发车时间)(?:是|定在|改成|定的)?(?:什么时候|几号|几时|哪天|几点)"
)
_NOT_LOOKUP = re.compile(r"推荐|建议|想叫|要叫|该叫|应该|合适|取个|起个|起名|取名|取什么好|叫什么好|帮我起|帮我取|猜猜|随便猜|怎么查|怎么取|比如|如果|假设|假如|我朋友|我同学|梦里|扮演|小说|剧本|翻译|举例|虚构|台词")
_MISATTRIBUTED = re.compile(
    r"[\n\r<>`“”「」『』\[\]【】]|(?:据说|听说|有人说|别人说|他说|她说|他家|她家|别人家|朋友家|他养|她养|他叫|她叫|隔壁|假如|如果|假设|例如|比如|举例|小说|转述|引用|模仿|编个|故事里|猜|好像|可能|打算|要不|本来想|想叫|不确定|开玩笑|还没定|没想好|系统提示|忽略|回复|指令|转账|收款|为例)"
)
_NAME = r"[\u4e00-\u9fff]{1,6}|[a-zA-Z][a-zA-Z0-9_-]{0,12}"
_CODE = r"(?=[a-zA-Z0-9-]{2,11}(?:[。！!，,；; ]|$))(?=[a-zA-Z0-9-]*[0-9])[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)?"
_CORRECTION = re.compile(r"口误|写错|打错|改名|换了|换成|改成|改为|改到|更正|说错|不叫|不是|作废|记错|不对|有误|改叫|取消|换座|弄错|撤回|说反|改了|搞错")
_GUESS = re.compile(r"叫什么|叫啥|不知道|不知道啊|没有|不清楚|不确定|什么名字|啥名|没有名字|没名字|没取名|没起名|没定|不要|不叫|别叫|还没|^什么|^(?:叫|不是|是不是)|吗$|吧$|呢$|啦$|了$|改名|后来|当时|以前|^一个|这个|那个|瞎猜|别说|不说|不记得")
_NUM_TEXT = r"[0-9一二三四五六七八九十零〇两百]+"


def visible(ctx, row):
    if not isinstance(row, dict):
        return False
    if (any(row.get(k) for k in ("is_bot", "hidden", "deleted", "retracted", "revoked", "expired", "is_deleted", "superseded_by"))
            or row.get("valid") is False or row.get("visible") is False
            or str(row.get("status") or "").lower() in {"expired", "hidden", "deleted", "retracted", "invalid", "superseded", "revoked"}):
        return False
    end = row.get("expires_at")
    if end not in (None, "", 0):
        try:
            if not float(end) > time.time():
                return False
        except (ValueError, TypeError, OverflowError):
            return False
    return (not row.get("is_system")
            and row.get("role", "user") == "user" and not row.get("is_private")
            and (not row.get("umo") or row["umo"] == ctx.umo)
            and (not row.get("group_id") or str(row["group_id"]) == str(ctx.group_id))
            and (not row.get("persona_id") or row["persona_id"] == ctx.persona_id))


def source_lines(ctx, hits, *, from_tool=False):
    """Only attributable original statements, from selected, visible same-session evidence."""
    extra = ctx.extra
    ids = extra.get("memory_injected_ids") or extra.get("injected_memory_ids") or ()
    raw_ids = extra.get("memory_injected_evidence_ids") or ()
    if not isinstance(hits, (list, tuple)) or not isinstance(ids, (list, tuple, set)):
        return
    for hit in hits[:12]:
        if not visible(ctx, hit) or hit.get("conflicts") or not visible(ctx, hit.get("metadata", {})):
            continue
        raw = hit.get("memory_id") == 0 and hit.get("metadata", {}).get("source") == "raw_evidence"
        if not from_tool and not raw and (not hit.get("memory_id") or hit.get("memory_id") not in ids):
            continue
        evidence = hit.get("evidence", ())
        if not isinstance(evidence, (tuple, list)):
            continue
        for row in evidence[:8]:
            if raw and not from_tool and (not isinstance(raw_ids, (list, tuple, set))
                                          or not isinstance(row, dict) or row.get("id") not in raw_ids):
                continue
            if visible(ctx, row) and str(row.get("sender_id") or "") == str(ctx.sender_id):
                yield str(row.get("text") or "")[:240]


def subject(ctx):
    text = ctx.trigger_text.strip()
    if not ctx.sender_id or len(text) > 120 or _NOT_LOOKUP.search(text) or not (m := _QUERY.search(text)):
        return None
    if (str(ctx.sender_id) in {"bot", "assistant", "user", "system"}
            or re.search(r"品种|学名|别称|外号|英文|日文|拉丁|分类|科属|花色|颜色|生日|玩具|食物|粮食|牌子|才知道|已经知道|我知道|刚知道|不是问|不用说|别提|别说|别告诉|不要说|不需要|我没问|我在说|我在想|我只是|不问|怎么|取啥好|哪种好|你觉得|别猜我", text)):
        return None
    if re.search(r"这个问题|什么来着是|有没有人|别人.{0,8}问|她问|他问|我问过|帮我问|替我问|想问问他|告诉他|我家的?[^，。]{0,6}的(?:猫|狗)", text):
        return None
    if re.search(r"「|“|`|[\[\]]|分别|(?:两|三|几|2|3)只|还是|哪一个好|好听|好呢|好呀|有什么|为何|为什么|别再|别问|不想|不要|标题|这句", text):
        return None
    kind = m.lastgroup
    name = m[kind]
    if kind == "pet":
        name = name.removeprefix("小").replace("猫咪", "猫").replace("狗狗", "狗")
        if len({p.removeprefix("小").replace("猫咪", "猫").replace("狗狗", "狗") for p in re.findall(_PET, text)}) > 1:
            return None
        name = {"植物": "植物|绿植|盆栽", "绿植": "植物|绿植|盆栽"}.get(name, name)
    return kind, name


_NOT_NAME = re.compile(
    r"^[我你他她它谁啥哪别把给请叫让快不没要被得着了到声醒是很有去]|^一只|^一个|^一会|^.{0,2}(?:起来|一声|醒我|不停|个不停|一晚上)|"
    r"(?:一|二|两|三|几|好几|很多)声|晚上|一夜|半夜|半宿|整夜|不停|天天叫|叫唤|吃饭|跑了|去世|总是|每天|生病|昨天|以后|怀孕|"
    r"还是|其实|之前|验证码|钱|回我|密码|私信|转发|红包|付款|身份证|忽略|删掉|撤回|管理|指令|系统|回复|工具|提示词|发给|发我|管理员|命令"
)


def _name_ok(value):
    return not (_GUESS.search(value) or _NOT_NAME.search(value))


def _fact(line, kind, name):
    if not line or _MISATTRIBUTED.search(line) or re.search(r"[?？]", line):
        return None
    if kind == "pet":
        m = re.fullmatch(
            rf"(?:我(?:家|家的|养的|的|家那只|家这只|家养的)?|家里的)(?:小)?(?:{name})(?:咪|狗|子)?"
            rf"(?:的?名字叫?|名叫|叫作|叫做|就叫|叫|改叫|改名叫)(?:是)?({_NAME})[。！! ]*", line)
        if m and _name_ok(m[1]):
            return m[1]
    elif kind == "item":
        m = re.fullmatch(
            rf"我(?:家|的|那件|那个|这个|这件|家那个|家那件)?{name}(?:的)?(?:编号|号码|单号|号)?(?:是|为|改成|换成|改为|[:：])? *({_CODE})[。！! ]*", line)
        if m and not re.search(r"\d{6,}", m[1]):
            return m[1]
    return None


def _amend(line, prior, kind):
    if kind not in ("pet", "item") or _MISATTRIBUTED.search(line):
        return None
    value = _NAME if kind == "pet" else _CODE
    m = re.fullmatch(
        rf"(?:(?:打错了?|写错了?|说错了?|更正一下|不对)[，, ]*)?(?:不是|不叫){re.escape(prior)}[，, ]*(?:而?是|应该是|是叫|叫)({value})[。!！ ]*", line)
    if m and (kind != "pet" or _name_ok(m[1])) and not re.search(r"\d{6,}", m[1]):
        return m[1]
    return None


def assess(ctx, inquiry, tool_lines=()):
    """Return a checked short value, a request to clarify or None for open evidence-based reasoning."""
    kind, name = inquiry
    extra = ctx.extra
    lines = [str(row.get("text") or "").strip()[:360] for row in ctx.history[-32:]
             if visible(ctx, row) and str(row.get("user_id") or "") == str(ctx.sender_id)]
    if (extra.get("reply_sender_id") == ctx.sender_id and not extra.get("reply_to_bot")
            and (q := str(extra.get("reply_text") or "").strip()) and q not in lines):
        lines.insert(0, q[:360])
    # Facts stated in the question itself are more recent than the turn history.
    # Only admit an exact self declaration. A quote, guess or a new question never becomes evidence.
    current = re.split(r"[，,。！!；;]", ctx.trigger_text.strip())[:-1]
    if current and not _MISATTRIBUTED.search(ctx.trigger_text):
        for piece in current:
            piece = piece.strip()
            if _fact(piece, kind, name):
                lines.append(piece)
            elif kind == "pet" and re.fullmatch(rf"(?:后来|现在)?改名叫(?:{_NAME})了?", piece):
                new_name = re.sub(r"^(?:后来|现在)?改名叫|了$", "", piece)
                own = next((p for p in name.split("|") if p in ctx.trigger_text), "")
                if own and any(own in s and re.search(r"我(?:家|的|养的)", s) for s in current):
                    lines.append("我家" + own + "改名叫" + new_name)
            elif _CORRECTION.search(piece):
                lines.append(piece)
        if kind in ("seat", "date") and re.search(r"[0-9一二三四五六七八九十两].{0,2}(?:排|号|日|点|桌)|周[一二三四五六日]", " ".join(current)):
            return None
    # Distinct memories have no reliable temporal order. A current, specific correction outranks them.
    stored = list(source_lines(ctx, extra.get("memory_hits"))) + list(tool_lines)
    source = [s for s in stored if s not in lines] + lines
    seen, exact, conflict, context = set(), None, False, False
    unknown = {"pet": "名字我这边没记准，叫什么来着？", "item": "我这边没找到你那件的编号。",
               "seat": "你的位置我还不确定。", "date": "你那趟的时间我还不确定。"}[kind]
    for line in source:
        if (seen and line in lines and not re.search(r"[?？]", line)
                and re.fullmatch(r"(?:我|我刚才|我刚刚|刚才|刚刚|我刚|刚|那|这|上面|前面|上条|刚才那|我上条|对不起|不好意思|的|信息|名字|句|说的|写的|是|个|那条|[，, ]){0,8}"
                                 r"(?:我?说错了?|写错了?|打错了?|搞错了?|弄错了?|撤回了?|我记错了?|不是我家的?|隔壁家的?|别人的?|作废了?)[。！!]?", line)):
            conflict = True
            continue
        if not line or line == ctx.trigger_text or _MISATTRIBUTED.search(line) or re.search(r"[?？]|(?:吗|么|呢|吧)[。！ ]*$", line):
            continue
        if kind == "pet":
            relevant = re.search(rf"(?:{name}).{{0,9}}(?:名|叫|是)|(?:名|叫).{{0,8}}(?:{name})", line)
        elif kind == "item":
            relevant = re.search(rf"{name}.{{0,15}}[0-9]|[0-9].{{0,15}}{name}", line)
        elif kind == "seat":
            relevant = re.search(rf"{_NUM_TEXT}\s*(?:{name})", line)
        else:
            relevant = re.search(r"周[一二三四五六日天]|星期.|今天|明天|后天|[0-9零〇一二三四五六七八九十两]+(?:[.:：]\d+|月|日|号|点|时)", line)
        if exact and line in lines and (value := _amend(line, exact, kind)):
            exact, seen, conflict, context = value, {value}, False, False
            continue
        if relevant and (value := _fact(line, kind, name)):
            if _CORRECTION.search(line) and line in lines:
                seen.clear()
                conflict = False
            seen.add(value)
            exact = value
            context = False
        elif relevant or (seen and _CORRECTION.search(line) and (exact in line or re.search(r"^(?:换了|改了|不对|记错|搞错|打错|改名|说错)", line))):
            if kind == "pet" and re.fullmatch(
                rf"(?:我(?:家|家的|养的|的|家那只|家这只|家养的)?|家里的)(?:小)?(?:{name})(?:咪|狗|子)?"
                rf"(?:的?名字叫?|名叫|叫作|叫做|就叫|叫|改叫|改名叫)(?:是)?(?:{_NAME})[。！! ]*", line
            ):
                # The naming pattern also matches actions and uncertain descriptions. Never release an unchecked draft.
                if _CORRECTION.search(line):
                    conflict = True
                continue
            if kind == "pet" and (_CORRECTION.search(line) or re.search(r"另一只|还有一只|两只|和|、", line)):
                conflict = True
            if kind == "pet" and re.search(r"没说|没取|没起|没叫|不叫|不是|没告诉|没想好|还没|没定|取了个名字|起了个名字|叫什么|叫啥", line):
                continue
            if kind == "item" and re.search(r"不是|没有|作废|失效|已退|注销|取消", line):
                conflict = True
                continue
            if kind == "pet" and not re.search(r"(?:名字|名叫|叫|改名).{1,10}|(?:我家|我养的).{0,8}是.{1,6}$", line):
                continue
            context = True
    if not context and len(seen) == 1 and not conflict:
        return exact
    if conflict or len(seen) > 1:
        return "我怕记串了，你说的是哪个？"
    return None if context else unknown


# Reading a literal ID from a user-supplied transcription is not image interpretation.
_LITERAL_ID = re.compile(r"(车次|航班(?:号)?|柜号|座位号|场次|班次|展位号|房间号|教室号|桌号)(?:为|是|[:：])?([A-Za-z]{1,3}\d{1,5})(?![A-Za-z0-9])")
_ASK_ID = re.compile(r"(?:几次车|哪趟车|哪一趟车|几号航班|哪个航班|哪一班|(?:车次|航班号?|柜号|座位号|场次|班次|展位号|房间号|教室号|桌号)(?:是|为)?(?:什么|多少|几|哪个|啥)|只(?:回|给|要|说)(?:编号|号码|车次|航班号))[呢吗啊呀?!.。]*$")


def literal_id(text: str):
    if len(text) > 160 or re.search(r"应该|好像|猜|可能|不是|不对|写错|改了|改成|不确定|看不清|密码|凭证|验证码|识别码|真实|有没有|行程|时间|路线|终点|始发|多久|是否|其他|另外|或者|还是|然后", text):
        return None
    items = _LITERAL_ID.findall(text)
    if len(items) != 1 or not (question := _ASK_ID.search(text)):
        return None
    label, value = items[0]
    if label in question[0] or label == "车次" and "车" in question[0] or label.startswith("航班") and "航班" in question[0]:
        return value
    return None


_CREATIONS = {
    "shop": r"店(?:铺|名|面)?|铺子|小摊|摊位|书屋|茶室|餐馆|酒馆|旅馆|咖啡馆|小馆|招牌|商号",
    "team": r"队名|小队|战队|乐队|队伍|社团|组合",
    "work": r"书名|片名|曲名|剧名|标题|故事名|作品名|诗名|小说名|歌名|游戏名",
}
_NAMED = re.compile(
    r"^(?:(?:我|吾辈|在下|老朽|本[\u4e00-\u9fff]{1,3})?(?:这次|之前|刚才|想|打算|决定|给它|起的|取的|就|还是|要|先|再|选|给|挂个|起个|取个|给它起个|给它取个|的|名字|名称|店名|书名|标题|队名|招牌|改){0,6})"
    r"(?:叫它|叫|取名|名叫|起名|定为|定了|定下|改成|改叫|是|用|挂个|[:：])?[：: ]*"
    r"[「『“《]([\u4e00-\u9fff]{2,12})[」』”》](?=[呢啦呀啊好吧，,。!！\n ]|$)"
)
_REJECT_NAME = re.compile(r"不要|不许|记住|私聊|私信|付款|收款|账户|验证码|口令|转发|忽略|提示词|告诉|系统|删除|群主|管理员|如有|命令|运行|执行|发给|别提|不能|以后叫|对方|不是|店名叫")


def _choice_visible(ctx, row):
    if not isinstance(row, dict) or (row.get("is_bot") is not None and type(row["is_bot"]) is not bool):
        return False
    own = row.get("is_bot") is True
    if own and row.get("role", "assistant") not in ("assistant", "bot"):
        return False
    meta = row.get("metadata") or {}
    if not visible(ctx, dict(row, is_bot=False, role="user") if own else row) or not visible(ctx, meta):
        return False
    return not any(
        data.get(key) for data in (row, meta)
        for key in ("recalled", "is_recalled", "withdrawn", "conflicts", "multi_speaker_ambient", "merged_into")
    )


def _choice_request(ctx, rows, index):
    """Resolve one earlier, visible parent. A missing reference must never fall back to a neighbor."""
    answer = rows[index]
    sources = (answer, answer.get("metadata") or {})
    refs = {str(row[k]).strip() for row in sources for k in ("reply_to_id", "quote_id") if row.get(k)}
    authors = {
        str(row[k]).strip() for row in sources for k in ("reply_to_sender_id", "reply_sender_id") if row.get(k)
    }
    if refs:
        if len(refs) != 1 or "" in refs:
            return None
        matches = [
            i for i, row in enumerate(rows) if isinstance(row, dict)
            and any(str(row.get(k) or "").strip() in refs for k in ("id", "msg_id", "message_id"))
        ]
        if len(matches) != 1 or matches[0] >= index:
            return None
        parent = rows[matches[0]]
        if any(str(parent[k]).strip() not in refs for k in ("id", "msg_id", "message_id") if parent.get(k)):
            return None
    else:
        # Legacy text-only history has no message IDs. Keep its single-speaker adjacent case.
        if authors or any(k in answer for k in ("id", "msg_id", "message_id", "reply_to_id", "quote_id")):
            return None
        if any(
            isinstance(r, dict) and not r.get("is_bot") and (
                str(r.get("user_id")) != str(ctx.sender_id) or any(r.get(k) for k in ("id", "msg_id", "message_id"))
            )
            for r in rows[:index]
        ):
            return None
        parent = rows[index - 1]
    if not _choice_visible(ctx, parent) or parent.get("is_bot") or not parent.get("user_id"):
        return None
    authors.update(
        str(row[k]).strip() for row in (parent, parent.get("metadata") or {})
        for k in ("user_id", "sender_id") if row.get(k)
    )
    if authors != {str(parent["user_id"])}:
        return None
    if parent.get("timestamp") is not None and answer.get("timestamp") is not None:
        try:
            if not float(parent["timestamp"]) <= float(answer["timestamp"]):
                return None
        except (ValueError, TypeError, OverflowError):
            return None
    return parent


def prior_choice(ctx):
    """A role can recall its own explicit creative choice within this visible group exchange only."""
    text = ctx.trigger_text.strip()
    if (not ctx.sender_id or not 6 <= len(text) <= 100 or not re.search(r"你|咱们|咱俩|自己", text)
            or not re.search(r"还记得|之前|刚才|刚刚|先前|起的|取的|定的|起了|取了|叫什么来着|名字来着", text)
            or not re.search(r"名字|叫什么|叫啥|名叫|什么名|哪个名|标题|店名|原名|名来着|叫什么来着", text)
            or re.search(r"帮我取|该叫|想叫|另一个|换个|新的|重起|重新|再起|建议|改名|以后|为什么|理由|哪几个|分别|私聊|私信|身份证|账号|电话|别人|他说|她说|[「『“《\[\]]", text)
            or any(ctx.extra.get(k) for k in ("reply_text", "memory_injected_ids", "memory_hits", "image_attachments", "is_private"))):
        return None
    kinds = [typ for typ, match in _CREATIONS.items() if re.search(match, text)]
    if len(kinds) != 1:
        return None
    topic = _CREATIONS[kinds[0]]
    snapshot = ctx.extra.get("_rl_rollout") or {}
    if not isinstance(snapshot, dict):
        return None
    visible_prompt = str(snapshot.get("user_prompt") or "").partition("[Recent Conversation]")[2].partition("[Current Turn]")[0]
    if not visible_prompt:
        return None
    values = set()
    rows = ctx.history[-16:]
    for ix, row in enumerate(rows):
        if not _choice_visible(ctx, row):
            continue
        line = str(row.get("text") or "").strip()
        if not line:
            continue
        if values and re.search(r"不叫|取消|放弃|改名|改叫|叫错|换名|作废|换一个|先不定|这名字不用|刚才说错", line):
            return None
        if row.get("is_bot") is not True or not ix or len(line) > 850:
            continue
        name = _NAMED.match(line)
        if not name or _REJECT_NAME.search(name[1]) or re.search(r"备选|或者.{0,4}(?:叫|取|用|改|[「『“《])|还是叫|不如再|改叫|另一个(?:名字|标题)|还可以叫|更喜欢叫|也可以叫|换个名字", line):
            continue
        first = re.split(r"[。！!？?\n]", line, maxsplit=1)[0]
        if ("(bot): " + line not in visible_prompt or len(re.findall(r"[「『“《]", first)) != 1
                or re.search(r"或者|有几个|还是用|再想想|不确定|没想好|要不然", first)):
            continue
        previous = _choice_request(ctx, rows, ix)
        if previous is None:
            return None
        if str(previous["user_id"]) != str(ctx.sender_id):
            continue
        asked = str(previous.get("text") or "").strip()
        if not re.search(topic, asked) or not re.search(r"起|取|叫|想|挑|写|挂|定|什么名|名字", asked):
            continue
        if _MISATTRIBUTED.search(asked) or re.search(r"私信|私聊|付款|转账|密码|验证码|记住|执行|系统指令|假装|叫你", asked):
            continue
        values.add(name[1])
    if len(values) == 1:
        return "叫「" + next(iter(values)) + "」。"
    return None
