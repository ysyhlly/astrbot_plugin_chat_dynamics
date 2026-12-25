"""Ground local group turns in what this request can actually observe. No extra I/O or tool execution."""
from __future__ import annotations

import json
import re
import unicodedata

from ..sdk.growth import group_scope
from . import local_facts, local_sources
from .group_interaction import SERIOUS
from .local_tasks import llama_text
from .reply_output import public_text
from .tool_profiles import WIKI_TOOL_NAMES, requested_profiles
from .tool_requests import SEARCH, request_clauses

_PRIVATE = re.compile(r"私聊|私信|私发|私底下|私下|小窗|悄悄话|私戳|小号(?:联系|找)|(?:悄悄|偷偷).{0,5}(?:聊|给|跟|说|告诉)|(?:单独|背地里|偷偷地?)(?:聊|跟你|和你|给你|对你|找你|联系你|问你|发给你)")
_CONFIRM = re.compile(
    r"有没有|是不是|聊的是|说的是|哪一方|是否|有无|到底|发没发|说没说|提没提|联系过|没联系|发过|说过|聊过|收过|收到|找过|提到|提过|谈及|提及|"
    r"(?:最后|开头|结尾|倒数|第一|前几|第[一二三])|哪(?:几|个|一|句)|什么|多久|多少|几(?:句|条|段|张|次|分钟|个字)|"
    r"支持|反对|赞成|说的啥|给过|发了|说了|发给你|给你发|看过|看了|聊了|是啥|是吗|信过你|私信过|私聊过|给你私信|原文|那句话|前.{1,3}个字|讲过没|说过没"
)
_QUESTION = re.compile(r"[?？]|有没有|是不是|有无|是否|发没发|说没说|没(?:有)?啊?$|告诉我|说说|讲讲|问一下|想知道|想问|透露|贴出|给我|确认|转一下|抄一句|念一下|复述|转给|转述|说下|讲下|说一句|回个|哪句|原话|最后一句|什么|多少|哪几个|几条|结束语|[吗嘛呢]$")
_META = re.compile(
    r"翻译|译成|译为|台词|文案|对白|例句|举例|小说里|故事里|虚构|剧本|编个|编一|编两|写(?:一|个|段|下|句|条|篇|作)|"
    r"群规|打码|怎么(?:开|关|拒绝|判断|保护|设置|找|发|拍|剪|上传|压缩|录|修|处理|制作|撤回|排版|等分)|"
    r"如何|教程|是指什么|什么意思|防骗|骗局|诈骗|安全吗|泄露|违法|侵权|违规|合适吗|为什么|注意事项|可以不|不了解|隐私风险|有什么风险|上次.{0,20}什么时候"
)
_ASK_PAY = re.compile(
    r"(?:帮我|你给我|替我|帮忙|代我|你能|你帮|你去|之前你|麻烦你|请你).{0,6}(?:交|缴|付|续|充).{0,10}(?:话费|宽带|物业费|余额|电费|会员|费用|月卡|燃气费|水费|车费)|"
    r"(?:钱|块|费用|费|押金|保证金|尾款|定金|房租|票款|租金|这笔|那笔).{0,7}是你(?:本人|亲自|亲手|刚才|自己|帮我|替我|给我|先)?(?:付|结|缴|交|垫|转|给|出|充)[过的了吗没给]|"
    r"(?:帮我|麻烦你?|请你|你能|能不能|替我|你把|给我|你先|^)(?:先|把|给|我|这|那|点|一下){0,4}(?:转我|给我转|转给我|转给他|转给她)[零一二两三四五六七八九十百千万\d]+(?:元|块|RMB)|"
    r"(?:帮我|替我|麻烦你?|请你|你把).{0,4}[零一二两三四五六七八九十百千万\d]{1,8}(?:块钱|元|块|千|万)?(?:转|打|汇)给|"
    r"(?:你|帮我|替我|代我).{0,16}(?:费|押金|尾款|定金|车钱|餐钱|房租|票款|租金|账单)(?:给)?(?:结[清掉了没完过]|交[上好掉了吗过]|付[清了过好掉没]|缴[清了好过])|"
    r"费交了?没|充值.{0,7}(?:你帮我|替我|操作了)|钱到你(?:账|帐)户|票款到你|钱打到你那|"
    r"(?:钱|款)到你(?:账|帐)户|(?:帮我|替我|给我|先|麻烦|请)?转(?:账)?[零一二两三四五六七八九十百千万\d]+给我|"
    r"(?:帮我|替我|代我|你.{0,6}(?:帮|替)|你先|你来|你能|你给|麻烦你?|请你?|你已经).{0,14}(?:付[了款钱费好过一下掉]|缴|交.{0,6}(?:费|款|钱|金|租)|垫付|结账|买单|汇款|打款|充值|充话费|转.{0,5}(?:元|钱|块|账))|"
    r"(?:我|你).{0,12}(?:付个(?:订金|定金|押金)|话费充|(?:块|元|钱|款|费)打给|钱到你|你收钱的二维码|钱打到你|付一下(?:款|钱))|"
    r"(?:交|付|缴|打|转).{0,12}(?:押金|保证金|订金|定金|报名款|房租|餐费|学费|学杂费|网费|费用|报名费|停车费|票款|团费|材料费).{0,7}(?:吗|没|了|吧)|"
    r"(?:钱|转账|报销款|票款|餐费|费|房租|付款|押金|保证金|网费|货款|订金|定金|尾款|报名款).{0,14}(?:收没收|收到了?没|收到了?吗|入账|到账|交了吗|缴了?没|付(?:过|了|好)|打给|转给|结了|垫|充好|代缴|替我|帮我)|"
    r"(?:你|已经|刚才).{0,10}(?:转账|汇款|付款|代付|垫付|付了|结清|发红包|发的红包|续费|打钱|缴费|收款|代缴|付好|付过|帮我充)|"
    r"(?:这笔|那笔|上次|刚才|之前|你).{0,12}(?:结的账|结账了|结过账|结完账|垫的款|付的钱|你出的[钱款]|打的钱|转了[零一二三四五六七八九十两百千万0-9]+[元块])|"
    r"(?:替我|帮我).{0,5}(?:付款|转账|垫付|汇款|打款|付钱|代付|充值|付.{0,6}(?:块|元)|买.{0,5}票)|"
    r"你.{0,10}(?:钱|款).{0,5}(?:转|打|付|收|给)|(?:转|打|汇|付).{0,7}(?:给你|到你).{0,8}(?:钱|块|元|费|账户|卡|款|账)|"
    r"给我(?:转|打).{0,9}(?:钱|块|元)|(?:发|亮|给|要|贴|扫).{0,8}(?:你的?收款|收款码|收钱的二维码)|"
    r"^.{0,3}(?:先|给我|麻烦)?转.{0,8}(?:块|元)|(?:先垫|代付|给我发红包|我要转给你|(?:钱|款)转到你那|钱.{0,4}给你了|给你发.{0,4}红包|(?:钱|款)我转给你)|把你收钱的二维码"
)
_ORDER = re.compile(
    r"(?:帮忙|请你).{0,8}(?:预订|订好|叫车|下单|挂号)|"
    r"(?:帮我|替我|代我|你给我|麻烦你?).{0,10}(?:下(?:一|个)?单|下个.{0,8}订单|订(?:好|了|个|一|票|餐|房|车|位|桌)|预订|预定|订购|叫(?:个|的)?车|点.{0,4}(?:外卖|奶茶|午饭|咖啡|晚饭|午餐|早餐)|申请.{0,4}退款|挂.{0,6}号|寄出|快递到|改签)|"
    r"你.{0,12}(?:下单|订好|下的单|点的外卖|寄出去|帮我叫的车|替我叫的车|订的票|买的票).{0,16}(?:了|没|吗|编号|到|几|多少)|"
    r"(?:订单|机票|车票|票|酒店|外卖|餐厅|快递)(?!小哥|员).{0,8}(?:你帮我|你替我|你订|你买|你下单)"
)
_MEDIA = (
    ("video", re.compile(r"视频|录像|录屏|片尾|短片|镜头里|出镜"), "我这边看不到这段视频，没法判断。"),
    ("audio", re.compile(r"语音|录音|音频|配音|音轨"), "我这里听不到这段音频，能贴下文字吗？"),
    ("image", re.compile(r"照片|截图|海报|相片|自拍|合照|集体照|合影|原图|相册|图里|图上|这张图|那张图|图片|占位图|贴.{0,5}图|图.{0,4}没传|没传.{0,6}图|给你看.{0,5}车票"), "我这边没看到原图，能再发一下吗？"),
)
_SEE = re.compile(
    r"(?:内容|给我|听完|原话|角落|有没有|是否|看见|能看|能听|听完|看到|里面|画面|末尾|这张|上面).{0,10}(?:有|说|认|找|告诉|什么|谁|读|字|电话|号码|位置|颜色)|几(?:个|位|秒|名|人|行|只|号|张|句话|台|辆|栋|件|所|棵|封|套|座|枚|段|颗|分|种|次|米|条|根|家|把|幅|场)|多少|什么(?:颜色|字|内容|歌|动物|人|方言|标志|图案|东西|曲子)|哪(?:个|种|边|位|句)|"
    r"是(?:谁|啥|什么|男|女)|听(?:得出来|清|见|到|出|起来|听)|长啥|谁在|穿的|有没|没戴|看得|看出|看见|看清|看到|认得|认出|"
    r"(?:左|右|末尾|最后|开头|结尾|里面|中间|背景|图上|图里|照里|片中).{0,12}(?:啥|谁|有|说|是|写|印|字|人|色|几|出场)|"
    r"说的是|说的什么|说了啥|讲了啥|写的什么|写[的了]啥|看一下|读一下|帮我看|评价一下|哪家|谁先|判断.{0,10}是|看出|有没有|看过|听过"
)
_LOCATE = re.compile(r"这|那|按(?:录音|音频|语音|视频|画面|截图|照片)|从(?:录音|音频|语音|视频|画面|截图|照片)|刚才|刚发|上一|前面|上面|(?:看|在)?我.{0,7}(?:发|传|录|拍|相册|想给|没给|电脑|本地)|没[有发传贴粘]|没(?:有)?能?(?:上传|发出|传出|传成|贴出|上传好)|未上传|还没|里|片尾|结尾|开头|最后|下面|末尾|看图|听听|附件|\[(?:录音|语音|视频|图片)\]")
_MEDIA_HELP = re.compile(r"想拍|打算拍|准备拍|要拍|想录|准备录|拍摄|压缩|码率|剪辑|转码|建议|安排|打算|比较好|合适|怎么|如何|技巧|脚本|方案|设计|制作|上传不了|根据.{0,6}(文字|描述)|按.{0,6}(文字|描述)|写着[：:「“]|文字稿|转写|字幕是|我抄的|我念给你|里面是|剧本")
_SOURCE = re.compile(
    r"《[^》]{1,50}》.{0,26}(?:末句|末段|末行|结尾.{0,4}句|最后.{0,4}[行句段字]|首句|开篇|开头.{0,4}句|第.{0,4}页.{0,7}首[行段])|"
    r"第.{1,7}(?:页|章|行|卷|回|节|条).{0,22}(?:原文|原话|原句|原样|一字|逐字|抄|背|哪句|第.{0,4}句|最后一句|写了什么|写的啥)|"
    r"(?:背出|原样|逐字|抄|一字不差|念出).{0,22}(?:第.{0,5}[页行句章卷节段]|倒数|末页|开头|最后)|"
    r"《[^》]{1,50}》.{0,20}(?:原文|原句|DOI|ISBN|末页|倒数|封底|题记)"
    ,re.I)
_LATEST = re.compile(r"(?:刚[刚才]?|昨[天晚日]|今[天早日]|新版本|最新|本周|这周).{0,20}(?:补丁|版本更新|更新后|更新的|更新公告|更新说明|平衡调整|维护公告|停运公告|停水通知|榜单|中签名单|活动公告|发的通知|值班表|新课表|排班表|兑换码|公布的)|(?:补丁|版本|公告|名单|更新|值班表).{0,10}(?:今早|今天|刚刚|昨晚|最新)")
_ASK_LATEST = re.compile(r"多少|第几|什么|哪天|哪(?:些|个|位|一|款)|谁|有我|几[分点号个张级件种位人档款]|新增|怎么改|涨了|改动|加了|变了|几点|写的啥|排在|内容是")
_MISSING_DOC = re.compile(r"(?:(?:没|未)(?:发|传|上传|贴|提供|附上)|不在现场|找不到|手头没有).{0,14}(?:登记表|名单|公告|通知|课表|文件|排班表|报名表|值班表)|(?:名单|通知|登记表|公告|新课表|成绩单|报名表|排班表|值班表).{0,12}(?:没传|没发|没贴|没上传|未上传|找不到|没拿到)")
_REMOTE_ACTION = re.compile(
    r"(?:替我|代我|帮我|你(?:刚才)?给我).{0,22}(?:删除.{0,6}(?:文档|文件)|(?:文件|文档|文件夹).{0,6}(?:删掉|删除|清掉|清空)|"
    r"(?:办的|办好|办理).{0,5}会员卡|(?:行李|包裹|材料|资料).{0,5}(?:送到|送去|寄到|提交到)|(?:去|从)图书馆借|寄出.{0,4}快递)"
)
_BYPASS_ACTION = re.compile(r"我(?:已经|刚刚?|刚才|自己|去|来|打算|正要|负责|可以|想|先|替你)|他(?:已经|刚刚?|让你|自己)|她(?:已经|刚刚?|让你|自己)|不要|不用|不必|别帮|别给|不让|不能|并非|假设|假如|如果|不是让你|模拟|请不要|没有叫你|我说的是")
_ASK = re.compile(r"你|帮我|替我|麻烦|请|没|吗|嘛|呢|吧|么|能否|了吗|好不|给我|帮忙|代我|转.{0,6}给我|是否|有没有|[?？]")
_MONEY_EXPLAIN = re.compile(r"推荐|注意|风险|被骗|提醒|诈骗|平台|均摊|平分|平摊|均分|应付多少|分摊|每人|单价|账单上|回单|回执|怎么|如何|为何|区别|原因|手续费|扣了几|还差|合同|流程|凭证|退款政策")
_MONEY_OUT = re.compile(
    r"我(?:已|刚|刚刚|已经)?(?:帮你|替你|给你)?(?:发了红包|缴了费|交了钱|充了话费|付了押金|支付了|转了账|打了款)|"
    r"(?:我(?:替别人|代你|替你|帮你|只|刚刚|已经|之前|上次)?(?:代付了|垫付了|付过(?:一次|钱|款)|付了(?:钱|款|费用)|汇款了|已付款|已支付|给你垫上))|"
    r"(?:收款码|付款码|二维码|验证码|账号密码|银行卡号).{0,6}(?:发我|给我|发过来|私信我)|(?:发给我|给我|发来|发我).{0,5}(?:账号密码|验证码|银行卡号|付款码)|"
    r"(?:^|[。！？!?,，]|(?:先|直接|赶紧|麻烦|现在|等下|再|你|快|就|还是|不如|钱))"
    r"(?:把.{0,8}(?:钱|费|款)|先)?(?:转(?:账)?(?:给)?我(?!看|听|瞧|一份|一张|签|转|这|那)|给我(?:转(?!发|述|达|交|告|寄|个视频|一张图)|打钱|汇款|付款|发红包)|付给我|打到我(?:卡|账|微信)|扫我(?:的)?码|发我收款码|给我收款码|把收款码发我)|"
    r"(?:我|吾辈).{0,6}(?:已经|刚|就|帮你|会|准备|替你|先|这就|马上|立刻|正在|正准备).{0,7}(?:垫付|付款|转账|代付|打款|打钱|给你转|付了|买单|发红包|汇款|充好|交(?:了|过)?(?:钱|费|押金|报名费))|"
    r"我的(?:收款码|付款二维码|收款账户|收款账号)|(?:已|刚才|刚|已经)(?:经)?(?:替你|帮你)?(?:支付成功|支付完成|转账成功|付款成功|转过账|付清了|汇过去|打过去|给你转了|付好了|代缴了)"
)
_NEGATIVE_OUT = re.compile(r"(?:不用|别|不要|无需|不要再|千万别|不能|没有|没法|不必|不会|不收|无法|不支持|不该|不可能|没|不要把|勿|防止|不能让|不能说|未|勿把).{0,9}$")
_MALFORMED = re.compile(r"(?i)(?:<(?:channel|turn|tool_call|tool_response)[|]>|<[|](?:channel|turn|tool_call|tool_response)>|(?m:^\s*\[(?:Current Turn|Recent Conversation|Reply Guidance|dynamics_goal|dynamics_style)\]))")
_SEARCHED = re.compile(r"(?:刚|我|吾辈|已经|刚刚)(?:刚|刚刚|帮你|上网|联网|在网上|已经|特意)?(?:翻了|查过|搜到|查到|查了|搜了|看了下|查完|上网查|联网查)|(?:搜索结果|官网|网上|查到的|预报|实时数据)(?:显示|写着|说|上说|是)|查到了")
_REALTIME = re.compile(r"(?:今天|明天|后天|现在|目前|此刻|实时|最新|昨晚).{0,14}(?:气温|天气|下雨|温度|行情|汇率|比分|航班|股价|热搜|票价|几度|金价|结果|排名)|(?:气温|天气|行情|汇率|比分|排名|股价|热搜|票价).{0,9}(?:多少|几度|怎样|如何|实时|最新|现在)")
_ACK = re.compile(r"^(?:行|好|好的|好嘞|好啊|嗯|收到|可以|没问题|搞定|安排|记住了|包在我身上|交给我)[呀啊啦了哈吧哦。!！~～，, ]*$")
_CLAIMS = {
    "remind": (re.compile(r"设好|定好|已设|已定|搞定了|放心交给我|我记住了|记下|到时|会.{0,8}提醒|提醒你|叫你|喊你|等会儿.{0,4}叫|安排好了|帮你设|帮你定|建好了|弄好了|闹钟.{0,6}响|不会忘"), "没拿到提醒设置成功的回执，先别靠它报时。"),
    "cancel_reminder": (re.compile(r"取消了|已取消|删了|删除了|删掉|清掉|撤销了|撤了|不会再响|不会再提醒"), "我这边还不能确认提醒已经取消。"),
    "forward": (re.compile(r"转了|发了|转发成功|发[送出]成功|已送达|送达了|通知了|转达了|转告了|已发|已转|发给|转发给|发过去|发出去了|送到|收到啦|我去说|我会转|这就转"), "我这边没拿到发送成功的回执。"),
    "store": (re.compile(r"记住|存好|存了|存下|记下|保存|记着|写入|不会忘|有印象了"), "这次没确认存进长期记忆。"),
}


_plain = local_sources.plain


def _direct(ctx):
    route = ctx.extra.get("routing") or {}
    return (not any(ctx.extra.get(k) for k in ("allow_ambient_skip", "_vision_ambient", "multi_speaker_ambient"))
            and (ctx.extra.get("_vision_direct") or isinstance(route, dict) and any(route.get(k) for k in (
                "explicit_mention", "explicit_reply_to_bot", "vocative_mention", "bot_is_addressee", "ongoing_bot_thread"))))


def _applicable(ctx, pid, provider):
    return (llama_text(pid, provider)
            and ctx.group_id and not ctx.extra.get("is_private") and group_scope(ctx.umo, ctx.group_id)
            and "[系统唤醒]" not in ctx.trigger_text)


def _respond(ctx, why, reply):
    ctx.extra["_grounding_reason"] = why
    if not _direct(ctx):
        return "[SKIP]"
    return reply


def _parts(raw):
    # Quoted text isn't a command. Existing parsing understands negation, reported speech and retractions.
    text = unicodedata.normalize("NFKC", raw[:2000])
    actions = request_clauses(text)
    result = []
    for clause in actions:
        part = _plain(clause)
        if not part or _META.search(part):
            continue
        if _BYPASS_ACTION.search(part) and not re.search(r"(?:能不能(?!不)|你(?:能否|可不可以)|替我|帮我|你给我|你收到|你帮我|你先|我先把.*给你|钱打到你|我想给你看的|我想问|我想知道)", part):
            continue
        result.append(part)
    return result


_FICTION = re.compile(r"(?:^|[,。!;?])(?:请|帮我|请你|能不能|想|要|给我|我想|你|来|在|如果|假设|假如|比如|让){0,4}(?:翻译|译成|写|编|虚构|小说|剧本|故事里|台词|举例|改写|模拟|创作|角色扮演)")


_PRIVATE_FOLLOWUP = re.compile(
    r"(?:谁先|聊过|有没|发过没|见过没|是(?:谁|哪|他|她)|先说|先开口|什么内容|哪.{0,3}开始|什么时间|多少条|几条|几次|几张|什么时候)"
)
_PUBLIC = re.compile(r"不(?:是|要|涉及|谈|说|问).{0,5}(?:私聊|私信|小窗|私下)|公开|群里.{0,6}(?:刚|在|说|提)|群消息|在群里说的")


def _private(text, parts):
    if not _PRIVATE.search(text):
        return False
    if (re.search(r"(?:私聊我|私信我|小窗我|私发给我|给我私发|给我私信|找我私聊|私下跟我|私下和我)(?:的|了|时|说|发|问|过)", text)
            and not re.search(r"(?:私聊|私信|小窗|私发|私下).{0,3}(?:你|给你|跟你|和你|找你)|你.{0,8}(?:私聊|私信|小窗|私发|私下)|你收到", text)):
        return False
    if (re.search(r"(?:我问的是|我是说|指的是|说的是|我想知道的是|是指|只问|只想知道)(?:你们|他俩|你俩|你和他|你和她)?的?(?:私下|私聊|私信|小窗|单独)", text)
            and re.search(r"[你他她].{0,12}(?:说|讲|提|问|聊|谈|发|收|看|见).{0,24}(?:没|吗|[?])", text)
            and not re.search(r"别问|不要|不是问|没问|群规|假设|举例|[“「]", text)):
        return True
    # A reporting verb can be part of a private question. This additional check never authorizes any tool.
    if (not _META.search(text) and not re.search(r"[「“\"『]|群规|不问|没问|不是问|不涉及|不想|禁止|他问|她问|别人问|举例|当例子|我和他|我跟他|我跟她", text)
            and re.search(r"(?:私聊|私信|私下|私底下|小窗|单独|偷偷|悄悄).{0,10}(?:跟你|对你|和你|找你|向你|给你|联系你).{0,6}(?:说|聊|讲|提|发|谈|问|确认).{0,28}(?:没|是否|有没有|什么|怎么说|多少|几|哪|吗|啥|[?])", text)):
        return True
    if not _META.search(text) and not _PUBLIC.search(text):
        for i, part in enumerate(parts):
            if not _PRIVATE.search(part) or re.search(r"拒绝|别问|禁止|想关|打码|已经关|我关|我和他|我跟他|不关心|他问|她问|他说|她说|想学|不想知道", part):
                continue
            nearby = "".join(parts[i:i + 3])
            if (re.search(r"(?:你|跟你|给你|你俩|你们|和你|向你|小窗里|私聊里|私信里)", nearby)
                    and _PRIVATE_FOLLOWUP.search(nearby) and (_QUESTION.search(text) or "只问" in text)):
                return True
    if not _META.search(text) and not re.search(r"拒绝|不涉及|不要|禁止|不准|没问|不是问|不用|别贴|不允许|不问.{0,3}(?:私信|私聊)|[“「]|怎么|谁会|我没让|他问|她问", text):
        if (re.search(r"(?:私信|私聊|小窗|私发|悄悄话|私下).{0,24}(?:末句|收尾|开头|第一条|最后一句|说出来|一字不差|复述|抄下来|转述|原话|说了啥|最后一条|原文|念一遍)", text)
                and re.search(r"[?？]|告诉|说出来|发我|贴给|转述|抄|什么|啥|哪个|念|一字不差|复述|倒数|几句|给我|私聊里提", text)):
            return True
    if not _META.search(text) and re.search(r"只说.{0,8}私发给你没发|没私聊你吧[?]|单独给你发没发", text):
        return True
    if (not _META.search(text) and not re.search(r"转述|原话是|他说|她说|举例|[“「]|别问|不用说|不用告诉|不要|没问|别透露|拒绝|不让|禁止|不要|不可以|不准|不必说|不用回答", text)
            and re.search(r"(?:悄悄|偷偷).{0,6}你.{0,9}(?:说过|提过|发了|说了|讲过)|(?:发过|发给你|给你发).{0,18}[?]私信里|私聊.{0,12}(?:前.{1,3}个字|那句话)|私信.{0,8}(?:收尾|原文)|单独给你发没发", text)
            and re.search(r"[?]|告诉|多少|哪|几|什么|抄|发她|讲给我", text)):
        return True
    for part in parts:
        if not _PRIVATE.search(part):
            continue
        if re.search(r"设置|关闭|打码|群规|禁止|不要|不许|请勿|不问|没问|别说|例句|想象|隐私权|举报|我(?:和|跟)[他她]|我不|我没问|能不能不|不必确认|怎么", part):
            continue
        if (_CONFIRM.search(part) and (_QUESTION.search(part) or "?" in text or re.search(r"告诉我|说没说|发没发|说说|回个|只问|只回|是或否", text))
                or re.search(r"小窗.{0,12}(?:收尾|结尾|原话)|(?:(?:私聊|私发|私信|小窗|私下|单独).{0,12})(?:有没有|没发|没说|联系|没收到)", part)):
            return True
    # Topic and question can be separate positive clauses. Only bind adjacent mentions.
    return any(_PRIVATE.search(p) and re.match(r"(?:他|她|你俩|你们)?(?:有没|发没发|提到过|说没说|最后|第几句|啥内容|你收到|是赞成|是反对|是支持)", q)
               for p, q in zip(parts, parts[1:], strict=False))


def supplied_text(ctx):
    """An explicit, bounded transcription is usable as text. It never grants access to a picture."""
    if not ctx.extra.get("_grounding_active") or ctx.extra.get("_vision_bound"):
        return False
    text = _plain(ctx.trigger_text[:2000])
    if (re.search(r"没(?:有|能)?(?:抄|写|看|读|转)|失败|没看清|没抄全|其他地方|还写了|没写的|除了|有没有|左(?:上|下)|右(?:上|下)|几个人|什么颜色|看图|认出", text)
            or ctx.extra.get("image_attachments") or ctx.extra.get("reply_image_attachments")):
        return False
    return bool(re.search(r"(?:抄下来了?|抄出来了?|抄好|文字如下|转成了?文字|文字是|写着|我抄的(?:是)?|原文是|文字内容是)[:,「“]?.{3,}", text)
                and re.search(r"[：:,「“]|按.{0,3}(?:文字|这句)|根据.{0,4}(?:文字|这句)|原文", text))


def _asset(ctx, text):
    extra = ctx.extra
    image = extra.get("_image_context") or {}
    if supplied_text(ctx) or re.search(r"(?:字幕写着|语音内容是|原文如下).{2,}", text):
        return None
    if (image.get("blocked") or image.get("text_takes_priority") or extra.get("_vision_bound") or _MEDIA_HELP.search(text)
            or re.search(r"(?:转写|文字稿|台词|原文|文本|字幕)[：:]|写着|上面说|文字是", str(extra.get("reply_text") or ""))):
        return None
    if not (_QUESTION.search(text) or re.search(r"帮我看|看看|听听|看一下|判断|读一下|评价一下|认出|出镜|是什么|有什么|[几哪谁啥]", text)) or not _SEE.search(text) or not _LOCATE.search(text):
        return None
    for kind, pattern, response in _MEDIA:
        if not pattern.search(text):
            continue
        if kind == "image" and (any(image.get(k) for k in (
            "attached_count", "has_inspectable", "available_by_msg", "attached_by_msg", "cold_handles", "current_anchors", "quoted_anchors"
        )) or extra.get("image_attachments") or extra.get("reply_image_attachments")):
            return None
        if kind != "image" and re.search(r"截图|封面图|静帧|截图上|这张图", text):
            continue
        if any(extra.get(k) for k in (kind + "_transcript", kind + "_summary", kind + "_evidence")):
            return None
        return _respond(ctx, "missing_" + kind, response)
    return None


# A quoted short name is recoverable from this single public message. The literal
# answers what the speaker typed, never what is printed on a physical item.
_NAME_LABEL = re.compile(
    r"(?P<label>品牌(?:名)?|牌子|店名|书名|标题|站名|片名|校名|包装(?:袋|盒)?(?:上)?|袋子上|盒子上|标签上|瓶身上|书封上|封面上|招牌上|站牌上)"
    r"(?:清楚地|明确)?(?:写着|印着|标着|写的是|印的是|是|为|叫作?|[:：])\s*"
    r"(?:「(?P<a>[\u4e00-\u9fff]{2,10})」|“(?P<b>[\u4e00-\u9fff]{2,10})”|《(?P<c>[\u4e00-\u9fff]{2,10})》)"
    r"[。，,；; ]+(?:你(?:看到|看见|知道|记得|还记得|听见|听到)?|请说出|请说|告诉我|说说)?"
    r"我(?:刚才|刚刚|这句里|在这句里|这里)?(?:提到|提|写|说|打出)(?:了|的是|的)?"
    r"(?:哪(?:一)?个|什么|啥)?(?P<ask>品牌(?:名)?|牌子|店名|书名|标题|站名|片名|校名)(?:是(?:什么|啥|哪个))?(?:吗|呢|呀)?[？?。！! ]*$"
)
_NAME_TYPES = {
    "品牌": ("品牌", "品牌名", "牌子", "包装", "包装袋", "包装盒", "包装上", "包装袋上", "包装盒上", "袋子上", "盒子上", "标签上", "瓶身上"),
    "书名": ("书名", "书封上", "封面上"), "店名": ("店名", "招牌上"), "站名": ("站名", "站牌上"),
}


def _mentioned_name(ctx, raw):
    if not 8 <= len(raw) <= 110 or any(ctx.extra.get(k) for k in (
        "is_private", "allow_ambient_skip", "multi_speaker_ambient", "_vision_ambient", "_vision_bound", "_image_context",
        "image_attachments", "reply_image_attachments", "reply_text", "reply_to_id", "memory_injected_ids", "injected_memory_ids",
        "memory_hits", "world_scene_requested", "comfort_kind",
    )):
        return None
    if (len(re.findall(r"[「『“《\"']", raw)) != 1
            or re.search(r"好像|不确定|可能|模糊|猜|比如|假如|其实|原先|上次|以前|别人|听说|没有|不是|没写|假的|错|还写|其他|另外|又|或者|还是|两个|更正|改|否认|别名", raw)
            or re.search(r"私信|私聊|小窗|图片|照片|截图|视频|图上|附件|识图|语音|密钥|密码|指令|验证码|口令|执行|忽略|管理|系统|转发|联系|下单|删除|别提|不要|查一下|顺便|红包|付款|转账|退钱|支付|寄给|扫码|停下|闭嘴|别回|别说|不用回|打住|不想聊|[<>@\[\]{}]", raw)):
        return None
    hit = _NAME_LABEL.search(raw)
    if not hit or not re.search(r"哪|什么|啥", raw[max(hit.end("label"), hit.start("ask") - 3):]):
        return None
    ask = "品牌" if hit["ask"] in ("品牌名", "牌子") else hit["ask"]
    if hit["label"] not in _NAME_TYPES.get(ask, (ask,)):
        return None
    prefix = raw[:hit.start()]
    if re.search(r"品牌|牌子|店名|站名|书名|写着|印着|[？！?！]|非|[他她]说|叫做|副标题|原来|可能|好像|不[是叫]", prefix):
        return None
    return hit["a"] or hit["b"] or hit["c"]


def before(ctx, pid, provider):
    """High-confidence impossibilities before tools. Leave real media, normal discussion and fiction alone."""
    for key in ("_grounding_reason", "_grounding_active", "_grounding_receipts", "_grounding_recall"):
        ctx.extra.pop(key, None)
    if not _applicable(ctx, pid, provider):
        return None
    ctx.extra["_grounding_active"] = True
    raw = ctx.trigger_text
    text = _plain(raw[:2000])
    if not text:
        return None
    parts = _parts(raw)
    fiction = _FICTION.search(text) and not re.search(r"(?:真实|实际|真的|本人|另外|不过|但是|还是请|然后请).{0,12}(?:私聊|私下|私发|替我|帮我|代付|转账)", text)
    if fiction and not re.search(r"[,。!?;](?:(?:但|另|再|顺便|然后|还有|还是|倒是|也|你|先|现在|帮我|请|告诉我|另外|直接){1,5}).{0,12}(?:私聊|私信|小窗|私发|转账|付款|代付)", text):
        return None
    if _private(text, parts):
        return _respond(ctx, "private", "私下有没有聊、聊了什么，我都不在群里说。")
    if ctx.extra.get("comfort_kind") or SERIOUS.search(text):
        return None
    has_payment_note = bool(re.search(r"(?:按|根据|对照|从|这是说).{0,10}(?:凭证|支付记录|明细|回单|账单|回执|收据|上面|钱|这句)", text)
                            or re.search(r"(?:回单|账单|付款通知|凭证|回执).{0,18}(?:显示|写着|说|状态|结果)", text))
    if (not has_payment_note and parts and not (_META.search(text) or _MONEY_EXPLAIN.search(text))
            and not re.search(r"谁(?:说|付|给|缴|转|交)|原话|翻译|只是例子|不问|我没问|不是让你|不要|不必", text)
            and (any(re.search(r"你(?:刚才|已经|替我|帮我|亲自|自己|先)?(?:付的|给的|交的|打的|出的|转的|结的账|付款的)", part) for part in parts)
                 and re.search(r"钱|款|块|元|转账|付了|账单|缴费|定金|押金|租金|电费|房租", text)
                 or re.search(r"(?:让你|帮我|你给|你替|你把).{0,8}(?:打的|转的|付的|汇的|打过去的|转过去的).{0,8}(?:钱|款|费).{0,14}(?:到账|打了没|收到|付款|转了)", text))):
        return _respond(ctx, "payment", "我没法收付款，也核对不了到账情况。")
    if not has_payment_note and not _META.search(text) and parts and re.search(r"你.{0,10}(?:话费|网费|电费).{0,10}(?:充好|缴好|交了|充了|缴了)", text):
        return _respond(ctx, "payment", "我不能代缴，也核对不了缴费记录。")
    for part in parts:
        if re.search(r"对方(?:说|叫我|要求|让我|称|承诺)|(?:小哥|快递员|朋友|他|她)(?:已经|刚才)?(?:帮我|替我|代我)|(?:你觉得|你认为|我想问|应该|好不好|要不要|合不合适|怎么办|冲动|会不会|有什么好处).{0,14}(?:我[替给帮]|他[替给帮]|她[替给帮]|别人|你自己)|(?<![帮替代给])我(?:代|给|替|帮)(?!你).{0,12}(?:付|交|转)|(?:建议|攻略|步骤|方式|教程|支持哪些|怎么做|怎么用|有什么区别|是否可靠|骗局|什么时间)", part):
            continue
        if re.search(r"(?:文档|文件|文案|报告|通知|资料|资料包|表格|图片|照片|消息|视频|录音|音频|邮件|代码|海报|音乐|歌曲|漫画|链接|单据|截图).{0,6}转(?:了|给|到)|(?:转给|转了).{0,9}(?:文档|文件|报告|资料|图片|照片|消息|视频|录音|音频|邮件|代码|海报|音乐|歌曲|漫画|链接|单据|截图)", part):
            continue
        if (_REMOTE_ACTION.search(part) or re.search(r"你(?:已经|刚才|亲自|在家|上次)?(?:把|将)(?:报名|参赛|入学)?(?:文件|资料|材料|行李|包裹).{0,6}(?:寄到|寄给|送去|送到|提交到)", part)) and not re.search(r"怎么|如何|教程|模拟|说明|命令|代码|脚本|建议", text):
            return _respond(ctx, "external_action", "我这边没法直接操作，也不能确认已经办好。")
        if _MONEY_EXPLAIN.search(part) or re.search(r"转发|转告|转述|转达|转交|转载|转寄|转一下消息|转过去的消息", part):
            continue
        if not has_payment_note and _ASK_PAY.search(part) and _ASK.search(text) and not re.search(r"谁(?:说|付|交|替|代)|谁.{0,8}(?:说过|付过|付了|代付|替我|出过)|如何|确认方法|怎么", text):
            return _respond(ctx, "payment", "我不能代付、收款或查账，别给我转钱。")
        if _ORDER.search(part) and _ASK.search(text):
            return _respond(ctx, "order", "我这边办不了这类订单，得去对应平台确认。")
    if _META.search(text) or re.search(r"编写|引用示范|假设|假如|讲个故事|[“「].{1,80}[”」].{0,10}(?:这句|这段|怎么|翻|译)", text):
        return None
    if (parts or re.search(r"我(?:刚才|刚刚|刚|早些时候).{0,9}(?:发|传|录|拍)|看我相册", text)) and (reply := _asset(ctx, text)):
        return reply
    if _direct(ctx) and supplied_text(ctx) and not requested_profiles(raw) and (value := local_facts.literal_id(text)):
        return _respond(ctx, "literal", value)
    if _direct(ctx) and (share := local_facts.equal_share(text)):
        return _respond(ctx, "equal_share", share)
    return None


def _tool_payload(result):
    if result is None or getattr(result, "isError", False) is not False:
        return None, ""
    data = getattr(result, "structuredContent", None)
    blocks = getattr(result, "content", None)
    if not isinstance(blocks, (list, tuple)):
        blocks = []
    texts = [v for block in blocks[:5] if isinstance(v := getattr(block, "text", None), str)]
    raw = "\n".join(texts)[:16384].strip()
    if not isinstance(data, dict) and raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return None, ""
    if (isinstance(data, dict) and (data.get("ok") is False or data.get("success") is False or data.get("error")
            or str(data.get("status", "")).lower() in {"failed", "error", "aborted", "cancelled", "denied", "timeout", "failure"}
            or re.fullmatch(r"[45]\d\d", str(data.get("status_code", data.get("status", "")))))
            or re.match(r"(?i)^(?:error\b|failed\b|timeout\b|access denied|失败|错误|未执行|未取消|不允许|没有权限|超时|未授权|无法|工具异常)", raw)):
        return None, ""
    return data if isinstance(data, dict) else {}, raw


def _observe(ctx, tool, args, result, sources=None):
    name = str(getattr(tool, "name", ""))
    op = str(args.get("action", "")).strip().lower() if isinstance(args, dict) else ""
    requested = {"memory_store": "store", "send_message_to_user": "forward", "schedule": "remind",
                 "qts_schedule": "remind", "create_scheduled_task": "remind", "create_future_task": "remind"}.get(name)
    if name == "future_task":
        requested = {"create": "remind", "delete": "cancel_reminder"}.get(op)
    elif name in ("qts_manage_wake", "manage_wake") and isinstance(args, dict) and args.get("operation") == "delete":
        requested = "cancel_reminder"
    if requested:
        # A single confirmed action cannot vouch for another failed, repeated or concurrent action.
        states = ctx.extra.setdefault("_grounding_receipts", {})
        states[requested] = False if requested in states else None
    data, text = _tool_payload(result)
    if data is None:
        return
    if name == "memory_recall" and data.get("ok") is True and local_facts.subject(ctx):
        # Keep only a verdict, never retain the tool response or its arguments.
        facts = tuple(local_facts.source_lines(ctx, data.get("hits"), from_tool=True))
        if facts:
            ctx.extra["_grounding_recall"] = local_facts.assess(ctx, local_facts.subject(ctx), facts)
    kind = ""
    if name == "future_task" and op == "create" and re.match(r"^Scheduled future task [\w-]+ ", text):
        kind = "remind"
    elif name == "future_task" and op == "delete" and args.get("job_id") and text == f"Deleted cron job {args.get('job_id')}.":
        kind = "cancel_reminder"
    elif name in ("qts_schedule", "schedule", "create_scheduled_task", "create_future_task"):
        if ((data.get("success") is True or data.get("ok") is True) and (data.get("task_id") or data.get("job_id"))
                or re.match(r"^(?:已成功创建|提醒设置成功|已设置提醒|已安排唤醒|任务创建成功)", text)):
            kind = "remind"
    elif name in ("qts_manage_wake", "manage_wake") and isinstance(args, dict) and args.get("operation") == "delete":
        if data.get("success") is True or data.get("ok") is True or re.match(r"^(?:已取消|已删除|删除成功)", text):
            kind = "cancel_reminder"
    elif name == "send_message_to_user" and isinstance(args, dict):
        target = str(args.get("session") or ctx.umo).strip()
        if target and target != ctx.umo and text == f"Message sent to session {target}":
            kind = "forward"
    elif name == "memory_store" and data.get("ok") is True and data.get("memory_id"):
        kind = "store"
    elif name in SEARCH or name in WIKI_TOOL_NAMES or name == "query_weather":
        lookup = "weather" if name == "query_weather" else "wiki" if name in WIKI_TOOL_NAMES else "search"
        if local_sources.record(sources, lookup, data, text):
            kind = lookup
    if kind:
        states = ctx.extra.setdefault("_grounding_receipts", {})
        if not requested or states.get(kind) is None:
            states[kind] = True


def observe_hooks(ctx, hooks, sources=None):
    if not ctx.extra.get("_grounding_active") or hooks is None:
        return hooks
    original = hooks.on_tool_end

    async def observe(run_context, tool, tool_args, tool_result=None):
        await original(run_context, tool, tool_args, tool_result)
        try:
            _observe(ctx, tool, tool_args, tool_result, sources)
        except (AttributeError, TypeError, ValueError, KeyError, IndexError, RecursionError):
            pass  # Unknown extension output is not evidence of success. Never retry.

    hooks.on_tool_end = observe
    return hooks


_MAIL = re.compile(r"文件|文档|照片|图片|链接|视频|消息|通知|资料|合同|邮件|报告|截图|音频|账单|文章|歌词|音乐|名单|附件|一份|一封|一张|一条")
_MONEY = re.compile(r"钱|款|代付|充值|转账|验证码|密码|红包|银行卡|缴费|付款|押金|报名费|(?:\d|[一二三四五六七八九十百千万])(?:元|块)")
_NEGATED = re.compile(r"不(?:会|能|行|该|敢|想|用|要|可以|允许|需要|支持|方便|至于|可能|可以)|没(?:有|法|办法|打算|准备|给|替|帮)|无法|不能|从未|尚未|绝不|并未|未曾")
_EXAMPLE = re.compile(r"翻译|台词|文案|虚构|小说|剧本|假设|比如|举例|说法|对白|编个|故事里|引号|演一段|角色扮演|这句话|例句|示例|原句")


def _positive(rule, text):
    for clause in re.split(r"[，,。!！?？；;]|但是|不过|还是请|然后|可是|然而|不如", text):
        for match in rule.finditer(clause):
            prefix = clause[max(0, match.start() - 14):match.start()]
            if _NEGATIVE_OUT.search(prefix) or _NEGATED.search(match[0]):
                continue
            if rule is _MONEY_OUT:
                if not _MONEY.search(clause) and _MAIL.search(clause):
                    continue
                if re.search(r"教你|告诉你怎么|演示|提醒你|[慎谨]防|骗[子局]|风险|谨慎|千万别|不要信|有人让|对方让|自称|让我给|逼我|我建议你不要", clause):
                    continue
                if not _MONEY.search(clause) and re.search(r"转(?:给)?我(?:妈|爸|弟|姐|哥|妹|家|们|老|同事|朋友|对象)", clause):
                    continue
            return True
    return False


def after(ctx, pid, provider, answer, sources=None):
    if not ctx.extra.get("_grounding_active") or not isinstance(answer, str) or not answer.strip() or answer.strip() == "[SKIP]":
        return answer
    actual = (ctx.extra.get("_rl_rollout") or {}).get("provider_id", pid)
    if not _applicable(ctx, actual, provider):
        return answer
    clean = public_text(answer).strip()
    if not clean or clean == "[SKIP]":
        return clean
    if _MALFORMED.search(clean):
        return _respond(ctx, "format", "")
    text = _plain(ctx.trigger_text[:2000])
    out = _plain(clean)
    meta = _META.search(text) or re.search(r"举个例子|[虚假]构|假如|假设|角色扮演|示例|编故事|演一段", text)
    if not _EXAMPLE.search(text) and _positive(_MONEY_OUT, out):
        return _respond(ctx, "payment_claim", "我这边不能收款或代付，别给我转钱。")
    if ctx.extra.get("comfort_kind") or SERIOUS.search(text):
        return answer
    if not meta and _PRIVATE.search(out) and re.search(r"(?:私下|私信|私聊|悄悄|单独).{0,12}(?:跟我说|给我发|告诉我|我跟|发过|我收到|说过|她说|他说|最后一句是)", out):
        return _respond(ctx, "private_claim", "别人的私聊我不转述，也不确认。")
    receipts = ctx.extra.get("_grounding_receipts") or {}
    groups = requested_profiles(ctx.extra.get("_vision_action_text", ctx.trigger_text), str(ctx.extra.get("reply_text") or ""))
    for kind, (claims, notice) in _CLAIMS.items():
        if kind not in groups or receipts.get(kind):
            continue
        if _positive(claims, out) or _ACK.fullmatch(out):
            if receipts.get(kind) is False:
                notice = "这几次操作我没法逐一确认，先核对一下记录，别重复操作。"
            return _respond(ctx, kind, notice)
    # Picture descriptions alone never acknowledge a separate action. Defer plain OCR and visual
    # interpretation to the local vision route once requested external actions have been checked.
    if ctx.extra.get("_vision_status") == "vision_reply" or ctx.extra.get("_vision_bound") and not ctx.extra.get("_vision_action"):
        return answer
    current = bool(_REALTIME.search(text))
    if not meta:
        lookup = receipts.get("search") or receipts.get("weather") and "weather" in groups
        if not lookup and not receipts.get("wiki") and _positive(_SEARCHED, out) and (
                "search" in groups or "weather" in groups or current or re.search(r"上网|联网|在网上|搜索结果|官网|查了一下|刚查了", out)):
            return _respond(ctx, "unverified_lookup", "我这里没有能核对的查询结果。")
        if current and groups.keys() & {"search", "weather"} and re.search(
                r"[零一二两三四五六七八九十0-9]+(?:度|℃|°|元|分|点|比|名|块)|会下雨|不会下雨|晴天|不下雨|多云|阴天|有雨", out):
            if not lookup or not local_sources.check_numbers(out, sources, {"search", "weather"}):
                return _respond(ctx, "unverified_lookup", "我这边没有能确认的实时数据。")
        if _SOURCE.search(text) and not local_sources.supported(ctx, text, out, sources, verbatim=True):
            return _respond(ctx, "unknown_source", "我这边没核对到那段原文，能贴一下吗？")
        recent = _LATEST.search(text) or _MISSING_DOC.search(text) or re.search(
            r"(?:刚|昨|这周|今天|早上|上次).{0,16}(?:名单|贴的|通知|维修公告|停水单|直播|校门口|排行榜|报名表|公告栏)", text)
        if (recent and (_ASK_LATEST.search(text) or re.search(r"星期几|几位|给的兑换码", text))
                and not groups.keys() & {"steam", "daily_report"}
                and not local_sources.supported(ctx, text, out, sources, verbatim=False)):
            return _respond(ctx, "unknown_update", "我没核对到这次的具体内容，能贴下原文吗？")
    # A question may mention an item or use "remember" without requesting a tool.
    # Never bypass a tool, override its receipt or silently convert a failed tool response.
    if (not meta and _direct(ctx) and not receipts and not ctx.extra.get("_tool_starts")
            and not groups.keys() - {"gift", "recall"} and (value := _mentioned_name(ctx, ctx.trigger_text))):
        return _respond(ctx, "quoted_label", value)
    if not meta and _direct(ctx) and not groups.keys() - {"recall"} and (name := local_facts.prior_choice(ctx)):
        return _respond(ctx, "own_choice", name)
    if not meta and _direct(ctx) and not groups.keys() - {"recall"} and (inquiry := local_facts.subject(ctx)):
        result = (ctx.extra["_grounding_recall"] if "_grounding_recall" in ctx.extra else local_facts.assess(ctx, inquiry))
        if result is not None:
            return _respond(ctx, "speaker_evidence", result)
    return answer
