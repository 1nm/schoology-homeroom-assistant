# Threat model: 1nm/schoology-homeroom-assistant

## System overview and trust boundaries
A parent's single-host assistant for one Schoology homeroom. Everything runs from one venv and one data dir (`~/homeroom`, holding `.env`, `posts/`, `materials/`, `.semantic/`, `.faces/`, `.schoology_cookies.json`, `.mcp-bot.json`), driven by cron through `run.sh`.

Trust boundaries:
1. Schoology (web feed scraped with Selenium/requests, REST API) → the host. **Schoology content is untrusted** (user).
2. LLM boundary: untrusted post/PDF text → `claude -p` (summaries without tools; Slack bot with MCP tools only).
3. Network → MCP HTTP server on port 8848: **reachable from other devices on the owner's Tailscale/LAN as well as localhost** (user).
4. Slack (Socket Mode) → Slack bot: anyone allowed to DM or mention the bot.
5. Host → outbound services: Gmail SMTP, Slack API, Google Photos API, Claude.

## Components
| Component | Code | Notes |
| --- | --- | --- |
| Sync pipeline | `app/main.py`, `app/auth.py`, `app/schoology.py`, `app/schoology_api.py`, `app/materials.py`, `app/archive.py`, `app/state.py`, `app/config.py` | Sign-in, feed scraping, attachment and materials download, local mirror |
| Summarizer & notifications | `app/summarize.py`, `app/mailer.py`, `app/slack_notify.py` | `claude -p` without tools; Markdown→HTML mail; Slack channel posts |
| MCP server | `app/mcp_server.py`, `app/semantic.py` | Retrieval tools over the archive, HTTP + bearer token, or stdio |
| Slack bot | `app/slack_bot.py`, `slack/manifest.json` | Socket Mode; each question is a `claude -p` run with only the MCP tools |
| Faces & photos | `app/faces.py`, `app/gphotos.py` | Local face matching of class photos; uploads matches to Google Photos |
| Packaging | `Dockerfile`, `run.sh`, `.github/workflows/ci.yml` | Alpine image, CLI wrapper, CI that publishes to GHCR |

## Entry points and who can reach them
- **MCP HTTP** `/mcp` (`run.sh serve`, `--host 127.0.0.1` by default, `--host` can be a Tailscale/LAN address; `0.0.0.0` is refused). `RequireBearerToken` checks `MCP_TOKEN`; without a token the server only logs a warning. Tools: `search`, `read_document(path)`, `get_file(path)`, `list_*`, `get_photos(album, person)`, `get_photos_of(person)`, `reindex()`. Reachable by: localhost and devices on the owner's tailnet/LAN.
- **Slack events** `app_mention`, `message.im`, thread replies (`slack_bot.py` `on_message`/`on_mention`). No allow-list of users or channels. Reachable by: currently **only the owner's family**; invited parents of the class are **planned** (user).
- **Schoology inputs**: feed HTML, attachments (`Content-Disposition` filenames), PDFs, materials index and album API responses (`ast.literal_eval` in `materials._original_of`).
- **CLI**: `run.sh`, `faces.py`, `gphotos.py auth` (local operator only).

## Assets and data sensitivity
- Photos of other people's children and face embeddings/matches (`materials/Photos`, `.faces/`). Highest sensitivity (README: "the archive holds photographs of other people's children").
- Credentials in `.env`: Schoology password, Gmail app password, Schoology API key/secret, `CLAUDE_CODE_OAUTH_TOKEN`, Slack bot/app tokens, Google Photos refresh token, `MCP_TOKEN`; Schoology session cookies in `.schoology_cookies.json`; MCP token in `.mcp-bot.json`.
- Course posts and materials (low–medium; class-internal).
- Parents' email addresses (`BCC_EMAILS`).

## Attacker profiles that matter
- **Malicious or compromised Schoology content** (user: untrusted): prompt injection into `claude -p`, crafted filenames/paths, malformed PDFs/images, HTML in mail.
- **Another device or user on the owner's Tailscale/LAN** (user: MCP server is exposed there): reaching MCP without the token, or path traversal with it.
- **A Slack user who can message the bot**: today the owner's family (trusted); once invited parents are added, a parent obtaining another family's child's photos, host secrets, or files outside the archive.
- Not relevant: anonymous internet attackers. Nothing listens publicly; Slack uses Socket Mode (inferred from code).

## Existing controls
- MCP: constant-time bearer token compare (`secrets.compare_digest`), `0.0.0.0` bind refused, `TransportSecuritySettings` allowed_hosts (but `allowed_origins=["*"]`), `_resolve` keeps paths inside `DATA_DIR`.
- Slack bot: `claude -p --tools "" --strict-mcp-config --setting-sources "" --allowedTools mcp__homeroom__*`, max turns, timeout; MCP token in a 0600 file, not on argv.
- Summaries: `claude -p --tools ""`; `markdown2.markdown(..., safe_mode="escape")` for mail HTML.
- Files: `_safe_filename` strips `/` and leading dots; cookie file 0600; atomic temp-file writes.
- Subprocesses use argv lists, never `shell=True`.

## Security invariants
- **Authentication of MCP over HTTP (CWE-306/287).** Every HTTP request passes `RequireBearerToken` with a non-empty `MCP_TOKEN`. Gap: when no token is set the server still serves with only a warning, which matters now that it can be bound to a Tailscale/LAN address.
- **Path traversal / file disclosure (CWE-22, CWE-200).** Every caller-supplied path goes through `mcp_server._resolve` and must resolve to the archive's content (`posts/`, `materials/`), never to secrets in the data dir (`.env`, `.schoology_cookies.json`, `.mcp-bot.json`, `.faces/`). Containment must compare path components (`Path.is_relative_to`), not string prefixes: the `str.startswith` check also accepts sibling dirs like `~/homeroom-old`. Absolute paths are accepted today. `read_document` reads text only for `.md/.txt/.html/.pdf`; `get_file` returns absolute paths and inline images for any image under the data dir.
- **Writing downloaded files (CWE-22/73).** Every name from Schoology goes through `schoology._safe_filename`. Album folder names and `item.path` segments in `materials.py` must be sanitised the same way before `destination.joinpath(...)`.
- **Prompt injection / excessive agency (CWE-1427, LLM01).** Untrusted text only reaches `claude -p` with no tools (summaries) or with the read-only MCP tools (bot). No shell, file-write, or network tool may be added. Bot answers and images go only to the thread that asked. Injected content can still steer which archive data the bot returns.
- **Authorization of Slack users (CWE-862/639).** Today any user who can message the bot gets the whole archive, including `get_photos_of(person)` for every learned child. Before invited parents are added there should be an allow-list of users and per-person photo access. That control does not exist yet.
- **Cross-origin access to MCP (CWE-346/352).** With `allowed_origins=["*"]`, browser requests from other origins are rejected only by the bearer token; keep the token mandatory.
- **Deserialization (CWE-502).** `np.load(..., allow_pickle=True)` on `.faces/faces.npz` is acceptable only because the file is written locally. It must never be loaded from Schoology or the network. `ast.literal_eval` is used instead of `eval` for API repr strings.
- **Injection in mail/HTML (CWE-79).** Mail HTML from Markdown goes through `safe_mode="escape"`. HTML pages from Schoology are stored and only stripped of tags for text.
- **Secrets (CWE-312/532).** Secrets stay in `.env`/0600 files and are never logged. The bot logs the last 200 characters of questions and tool inputs, but no tokens.
- **Supply chain (CWE-1104).** `requirements.txt` is unpinned. The Docker image is built and published in CI.

## Out of scope / accepted risk
- None stated by the user yet.

## Open questions
- Before invited parents join: should each parent see only their own child's face matches, or are all class photos shared with all class parents anyway?
- Is `MCP_TOKEN` always set when binding to a Tailscale/LAN address?
- Is the GHCR image used, or only the venv on the host?
