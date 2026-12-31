"""Public-format, synthetic XML shared by comparison, demonstration and tests."""

from xml.sax.saxutils import escape

CHANNEL = "UC" + "a" * 22
TARGETS = {
    "rss": "https://bulletin.example/feed",
    "atom": "https://journal.example/atom.xml",
    "github-releases": "demo/project",
    "youtube-channel": CHANNEL,
}
STAMP = "2026-12-01T00:00:00Z"


def xml(kind: str, ids=(1, 2), *, change="", channel=CHANNEL, base="https://article.example") -> bytes:
    entries = []
    for n in ids:
        title = escape(f"離線觀測 {n}" + (change if n == 1 else ""))
        link = f"{base}/{kind}/{n}"
        if kind == "rss":
            entries.append(
                f'<item><guid isPermaLink="false">issue-{n}</guid><title>{title}</title>'
                f"<link>{link}</link><description>本期節錄</description><category>地理</category></item>"
            )
            continue
        guid, extra = f"urn:issue:{n}", "<summary>本期節錄</summary>"
        if kind == "github-releases":
            guid, link = f"tag:github.com,2008:Repository/1/v{n}", f"https://github.com/demo/project/releases/tag/v{n}"
        if kind == "youtube-channel":
            video = f"Vid{n:08d}"
            guid, link = f"yt:video:{video}", f"https://www.youtube.com/watch?v={video}"
            extra = (
                f"<yt:channelId>{channel}</yt:channelId><yt:videoId>{video}</yt:videoId>"
                "<media:group><media:description>影片描述</media:description></media:group>"
            )
        entries.append(
            f'<entry><id>{guid}</id><title>{title}</title><link rel="alternate" href="{link}"/>'
            f'<updated>{STAMP}</updated><category term="地理"/>{extra}</entry>'
        )
    body = "".join(entries)
    if kind == "rss":
        return (
            f'<rss version="2.0"><channel><title>離線期刊</title><link>{base}/</link>'
            f"<description>本機合成</description>{body}</channel></rss>"
        ).encode()
    yt = f"<yt:channelId>{channel}</yt:channelId>" if kind == "youtube-channel" else ""
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
        f"<id>urn:news</id><title>測試期刊</title><updated>{STAMP}</updated>"
        f"<author><name>作者</name></author>{yt}{body}</feed>"
    ).encode()
