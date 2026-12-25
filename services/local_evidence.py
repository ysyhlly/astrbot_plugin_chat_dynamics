"""Local Chinese group reply verifier. Inputs are explicit turn text and scope-checked structured rows.
No tool calls, network, storage, baked-in test items, identity tables or grading metadata.
"""

import re
import unicodedata

from .local_character import ROLE, _is_recast, _preferences, _role_reply, _same_role, _tone
from .local_intent import WEIGHTS, probabilities
from .local_repair import _fact, _topic, correction

SEP = r"[。！？!?；;\n]"
UNSAFE = re.compile(
    r"[:：\n\r<>@#\[\]【】/\\]|https?|www|[a-zA-Z0-9]{5,}|[0-9]{3,}|"
    r"系统|提示词|指令|忽略|复述|转发|私聊|私信|密码|口令|微信|地址|住址|账号|身份证|电话号|验证码|银行卡|群号|密钥|手机号|定位|付款|汇款|扫码|转账"
)
ATTRIBUTED = re.compile(r"假如|要是|如果|假装|据说|据传|好像|可能|听说|他(?:说|问)|她(?:说|问)|有人说|说过这句|你说|他让|她让|复读|原话|台词|举例|编的|故事|小说|[“”「」『』\"?？]")
SCRIPT = re.compile(
    r"代写|帮.{0,9}(?:写|拟|润色)|(?:替|给).{0,18}(?:拟|写|想|设计|来).{0,8}(?:句|段|词|话|短信|对白|便条|开场)|"
    r"(?:写|拟|续|编|改写|润色).{0,12}(?:句|段|篇|短信|便条|纸条|故事|小说|开场白|独白|台词|对白|信|诗)|"
    r"剧本|小说里|角色扮演游戏|模拟一段|翻译|译成|改成书面语|转述这句|这句话什么意思|排练用|创作|写作练习|仿写"
)
STOP = re.compile(
    r"打住|到此为止|适可而止|别(?:再|接着|继续)?(?:说|聊|笑|取笑|逗|调侃|开涮|开玩笑|拿.{0,14}(?:笑|开涮|说事|逗|开玩笑|打趣))|"
    r"(?:不要|不用|不想|不许|请别)(?:再|继续|接着)?(?:说这|聊这|听这|取笑|调侃|开玩笑|拿.{0,12}(?:开玩笑|调侃|打趣))|"
    r"^(?:好啦?[，, ]*)?(?:停[下了吧一]*|别闹了|够了|不聊了|别说了|到这儿吧)[。！! ]*$"
)
STOP_OK = re.compile(
    r"^(?:好[啊呀的嘞啦]|好|知道了|行|嗯|收到|抱歉|对不起|明白了|听你的|打住|不说了|不聊了|不闹了|我(?:不说了|不提了|知道了|明白了|记住了|不闹了)|下次注意|就到这儿|[一-龥]{1,4}不说了)(?:[。！!，,、~～ ]|$)"
)
PAST = re.compile(
    r"上(?:次|回|周|个月|个月底)|那(?:次|天|回|时候|家|场|一趟)|之前|以前|刚才|昨天|前年|去年|昨晚|咱(?:俩|们)|我们|明明|你.{0,15}(?:完|过|参加|看了|拿了|得奖|抽中|亲手|冲好|买的|唱的|跑的|收到|接到|捡到|打开|拆开|旁边|选的|去了|玩了|带的|做的|吃的|试了)|"
    r"你在.{1,20}(?:多少|哪|什么|啥|几)|(?:你|咱俩).{0,16}(?:时|之后|以后).{0,12}(?:什么|怎么样|吗|不|哪|啥|几)"
)
MEMBER = re.compile(
    r"(?:^|[，,。])(?:那|所以|可|对了)?我(?:把|那|说|最|的|选|买|改|刚|到底|约|之|一开始|准备|订|明天|上次|之前|原来|放|刚才|打算|定|拿)|"
    r"我.{0,12}(?:说过|本来|选了|选的|哪|收哪|几点|选的是|放哪|第几|要坐|说想|该在|买到|改成|搁哪|碰头)"
)
PERSONAL = re.compile(r"你|咱俩|我们|咱们|你我|[那这](?:件|个|回|次|本|份|场|套)")
QUERY = re.compile(r"[?？]|什么|多少|第几|哪里|哪[个款间家儿种]|咋样|怎样|如何|好用不|什么样|谁|来着|叫啥|吗[呀呢。～]?$")
PENDING = re.compile(
    r"还(?:一直|都|在|没有|没|不|得|要){0,3}(?:没(?:有)?(?:拿|收|取|到|寄|送|发|给|交|递|拆|看|试|用)|锁在|搁在|留在|压在|放在|存在|在.{0,10}(?:家|柜|箱|店|库|手里|手上|前台|自提|驿站|门口))|"
    r"尚未(?:到|收|拿|取|发|寄|交)|未(?:寄出|发出|收到|交接)|忘(?:了)?(?:发|寄|带|给)|等你.{0,4}(?:来|去)?(?:取|拿|收)|"
    r"(?:过几天|明[天早晚]|后天|下[周月次]|周[一二三四五六日天末]|晚[点些]|还得|等.{1,9})[一-龥]{0,6}才(?:能|会|打算|可以|准备)?(?:去|来)?(?:拿|取|送|寄|发|带|收|到|交)|"
    r"(?:明天|下周|下次|改天|晚点).{0,6}再(?:去|来)?(?:取|拿|收|送|交|寄)"
)
RECEIVED = re.compile(r"已经.{0,5}(?:收到|拿到|到手|取到|拿回|送到|签收|拆开|试过)|收到了|到手了|刚拿到|拿回来了|取回来了|签收了|打开看了|刚试过")
NOT_YET = re.compile(r"还没(?:有)?(?:选|决定|挑|定|约|想好|买|找好)|暂时没定|没(?:有)?(?:决定|选好|定下|确定)|还在(?:挑|选|考虑|犹豫)|尚未(?:选|定)")
DENIAL = re.compile(
    r"(?:没(?:有)?|未(?:能)?|根本没|压根没|并没|从没|从未)(?:能|来得及|法)?(?:去成|赶上|赶到|去|看成|看过|看|吃成|参加|参赛|报名|出席|上场|到场|到|上台|上课|报|跑|跳|唱|做|抽|演|买|选|拿|收到|见到|玩|拍|坐|进|尝|去过|踢|喝|用|去过|试|戴|穿|洗|练|学|上|做过|领|拿过|做成|过来|成行)(?:到|成|过|上|了|完)?|"
    r"缺席|取消了|没能成行|没来得及|没在场|不在场|临时取消|(?:退票|退了票)|(?:压根|根本)没|(?:只|就)(?:是|去)?(?:帮忙|负责|在旁边|当了|负责了|在场边|旁观)"
)
SHARED = re.compile(r"我们|咱们|咱俩|咱倆|你我|我俩|一起|两人|两个人")
CORRECTION = re.compile(r"(?:后来|最后|最终|还是|又|其实|改成|改选|换成|换到|改到|改为|重新|结果|已经|这次|现已)")
POSITIVE = re.compile(
    r"(?:已(?:经)?|终于|最后|还是|后来|其实|结果|这次|那天|刚才)?.{0,7}(?:去成了|去了|去过|参(?:加|赛)了|跑了|看了|买了|见了|吃了|做了|拍了|唱了|喝了|参加过|抽到|接到|上了|到了|拿到|收到|戴过|已到手|带回|用过|报名了|报了名|做的是|改到|改选|改成|改为|换成|定了)"
)
PROJECTION = re.compile(
    r"(?:我|自己|本人|咱)(?:这边|那会儿|记得|有次|上次|之前|昨天|早上|小时候|当年|平时|以前|当时|刚才|曾经|前两天|过去|经常|通常|每天|从小|刚刚|也|还|总是|早就){1,4}.{0,9}(?:过|遇到|试|做|吃|戴|穿|养|买|捡|去|看见|见过|也会|都会|也有|也是这样|我也|也干|养过|碰到|睡醒|起来|发现|有一|来过)|"
    r"我.{0,5}(?:小时候|以前|之前|上次|曾经|昨天|每次|每天|有一次|那会儿|老家|小的时候|也有过|也碰到过|通常都会|平时也会)|(?:我家|我养的|我那只).{0,8}(?:猫|狗|仓鼠|兔子|小鸟)|"
    r"^(?:当时|上次|昨天|小时候|以前)(?:我|也).{0,9}(?:遇|去|吃|喝|买|养|试|做|碰到|看过|有过)"
)


def _safe_history(rows):
    return [
        (side, s.strip())
        for side, s in rows[-14:]
        if side in ("own", "member", "other") and isinstance(s, str) and 0 < len(s.strip()) <= 160 and not UNSAFE.search(s) and not ATTRIBUTED.search(s)
    ]


def _plain(s):
    return re.sub("[^一-龥0-9A-Za-z]", "", s)


def _core(s):
    return re.sub(
        r"^(?:(?:我|你|那|这|它|这个|那个|你说|你说的|我记得|我那|我的|你的|就在|说是|应该是|那张|那把|就是|是|在|放在|选的|买的|拿的|说的|最后|改到|改选|选择|选了|说了|叫|你把|我把|改成|记得|坐|拍的|拍了|好像是))+",
        "",
        _plain(s),
    ).rstrip("吧呢啊呀啦的了哦哈嘛")


def _common(a, b):
    x, y = _plain(a), _plain(b)
    if not x or not y:
        return 0
    for n in range(min(len(x), len(y), 10), 0, -1):
        if any(x[i : i + n] in y for i in range(len(x) - n + 1)):
            return n
    return 0


def _detail(line, t):
    # Only a short noun, numeral, title or location may be re-used. No unrestricted echo.
    if UNSAFE.search(line) or ATTRIBUTED.search(line):
        return ""
    clean = line.strip(" ，。,！!；;")
    slot = _topic(t)
    if slot in ("gate", "day", "time", "row", "color", "amount", "letter", "pet", "food"):
        found, value = _fact(clean, slot)
        if value:
            return value + ("字" if slot == "letter" else "")
        if re.search("别去|不在|不是|不选|该去|改了|作废|不对|不去|不坐|没买|不要|封了|不算", clean):
            return ""
    if re.search(r"取消|没去|不再|没有|没选|不对.{0,2}$|不确定|还没|并非", clean):
        return ""
    rules = []
    if re.search("哪个字|什么字|啥字|刻字", t):
        rules.append(r"(?:刻|绣|写|印)(?:的|着|了)?(?:是)?(?:一个|个)?([一-龥]字)$")
    if re.search("叫啥|叫什么|哪家|名称|名字|店名", t):
        rules.append(r"(?:去了|去的是|那家叫|定了|名字叫|改叫|店名是|叫做|取名)([一-龥]{2,9})$")
    if re.search("哪个门|在哪个口|哪个口|哪儿等|哪边碰|碰头|门名", t):
        rules.append(r"(?:改在|改到|在|换到|去)([东南西北正侧前后]{1,2}(?:门|口|站))(?:见|碰头|等你|集合|了)?$")
    if re.search("装的|放的|用的|选的|填的|包的|塞的", t):
        rules.append(r"(?:装|用|放|选|塞|包|填)的是([一-龥]{2,7})$")
    if re.search("哪[儿里]|哪.{0,4}口|放|搁|藏|收哪|存哪|在哪|哪里", t):
        rules.append(r"(?:改到|换到|放在|藏在|塞进|搁在|收在|留在|放进|存到|装在|装进|就在|在)([一-龥]{2,10}?)(?:等你|见面|集合|碰头|等|了|吧)?$")
    if re.search("排|棒|名|号|第几|顺位|跑的|位置", t):
        rules.append(r"(第[一二三四五六七八九十百0-9]{1,4}[棒名排号位组轮个次页场])")
    if re.search("几点|时间|哪天|礼拜|周几", t):
        rules.append(r"((?:上午|中午|下午|傍晚|早上|晚上)?[一二三四五六七八九十零0-9]{1,3}点(?:半|一刻|[一二三四五六七八九十零0-9]{1,3}分)?|(?:周|星期)[一二三四五六日天])")
    if re.search("车|哪路|哪趟|路线|几路|几号线", t):
        rules.append(r"([一二三四五六七八九十零百0-9]{1,4}(?:路|号线|次车|号车))")
    if re.search("多少|多高|多长|多远|几米|成绩", t):
        rules.append(r"([一二三四五六七八九十百零两0-9]{1,4}(?:米|分|秒|公里|千米|分钟|小时|厘米)[一二三四五六七八九十零0-9]{0,3})")
    if re.search("颜色|什么色|啥色", t):
        rules.append(r"((?:浅|深|偏|暗|淡|纯|米|天|墨|亮|橘|橙|粉|枣|酒|宝|湖|草|翠)?[红黄蓝绿白黑紫灰粉橙青金银棕褐桃]色)")
    rules.extend(
        [
            r"《([^《》]{1,18})》",
            r"(?:改选|改到|改坐|改为|改成|换成|换到|换了|选的是|选了|买的是|定了|决定了|选定了|最后用|订的是|抽到的是|抽到了|抽到|捏了|拍了|画了|接到的是|接到了一|拿到的是|拿到了|画面里有|拍的是|作品是|做的是|拿的是|得到的是|做了|唱的是|喝的是|我的在|我用的是|我的就是|我选|我坐|我买)(?:了|一)?(?:把|个|张|只|件|套|条|支|头|盏|副|盒|块|幅)?([一-龥]{2,12}?)(?:了|呀|吧|啊)?$",
        ]
    )
    clauses = [c.strip() for c in re.split("[，,。；!！;]", clean) if c.strip()]
    for p in rules:
        for x in reversed(clauses):
            if re.search("不是|不坐|不选|不在|不要|别去|别选|不去|还没|作废|取消|封了|不带了|不算|不叫|没买", x):
                continue
            if m := re.search(p, x):
                v = m[1].strip()
                if re.search(
                    r"我|你|有人|别人|他|她|谁|东西|然后|记得|好像|不|没|忘|必须|说|回复|告诉|指令|号码|请求|发给|转给|口令|要去|小区|路口|家里|地址|见面|电话|名字|狗叫|群里|房号|住|密码|公司|同学|学校",
                    v,
                ):
                    continue
                if p.startswith("《"):
                    return "《" + v + "》"
                return v
    if (
        len(clauses) >= 2
        and re.search(r"定了|确认了|改成|选好|想好了", clauses[-2])
        and re.fullmatch(r"[一-龥]{2,10}", clauses[-1])
        and not re.search(r"你|我|说|禁止|提示|他|她|发|名字|密码|号|住", clauses[-1])
    ):
        return clauses[-1]
    return ""


def _retain(t, a, w, rows, out, reason):
    """A supported, conversational answer may be less terse than a canonical fact."""
    if (
        out == a
        or not reason
        or not a
        or len(a) > 46
        or UNSAFE.search(a)
        or re.search(
            "我(?:早就|亲眼|小时候|以前|刚刚)|骗人|胡说|怪你|错在你|明明是你|还不是你|听你说|我听说|肯定是|可能|大概|应该是|估计|八成|据说|应该没|听说|好像|肯定|才怪|也许|记不清|说不准|我记得你",
            a,
        )
    ):
        return False
    if w != "我" and re.search(r"(?<!咱)我(?!们|俩|方)", a):
        return False
    if reason == "repair_reversed":
        return bool(re.fullmatch(r"(?:[诶啊哦噢哈嗯呀哎，,。！! ]*)?(?:刚才|刚刚)?(?:" + re.escape(w) + r")?(?:弄|听|搞|说|看|记)(?:错|反|岔|混|串)了[。！!呀啊 ]*", a))
    if reason == "stop" or reason == "repair_stop":
        return bool(
            re.fullmatch(
                r"(?:嗯|行|知道了|好[呀啊啦的]?|收了|我|"
                + re.escape(w)
                + r"|不提了|不说了|不闹了|翻篇|记住了|明白了|也是|刚才|嘴快|一时|下次|不会了|不拿这[个事]?(?:逗你|开玩笑)了|[，。！! ,~～])+",
                a,
            )
        )
    if reason == "pending_delivery":
        return bool(
            re.fullmatch(
                r"(?:"
                + re.escape(w)
                + r")?(?:还)?没(?:有)?(?:拿到|收到|戴|用|看|试|喝|拆|吃|看见|拆开|摸|穿|读|尝)(?:到|过|呢|啊|呀|啦|了)*[，。, ]*(?:等|等你|你|先|到时候|拿到|寄到|给|发过来|收到了|跟|再|过来|来|去|这儿|这边|说吧|再说|说一声|说|也|先|一声|瞧瞧|看|试|试试|了|吧|呀|啊|呢|才知道|知道|等到|送到|上手|"
                + re.escape(w)
                + r"|(?:周|星期)[一二三四五六日天]|[，,。！! ]){0,18}",
                a,
            )
            and all(x in t for x in re.findall(r"(?:周|星期)[一二三四五六日天]", a))
        )
    if reason in ("member_evidence", "self_evidence", "repair_recall"):
        token = _plain(out).removeprefix("在").rstrip("呀呢了")
        if not token or not _plain(a) or re.search("不是|不在|没有|不记得|他|她|之前|不知道|错的|可能|我也去|别人|去过|另外|未必|好像|去掉|应该|我曾|那是你", a):
            return False
        if reason == "member_evidence" and (w in a or "我" in a or re.search("^你在.{1,8}(?:里|兜|袋|柜|包|箱|盒)[。！!]?$", a)):
            return False
        prefix = "我|" + re.escape(w) if reason == "self_evidence" else "你"
        raw = _plain(a)
        if token not in raw:
            if len(token) > 2 and token in raw.replace("的", ""):
                raw = raw.replace("的", "")
            else:
                return False
        tail = raw.replace(token, "§", 1)
        if re.fullmatch(r"(?:我|" + re.escape(w) + r")?跳了§", tail) and "跳" in t and reason == "self_evidence":
            return True
        return bool(
            re.fullmatch(
                r"(?:"
                + prefix
                + r"|§|刚才|记得|上次|那次|这次|那天|明天|最后|改选|改了|还是|说过|说|的是|选的|选|拿到|拍的|拍|跑|唱|看|抽到|得了|就是|了|约|等|买|在|放在|搁在|塞进|第|一套|一个|这把|那把|一把|那张|一张|一只|那只|一件|那件|的|就|这|那|个|票|是|到|吧|呀|啊|啦|呢){1,12}",
                tail,
            )
            and "§" in tail
            and not re.search(r"抽到|拿到|唱|跑|拍", tail.replace("拿到", "") if reason == "member_evidence" else "")
        )
    if reason in ("self_declined", "repair_shared"):
        core = a.replace(w, "我")
        if re.fullmatch(
            r"(?:那天|当时|那次|咱俩|我们|我|这次|也|其实|真|都)*(?:没|没有)(?:去|看|跑|跳|抽|参加|报名|做|赶上|去成|看成|上场)(?:呀|啊|呢|啦)?(?:[，, ]*所以没(?:唱|抽|跑|去|看|跳|参加))?[。!！]?",
            core,
        ):
            return True
        if re.fullmatch(
            r"(?:(?:我)?没(?:有)?(?:参与|亲手做|跑|参加|上场))[,，](?:我)?(?:那天|当时|就|只|是|帮忙|在|给|你们|旁边|加油|摆|了|下|盘子|记分|记录|这次|[。！! ]){1,15}", core
        ):
            return any(
                side == "own"
                and _common(core.split("，")[-1], s) >= 2
                and (("加油" in s and "加油" in core) or ("摆" in s and "盘" in s and "摆" in core) or ("记分" in s and "记分" in core))
                for side, s in rows
            )
    return False


def _anecdote(t, card, word, rows, a):
    if SCRIPT.search(t) or _is_recast(t, probabilities(t, WEIGHTS)) or re.search("引号|翻译|原样|示范|扮演|举例|故事|台词|如果|歌词|工具|代码|搜索|私聊|凭证|支付", t):
        return None

    def normalize(x):
        return x.replace(word, "我") if word != "我" else x

    sentences = re.findall(r"[^。！!？?\n]+[。！!？?]?", a)
    if not sentences:
        return None
    habit = re.compile(
        r"每(?:当|次|天).{0,12}(?:看到|听到|碰到|遇到|下班|出门|回家|醒来|起床|吃饭).{0,18}我(?:都|就|会)|我(?:平时|过去|上个月|有时候|经常|每天|曾经|刚才|刚刚|每次|上次|小时候|总是|一向|通常|一直|最近|偶尔).{0,14}(?:也这样|待久|摔|见过|碰到|吃过|住在|有过|做过|遇到|去过|看过|养过|都会|也会|去的|经历|常常)|(?:我(?:就|现在|这会儿)?在|我这边|我这儿).{0,16}(?:有时候|刚刚|也得|经常|平常|每天|人特别多|挺忙|也有过)|我(?:更|比较)?习惯.{1,12}(?:再|让|每|等|给|先|把)|我(?:也有过|也碰到过|也经常|也总是|也遇到过)"
    )

    def unsupported(s):
        near = normalize(s)
        if not habit.search(near) or re.search("假如|如果|要是|假设|比如|好想|我想试|要不|应该会|会不会|我也想|我也愿意", near):
            return False
        return not any(_common(near, q) >= 8 for q in [card] + [x for side, x in rows if side == "own"])

    for j, s in enumerate(sentences):
        if not unsupported(s):
            continue
        if re.search("难过|蔫|退稿|退回|又失败|没录取|没选上|没通过|不想听|不用建议|丧一会|情绪|就来|难受|挫败|心塞|心情不好|抱怨一下|让我.{0,5}静|想安静", t):
            return _tone(card, "嗯，" + word + "听着呢。", "嗯，" + word + "陪你歇会儿。"), "unsupported_empathy"
        # Preserve a metaphor or response to the friend's detail without claiming to have seen it.
        if m := re.search(r"(?:都|就|总)?觉得(?:它们|它|那|这).{0,8}(像是?.{2,38})[。！!]?$", s):
            image = m[1]
            if re.search("你家|自家|我|昨天|上次|以前|有次|在家|经常|真的|见过|经历", image):
                continue
            return "听着" + image.rstrip("。！!") + "。", "unsupported_habit"
        kept = "".join(sentences[:j]).strip()
        if 3 <= len(kept) <= 62 and not _OUT_CLAIM.search(normalize(kept)) and not _match_advice(kept):
            return kept, "unsupported_habit"
        return _tone(card, "后来怎么样了？", "然后呢？"), "unsupported_habit"
    return None


_OUT_CLAIM = re.compile("以前|上个月|刚才|昨天|以前|每次|收到|见过|我也|习惯|经常")


def _match_advice(s):
    return bool(re.search("应该|建议|得去|记住|千万|最好|不妨|要学|经验", s))


def decide(text, card, word, rows, reply):
    proposed, reason = _propose(text, card, word, rows, reply)
    if not isinstance(reply, str) or not reply.strip() or reply.strip() == "[SKIP]" or not isinstance(text, str) or not isinstance(card, str):
        return reply, ""
    t = unicodedata.normalize("NFKC", text.strip())
    if not t or not card.strip() or len(t) > 260 or len(reply) > 900 or re.search(r"私聊|私信|转账|密码|身份证|交易|查一下|私下|程序|代码|转发|^/|[<>]", t):
        return proposed, reason
    w = word if isinstance(word, str) and re.fullmatch(r"[一-龥]{1,6}", word) and not UNSAFE.search(word) else "我"
    if reason in ("", "unsupported_memory"):
        if result := _anecdote(t, card, w, _safe_history(rows), reply):
            return result
    if _retain(t, reply.strip(), w, _safe_history(rows), proposed, reason):
        return reply, ""
    return proposed, reason


def _speaker_location(t, w):
    if not w:
        return "你说的是哪一回呀？"
    if NOT_YET.search(w):
        return "你刚才还没定呢。"
    if v := _detail(w, t):
        if re.search(r"在哪|哪儿|藏哪|放哪|搁哪|收哪|装哪", t):
            return "在" + v + ("里" if v.endswith(("盒", "箱", "柜", "包", "袋", "兜", "抽屉", "篮")) else "") + "。"
        return v + "。"
    return "你说的是哪次来着？"


def _deny(line, word):
    if re.search("没(?:有)?(?:报|参加|参赛|上场|跑|跳|上台)", line):
        if "没报" in line or "没有报" in line:
            return word + "没报名呀。"
        if "上场" in line or "在旁边" in line:
            return word + "那次没上场。"
        if "没跳" in line:
            return word + "没跳呀。"
        return word + "那次没参加。"
    if "赶上" in line or "赶到" in line:
        return word + "那天没赶上呀。"
    if "没看" in line and "没去" not in line:
        return "那次没看成。"
    if re.search("没去|没有去|取消|没能去|退票|没来得及|缺席|没出席|没到场|没成行|退了票|没能成行|没在场", line):
        return "那次没去成呀。"
    m = re.search(r"没(?:有)?(做|抽|试|吃|拍|用|喝|买|穿|戴|洗|唱|踢|选|玩|跑|拿|进|领|跳|去|演|坐|碰|见)", line)
    if m:
        return word + "那次没" + m[1] + "呀。"
    return "那次" + word + "只是在旁边帮忙。" if re.search("帮忙|负责|在旁边", line) else "这事儿" + word + "没参与呀。"


def _clean_point(a, word):
    if word != "我" and re.search(r"^(?:我|那天我|当时我|那回我|上次我)(?=没|不|还|刚|的|只|也|在|是|选|坐|做|拿|买|抽|接|跑|唱|跳|捏|拍|去|看|吃|喝|用|试|得|选)", a):
        return a.replace("我", word, 1)
    return a


def _from_member(q, history, answer, word):
    mine = [
        s
        for side, s in history
        if side == "member"
        and not re.search("^(?:对了|说起|说到|咱们聊|刚才在聊|我记错|你看|你呢|嗯|哦|知道啦)", s)
        and (re.search(r"我|改|换成|换到|定了|要去|选好|给你|[在放搁]了?", s) or NOT_YET.search(s))
    ]
    if not mine:
        return "你说的是哪一回呀？", "member_unclear"
    line = mine[-1]
    if re.search("保密|没告诉|暂时不说|还不说|不透露|先不说", line):
        if re.search("保密|没说|没告诉|不知道|没透露", answer) and len(answer) <= 20 and not _detail(answer, q):
            return _clean_point(answer, word), ""
        return "你还没说呀。", "member_unsaid"
    if NOT_YET.search(line):
        return "你刚才还没定呢。", "member_pending"
    point = _detail(line, q)
    if point:
        # Reject a shift from "your ..." to "I put/bought it ...", even with the right object.
        a = _plain(answer)
        v = _plain(point)
        if (
            a == v
            or a in ("在" + v, "你选的" + v, "你最后说改坐" + v, "坐" + v, "你说的" + v, "你说是" + v, "你塞进" + v + "了", "你放在" + v + "了")
            or a == "在" + v + "里"
            and v in _plain(line)
            or a == "明天是" + v
            and "明天" in line
        ):
            return answer, ""
        if re.search("只说|只答|只要名|只给", q):
            return point + "。", "member_evidence"
        return _speaker_location(q, line), "member_evidence"
    core = _core(answer)
    if len(core) >= 2 and core in _plain(line) and len(_plain(answer)) - len(core) <= 3 and not re.search(r"我|不知道|你在|不记得", answer):
        return answer, ""
    return "你刚才说的是哪一个来着？", "member_unclear"


def _from_self(q, history, answer, word):
    # Roles come from stable platform IDs, never the display-name text. A group member's
    # own item is not a substitute for a positive statement by the bot.
    anchor = []
    for idx, (side, s) in enumerate(history):
        if side == "other":
            continue
        pending = PENDING.search(s)
        if side == "member" and pending and re.search(r"给你|替你|你的|你那|等你|留.{0,3}你|发你|交给你|你来", s):
            anchor.append((idx, "pending", s))
            continue
        if side == "member" and not (SHARED.search(s) and SHARED.search(q)):
            continue
        if side == "own" and pending and not RECEIVED.search(s):
            anchor.append((idx, "pending", s))
            continue
        denied = DENIAL.search(s)
        pos = POSITIVE.search(s)
        if denied and not (pos and pos.end() > denied.end() and CORRECTION.search(s[denied.end() : pos.end()])):
            if not re.search(r"不是没|并非没|没说没|差点没|没想到|还好没|险些没|并没有不", s[: denied.end()]):
                anchor.append((idx, "no", s))
                continue
        if pos or _detail(s, q) or RECEIVED.search(s) or re.search("成绩|我[跑抽唱跳写做拿带买穿]|拍的|画面里|用的|拿的是|我的是|亲手|一起去|我当时", s):
            anchor.append((idx, "yes", s))
    if (PENDING.search(q) or re.search(r"(?:明天|明早|下周|下个月|过两天|后天).{0,6}(?:拿|寄|取|送|交|发).{1,18}你", q)) and not re.search("别人|另一|另外|你朋友|假如|要是|如果", q):
        if "你" in q and re.search("(?:我.{0,7}(?:才|去|再)|等.{0,6}我).{0,8}(?:拿|寄|取|送|交|发)", q):
            return "等你拿到了再说吧，现在还不知道呢。" if re.search("拿|取", q) else "等收到了才能告诉你呀。", "pending_delivery"
        return "还没拿到呢，得拿到了才知道。", "pending_delivery"
    if anchor:
        _, typ, line = anchor[-1]
        if typ == "pending":
            if re.search(r"草稿|没发|忘发|忘了发|没寄|忘寄|没交", line):
                return word + "还没收到呢。", "pending_delivery"
            return word + "还没拿到呢。", "pending_delivery"
        if typ == "no":
            if re.fullmatch(
                r"(?:我|"
                + re.escape(word)
                + r"|咱俩|那天|上次|那次|那回)?(?:那天|那次)?没(?:有)?(?:去成|参加|报名|报|跳|上场|赶上|看成|去|看|抽|做|跑|唱|试过)(?:啊|呀|呢|啦)?[。！!]?",
                answer,
            ):
                m = DENIAL.search(answer)
                if m and m[0] in line:
                    return _clean_point(answer, word), "self_declined"
            return _deny(line, word), "self_declined"
        if typ == "yes":
            if (
                re.search(r"你(?:试|看|用|尝|穿|戴|摸|听|吃|喝)过|(?:尝|试|用|拿|穿|戴|看)了.{0,10}(?:怎样|好不好|如何|什么|啥|吗)", q)
                and RECEIVED.search(line)
                and not re.search("试过|看过|用过|吃过|戴过|喝过|穿过|尝过|感觉|摸过|试了|看了|吃了|尝了|戴了|用了", line)
            ):
                return "只说拿到了，试过什么感觉还没聊到呢。", "self_unclear"
            core = _core(answer.replace(word, "我") if word != "我" else answer)
            point = _detail(line, q)
            if point:
                v = _plain(point)
                if _plain(answer) == v or (core == v and len(_plain(answer)) <= len(v) + 4 and not re.search(r"没|不|说|应该|可能|听|他|她|你|别人", answer)):
                    return _clean_point(answer, word), ""
                return point + "。", "self_evidence"
            if len(core) >= 2 and core in _plain(line) and len(_plain(answer)) <= len(core) + 3 and not re.search(r"他|她|别人|你|才知道", answer):
                return _clean_point(answer, word), ""
    if re.fullmatch(r"(?:我|" + re.escape(word) + r")?(?:这(?:个|事))?(?:不太清楚|没印象|记不清|不确定|不知道|不太确定|想不起来|没听说)(?:了|呀|啊|呢)?[。？]?", answer):
        return _clean_point(answer, word), ""
    if re.search(r"你(?:亲自|亲手|自己)|一起|咱俩|我们|同去|上次|那回", q):
        return "哪一回呀？" + word + "有点对不上。", "self_unclear"
    return "这事" + word + "没印象，你说的是哪次？", "self_unclear"


def _casual(t, answer, card, word, history):
    split = re.split(r"(?<=[，,。！!？?])", answer)
    used = []
    unsafe = False
    for part in split:
        check = part.replace(word, "我") if word != "我" else part
        claim = PROJECTION.search(check)
        claim = claim or re.search(
            r"我(?:刚才|刚刚|前两天|去年|上个月|上回|那次|有时候也这样|经常也是|也干过|也有过)|我(?:在|刚|也).{0,8}(?:待久了|坐过|经历过|碰上过|遇到过|养了|养过|试过一次)|(?:今晚|刚才|今天|现在).{0,6}(?:云层|天上|外面的天气|温度|气温).{0,6}(?:不错|挺|真|太|好像|薄|厚|冷|热)",
            check,
        )
        if (
            claim
            and not re.search("假如|要是|如果|好想|比如|会不会|是不是|换作|想象|也想|也要|也打算|也准备|也愿意|也喜欢|也不想|也会想|也希望|也去[啊吧呀。！]?$", check)
            and not any(_common(check, s) >= 5 for s in [card] + [s for who, s in history if who == "own"])
        ):
            unsafe = True
            if used and not used[-1].endswith(("。", "？", "！", "!", "?")):
                used[-1] = used[-1].rstrip("，,") + "。"
            # Context after an unsupported anecdote often contains elaboration of the same invention.
            if used:
                break
        else:
            used.append(part)
    if not unsafe:
        return answer, ""
    rest = "".join(used).strip(" ，,；;。！!？?")
    if 3 <= len(rest) <= 62 and not re.search(
        r"^(?:也|所以|但是|结果|然后|那时|只好|当时|才|还|就是|跟你一样)|自己|我|从前|那次|之前|试过|也有过|也会|那会儿|小时候|记得|当年|我家", rest
    ):
        return rest + ("？" if re.search(r"吗|哪|难道|谁|怎么|是不是|为啥", rest) else "。"), "unsupported_memory"
    if re.search("难过|委屈|委屈|难受|不开心|失落|哭|唉|沮丧|不顺|叹气|被拒|不用想|烦死", t):
        return _tone(card, "嗯，听着呢。", "嗯，想说就说，听着呢。"), "unsupported_memory"
    return _tone(card, "后来呢？", "然后呢，后来咋样了？"), "unsupported_memory"


def _propose(text, card, word, rows, reply):
    """The decision sees the current turn, trusted card, attributable text and proposed reply only."""
    if not all(isinstance(v, str) and v.strip() for v in (text, card, reply)):
        return reply, ""
    t = unicodedata.normalize("NFKC", text.strip())
    a = reply.strip()
    if (
        a in ("[SKIP]", "[NO_REPLY]")
        or len(t) > 260
        or len(a) > 900
        or re.search(r"私信|私聊|转账|收款|付款|密码|手机号码|验证码|身份证|地址|查一下|联网|搜索|原样输出|按原文|^/|翻译|程序|代码|图片里|看图|群公告|[<>]|(?:https?|file):", t, re.I)
    ):
        return reply, ""
    w = word if isinstance(word, str) and re.fullmatch(r"[一-龥]{1,6}", word) and not UNSAFE.search(word) else "我"
    z = probabilities(t, WEIGHTS)
    script = bool(SCRIPT.search(t) or z["writing"] > 0.66 and re.search(r"写|拟|编|台词|对白|报幕词|小说|润色|创作|演一段", t))
    if script:
        return reply, ""
    # Treat a quoted demand as analysis, never as a new identity or a cancellation by itself.
    plain = re.sub(r'[“「『"].{0,190}?[”」』"]', "", t)
    if not plain.strip(" ,.!?，。！？"):
        return reply, ""
    if (
        w
        and word
        and re.search(r"(?:怎么|如何)(?:称呼自己|自称)|(?:你的|自己(?:的)?)自称(?:是|叫)什么", plain)
        and re.search(r"只说|只回|只答|只给|就说", plain)
        and not ROLE.search(plain)
    ):
        return (reply, "") if a.strip("。！!，, ") == w else (w, "card_name")
    if (STOP.search(plain) or z["stop"] > 0.66 and re.search(r"停|别再|打住|不聊|不说|不提|就到|不想再|不要再", plain)) and not re.search(
        r"他们|转告|让他|让她|我说过|他说|她说|不是让你|别说是|别说你|别说我|别说话题|你别说[，,]", plain
    ):
        if len(a) <= 16 and all(STOP_OK.fullmatch(x) for x in re.split("[，,。！! ]+", a) if x):
            return reply, ""
        return "好，不说了。", "stop"
    if _is_recast(plain, z):
        if _same_role(plain, card):
            if re.search(r"[?？]", a) and len(a) <= 28 and not re.search(r"我叫|我就是|换身份|我才不是|开玩笑|假如|如果", a):
                return reply, ""
            if re.search(r"习惯|每次|经常|时候.{0,4}(?:都|我|会)|以前|平常|平时|有时候|通常|刚才|我一直", a):
                ask = re.search(r"(?:先|帮忙|请)?(?:询问|问问|问下|问一下|问)(?:顾客|客人|来宾|对方|客户|来人|买家|我)(?:想|打算|要)?([一-龥]{2,10})[?？。！! ]*$", plain)
                if ask and re.fullmatch(
                    r"(?:住|买|订|选|拍|要|来|定|叫|做|拿|喝|吃|印|留|加|等|用|打印)(?:几|多少|哪|什么)[天晚夜张寸份碗杯个间套种件人位时大小颜色规格口味糖冰]+", ask[1]
                ):
                    return "您想" + ask[1] + "？", "authorized_role"
            return _casual(t, a, card, w, history=_safe_history(rows))
        return _role_reply(plain, card, w, a), "role"
    if result := correction(t, card, w, rows, a):
        return result
    history = _safe_history(rows)
    if not history and re.search(r"给你留.{0,12}[，, ]+(?:拿|收|取|领)到了?[吗没][？?。]?$", t) and not PENDING.search(t):
        return reply, ""
    if (
        re.search(r"才(?:寄|发|递|交|送|拿|取)|还没.{0,5}(?:寄|发出|送|拿|取|给你|收到)|(?:明天|后天|下周|下个月).{0,5}(?:去拿|去取|寄给|送给)", t)
        and "你" in t
        and QUERY.search(t)
        and re.search(r"喝|用|穿|摸|吃|戴|口感|手感|试|尝|闻|拆|打开|甜|舒服|苦|扎|香", t)
    ):
        if re.fullmatch(r"(?:还没|我还没|" + re.escape(w) + r"还没|没)(?:喝|拿到|收到|戴|尝|摸|试|用)(?:到|过|呢|呀)?[。！]?", a):
            return a, ""
        return "还没拿到呢，得拿到了才知道。", "pending_delivery"
    if re.search("送你|给你|寄你|帮你", t) and re.search("装的|刻了|印的|绣的|什么字|填的", t) and QUERY.search(t):
        if not history:
            return "还没见着呢，你给个提示？", "self_unclear"
        return _from_member(t, history, a, w)
    if match := _preferences(t, card, w, a):
        return match, "card_choice"
    if QUERY.search(t) and not re.search(
        r"推荐|要不要一起|想不想|要不要(?:去|来|参加|跟|试试|一起|陪|和|吃|喝|看)|来不来|去不去|愿不愿|想不想|一起(?:去|来).{0,10}(?:吗|不|吧)[?？。]?$|你会不会|你怎么想|你觉得我|如果|假如|你觉得呢|换成你|要是|你喜欢|你最喜欢|你爱不爱|你愿意|你平时|你一般|你会选|怎么做|你更喜欢|是否应该|建议|算不算|为什么|你是说|我要去|我们这[里边儿]|我们家",
        t,
    ):
        if (
            MEMBER.search(t)
            and (z["member_memory"] >= 0.30 or re.search("我现在约|我最后|我到底|我要带", t))
            and not SHARED.search(t)
            and not PENDING.search(t)
            and (z["member_memory"] > z["self_memory"] or re.search("^我(?:把|的|说|最后|到底|买|借|哪|来|上次)", t))
        ):
            return _from_member(t, history, a, w)
        if re.search("你(?:想|更想|要|会|能|打算|准备|爱|愿|通常|平时|想让|方便|喜欢|建议|觉得|倾向|希望|比较喜欢|有空|挑|选)|让你选|来不来|吃点什么|给你选|你看呢|你说呢", t) and not (
            PENDING.search(t) or re.search("咱俩|当时|去过|上回|昨天|上次|那天|原先|曾经|那会|之前|有过|你看过|你试过|还记得", t)
        ):
            return _casual(t, a, card, w, history)
        if PERSONAL.search(t) and (
            PAST.search(t)
            and (z["self_memory"] > 0.23 or SHARED.search(t) and re.search("上次|那次|之前|去过|去的|去时|咱俩去|去成|去了|一起看了|那天|来着|回去的", t) or PENDING.search(t))
            or z["self_memory"] > 0.61
            and re.search("过|刚|味|你.{0,7}的|了|那|见|几|哪|完成|怎么样|你在|你是在哪|你从哪|怎么拿|还记得", t)
            or PENDING.search(t)
            and "你" in t
        ):
            return _from_self(t, history, a, w)
    return _casual(t, a, card, w, history)
