"""Offline fixtures. All values below are synthetic. There is no external transport."""

from keep_extract.net import Page
from subfeed.transport import Reply

SCOPE = {"owner": "fixture", "instance": "private", "generation": "g1", "private": True}
FEED = "https://river.example/feed"
LINK = "https://river.example/Survey?utm_source=reader#SectionA"
DESCRIPTION = "河岸志工每週在同一時間記錄水位，並在雨季前後比對兩個測站的差異。"
PARA = "河岸居民從去年起每週記錄水位與溫度，並比較降雨前後的差異。研究小組在每個觀測點設置了相同的標尺。" * 3
MORE = "冬季樣本反映上游與下游有不同的變化。為了釐清原因，志工將在春季使用相同方法重測，並公開採樣時間與測量條件。" * 3


def rss(title="河口觀測紀錄", link=LINK, description=DESCRIPTION):
    return f"""<rss version="2.0"><channel><title>河岸週報</title>
    <item><guid isPermaLink="false">station-42</guid><title>{title}</title>
    <link>{link}</link><description>{description}</description>
    <pubDate>Tue, 01 Dec 2026 09:30:00 GMT</pubDate><category>觀測</category></item></channel></rss>""".encode()


def page(extra=""):
    return Page(
        200,
        "text/html",
        (
            f'<html><head><meta name="author" content="河岸研究組"></head><body><article>'
            f"<h1>河口觀測報告</h1><p>{PARA}</p><p>{MORE}{extra}</p></article></body></html>"
        ).encode(),
    )


def intent(iid, stream, action, at, **kwargs):
    return dict(v=1, intent_id=iid, stream=stream, action=action, observed_ms=at, **kwargs)


def edit(iid, item, rev, action, at, value=None, **kwargs):
    return intent(iid, "core", action, at, item_id=item, base_rev=rev, value=value, **kwargs)


def on_card(iid, card, action, at, **kwargs):
    return intent(
        iid,
        "promotion" if action == "save" else "signal",
        action,
        at,
        batch_id=card["batch_id"],
        item_id=card["id"],
        candidate_revision=card["revision"],
        **kwargs,
    )


def register(vm, at, label="river", url=FEED):
    return vm.submit(intent(label, "source", "subscribe", at, kind="rss", target=url), authorized=True)


def seed(vm, at):
    register(vm, at)
    assert vm.tick(lambda *_: Reply(200, {}, rss()), now=lambda: at)[0]["added"] == 1
    return vm.deck("initial", now=at)["items"][0]
