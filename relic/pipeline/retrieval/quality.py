"""Local quality multipliers, response-act buckets, fragment filters, and offline local sampler."""

from __future__ import annotations

import math
import random
import re
from typing import Any, Sequence

CANDIDATE_LIMIT = 200
RRF_K = 60

FILLER_RE = re.compile(
    r"^(?:嗯+|哦+|噢+|啊+|呃+|好吧|好的|行吧|可以|确实|对啊|是的|对对对|收到|明白|ok|kk|1|？+|\?+|。+|\.+|…+)$",
    re.I,
)
DEICTIC_START_RE = re.compile(
    r"^(?:这个|那个|这玩意|那玩意|上面|楼上|如图|看图|点进去|我刚发|刚才那个|他说的|你发的|这张|那张|第[一二三四五六七八九十0-9]+个)"
)
MEDIA_REF_RE = re.compile(r"(?:如图|看图|图挂了|图裂了|点开看|上面那张|视频里|转发的)")
OPEN_CLAUSE_END_RE = re.compile(
    r"(?:[,，:：、]|(?:话说|其实|比如|因为|所以|但是|不过|就是|而且|然后|顺便|感觉|我觉得|我记得|好像|主要是|相当于|也就是说|问题是|关键是))$"
)
DANGLING_START_RE = re.compile(
    r"^(?:而且|但是|不过|所以|然后|另外|顺便|还有就是|问题是|关键是|总之|也就是说)"
)
EXPRESSIVE_RE = re.compile(
    r"(?:笑死|离谱|逆天|汗流浃背|绷不住|绷|急了|乐|典|赢|麻了|寄|摆了|菜|小白|我服了|别急|喵|草|卧槽|抽象|难绷|真的假的|怎么可能|难道|不是吧|不会吧|何意味|真假|牛逼|nb|太强|羡慕|酸|破防|狗托|富哥|智商税|没必要|不亏|血亏|稳了|完蛋)",
    re.I,
)

ACT_PATTERNS: dict[str, re.Pattern[str]] = {
    "self_mock": re.compile(r"(?:我菜|小白|汗流浃背|我寄了|摆了|太菜|菜死了|我不会|写不出来|丢人|小丑|废物|菜狗|傻了|笨|智商|寄了|不行了|救命)"),
    "roast": re.compile(r"(?:离谱|逆天|抽象|绷不住|难绷|急了|典|笑死|什么鬼|有病|你是懂|人才|牛逼|nb|真刑|逆大天|草|乐|就这|哈哈|神人|搞笑)"),
    "envy": re.compile(r"(?:羡慕|酸|破防|狗托|欧皇|运气|富哥|佬|带带|v我|吸欧气|凭什么|嫉妒|太强|牛逼|nb|好强|赢麻|吃柠檬|慕了)", re.I),
    "praise": re.compile(r"(?:牛逼|nb|太强|厉害|好耶|恭喜|稳|大师|大佬|强啊|绝了|神|漂亮|好看|可以的|挺好)", re.I),
    "shock": re.compile(r"(?:卧槽|wc|我草|真的假的|不是吧|不会吧|离谱|逆天|啥玩意|什么鬼|震惊|好家伙|大瓜|这么猛|太夸张|真假|啊\?|啊？)", re.I),
    "agree": re.compile(r"(?:确实|太对了|很有道理|同意|一模一样|没毛病|太真实|说得对|我也觉得|同感|(?<!不)是的|真不戳|有道理)"),
    "deny": re.compile(r"(?:不是|才不是|别瞎说|怎么可能|哪有|胡说|假的|不可能|不存在|没有啊|扯淡|骗人|才没|别造谣|谁说的|纯属)"),
    "comfort": re.compile(r"(?:没事|小事|别急|慢慢来|还好|问题不大|早点睡|歇会|稳住|会好的|不亏|加油|摸摸|别emo|放宽心|正常|习惯就好)"),
    "question": re.compile(r"(?:[？?]|怎么了|怎么|为啥|为什么|啥情况|真的假的|不是吧|不会吧|难道|吗$|细说|说吧|展开说说|然后呢)"),
    "clarify": re.compile(r"(?:其实|意思|也就是说|因为|所以|换句话说|简单来说|区别在于|主要还是|不一定|看情况|取决于|性价比|划算|值得|不值)"),
    "resign": re.compile(r"(?:摆了|算了|没办法|寄|麻了|无所谓|随便吧|躺平|毁灭吧|累了|困了|穷|吃土|没钱|早八|熬夜|通宵|润了|不想干)"),
    "playful": re.compile(r"(?:喵|乐|笑死|好家伙|绷不住|典|何意味|懂了|哈哈|草|别急|我猜|其实我是|纯属|反手|直接|整活|玩梗)"),
}

FOREIGN_SPECIFIC_RE = re.compile(
    r"(?:钱包|快递|外卖员|老师说|导员|室友|宿舍楼|身份证|银行卡|手机号|验证码|密码|链接|群文件|群主|管理员|上面那|楼上|刚才那|昨天那|上周|下周|明天考|期末考|论文|作业|简历|面试官|地铁|高铁|航班|车票|光电|物理系|化学系|生物系|学院|专业课|选修课)"
)


def detect_response_acts(text: str | None) -> tuple[str, ...]:
    s = (text or "").strip()
    if not s:
        return ()
    return tuple(act for act, pat in ACT_PATTERNS.items() if pat.search(s))


def is_broken_fragment(rep: str | None, has_burst: bool = False) -> bool:
    s = (rep or "").strip()
    if not s:
        return True
    if MEDIA_REF_RE.search(s):
        return True
    if not has_burst:
        if FILLER_RE.fullmatch(s) or len(s) <= 2:
            return True
        if OPEN_CLAUSE_END_RE.search(s):
            return True
        if DANGLING_START_RE.match(s) and len(s) <= 10:
            return True
    return False


def is_universal_act_candidate(rep: str | None, has_burst: bool) -> bool:
    s = (rep or "").strip()
    if not (3 <= len(s) <= 38):
        return False
    if is_broken_fragment(s, has_burst) or DEICTIC_START_RE.match(s):
        return False
    if not has_burst and FOREIGN_SPECIFIC_RE.search(s):
        return False
    return True


def local_quality_multiplier(item: dict[str, Any], *, target_acts: Sequence[str] = ()) -> float:
    rep = (item.get("reply") or "").strip()
    has_burst = len(item.get("burst") or ()) >= 2
    mult = 1.0
    if not has_burst and not item.get("trigger"):
        if FILLER_RE.fullmatch(rep):
            mult *= 0.12
        elif len(rep) <= 2:
            mult *= 0.28
        if OPEN_CLAUSE_END_RE.search(rep):
            mult *= 0.20
        elif DANGLING_START_RE.match(rep) and len(rep) <= 10:
            mult *= 0.35
        if MEDIA_REF_RE.search(rep):
            mult *= 0.18
        elif DEICTIC_START_RE.match(rep) and len(rep) <= 16:
            mult *= 0.38
    if 5 <= len(rep) <= 36:
        mult *= 1.12
    if EXPRESSIVE_RE.search(rep):
        mult *= 1.24
    if has_burst:
        mult *= 1.18
    if target_acts:
        acts = detect_response_acts(rep)
        if any(a in target_acts for a in acts):
            mult *= 1.32
    return mult


def is_solo_echo(query: str, reply: str) -> bool:
    """Detect solo-corpus candidates that merely echo words from the user's prompt."""
    q_norm = "".join(ch for ch in (query or "").casefold() if ch.isalnum())
    r_norm = "".join(ch for ch in (reply or "").casefold() if ch.isalnum())
    if len(q_norm) < 4 or len(r_norm) < 2:
        return False
    if r_norm in q_norm or q_norm in r_norm:
        return True
    q_chars = set(q_norm)
    r_chars = set(r_norm)
    overlap = len(q_chars & r_chars)
    return (overlap / len(r_chars)) >= 0.65 and overlap >= 2


def sample_local(hits: list[dict[str, Any]], direct: bool) -> dict[str, Any] | None:
    if not hits:
        return None
    threshold = 0.25 if direct else 0.75
    eligible = [h for h in hits if float(h.get("confidence", h.get("score") or 0.0)) >= threshold]
    if not eligible:
        if direct:
            eligible = list(hits[:5])
        else:
            return None
    peak = max(float(h.get("score") or 0.0) for h in eligible)
    if peak <= 0:
        return eligible[0]
    pool = [h for h in eligible if float(h.get("score") or 0.0) >= 0.75 * peak][:5]
    weights = [math.exp((float(h.get("score") or 0.0) / peak - 1.0) / 0.2) for h in pool]
    return random.choices(pool, weights=weights, k=1)[0]
