# OmniKeep for Muse

**Your zero-server, local-first second brain — built for Meta Muse, Claude Code, Cursor, and Codex.**

> One SQLite file on your machine. Zero Docker. Zero API keys. Zero cloud lock-in.  
> Full-text CJK + English search, Pocket/Bookmarks import with a shareable **Reading DNA** card (SVG + PNG-downloadable HTML), and a universal **stdio MCP** server that works day-1 across every AI coding & personal agent.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](#license)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab.svg)](#why-omnikeep)
[![Zero Core Dependencies](https://img.shields.io/badge/Core%20Deps-0%20(Stdlib)-10b981.svg)](#why-omnikeep)
[![MCP Registry](https://img.shields.io/badge/MCP-stdio%20Ready-8b5cf6.svg)](#universal-mcp)

<!-- mcp-name: io.github.b40609/omnikeep-muse -->

---

## Why OmniKeep?

- **You own the database** — Everything lives in `~/.omnikeep/data/omnikeep.db` (SQLite WAL + FTS5 `trigram` + 2-char CJK `LIKE` fallback). No SaaS can shut down and hold your bookmarks hostage (RIP Pocket, July 2025).
- **Zero extra AI bills** — Your existing agent (Muse, Claude Code, Cursor, Codex) reads, summarizes, tags, and recalls your library natively. No OpenAI/Anthropic API keys required.
- **Pre-Action Recall** — Built-in `SKILL.md` teaches your agent to search your saved knowledge *before* researching, planning, or recommending anything.
- **Auditable by design** — Pure Python stdlib core, SHA-256 pinned `install.sh`, SSRF protection (Muse Sentinel Fake-IP compatible), and `ok audit-net` to inspect every outbound domain and request count.

## 10-Second Quickstart

**In Meta Muse** (paste into chat):
> Install OmniKeep for Muse from `https://github.com/b40609/omnikeep-muse` using `install.sh`, verify `ok stats --json`, and import my Pocket/bookmarks file if I attach one.

**Try locally with the bundled sample**:
```bash
pip install -e .
ok import examples/sample_pocket.csv --json
ok search "輝達 Blackwell" --json
ok dna --handle "@yourname" --json
```

## Universal MCP

`omnikeep-muse` exposes a zero-dependency stdio JSON-RPC 2.0 MCP server (`mcp-name: io.github.b40609/omnikeep-muse`).

**Claude Code**:
```bash
claude mcp add omnikeep -- uvx omnikeep-muse mcp
```

**Cursor** (`.cursor/mcp.json` or `~/.cursor/mcp.json`):
```json
{
  "mcpServers": {
    "omnikeep": {
      "command": "uvx",
      "args": ["omnikeep-muse", "mcp"]
    }
  }
}
```

**Codex** (`~/.codex/config.toml`):
```toml
[mcp_servers.omnikeep]
command = "uvx"
args = ["omnikeep-muse", "mcp"]
```

**Local CLI**:
```bash
ok mcp
```

## Rescuing Your Pocket or Browser Bookmarks

```bash
ok import ~/Downloads/pocket.zip        # Supports Pocket .zip/.csv/ril_export.html & Chrome/Safari/Firefox HTML
ok dna --handle "@yourname"             # Generates ~/.omnikeep/exports/reading-dna.svg and reading-dna.html (PNG export)
```

## Health & Network Audit

```bash
ok doctor --json                        # SQLite integrity_check + FTS5 integrity-check + library stats
ok audit-net --hours 24 --json          # Outbound domains, request counts, and received bytes
ok stats --json                         # Library overview (works as `ok --json stats` too)
```

## How this was built

OmniKeep for Muse was designed, implemented, reviewed, verified, and shipped by orchestrating a team of AI agents from Meta Muse — one human giving direction, agents doing the work, cross-checking each other before anything merged.

The orchestration layer behind that workflow — **OmniKit** and **OmniMuse** — is coming soon. Follow [@b40609](https://github.com/b40609) to catch the release.

## License

MIT — see [LICENSE](LICENSE).
