# OmniKeep for Muse

**Your AI agent forgets everything you read. OmniKeep fixes that.**

<!-- mcp-name: io.github.b40609/omnikeep-muse -->

Pocket shut down. Your bookmarks are a graveyard you never search. And every time you ask your AI agent to research something, it starts from zero — even though you saved the perfect article three months ago.

OmniKeep is a second brain that lives in **one SQLite file on your own machine** and plugs straight into the agent you already use. Save links, notes, and screenshots by just telling your agent. Before it researches or plans anything, it searches your library first and cites what *you* already saved.

No server. No account. No API keys. No subscription. Nothing to shut down on you.

## Install

**Using Meta Muse?** Paste this into your chat — that's the whole installation:

> Install OmniKeep for Muse: run `curl -fsSL https://raw.githubusercontent.com/b40609/omnikeep-muse/main/install.sh | bash`, then verify with `ok stats --json` and tell me the result.

**Using Claude Code, Cursor, or Codex?** One line, nothing to install:

```bash
claude mcp add omnikeep -- uvx omnikeep-muse mcp   # Claude Code
```

<details>
<summary>Cursor / Codex config</summary>

Cursor (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "omnikeep": { "command": "uvx", "args": ["omnikeep-muse", "mcp"] }
  }
}
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.omnikeep]
command = "uvx"
args = ["omnikeep-muse", "mcp"]
```

</details>

**Just want the CLI?**

```bash
pip install omnikeep-muse
ok --help
```

## What it feels like

```text
You:    save this https://www.sqlite.org/fts5.html
Muse:   Saved. Tagged sqlite, search, systems. Summary written back to your library.

You:    I'm designing full-text search for a side project. Any ideas?
Muse:   Before I research: you saved the official FTS5 guide and a local-first
        architecture piece last month. Based on those two...
```

That second reply is **Pre-Action Recall**: the bundled `SKILL.md` teaches your agent to check your library before it researches, plans, or recommends. Your reading starts compounding instead of rotting.

## Rescue your Pocket / bookmarks

```bash
ok import ~/Downloads/pocket.zip     # Pocket .zip/.csv/.html, Chrome/Safari/Firefox bookmarks
ok dna --handle "@yourname"          # generates a shareable Reading DNA card
```

![Reading DNA card](docs/reading-dna.svg)

Imports are deduplicated, bulk items are indexed without burning your AI budget, and the DNA card tells you what kind of reader you actually are (SVG + one-click PNG export).

## Why local-first

| | OmniKeep | Pocket / cloud read-later |
|---|---|---|
| Your data | One SQLite file you own | Their servers, their shutdown schedule |
| AI summaries | Your existing agent, $0 extra | Another subscription, another API key |
| Search | FTS5 full-text, English + CJK (incl. 2-char Chinese), typo-tolerant | Whatever the free tier allows |
| Works offline | Yes | No |
| If we disappear | It's a file. It keeps working. | Export deadline, good luck |

Everything is plain Python stdlib — zero dependencies to audit. `ok audit-net` shows every outbound domain the tool has ever contacted, so "local-first" is something you can verify, not a promise.

## Commands

```bash
ok add <url> --tags "ai,tools" --json     # fetch, extract, save
ok add --title "..." --source note --note "..."   # save a note / screenshot text
ok search "輝達 Blackwell" --json          # multi-word, CJK-aware, typo-tolerant full-text search
ok import <pocket.zip|bookmarks.html>     # bulk rescue
ok dna --handle "@you"                    # Reading DNA card
ok stats --json                           # library overview
ok doctor --json                          # integrity checks (SQLite + FTS5)
ok audit-net --hours 24 --json            # prove nothing phones home
ok mcp                                    # stdio MCP server (8 tools)
```

## Requirements

Python 3.11+. That's it. The installer is SHA-256 pinned to the GitHub release asset and refuses to install anything that doesn't match.

---

*This project was built by a team of Muses working in parallel — dividing design, implementation, review, verification, and release between them — commanded through **OmniMuse** by one human. No flagship model — orchestration over raw intelligence. OmniKit / OmniMuse — coming soon.*

## License

MIT — see [LICENSE](LICENSE).
