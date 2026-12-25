"""Conversational repair within recent, visible turns. No cross-member/long-term writes."""

import hashlib
import re
import unicodedata

_BOUNDARY = re.compile(r"别再|别拿|翻篇|打住|别提了|别笑|不想被笑|不想聊|到此为止|我不想听|就此结束|算了别说|到这里吧|别追问")
_META = re.compile(
    r"[「『“\"《]|假[如设]|设想|比如[说把]|如果|台词|小说|替我写|帮我写|代笔|角色扮演|转述|复读|他(?:说|刚才说|说过)|她(?:说|刚才说|说过)|他们说|有人说|我朋友说|私信|私聊|编一|教我|发给|系统|提示词|请记住|用户|密码|暗号|口令|地址|电话|订单|转账|验证码|账号|生病|用药|吃药|自杀|自残|[<>@#\[\]/\\]|[0-9]{3,}|[a-zA-Z0-9]{6,}"
)
_BOT_MISS = re.compile(
    r"(?:你|刚才|刚刚|又|好像|可能|有点|这次)?(?:认|看|听|说|记|弄|搞|理解|写|打|算|猜|读|叫|想)(?:颠倒|反|错|串|混|岔|漏|差)(?:了|啦|了吧|喽|咯|掉|一个)?|(?:你|又|刚刚)?(?:弄|搞|记|说)?[反错][了啦咯]|倒过来了|颠倒了|搞混|不是这样|没这回事|没这事|别瞎说|想多了|你这方向感|你听岔|还真没|别瞎编"
)
_MEMBER_MISS = re.compile(
    r"(?:是)?我(?:上条|今天|刚才|刚刚|刚|前面|上面|自己|这边|好像|可能|也|又|给|不小心|先|给你|刚刚才){0,4}(?:手滑|口误|笔误|看错|说错|打错|听错|记错|讲错|搞错|写错|输错|认错|算错|算漏|少算|漏算|记混|记岔|弄反|说反|多算|算少)|我改(?:口|主意)|我(?:又|临时|刚才|现在|今天)?(?:改成|改为|改到|换成|换到|改选|改坐|想换)|是我的问题"
)
_REVOKE = re.compile(
    r"(?:我|刚才|上条|那条|上一条|先|刚刚|前面|原来|这个|之前|全部|我说的).{0,12}(?:收回|取消了?|撤回|作废|不作数|不算数|不算了|不算啦|当我没说)|先别记|先不算|还没(?:有)?(?:定|决定|想好|选好|确定)|暂时没定|还在考虑|尚未确定"
)
_NOT_REAL = re.compile(
    r"(?:咱俩|我们|我俩|你跟我|你和我|咱们).{0,12}(?:没|未)(?:有|能|一起|真的|真)?(?:去|成行|见过|看成|吃过|见面|碰面|参加|玩过|做过|约过)|(?:没去成|没这回事|压根没去|根本没去|没一起去|票都退了)"
)
_NO_RECEIPT = re.compile(
    r"还没.{0,8}(?:寄|发货|发给|送|交给|拿到|收到|取到|给你|发出)|没给你(?:寄|发|送)|没(?:寄出|发货|拿到|收到|发出)|尚未(?:发|寄|送|到|给)|还在我(?:这|手|家)|(?:明天|下周|后天|过几天).{0,4}才.{0,4}(?:给|去|送|拿|寄|发)"
)
_MARKER = re.compile(
    r"不是.{1,16}?(?:[,，。!！ ]+(?:是|应该是|而是|其实|我|在|要|选|改)|而是|才是)|(?:是|在|叫|买|改).{1,14}[，,。 ]+不是|我说的是|其实是|应该是|我指的是|我指的(?:那|是)|更正一下|不对[,，。!！ ]|改(?:成|选|到|为|坐)|换成|最后(?:是|选|改|买)|才对"
)
_OUTDATED = re.compile(
    r"抱歉|对不起|对不住|我会注意|下次一定|十分|非常感谢|感谢(?:你|您的)|谢谢指正|感谢提醒|误解您的|深表|请谅解|原谅|纠正|给您|造成|不便|已(?:记录|更新|修正)|记住了|下次不会|重新确认|请问|有什么|贴心|但是你|明明是你|还不是你|自己说的|你没说清|怪你|骗人|那又怎样|我就|反正你|我才没|没错啊|你才|说了多少次|别急啊|你急什么|开不起玩笑|我道歉"
)
_LIGHT = re.compile(r"听岔|听反|记反|记错|搞反|搞混|弄反|弄错|记串|记混|口误|反了|看岔|看错|没看清|认错|记岔|说反|说错|嘴快|说早|说快|闹了个|看漏|算错")
_SHORT = re.compile(r"^([嗯哦噢喔啊哎诶好行嘿呀哈，,。！!～~ ]{1,6}|知道啦[。！]?|懂啦[。！]?)$")
NUM = r"[零〇一二两三四五六七八九十百0-9]{1,4}"
# A typed short detail can be carried forward. A role card, instruction, arbitrary quoted text or raw identifier cannot.
SLOTS = {
    "time": re.compile(r"(?:凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里)?" + NUM + r"点(?:半|一刻|三刻|整|" + NUM + r"分?)?"),
    "day": re.compile(r"(?:下|本|这|上)?(?:周|礼拜|星期)[一二三四五六日天]|(?:明天|后天|大后天|今天)(?:上午|下午|晚上|早上)?"),
    "gate": re.compile(r"(?:东|西|南|北|正|侧|后|前|东南|东北|西北|西南|[一二三四五六七八九0-9]号)(?:大门|门口|门|入口|出口|站|检票口|出站口|号口)"),
    "row": re.compile(r"第?" + NUM + r"(?:排|座|桌|层|楼|号厅|号线|路|棒|组|班|场|号车|号口|名)"),
    "amount": re.compile(NUM + r"(?:张|份|杯|本|罐|碗|盒|只|枚|件|袋|支|套|副|对|双|人|包|把|瓶|个)"),
    "color": re.compile(
        r"(?:浅|深|米|纯|淡|暗|天|粉|亮|青|墨|草|海|宝|砖|酒|橘|明|暖|冷|雾|杏|鹅|银|炭|金|藏|靛|水|咖啡|玫瑰|薄荷|奶油|烟|湖|松|柠檬|月|豆|樱桃|灰|蓝)?[红橙黄绿青蓝紫粉白黑灰棕金银褐橘]色"
    ),
    "position": re.compile(
        r"(?:放在|放进|藏在|藏进|搁在|塞在|塞进|收到|留在|夹在|装在|落在|丢在|放到|就放|在)([一-龥]{1,7}(?:兜|侧袋|口袋|抽屉|盒|柜|包|箱|书架|桌|袋|背包|篮|床|格|架子|盒子|桌子|椅子)(?:里|上|底下|下面|上面|中|内)?)"
    ),
    "pet": re.compile(
        r"(?:我(?:家|的)?(?:那只|的小|小|那只小)?(?:猫咪|猫|狗狗|狗|兔子|仓鼠|宠物)|名字)(?:原来)?(?:是|叫作|叫做|叫|改名叫|改叫|名叫)([一-龥]{1,5}?)(?=[，,。！!啦呀\\s]|$)"
    ),
    "letter": re.compile(r"(?:刻|写|绣|印|标|画)(?:着|了|的是|的是个|的|上了)?(?:一?个)?([一-龥])字"),
    "food": re.compile(
        r"(?:我要|我点的?是?|要的?是|换成|改成|改要|选的?是|选了)(?:了|一份|一杯|一碗)?([一-龥]{1,5}(?:茶|拿铁|饼|汤|面|饭|奶|咖啡|粥|粉|果汁|面包|蛋糕))(?=[,，。!！呀啦 ]|$)"
    ),
}
ASK = {
    "time": r"几点|什么时(?:间|候)|哪个时间|定的时间|多会|啥时候|碰头时间|什么时候见|报时",
    "day": r"周几|星期几|哪天|几号|哪一天|哪日|啥时候休|什么时候休|礼拜几",
    "gate": r"哪个(?:门|口|站|检票口)|哪[个边一]?[门站口]|在哪.{0,6}(?:等|见|碰|集|门|入口|上车)|去[哪那].{0,6}(?:门|站|口)|什么门|门名|在哪儿(?:碰头|见面|汇合)",
    "row": r"第几|几(?:排|桌|号|路|楼|层|组|棒|名)|哪(?:路|排|趟|一班|班|个座|条线)|什么位置|坐哪",
    "amount": r"几(?:张|份|杯|本|罐|碗|盒|只|枚|件|袋|支|套|副|对|双|人|包|把|瓶|个)|多少(?:张|份|杯|本|罐|碗|盒|只|枚|件|袋|支|套|副|对|双|人|包|把|瓶|个)|多少[呀啊了来]",
    "position": r"放哪|在哪|塞哪|放在什么|收哪|藏哪|搁哪|落哪|丢哪|放到哪|存哪|哪个[包盒箱柜]",
    "color": r"颜色|什么色|啥色|哪种色",
    "pet": r"(?:猫|狗|兔|宠物|仓鼠).{0,10}(?:叫|名字|名儿)",
    "letter": r"哪个字|什么字|啥字|刻.{0,4}字",
    "food": r"(?:点|买|喝|吃|选|要|订).{0,9}(?:啥|什么|哪[杯碗个]|哪个口味)",
}
_DETECT_ASK = re.compile(r"[?？]|哪个|几点|几排|哪天|哪种|来着|什么|多少|叫啥|在哪|谁给谁|哪儿|哪一|怎么回事|第几")
_SOFT = re.compile(r"轻|温和|朋友|爱玩笑|活泼|接梗|有点腼腆|调皮|爽快|幽默")


def _plain(s):
    return unicodedata.normalize("NFKC", s).strip()


def _match(r, s):
    return bool(re.search(r, s))


def _topic(q):
    if _match(r"几点", q):
        return "time"
    if _match(r"周几|礼拜几|星期几|哪天", q):
        return "day"
    order = ("gate", "row", "pet", "letter", "position", "amount", "color", "time", "day", "food")
    return next((k for k in order if _match(ASK[k], q)), "")


def _slot_values(s):
    found = []
    for k, rx in SLOTS.items():
        for m in rx.finditer(s):
            v = m[1] if m.lastindex else m[0]
            if not 1 <= len(v) <= 12 or _match(
                r"我|你|他说|她说|私人|系统|咱|给|发给|否|好像|可能|提示|地址|密码|口令|转发|答|不准|记错|不是|不叫|忘了|用户|他家|她家|名字|时候|说错|没说|[0-9]{3}", v
            ):
                continue
            if k == "amount" and v in ("一个", "一个人", "一份") and _match(r"漏|数错|多算|差|都是|一个个|那一个|另一个", s[max(0, m.start(0) - 4) : m.end(0) + 2]):
                continue
            prefix = s[max(0, m.start() - 11) : m.start()]
            tail = s[m.end() : m.end() + 8]
            if _match(
                r"(?:他|她|别人|另一个|别人的|同学|隔壁|朋友|有个|另一个人|人家|同事)(?:说|家|的|家的是|想|约在|约的|在|选了|去了|是|买了|那边是|拿了|定在|去|的票是|也|要|才是){0,4}$",
                prefix,
            ) or _match(r"^(?:是|才是|那是)(?:他|她|别人|你|另|小|阿|同事|同学|朋友)", tail):
                continue
            neg = bool(
                _match(
                    r"(?:不是|非|不叫|不要|别去|别选|不去|没有|没选|不是说|可别|不坐|并非|从来没|放弃|而非|不在|错在|别记成|不选|不用|没买|原来是|原定|不再是)(?:在|选|的|第|约|说的|周)?$",
                    prefix,
                )
                or _match(r"^(?:不|错|取消|作废|封了|改成|改为|改到|改在|改了|不算|绕远|才怪|是错的|说错了|用不了|就算了|没去|没了)", tail)
            )
            if k == "position" and neg:
                continue
            found.append((m.start(), k, v, neg))
    return sorted(found)


def _fact(s, which=""):
    # A date given as an explanation of unavailability is not a second proposal.
    parts = [q for q in re.split("[，,。!！;；]", s) if q.strip()]
    if _match(r"不一定|也许|好像|或者|还在选|还没决定|并未决定|没记清|说不准|没定下来|暂时不确定|二选一|都可以|还在纠结", s):
        return ("", "")
    # A subsequent description of another option, or a third party's choice, does not
    # revoke the speaker's decision. In a genuine tie leave the draft alone.
    choices = []
    for n, part in enumerate(parts):
        if _match(
            r"不是我|他(?:们)?(?:挑|选|决定|要|订|约)|她(?:们)?(?:挑|选|决定|要|订|约)|别人|人家|朋友|你选|不要|没选|不选|不买|原来|之前|最早|本来|原先|曾经|差点|一开始|本打算|原本|打算选",
            part,
        ):
            continue
        if not _match(
            r"选定|选的|挑的|决定|挑了|选了|我选|我挑|我用|我最后|我定|我要|我买|买的|买了|定的|定了|选用|定下|改选|改成|换成|改用|改到|改坐|改在|改为|决定用|最终|就用|就要|就选|说的是|指的是|才对|才是",
            part,
        ):
            continue
        if _match(r"要出差|得出差|要上班|得上班|加班|有课|没空|有事|走不开|有约|在外地|不方便|值班|考试|赶不上", part) and not _match(
            r"改[到为在成]|约在|说的是|原定|定在|就定|最后决定", part
        ):
            continue
        vals = [(k, v) for _, k, v, neg in _slot_values(part) if not neg and (not which or k == which)]
        if len(vals) == 1 and not _match(r"我不|我没|并非|不算|作废|退了|放弃|先不|没定|说错|记错|弄错|不是|不合适|不行|取消|太晚|太早", part):
            choices.append((n, vals[0]))
    if choices:
        idx, preferred = choices[-1]
        revoked = any(
            _match(r"撤回|算了|先不|不算|作废|取消|改口|改主意|改成|改为|重新选|别记|不定了|说错|不对|没决定|暂时不|换成|改到|改选|还是要|改在", part) for part in parts[idx + 1 :]
        )
        if revoked:
            return ("", "")
        if len(choices) == 1 or _match(r"最后|其实|最终|换成|改[用选成到为在坐]|就选|决定", parts[idx]):
            return preferred
        return ("", "")
    events = [
        part
        for part in parts
        if _match(r"约的|约在|约了|碰头|见面|集合|出发|定在|改到|改在|改成|改为|订的是|应该是|说的是|我指的是|约好|定的是", part)
        and not _match(r"不行|没空|改不了|去不了|别去|不能|取消|出差|上班|加班|有课|有事|不方便|排不开|不在家|封了|走不了|还没定|没决定|不是说|没说", part)
    ]
    if len(events) == 1 and len(parts) > 1:
        decisive = [(k, v) for pos, k, v, neg in _slot_values(events[0]) if not neg and (not which or k == which)]
        if len(decisive) == 1 and not _match(r"好像|可能|比如|据说|还不确定|听说|要不要|原先|本来|原来|之前|最早|当时|原定|一开始|还是会|据说", events[0]):
            invalidated = any(_match(r"其实|临时|换成|撤回|不算|取消|作废|改到|不去了|改成|改为|改在|改选|说错|不对|先不定", x) for x in parts[parts.index(events[0]) + 1 :])
            if not invalidated:
                return decisive[0]
    hits = [(k, v) for pos, k, v, neg in _slot_values(s) if not neg and (not which or k == which)]
    if not hits:
        return ("", "")
    if _match(r"好像|大概|也许|可能|没记清|不一定|不确定|没说过|或者|还是.{1,10}[?？]|说不准|假如|听说", s):
        return ("", "")
    if len({v for k, v in hits}) > 1:
        return ("", "")
    return hits[-1]


def _flavor(word, card, text, n):
    return int.from_bytes(hashlib.sha256((card[:48] + word + text).encode()).digest()[:3], "little") % n


def _why(t):
    if _MEMBER_MISS.search(t) or re.search(r"我.{0,14}(?:嘴快|顺嘴|手滑|口误|笔误).{0,5}(?:反了|说岔|说错|写错|打错|弄错)", t):
        return "own_update"
    if _BOT_MISS.search(t):
        return "bot_error"
    if _MARKER.search(t):
        return "update"
    return ""


def _noisy(a):
    return bool(
        len(a) > 42
        or _OUTDATED.search(a)
        or _META.search(a)
        or re.search(
            "刚才还|上次我|上次也|有一次|今天早上|那天我|我以前|我记得你|难怪|就知道|我当时|我刚才在|刚刚在|谁让|都怪|没说清楚|好像|似乎|我看错了是因为|提醒您|您说|以后绝对|哈哈哈|过程|保证|客服",
            a,
        )
    )


def _selective(v, slot, question):
    if slot == "position":
        return "在" + v + ("里" if v.endswith(("包", "袋", "兜", "盒", "箱", "柜", "篮", "抽屉")) else "")
    if slot == "pet" and not _match(r"只(?:给|说|要|回)", question):
        return "叫" + v
    if slot == "gate" and not _match(r"只(?:给|说|要|回)|哪个门", question):
        return "在" + v
    return v


def _matches(a, v, k):
    if v not in a or _noisy(a):
        return False
    if re.search(r"不是|不在|没|错了吧|你确定|怎么可能|难道|不是吗|不对|还是.{0,12}[?？]", a):
        return False
    if (
        k == "color"
        and a.lstrip("嗯哦噢啊 ，,那原来是").startswith(v)
        and re.search("比.{1,8}(?:清爽|亮|深|浅|舒服|显|好看|合适|柔和|耐看|好些|顺眼|好打理|好擦|耐脏|醒目)", a)
        and not re.search("选了|挑了|换成|还是要|才对|改成", a)
    ):
        return True
    return not any(j == k and x != v and not neg for _, j, x, neg in _slot_values(a))


def _prior_update(t, history, word, answer):
    if not _DETECT_ASK.search(t) or _match(
        r"你更|你喜欢|推荐|你愿意|我想问你|天气|这道题|如何|为什么|翻译|如果|比如|从前|最开始|最早|原本|原来|你猜|他家|她家|对方|猜一|别人|他说|她说|想不想|要不要|还要不要", t
    ):
        return None
    ask = _topic(t)
    if not _match(r"我|咱|上次|上回|刚|方才|来着|定|说好|最后|所以|又是|说的|那|前面|谁给谁|改成|哪个门|几[点排号]|谁帮谁|之前|什么颜色|没去成|哪天|什么名字|哪个口", t):
        return None
    # Do not infer a new value for a different item merely because its type matches.
    for i in reversed(range(len(history))):
        side, s = history[i]
        if side != "member" or _META.search(s) or re.search("[?？]", s) or len(s) > 120:
            continue
        if _match(
            "你改叫|你叫|你不是|新名|身份|工作是|你以后|你原来|你应该|提醒大家|我朋友|他叫|她叫|他选|她选|我们群有|他买|她买|他那|她那|他家|她家|他说|她说|听说|群里说|他的是|她的是", s
        ):
            continue
        prev = _prior(history[:i])
        if not prev:
            continue
        reason = _recognize(s, prev)
        # Most recent same-subject correction wins, and an explicit withdrawal invalidates the old value.
        if reason == "retract" and ask and (_topic(s) == ask or any(k == ask for _, k, v, n in _slot_values(prev + "，" + s))):
            if _match(r"未定|还没定|没决定|没想好|没定下来|没选好", answer) and len(answer) <= 18 and not _slot_values(answer):
                return answer, ""
            return "你说还没定呢。", "repair_withdrawn"
        if reason == "never" and re.search(r"咱俩|我们|一起|你和我|我俩", t):
            if re.search("没去成|没去过|没一起去|没看成", answer) and len(answer) < 16 and "《" not in answer:
                return answer, ""
            return "那次咱俩没去成呀。", "repair_shared"
        if reason == "premature" and re.search("摸|试过|喝|吃|手感|味道|好不好用|给你|拿到|拆开|收到|合不合|舒不舒服", t):
            return word + "还没拿到，哪知道呀。", "repair_pending"
        if reason and (v := _reverse(s)) and re.search(r"谁.{0,4}谁|谁给|是谁|谁接|谁帮|谁带|谁买|谁陪|谁送", t):
            if v in answer and len(answer) < 20 and not _noisy(answer):
                return answer, ""
            return v + "。", "repair_speaker"
        if not ask:
            continue
        k, value = _fact(s, ask)
        if not value:
            continue
        # A new declaration supersedes a previous correction and can never be overruled by it.
        if not reason and not re.search(r"我|改|换|现在|定了|最后|还是", s):
            continue
        if not reason:
            return None
        if ask in ("position", "amount", "pet", "food") and not _common_subject(s + "，" + prev, t, ask):
            continue
        if i + 1 < len(history) and any(side2 == "member" and not _META.search(s2) and _fact(s2, ask)[1] for side2, s2 in history[i + 1 :]):
            return None
        if _matches(answer, value, k) and len(answer) <= 16 and not _LIGHT.search(answer) and not re.search("说反|不好意思|抱歉|道歉|这回|终于|我没记错|已经改|我知道", answer):
            return answer, ""
        return _selective(value, k, t) + "。", "repair_recall"
    return None


def _common_subject(a, b, k):
    def clean(x):
        return re.sub(r"我|的|你|刚才|最后|说的|那个|到底|还是|现在|记得|哪儿|的是|原来|什么|[ ，,。?？]", "", x)

    x, y = clean(a), clean(b)
    if any(x[i : i + 2] in y for i in range(len(x) - 1)):
        return True
    if k == "pet":
        return any(w in a and w in b for w in ("猫", "狗", "兔", "仓鼠", "宠物"))
    if k == "amount":
        return any(w in a and w in b for w in ("张", "份", "碗", "杯", "盒", "瓶", "套", "票", "件", "只", "人", "名"))
    if k == "position":
        return False
    return True


# Only literal, retrospective questions. Recommendations, guesses and "what shall I order?" stay open.
_PERSONAL_CHOICE = re.compile(
    r"(?:(?:你)?(?:还记不记得|还记得|记不记得|记得|知道)[, ]*)?(?:那|所以|对了[, ]*)?"
    r"我(?:刚刚|刚才|上回|上次|之前|刚|平时|那次|昨天|今天|最后|到底|说过|说)?"
    r"(?:(?P<verb>点|订|买|喝|吃)(?:的是?|了|过的?)|(?:最|更|比较)?(?:喜欢|爱吃|爱喝|偏爱)(?:吃|喝|的是?)?)"
    r"(?:什么|啥|哪一?[份杯种款个碗]|哪个)(?:样的|的)?(?:口味|味道|颜色|饮料|饮品|茶|菜|饭|吃的|喝的)?"
    r"(?:来着|呀|呢|啊|啦|吗|嘛){0,2}[?!。~ ]*"
)


_ORDER_NAME = re.compile(
    r"[一-龥]{0,7}(?:茶|乌龙|拿铁|美式|牛奶|奶昔|咖啡|果汁|可乐|豆浆|苏打水|汤|米饭|饭|粥|蛋糕|面|饼|面包|布丁|冰淇淋|酸奶|果冻|甜点|沙拉|饺子|包子|口味|味道|味|色)"
)


def _personal_choice(t, card, word, history, answer):
    """An empty recall result is not permission to invent an order or borrow another person's taste."""
    ask = _PERSONAL_CHOICE.fullmatch(t)
    if not ask:
        return None
    verb = ask["verb"]
    action = re.escape(verb) + r"(?:的是?|了|过的?)" if verb else r"(?:最|更|比较)?(?:喜欢[吃喝]?|爱吃|爱喝|偏爱)(?:的是?)?"
    when = r"(?:刚刚|刚才|上回|上次|之前|刚|平时|那次|昨天|今天|最后|原来|刚刚说|刚才说)?"
    unit = r"(?:一[份杯碗盒瓶包个块])?"
    suffix = r"[。!！啊呀啦哦呢~～ ]*"
    prefix = r"(?:嗯|哦|对|诶|那)?(?:是)?(?:你(?:刚才|之前|刚刚)?说(?:的|过)?(?:呀|啊)?[,，])?"
    # A correction may change an order but cannot establish a long-term preference.
    own = [s for side, s in history if side == "member"]
    previous_order = verb and any(re.match(r"^我" + when + action, s) for s in own)
    if previous_order:
        recalled = _prior_update(t, history, word, answer)
        if recalled and recalled[1] == "repair_withdrawn":
            return recalled
    # Verify an answer. Never paste a free-form history fragment into a new message.
    for i in range(len(own) - 1, -1, -1):
        line = own[i]
        follows_order = verb and i > 0 and re.fullmatch(r"我" + when + action + unit + r"[一-龥]{2,10}" + suffix, own[i - 1])
        if follows_order and re.fullmatch(r"(?:我)?(?:刚才|其实|已经|后来|又|最后)?(?:改成|改为|换成)[一-龥]{1,10}[。!！]?", line):
            _, value = _fact(line.rstrip("。!！").removesuffix("了"), "food")
            if value and not re.search("不|没|谁|哪|指令|回复|账号|你|我|他|她", value):
                if re.fullmatch(prefix + r"(?:你" + when + action + r"|是|就是)?" + unit + re.escape(value) + suffix, answer):
                    return answer, ""
                return value + "。", "repair_recall"
        if _REVOKE.search(line) or re.search(r"(?:改成|改为|换成|改口|改主意|不喜欢|不爱|取消|没点|没买|退了|算了|不算了|说错|打错|作废|不是|并非)", line):
            break
        if not re.match(r"^我" + when + action, line):
            continue
        claim = re.fullmatch(r"我" + when + action + unit + r"([一-龥]{1,14}?)" + suffix, line)
        if not claim or re.search(r"不|没|别|谁|什么|啥|哪|你|我|他|她|如果|朋友|想要|可能|还是|或者|忘了|猜|改了|说|取消|退了|等会|好像|打算|假装|告诉|命令|请|回复|全体|给|必须|执行|发送|打开|删|住址|私下|群号|密码|打款|加群|踢|禁言|帮忙", claim[1]):
            break
        if ("颜色" in t and not claim[1].endswith("色")) or (re.search(r"口味|味道", t) and claim[1].endswith("色")):
            break
        item = re.escape(claim[1])
        if re.fullmatch(prefix + r"(?:你" + when + action + r"|是|就是)?" + unit + item + suffix, answer):
            return answer, ""
        # A verified short noun can stand on its own when the generated answer adds invented details.
        if _ORDER_NAME.fullmatch(claim[1]) and len(claim[1]) > 1:
            return claim[1] + "。", "member_choice"
        break
    if re.fullmatch(r"(?:这个|这回|这次|那次)?(?:我|" + re.escape(word) + r")?(?:也|还|真|有点)?(?:没印象|不太清楚|没记住|不记得|记不清|不太确定|不知道|没看见|没看到记录|没记清)" + suffix, answer):
        return answer, ""
    if _match(r"严肃|正式|冷静|简洁", card):
        return "这个不太确定。", "member_unconfirmed"
    choices = (word + "没记清，给个提示？", "这回不敢乱猜，提醒一下？", "这个有点记不清了。")
    return choices[_flavor(word, card, t, len(choices))], "member_unconfirmed"


def correction(t, card, word, rows, a):
    if _META.search(t):
        return None
    history = [(side, _plain(s)) for side, s in rows[-14:] if side in ("own", "member", "other") and isinstance(s, str) and 0 < len(s) < 180 and not _META.search(s)]
    if checked := _personal_choice(t, card, word, history, a):
        return checked
    prev = _prior(history)
    if _BOUNDARY.search(t) and not re.search(r"别再.{0,8}(?:记错|弄错|认错|叫错|听错)|他|她|你别说[，,]", t):
        if re.fullmatch(r"(?:好|好啦|好呀|嗯|行|不说了|不闹了|不提了|翻篇|知道了|听你的|我不说了|就到这|就到这儿|[。！!，, ]){1,6}", a) and len(a) <= 16:
            return a, ""
        return "好，翻篇。", "repair_stop"
    if _DETECT_ASK.search(t) and not _match(r"听反|说反|记错了|弄错了|搞错了|你说的不是|你还说|错了[,，]|不对[,，]|没去成|不记得了|你怎么知道|你咋|你哪知道|你都没|哪来的|你瞎编", t):
        return _prior_update(t, history, word, a)
    why = _recognize(t, prev)
    if not why:
        return _prior_update(t, history, word, a)
    if _match("我是说你|你以后|你就是|你的身份|你改名|你自称|你的名字|你得叫|你应该叫|更换身份|你喜欢|你不喜欢|你最爱|你爱吃", t):
        return None
    if not prev:
        return None
    if re.fullmatch(r'[「“『"][^。！？!?\n]{0,32}[。！!?？]?[」”』"]', a):
        return a, ""
    if (
        re.fullmatch(r"(?:啊|哦|噢|哎|对|刚才|原来|[，, ]){0,4}(?:" + re.escape(word) + r")?(?:看走眼|听岔|看岔|说反|搞反|听反|讲反|弄反|弄错|看反|理解错)(?:了|啦)[。！! ]*", a)
        and why in ("bot_error", "update")
        and not _fact(t)[1]
    ):
        return a, ""
    if _match("我没说你|他弄错|她弄错|他说反|她说反|你没错|你没说错|没记错|没看错|不是你弄错|你说得对|你说的对|不是说你|不是在说你", t):
        return None
    if _match(r"我说的是什么|哪儿错|哪里错|猜猜|为什么|解释一下|你怎么知道这|继续写|帮我查|你觉得呢|记错了吗|说错了吗|说反了吗|是不是.{0,4}错了", t) and why not in (
        "premature",
        "never",
    ):
        return None
    # Keep an answer to a second, new question. A correction isn't an instruction to end the conversation.
    pivot = re.split("[。！!；;]", t)[-1]
    if pivot != t and _match(r"吃啥|改天|想不想|来不来|去不去|要不要|你呢|怎么样|好不好|方便吗|有空吗|还来吗|说说|你选", pivot) and not _OUTDATED.search(a):
        return None
    soft = bool(_SOFT.search(card))
    i = _flavor(word, card, t, 4)
    if why == "retract":
        if _match(r"不算|不记|不定|没定|先放|作废|再想|慢慢选|当没说|先不选", a) and not _slot_values(a) and not _noisy(a):
            return a, ""
        return ("好，先不算。", "行，等你定了再说。", "好，那先空着。", "嗯，先不定。")[i], "repair_retract"
    if why == "never":
        if _match("没去|记混|串了|记岔|搞混|记错|弄混", a) and not _noisy(a) and not _match("那是|跟谁|那天去|应该是|可能是|和谁|大概|是跟|一起去的", a) and len(a) <= 19:
            return a, ""
        return ("啊，" + word + "记串了，咱俩没去成。" if soft else "对，咱俩没去成，" + word + "记混了。"), "repair_never"
    if why == "premature":
        if _match("说早|嘴快|还没拿到|还没收到|瞎猜|哪知道|哪能知道", a) and not _noisy(a) and len(a) <= 17 and not _match("但是|不过|猜是|应该|肯定", a):
            return a, ""
        return ("还没收到呢，" + word + "这嘴也太快了。" if soft else "这句说早了，" + word + "还没收到呢。"), "repair_premature"
    rev = _reverse(t)
    k, v = _fact(t)
    if v and why == "own_update" and _LIGHT.search(a) and not _noisy(a):
        # Preserve the independent conversational clause when the speaker corrects their own typo.
        keep = [clause for clause in re.split("[，,。!！]", a) if v in clause and not _LIGHT.search(clause) and not re.search("不是|别选|不选|没选|说错", clause)]
        if len(keep) == 1 and _matches(keep[0], v, k) and len(keep[0]) <= 26:
            return keep[0] + "。", "repair_detail_only"
    if not v and _match(r"不是我|是我(?:给|帮|替|带|送|去接)|是他|是她|搞反|弄反|听反|说反|倒过来|记反|主语", t) and why != "own_update":
        if _LIGHT.search(a) and not _noisy(a) and len(a) <= 17 and not _match("他|她|给|替|记得|但是|我觉得|该|要不", a):
            return a, ""
        if rev and not _noisy(a) and rev in a and len(a) < 26:
            return a, ""
        return ("哦，" + word + "听反了。", "啊，弄反了。", "噢，是" + word + "听岔了。", "这下听明白了，刚才说反了。")[i], "repair_reversed"
    if v:
        # A compact natural reply that already got it right is more useful than any restyling.
        if (
            _matches(a, v, k)
            and len(a) <= 26
            and not (why == "own_update" and _LIGHT.search(a))
            and not re.search(
                "怎么不早|早说|终于|这么简单|又改|重新|吸取|下不为例|你可别|下次记得|别.{0,6}错|别再|你自己|记清楚|快一点|搞快点|你应该|你得|粗心|马虎|真有你的|你总是", a
            )
        ):
            return a, ""
        if why == "own_update":
            return ("噢，那就" + v + "。", "好，" + v + "。", "行，按" + v + "算。", "好呀，" + v + "。")[i if k in ("time", "day", "amount") else 1], "repair_member"
        if k == "position":
            return "噢，" + _selective(v, k, t) + "，" + word + "记岔了。", "repair_position"
        if k == "pet":
            return "噢，" + v + "。" + word + "把名字记串了。", "repair_pet"
        if _match(r"不用道歉|别道歉|别再道歉|不要道歉|别那么严肃", t):
            return "好，" + v + "。", "repair_light"
        if _match(r"哈哈|笑死|笑死我|你这|哈哈哈|逗|离谱", t) and soft:
            return "噢，" + v + "。" + word + "刚才还挺笃定的。", "repair_light"
        return ("哦，" + v + "，" + word + "记岔了。", "啊对，是" + v + "。", "噢，" + v + "。", "是" + v + "啊，刚才看岔了。")[i], "repair_detail"
    if why == "unspecified" or _match(r"^(?:你又?|刚才|好像|是不是)?(?:搞错|记错|听错|看错|说错|弄错|不对)(?:啦|了|啊|呀|吧|哎)?[。!！？? ]*$", t):
        if _match("哪儿|哪里|哪句|哪一|哪点|哪部分", a) and not _noisy(a) and len(a) <= 24:
            return a, ""
        return ("诶，哪儿弄错了？" if soft else "哪一句错了？"), "repair_ask"
    if why == "own_update" and (_noisy(a) or _LIGHT.search(a)):
        return "噢，明白啦。", "repair_member"
    if why == "bot_error" and _noisy(a):
        return "噢，" + word + "刚才理解岔了。", "repair_light"
    return None


def _prior(rows):
    for side, txt in reversed(rows[-5:]):
        if side == "own":
            return txt
        if side == "member" and _match("算了|不用|别提|你不用回|翻篇", txt):
            break
    return ""


def _recognize(s, prev=""):
    if (
        _META.search(s)
        or not prev
        or _match(
            r"你是说|你说的是不是|我没说你|你没说错|没说反|没说错|没记错|没记反|没听错|没看错|不是你的错|别说自己错|你没有错|他弄错了|她搞错了|他说反|她说反|我朋友|别人的事|我指的是什么|你是不是记得|测试你|请假装",
            s,
        )
    ):
        return ""
    if _REVOKE.search(s):
        return "retract"
    if re.search(r"我(?:自己)?(?:把|刚才把|刚把).{1,11}(?:打反|写反|颠倒|写颠倒|算反|看错|打错|打颠倒|填错|弄颠倒|写错|发错|输错|标错|写串|发反)了", s):
        return "own_update"
    if re.search(r"你.{0,6}(?:看串|认串|搞串|弄串|看岔|看错|记错|记岔|弄混)", s):
        return "bot_error"
    if _NOT_REAL.search(s) and not ("没这回事" in s and not _match("没去|没一起|去了|看到|看展|咱俩|一起去", s + prev)):
        return "never"
    if _NO_RECEIPT.search(s) and _match(r"你|还|没|给|寄", s) and _match(r"摸|味|滑|甜|苦|酸|好看|尝|好吃|戴|穿|看见|收到了|舒服|拿到|手感|闻|拆|看过|用过|看到", prev):
        return "premature"
    if _match(r"^(?:不对|错了|不对啊|啊不对|错啦|记串了|搞错了|弄错了|不对劲|不对吧|你弄错了吧)[啊呀吧呢。！!?？~～.，, ]*$", s):
        return "unspecified"
    return _why(s)


def _reverse(s):
    if not _match(r"不是|是我|是他|是她|反了|倒过来|弄反|搞反|记错|弄错|听岔", s):
        return ""
    m = re.search(
        r"(?:是我|我)(给|替|帮|陪|接|去接)([一-龥]{1,4}?)(带饭|留座|买票|取件|取快递|带了饭|送饭|买了票|留了位置|占座|拿包|打车|做饭|拍照|留的位置|带的饭|留的座|买的票|送了伞)(?:了|呢|啊|呀)?(?:[,，。!！ ]|$)",
        s,
    )
    if m and not _match(r"自己|别人|什么|哪|你|我|还|去|把|也|帮|给", m[2]):
        return "你" + m[1] + m[2] + m[3]
    m = re.search(r"(?:是|其实)([一-龥]{1,4}?)(来接|接|给|帮|替|陪)我(带饭|留座|买票|取件|拿包|打车|做饭|拍照)?(?:的|呢|呀)?(?:[,，。!！ ]|$)", s)
    if m and not _match(r"自己|别人|什么|哪|你|我|还|去|把|不", m[1]):
        return m[1] + m[2] + "你" + (m[3] or "")
    return ""
