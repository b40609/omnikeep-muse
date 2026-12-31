"""Access evidence shared by publisher parsing, subscription refill and storage."""

import re
from enum import IntEnum


class Access(IntEnum):
    """Only independent article prose can disambiguate a contextual signal."""

    CLEAR = 0
    CONTEXT = 1
    RESTRICTED = 2


# These are independent signals, not publisher-specific banner texts. An
# offer needs a reading object, an audience needs exclusivity or an explicit
# scope. Work within one sentence or one small group of adjacent CTA blocks.
OFFER = re.compile(
    r"\b(?:become|join|create|open|make|start|upgrade|switch|get|buy|purchase|set up|sign up for) "
    r"(?:(?:to|a|an|our|your|as|the|free|new|paid|premium|full|digital|trial|\d{1,3}[- ](?:day|week|month)s?) ){0,6}"
    r"(?:member|subscriber|membership|subscription|account|plan|trial)\b|"
    r"\bsubscribe for (?:only )?(?:us)?[$€£]\s*\d+(?:\.\d+)?(?:/| (?:a|per) )(?:day|week|month|year)\b|"
    r"單篇購買|付費解鎖|"
    r"\b(?:upgrade|switch) to (?:paid|premium|pro)\b|"
    r"(?:加入|成為|升級|開通|購買|建立|創建|註冊)(?:為|至|成)?(?:免費|付費|正式|高級|專屬|進階)?(?:會員|訂戶|訂閱|方案|帳號|帳戶)"
)
READ_SCOPE = re.compile(
    r"\b(?:(?:continue|keep|finish|start) reading|(?:read|unlock|access|view|see) (?:on|more|the rest)|"
    r"(?:full|entire|remaining|complete|whole) (?:article|post|story|text|report|content|page|analysis)|"
    r"(?:read|unlock|view|access|see) (?:the |this )?(?:post|article|story|content))\b|"
    r"全文|繼續(?:閱讀|查看)|(?:閱讀|解鎖|查看)(?:本篇|本文|更多|剩餘|後續)|"
    r"(?:完整|全部|剩餘|本篇|這篇)(?:文章|內容|報導|專題|段落)"
)
AUDIENCE = r"(?:paid |premium |paying |registered )?(?:subscribers?|members?|supporters?|customers?)"
WORK = r"(?:article|post|story|newsletter|report|content|page|issue)"
EXCLUSIVE = re.compile(
    rf"\b(?:this |the )?{WORK} (?:is )?(?:available |reserved |accessible )?(?:only )?(?:for|to) {AUDIENCE}\b|"
    rf"\bonly {AUDIENCE} (?:can|may|have) (?:read|access|view|see|continue|unlock)\b|"
    rf"(?:^|\b(?:for |is |a )){AUDIENCE}[- ]only(?:$|[.!:,]| {WORK}\b)|"
    r"(?:本篇|本文|這篇|此篇|內容|文章|專題|報導)(?:文章|內容|報導)?(?:為|是|屬於|僅供|僅限|只限|只供)?"
    r"(?:付費|訂閱|會員|訂戶)(?:會員|訂戶)?(?:限定|專屬|閱讀|查看|可見)|"
    r"(?:僅限|只限|僅供)(?:付費|訂閱)?(?:會員|訂戶)(?:$|閱讀|查看)|"
    r"^(?:僅限|只限|僅供)?(?:付費|訂閱|會員|訂戶)(?:會員|訂戶)?(?:限定|專屬|可見|閱讀)"
)
UPGRADE = re.compile(r"(?:please )?upgrade to (?:paid|premium)(?: now)?|升級(?:為|至)?付費會員")
METER = re.compile(
    r"\byou(?: have|['’]ve)? (?:reached|hit|exceeded) (?:your|the) "
    r"(?:(?:daily|weekly|monthly|free) ){0,2}(?:article limit|limit of (?:\d+ )?(?:free )?articles|"
    r"end of (?:the |your )?free preview)\b|"
    rf"\bthis {WORK} is (?:now )?locked\b|"
    r"免費(?:閱讀|瀏覽)(?:額度|次數)(?:已經?)?(?:用完|用盡|耗盡)|"
    r"(?:免費)?試閱(?:到此|至此|已經?)?(?:結束|為止)"
)
QUOTED_TEXT = re.compile(
    r'“[^”]{1,256}”|「[^」]{1,256}」|『[^』]{1,256}』|‘[^’]{1,256}’|"[^"]{1,256}"'
    r"|(?<!\w)'[^']{1,256}'(?!\w)"
)
REPORT_FEATURE = re.compile(
    r"\b(?:the )?(?:full|entire) report (?:history|for (?:up to )?[\d,.]+[km]? (?:monthly |daily )?events)\b"
)


def editorial_objects(sentence: str) -> str:
    """Remove only the quoted example or product object. Keep later prompts visible."""
    def mention(match):
        before = sentence[max(0, match.start() - 96):match.start()].rstrip()
        after = sentence[match.end():match.end() + 96].lstrip()
        if (any(c.isalpha() for c in before) and any(c.isalpha() for c in after)
                or re.search(r"(?:\b(?:says?|saying|reads?|example|displays?)|標示|顯示|寫著|例如)[:：]?$", before)):
            return " "
        return match[0]

    text = QUOTED_TEXT.sub(mention, sentence)
    if re.search(r"\b(?:teams|users|developers|operators) (?:can|may)\b", text):
        text = REPORT_FEATURE.sub("", text)
    if re.search(r"\b(?:become a member|join) to support\b", text):
        text = re.sub(r"\bkeep reading (?:independent )?(?:free|open-access) (?:analysis|reporting|journalism)\b", "", text)
    return text


def membership_gate(text: str) -> bool:
    """Resolve an offer against its own reading object, in either order."""
    if not text:
        return False
    if METER.search(text) or EXCLUSIVE.search(text) or UPGRADE.fullmatch(text.strip(" .!。！")):
        return True
    if not OFFER.search(text) or not READ_SCOPE.search(text):
        return False
    for clause in re.split(r"(?<=[.!?])\s+|[。！？]+", text):
        if not READ_SCOPE.search(clause):
            continue
        for offer in OFFER.finditer(clause):
            before = clause[max(0, offer.start() - 32):offer.start()]
            if not re.search(r"(?:no need to |do not need to |don't need to |無需|不必|不用|不需|無須)$", before):
                return True
    return False


def membership_signal(text: str, *, editorial=False) -> Access:
    """Only a report or an example can defer a decision to independent prose."""
    if not membership_gate(text):
        return Access.CLEAR
    if editorial and not membership_gate(editorial_objects(text)):
        return Access.CONTEXT
    return Access.RESTRICTED


# Distinguish a page label from an editorial headline, and a request for
# access from a discussion of an account feature. Keep checks local to one
# sentence so a descriptive prefix cannot excuse a separate restriction.
PAGE_LABEL = re.compile(
    r"(?:(?:please )?(?:log[ -]?in|sign[ -]?in|sign up)(?: to your account)?|(?:會員)?(?:登[入錄]|註冊))"
    r"(?: *[|｜–—].*| - .*)?|captcha|404(?:[ -]+(?:page )?not found)?",
    re.I,
)
CHALLENGE = re.compile(
    r"just a moment\b(?! (?:ago|later)\b)|"
    r"access denied(?:$|[.!:]| *[|–—]| - | (?:\(?403|to (?:this|the)|you (?:do not|don't))\b)|"
    r"captcha (?:required|verification)\b|(?:please )?verify (?:that )?you are human|"
    r"(?:please |you (?:must|need to) )?enable javascript (?:and cookies\b|to )|"
    r"(?:we're |we are )?checking your browser\b|unusual traffic(?:$| (?:from|on) your\b)|"
    r"(?:sorry, )?we (?:have )?detected unusual traffic\b|this (?:page|content) (?:isn't|is not) available",
    re.I,
)
ACCOUNT_ACTION = re.compile(
    r"\b(?:log[ -]?in|sign[ -]?in|sign up|register|subscribe|subscription) "
    r"(?:(?:is )?(required)\b|to (keep reading|continue|read|view|access|see|unlock)\b)",
    re.I,
)
READING = re.compile(
    r"\b(?:article|post|content|story|text|more|rest(?! api\b)|paragraphs?|reading|"
    r"(?:this|full|entire|remaining) (?:page|report|analysis))\b",
    re.I,
)
ZH_ACTION = re.compile(r"請先登[入錄]|(?:登[入錄]|註冊|訂閱)(?:後?才能|後?才可|後|以)")
ZH_READING = re.compile(
    r"全文|解鎖|繼續(?:閱讀|查看)|(?:閱讀|查看)\s*(?:本篇|本文|此文|更多(?!錯誤(?:紀錄|記錄|日誌|訊息))|"
    r"剩餘|後續|(?:這篇|完整|全部|此篇|這段)?(?:文章|內容|段落))"
)
QUOTES = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"', "'": "'"}
ACCESS_EXPLANATION = re.compile(
    r"access denied to the [\w -]{1,48} (?:usually |often )?(?:indicates|means|occurs|results from|can happen when)\b|"
    r"access denied: how to (?:debug|fix|troubleshoot|resolve) [\w -]{1,60} (?:permissions|errors?)\b|"
    r"this page (?:isn't|is not) available in (?:high-contrast )?(?:dark|light) mode\b"
)
TECHNICAL_ERROR = re.compile(
    r"access denied: (?:check|verify|review) (?:the |your )?(?:iam (?:role|policy)|bucket (?:acl|policy))\b|"
    r"access denied (?:\(403\)|403) on (?:[\w-]+ ){0,2}(?:origins?|buckets?|endpoints?) "
    r"is (?:usually |often )?caused by\b|"
    r"access denied (?:\(403\)|403) (?:usually |often )?"
    r"(?:(?:occurs|happens|is returned) when (?!you\b|we\b)\w+ |"
    r"is (?:a |an )?(?:common |typical )?(?:[\w-]+ ){0,3}(?:misconfiguration|configuration error)\b|"
    r"(?:means|indicates) (?:that )?(?:the |an? )?(?:iam |service )?(?:role|policy|account|client|user|request)\b)|"
    r"checking your browser (?:extensions?|settings|console|cache)\b (?:is|can|helps?|will)\b|"
    r"this (?:page|content) (?:isn't|is not) available in "
    r"(?:(?:legacy|older|unsupported) browsers|(?:the |a )?cached (?:http )?response)\b|"
    r"this page (?:isn't|is not) available offline (?:unless|until|if) .{0,64}\b(?:service worker|cache\w*)\b"
)
REPORTED_POLICY = re.compile(
    r"\b(?:(?:publishers|newspapers|sites|platforms) (?:often |usually )?require|"
    r"(?:when|if) a (?:news )?(?:publisher|newspaper|site|platform) (?:requires|asks)) "
    r"(?:their )?(?:readers|users|visitors|you) to$"
)
ZH_REPORTED_POLICY = re.compile(
    r"(?:多數|許多|部分|不少|有些|各大)(?:新聞|媒體|出版|內容)?(?:平台|網站|媒體|報社)(?:會|開始)?要求(?:讀者|使用者|用戶)$|"
    r"(?:如果|若)(?:來源|其他|第三方)(?:網站|平台)要求(?:讀者|使用者|用戶)?$"
)
INTERACTION = re.compile(
    r"(?:請先)?登[入錄](?:後|以|再)?(?:即可|才能|可)?(?:收藏(?:本文|(?:[這此]篇)?文章)?|加入書籤|書籤|追蹤(?:此?作者)?|"
    r"按讚|拍手(?:支持作者)?|回覆|加入討論|(?:(?:查看|閱讀)(?:更多)?)?(?:留言|評論))|"
    r"(?:收藏|加入書籤)\s*[（(]請先登[入錄][）)]|(?:sign|log) in to (?:(?:access|view|see) (?:your )?"
    r"(?:bookmarks|reading list(?: and bookmarks)?)|"
    r"(?:read|view|see) (?:more )?(?:comments|replies)|join the discussion|save|bookmark|read later)",
    re.I,
)
NEWSLETTER = re.compile(
    r"訂閱以(?:(?:獲取|接收|收到)(?:每日|每週|每月|最新)[^，,。！？]{0,12}(?:精選|快訊|電子報|文章|筆記)|"
    r"閱讀(?:每日|每週|每月)?(?:最新|精選)(?:技術|科技)?文章)"
    r"(?:[與和]活動通知)?(?:[，,]\s*(?:隨時可取消(?:訂閱)?|我們不會寄送垃圾信))?(?:\s*訂閱)?[。！]?|"
    r"subscribe to read (?:our |the )?(?:daily |weekly |monthly )?newsletter(?: and never miss a (?:post|story))?[.!]?|"
    r"subscribe to read (?:our )?(?:daily|weekly|monthly|latest) (?:(?:engineering|technical|tech) )?"
    r"(?:articles|posts|stories)[.!]?|"
    r"subscribe to read new (?:stories|articles|posts) every (?:day|week|month)[.!]?|"
    r"subscribe to read more (?:stories|articles|posts) like this(?: one)?"
    r"(?:, delivered (?:daily|weekly|monthly))?(?:\s*subscribe)?[.!]?"
)
READING_CONTINUATION = re.compile(
    r"\b(?:unlock|(?:continue|keep|finish) reading|read (?:more|the rest)|"
    r"(?:read|view|access|see) (?:the|this) (?:post|article|story|content)|"
    r"(?:full|entire|remaining) (?:article|post|story|text|content|report|analysis|page|paragraphs?))\b",
    re.I,
)
WIDGET_INSTRUCTION = re.compile(
    r"(?:please )?enable javascript to (?:run|use|load|view) (?:the |this )?(?:interactive )?"
    r"(?:benchmark )?(?:widget|demo|playground|chart|visualization)(?: above| below)?"
)
# Remove only a non-reading object in established prose. Keep the rest of
# the same sentence available for checks such as "and read the full article".
FEATURE_OBJECT = re.compile(
    r"^(?:your |the )?reading (?:history|list)\b|\b(?:learn more about|content-type)\b|"
    r"^(?:the |your )?content delivery network\b|"
    r"\b(?:post (?:requests?|endpoints?|methods?)|text (?:diffs?|editors?|fields?|files?|messages?))\b|"
    r"^more (?:features|information about (?:quota|usage|metrics|errors?|latency|rate limits))\b|"
    r"\b(?:view|see|show) more details(?: about\b|$)|"
    r"\bmore (?:than (?:\d+|one|two|three|four|five|six|seven|eight|nine|ten) )?"
    r"(?:concurrent |api |compute |storage |system )?(?:pipelines|jobs|requests|connections|quota|metrics|logs|traces)\b"
)
SOFTWARE_REQUIREMENT = re.compile(
    r"^to (?:run|install|use|enable) (?:the |a |this )?(?:proprietary |premium )?(?:plugin|extension|tool|software|cli)\b|"
    r"^to (?:configure|set up|manage) (?:the |a |your )?(?:[\w-]+ ){0,2}(?:webhooks?|endpoints?|plugins?|servers?)\b"
)
ZH_FEATURE_OBJECT = re.compile(
    r"^(?:即可|可以|可)?(?:查看全文(?:搜尋|檢索)|查看完整內容的(?:編輯|修訂|版本)歷史|"
    r"解鎖(?:進階功能|(?:團隊|專案|個人)工作區)|"
    r"(?:查看更多|解鎖)(?:(?:系統|帳號|個人|效能|進階|自訂|專案|統計)?(?:設定|選項|指標|圖表|排程|網域|排版)|"
    r"(?:專案)?執行(?:紀錄|記錄|日誌)|自動化報表|(?:團隊)?協作功能|硬體加速|雲端同步|多裝置備份))"
)


def quoted_mention(prefix: str, target: str) -> bool:
    """Require a matching end quote and prose on at least one side."""
    prefix = prefix.removesuffix("please").rstrip()
    close = QUOTES.get(prefix[-1:])
    if not close:
        return False
    _, end, after = target.partition(close)
    return bool(end and any(c.isalpha() for c in prefix[:-1] + after))


def reported_step(prefix: str, prose: bool) -> bool:
    """Distinguish a described user flow from an imperative after a teaser."""
    if not prefix or (not prose and len(prefix) < 12):
        return False
    clause = re.split(r"[,，:：]", prefix)[-1].strip()
    if not clause:
        return (
            prefix.startswith("當")
            and "時" in prefix
            and any(verb in prefix for verb in ("導向", "引導", "提示", "要求"))
        )
    if clause.startswith(("請", "您", "你", "欲")):
        return False
    return clause.endswith(("完成", "顯示")) or any(verb in clause for verb in ("要求", "提示", "導向", "引導"))


def newsletter_invite(text: str) -> bool:
    return bool(NEWSLETTER.fullmatch(text) and not ZH_READING.search(text))


def reading_continuation(text: str) -> bool:
    """After an optional prompt, require a reading instruction or a restricted scope."""
    return bool(READING_CONTINUATION.search(text) or ZH_READING.search(text.replace(" ", "")))


def editorial_heading(text: str) -> bool:
    """Only the first subtitle counts. A site suffix cannot make a label descriptive."""
    parts = re.split(r"\s*[|｜–—]\s*|\s+-\s+", text, maxsplit=2)
    if len(parts) < 2 or reading_continuation(text):
        return False
    subtitle = parts[1].casefold()
    if re.search(r"\b(?:your|portal|continue|account|member area)\b|繼續|會員中心|帳號密碼|密碼重設", subtitle):
        return False
    words = re.findall(r"[a-z][\w'-]*", subtitle)
    han = sum("\u3400" <= c <= "\u9fff" for c in subtitle)
    # A topic and an editorial qualifier can share the same noun as a
    # login form. Count mixed-script headings and abbreviated technical titles.
    acronym = bool(re.search(r"\b[A-Z]{2,}\b", parts[1]))
    return (
        han >= 9
        or (han >= 4 and bool(words))
        or len(words) >= 4
        or (len(words) >= 3 and acronym)
        or (len(words) >= 2 and words[0].endswith("ing"))
    )


# The rest of a sentence is still checked after any contextual cue. In
# particular, an account requirement for a tool can be followed by a second
# requirement for the article. No length of prose cancels the latter.
READER_SCOPE = re.compile(
    r"\b(?:articles?|posts?|stories|story|paragraphs?|reading|subscri\w*|members?|membership|pay|paid|payment|"
    r"log[ -]?in|sign[ -]?in|verify|captcha|access denied|checking your browser|you (?:must|need to))\b|"
    r"本篇|本文|這篇|此篇|會員|訂閱|(?:完整|剩餘|後續|全部)(?:文章|內容|段落|報導|報告|專題)"
)


def restricted_suffix(text: str) -> bool:
    return bool(READER_SCOPE.search(text) or reading_continuation(text))


def contextual_challenge(text: str) -> bool:
    """A diagnostic, compatibility qualification or narrative needs corroboration."""
    match = CHALLENGE.match(text)
    rest = text[match.end():].strip() if match else text
    if len(text.split()) < 8 or restricted_suffix(rest):
        return False
    # A challenge used as the subject of a statement, or followed by
    # an indirect question, needs independent prose in the same article.
    if text.startswith(("enable javascript ", "captcha verification ", "unusual traffic ")):
        return bool(re.search(r"\b(?:how|why|whether|causes?|can|may|is|are|was|were)\b", rest)
                    and not re.search(r"\b(?:continue|proceed|verify|human|network|browser|cookies|blocked)\b", rest))
    if text.startswith("access denied"):
        return bool(re.search(r"\b(?:when|because|caused by|means|indicates)\b", text))
    if text.startswith(("this page ", "this content ")):
        return bool(re.search(r"\bavailable (?:on|in) .+?\b(?:because|when|that|which)\b", text))
    return text.startswith("just a moment ") and not re.search(
        r"\b(?:you|your|continue|wait|check|confirm|redirect|verify|checking|verifying)\b", text
    )


REPORT_LOCATION = re.compile(r"(?:the )?full report (?:in|on) \S+ ")


def contextual_action(prefix: str, verb: str, target: str, *, excerpt: bool) -> bool:
    """Resolve the grammatical object before considering a generic 'more' or 'report'."""
    if verb == "required":
        # An infinitive with a concrete task and object, not a bare mandate.
        return bool(
            re.match(r"to (?!read|access|view|see|unlock|continue|keep|finish)\w+ ", target)
            and len(target.split()) >= 6
            and not restricted_suffix(target)
        )
    if verb not in {"view", "see", "access", "unlock"}:
        return False
    if prefix and prefix not in {"please", "you", "you must", "you need to"} and REPORT_LOCATION.match(target):
        return len(target.split()) >= 7 and not restricted_suffix(target.partition("report ")[2])
    # Quantified objects in a description are weak evidence. Never treat
    # "more" alone, a reference to this work or a reading instruction as such.
    return bool(
        (prefix or excerpt)
        and re.search(r"\bmore [\w-]+s\b", target)
        and not restricted_suffix(target)
    )


def contextual_zh(prefix: str, target: str) -> bool:
    if not target:
        # A terminal command is the object of the operation, not a second
        # request addressed to the reader. Keep the surrounding context.
        command = re.search(r"(?:終端機|命令列|控制台).*(?:執行|輸入)\s+([a-z0-9_. -]+)[，,]$", prefix)
        context = prefix[:command.start(1)] if command else prefix
        return bool(
            prefix.endswith(("，", ","))
            and (
                (len(prefix) >= 10 and prefix[-2] == "後")
                or (prefix[-2:-1] == "前" and re.search("設定|配置|安裝|部署", prefix))
                or command
            )
            and not re.search(r"文章|內容|讀者|訪客|閱讀|更多|會員|試閱", prefix)
            and not restricted_suffix(context)
        )
    obj = re.match(r"(?:即可|可以|可)?(?:解鎖|查看更多)(.+)", target)
    return bool(
        obj and len(obj[1]) >= 6 and not restricted_suffix(obj[1])
        and not re.search(r"全文|文章|內文|報導|段落|閱讀|內容|專題", obj[1])
    )


def access_request(sentence: str, *, prose: bool, control: bool, excerpt: bool) -> Access:
    """Controls describe an action. In prose require a reader-facing request or a reading target."""
    verdict = membership_signal(sentence, editorial=(prose or excerpt) and not control)
    if verdict == Access.RESTRICTED:
        return verdict
    if control and (INTERACTION.fullmatch(sentence) or newsletter_invite(sentence)):
        return Access.CLEAR
    if prose and not control and WIDGET_INSTRUCTION.fullmatch(sentence):
        return Access.CLEAR
    # Excerpts can describe a specific feature or error. They cannot establish
    # full article context for quotations, bare login prompts or examples.
    technical = (prose or excerpt) and not control
    if excerpt and newsletter_invite(sentence):
        return Access.CONTEXT
    if CHALLENGE.match(sentence):
        language = prose and re.match(r"this page (?:isn't|is not) available in your language\b", sentence)
        if control or not (
            ACCESS_EXPLANATION.match(sentence)
            or (
                technical
                and TECHNICAL_ERROR.match(sentence)
                and not re.search(r"\b(?:subscri\w*|members?|membership|pay|paid|payment|log[ -]?in|sign[ -]?in)\b", sentence)
                and not reading_continuation(sentence)
            )
            or language
        ):
            if control or not contextual_challenge(sentence):
                return Access.RESTRICTED
            verdict = Access.CONTEXT
    english = english_actions(sentence, prose=prose, control=control, excerpt=excerpt)
    if english == Access.RESTRICTED:
        return english
    chinese = chinese_actions(sentence, prose=prose, control=control, excerpt=excerpt)
    return max(verdict, english, chinese)


def english_actions(sentence: str, *, prose: bool, control: bool, excerpt: bool) -> Access:
    technical = (prose or excerpt) and not control
    verdict = Access.CLEAR
    checked_continuation = False
    for action in ACCOUNT_ACTION.finditer(sentence):
        prefix = sentence[max(0, action.start() - 64) : action.start()].strip()
        target = sentence[action.end() : action.end() + 100].strip()
        if prose and quoted_mention(prefix, target):
            continue
        if not control and (
            REPORTED_POLICY.search(prefix)
            or (prefix in {"when users", "when readers"} and re.search(r", (?:the )?(?:server|system|app)\b", target))
        ):
            continue
        if (" " + prefix).endswith(
            (" no", " no longer need to", " don't need to", " do not need to", " don't have to", " do not have to")
        ):
            continue
        reading_target = target
        if technical:
            if action[1] and prefix and re.match(r"(?:when|if|after|whenever|once) \w+ ", target):
                if not restricted_suffix(sentence[action.end():]) and not READING.search(target):
                    continue
            # In a reported workflow an indefinite object is not the current
            # article. Remove just that object, keeping any later requirement.
            if re.search(r"\b(?:users|developers|operators|admins)(?: must| can| need to)?$", prefix):
                if action[2] == "read" and re.search(r"\b(?:example|demo|tutorial|sample)\b", prefix):
                    reading_target = re.sub(r"^an? (?:article|post|story)\b", "", target)
                if action[2] in {"view", "see", "access"}:
                    reading_target = re.sub(r"^the rest of (?:the |your )?(?:dashboard|settings|console)\b", "", target)
            # "Read more features" can mean journalism. Only apply the
            # technical vocabulary to "read" with an explicit text object.
            if action[2] in {"access", "view", "see", "unlock"} or (
                action[2] == "read" and re.match(r"^(?:the |your )?text ", target)
            ):
                reading_target = FEATURE_OBJECT.sub("", reading_target)
            if action[2] == "unlock" and re.search(r"\b(?:dark mode|themes?|plugins?)\b", target):
                # The final "and more" in a feature list is not an object of "read".
                reading_target = re.sub(r", and more$", "", reading_target)
            if prefix.endswith("removed the requirement to") and not re.search(
                r"\b(?:not|never) (?:\w+ )?removed the requirement to$", prefix
            ):
                continue
            if action[2] == "access" and re.search(r"\b(?:users|engineers|developers) (?:must|can|need to)$", prefix):
                # Remove just the non-reading object. Any later reference to
                # this article or a continuation remains subject to the gate.
                reading_target = re.sub(
                    r"^(?:(?:the )?content stored (?:in|on)|more than [0-9]+ (?:internal )?(?:developer )?tools)\b",
                    "",
                    reading_target,
                )
        requirement = technical and action[1] and SOFTWARE_REQUIREMENT.match(target)
        contextual = (
            not control
            and not requirement
            and (action[1] or READING.search(reading_target))
            and contextual_action(prefix, action[1] or action[2], target, excerpt=excerpt)
        )
        # Bound local object matching, not the search for a later reading
        # requirement. Scan the suffix once, excluding only the known object.
        if not checked_continuation:
            remainder = sentence[action.end() :].strip()
            if contextual and REPORT_LOCATION.match(target):
                remainder = remainder.partition("report ")[2]
            if reading_continuation(remainder):
                return Access.RESTRICTED
            if (reading_target != target or requirement) and re.search(r"\b(?:articles|posts|stories)\b", remainder):
                return Access.RESTRICTED
            checked_continuation = True
        if contextual:
            verdict = Access.CONTEXT
            continue
        if READING.search(reading_target) or action[2] == "keep reading":
            return Access.RESTRICTED
        if control:
            if not set(target.split()).intersection(
                {"comment", "comments", "newsletter", "newsletters", "updates", "digest"}
            ):
                return Access.RESTRICTED
            continue
        if action[1] and target.startswith("for ") and not target.startswith("for access"):
            continue
        if requirement:
            continue
        if not target or action[1] or action[2] == "continue":
            if not prose or prefix in ("", "please", "you must", "you need to"):
                return Access.RESTRICTED
    return verdict


def chinese_actions(sentence: str, *, prose: bool, control: bool, excerpt: bool) -> Access:
    technical = (prose or excerpt) and not control
    verdict = Access.CLEAR
    checked_continuation = False
    for action in ZH_ACTION.finditer(sentence):
        prefix = sentence[max(0, action.start() - 40) : action.start()].rstrip()
        target = sentence[action.end() : action.end() + 40].lstrip()
        if prose and quoted_mention(prefix, target):
            continue
        if prefix.endswith(("不必", "不需", "不需要", "無需", "無須", "不用", "免", "取消了")):
            continue
        if not control and (
            ZH_REPORTED_POLICY.search(prefix)
            or (
                prefix.endswith(("已移除", "移除了", "已取消", "已解除", "解除了"))
                and re.match(r"(?:閱讀|查看)(?:全文|完整文章|完整內容)的限制", target)
            )
            or (prefix in {"使用者", "用戶"} and re.search(r"[，,]這是(?:常見|典型)的", target))
        ):
            continue
        if (
            prose
            and not control
            and prefix.endswith(("顯示", "出現", "彈出", "跳出"))
            and re.match(r"(?:後?才能|後|以)?(?:閱讀|查看)(?:全文|完整文章)的(?:提示|訊息|字樣|遮罩|視窗)", target)
        ):
            continue
        if (
            prose
            and not control
            and prefix.endswith(("讀者", "使用者", "用戶"))
            and re.match(
                r"(?:閱讀|查看)(?:完整文章|全文|完整內容)的(?:設計|模式|機制|做法)(?:在|已|於|逐漸|越來越)", target
            )
        ):
            continue
        reading_target = ZH_FEATURE_OBJECT.sub("", target) if technical else target
        if technical and prefix.endswith(("使用者", "用戶")) and re.search(r"範例|示範|教學", prefix):
            reading_target = re.sub(r"^(?:即可|可以|可)?(?:查看|閱讀)文章內容(?=[，,])", "", reading_target)
        if technical and prefix.endswith(("管理員", "審核員")):
            reading_target = re.sub(r"^(?:即可|可)?查看完整內容審核(?:紀錄|記錄|日誌)", "", reading_target)
        contextual = not control and ZH_READING.search(reading_target) and contextual_zh(prefix, target)
        if not checked_continuation:
            remainder = reading_target + sentence[action.end() + 40 :]
            if contextual:
                # Check the whole object for a later reading target, even if
                # only its first few words were needed to classify the action.
                if not contextual_zh(prefix, remainder):
                    return Access.RESTRICTED
            elif reading_continuation(remainder):
                return Access.RESTRICTED
            if reading_target != target and re.search(
                r"本篇|本文|這篇|此篇|(?:完整|剩餘|後續|全部|會員)(?:文章|內容|段落|報導|報告|專題)", remainder
            ):
                return Access.RESTRICTED
            checked_continuation = True
        if contextual:
            verdict = Access.CONTEXT
            continue
        if ZH_READING.search(reading_target):
            return Access.RESTRICTED
        if (
            prose
            and not control
            and not target
            and (
                re.search(
                    r"(?:完成|開啟|啟動|安裝|設定)[^，,]{0,12}後[，,]\s*(?:點擊|點選|按下|輕觸)[左右][上下]角(?:的)?按鈕[，,]$",
                    prefix,
                )
                or (
                    action[0] == "請先登入"
                    and re.fullmatch(r"(?:初次|首次|第一次)(?:開啟|進入|使用)(?:管理介面|管理後台|控制台)時[，,]", prefix)
                )
            )
        ):
            continue
        if control and not any(word in target for word in ("留言", "評論", "意見", "電子報", "文章通知")):
            return Access.RESTRICTED
        if target in ("", "繼續", "閱讀", "查看", "後繼續", "後閱讀", "後查看"):
            # A reported step can end with a short action, including in a feed
            # excerpt. A bare instruction or an explicit reading target still blocks.
            if not control and target in ("", "繼續", "後繼續") and reported_step(prefix, prose):
                continue
            if not control and not target and contextual_zh(prefix, target):
                verdict = Access.CONTEXT
                continue
            return Access.RESTRICTED
    return verdict


def access_verdict(text: str, *, title=False, prose=False, control=False, excerpt=False) -> Access:
    clean = " ".join(text.casefold().split()).strip(" -|–—·")
    if (title or excerpt) and PAGE_LABEL.fullmatch(clean.rstrip(".!。！…")):
        if not title or not editorial_heading(" ".join(text.split()).strip(" -|–—·")):
            return Access.RESTRICTED
    verdict = Access.CLEAR
    last = ""
    parts = re.split(r"(?<=[.!?])\s+|[。！？]+", clean)
    for index, part in enumerate(parts):
        sentence = part.strip(" .!?…")
        if len(sentence) > 1 and QUOTES.get(sentence[0]) == sentence[-1]:
            sentence = sentence[1:-1].strip(" .!?…")
        if sentence:
            last = sentence
            if (prose and not control and sentence == "access denied" and index + 1 < len(parts)
                    and re.match(r"(?:it|that|this) was\b", parts[index + 1])
                    and not restricted_suffix(parts[index + 1])):
                verdict = Access.CONTEXT
                continue
            verdict = max(verdict, access_request(sentence, prose=prose, control=control, excerpt=excerpt))
            if verdict == Access.RESTRICTED:
                return verdict
    # A bare login label can start a sequence of setup instructions. At the
    # end of a preview it is a gate. Explicit requirements block at any point.
    if excerpt and PAGE_LABEL.fullmatch(last):
        return Access.RESTRICTED
    return verdict


def article_wall(text: str, *, title=False, prose=False, control=False, excerpt=False) -> bool:
    """Callers without independent body evidence must treat ambiguity conservatively."""
    return access_verdict(text, title=title, prose=prose, control=control, excerpt=excerpt) != Access.CLEAR
