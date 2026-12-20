"""B站 / 小红书语音命令解析（纯函数，无 I/O）。

口令刻意采用「带 App 名」的说法（「哔哩哔哩搜索 XXX」「B站暂停」「打开小红书收藏」等），
避开 AliGenie 原生技能域——同一句话会被原厂栈与 bridge 旁路同时听到，
只有「精灵不懂、bridge 才懂」的说法才不会双执行（facts §2.7）。

两类解析：
  - parse_search_command()  : 文本 → (app_key, keyword)，搜索类
  - parse_control_command() : 文本 → (app_key, action)，启动/关闭/播控/收藏/关注

各 App 的部署参数（端点、组件、坐标）在 deploy/config.py 的 APP_CONFIG 里。
"""

from core.commands.matching import normalize_command_text

# 别名 -> 规范 app_key。别名一律小写（normalize_command_text 会 lower）。
APP_TABLE: dict[str, str] = {
    # 「哔哩哔哩」才是推荐口令——实测 ASR 对「B站」识别率低（听成「BB站」「第一站」），
    # 下面几个 Latin/谐音别名只作兜底容错，不写进推荐口令表。
    "哔哩哔哩": "b站",
    "bilibili": "b站",
    "b站": "b站",
    "bb站": "b站",       # ASR 把「B站」听成「BB站」的兜底
    "第一站": "b站",     # ASR 把「B站」听成「第一站」的兜底（仅在带控制词时命中）
    "小红书": "小红书",
    "xhs": "小红书",
    "红书": "小红书",
}

# 搜索触发词：搜 / 搜索 / 找 三者同等支持（用户裁决 2026-12-17）；「播放/看」作自然说法。
# 注：带「天气」等原厂技能词的句子仍可能被原厂抢答，那是原厂 NLU 行为，本模块不为此删词。
_VERBS = ("搜索", "搜", "找", "播放", "看")
MAX_KEYWORD_LEN = 40


def _strip_verbs(text: str) -> str:
    """从左侧剥掉一个动词（最长优先），只剥一个。"""
    for verb in _VERBS:
        if text.startswith(verb):
            return text[len(verb):]
    return text


def _find_app(normalized: str) -> tuple[str, int, int] | None:
    """在归一化文本里找 app 别名：返回 (alias, start, end)；最长优先。"""
    for alias in sorted(APP_TABLE, key=len, reverse=True):
        idx = normalized.find(alias)
        if idx >= 0:
            return alias, idx, idx + len(alias)
    return None


def parse_search_command(text: str) -> tuple[str, str] | None:
    """解析前缀式搜索口令。

    支持三种形态与三个动词：
      搜/搜索/找 + B站<关键词>  或  B站 + 搜/搜索/找 + <关键词>
    （小红书同理，含 bilibili / 哔哩哔哩 / xhs / 红书 / BB站 / 第一站 别名）。

    返回 (app_key, keyword)；非本命令、关键词为空/超长/内嵌其他 app 名时返回 None。
    """
    normalized = normalize_command_text(text)
    if not normalized:
        return None
    hit = _find_app(normalized)
    if hit is None:
        return None
    alias, idx, end = hit
    before = normalized[:idx]
    after = normalized[end:]

    # 前缀式：before 只能由一个动词组成（或空）；关键词取 after。
    # 后置式：before 为空；关键词取 after 剥掉一个动词。
    if before:
        if _strip_verbs(before):  # 剥完还有残留 => 不是纯动词前缀
            return None
        keyword = after
    else:
        stripped = _strip_verbs(after)
        if stripped == after:  # 没有动词 => 不是本命令（如裸「B站天气」）
            return None
        keyword = stripped

    keyword = keyword.strip()
    if not keyword or len(keyword) > MAX_KEYWORD_LEN:
        return None
    # 关键词里再出现 app 名 => 视为歧义句，拒绝（宁可少截不可错吞）。
    for other in APP_TABLE:
        if other in keyword:
            return None
    if _strip_verbs(keyword) != keyword:  # 关键词自身以动词开头，拒绝
        return None

    return APP_TABLE[alias], keyword


# 控制类动作：token 按「长词优先」顺序匹配；_FILLER 是可有可无的礼貌/引导词。
_ACTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("favorites", ("收藏夹", "我的收藏", "收藏")),
    ("following", ("关注列表", "我的关注", "关注")),
    ("play_pause", ("暂停播放", "继续播放", "暂停", "继续", "播放")),
    ("next", ("下一集", "下一个视频", "下一个", "下一条")),
    ("prev", ("上一集", "上一个视频", "上一个", "上一条")),
    ("launch", ("打开", "启动")),
    ("close", ("关闭", "退出")),
    ("back", ("返回", "后退")),
)
# 「的」「了」是 ASR 在「小红书启动」这类句子里常插入的语气词（实测听成「小红书的启动」）
_FILLER = ("请帮我", "帮我", "一下", "请", "给我", "打开", "启动", "的", "了")


def parse_control_command(text: str) -> tuple[str, str] | None:
    """解析带 App 名的控制口令 → (app_key, action)。

    支持：打开/关闭 App；B站暂停/继续/下一个/上一个；打开 B站收藏/关注
    （小红书同理）。「打开/启动」允许作为其它动作的引导词（如「打开B站收藏」）。
    搜某词这类命令返回 None（由 parse_search_command 处理）。
    """
    normalized = normalize_command_text(text)
    if not normalized:
        return None
    hit = _find_app(normalized)
    if hit is None:
        return None
    alias, idx, end = hit
    tokens = normalized[:idx] + normalized[end:]
    if not tokens:
        return None

    for action, words in _ACTIONS:
        for word in words:
            if word not in tokens:
                continue
            rest = tokens.replace(word, "", 1)
            for filler in _FILLER:
                rest = rest.replace(filler, "")
            if not rest.strip():
                return APP_TABLE[alias], action
    return None


def parse_back_command(text: str) -> bool:
    """解析不带 App 名的「返回」——发给当前前台（keyevent 4）。

    带 App 名的写法（「哔哩哔哩返回」）走 parse_control_command，这里返回 False。
    """
    normalized = normalize_command_text(text)
    if not normalized:
        return False
    # 含 app 名 => 交给 parse_control_command 处理，避免无差别给前台发返回。
    if _find_app(normalized) is not None:
        return False
    for word in ("返回", "后退"):
        rest = normalized.replace(word, "", 1)
        for filler in _FILLER:
            rest = rest.replace(filler, "")
        if not rest.strip():
            return True
    return False

