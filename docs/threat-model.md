# Threat model: SlackListener
<!-- threat-model-format: 1 -->

## System
A single-tenant Slack bot (Python, Slack Bolt). It listens to configured channels and slash commands, optionally
fetches third-party data (OpenWeatherMap, RSS feeds, f1api.dev), sends a prompt to an LLM through OpenRouter, and
posts the model's reply back to Slack. It connects to Slack over outbound Socket Mode and opens no inbound port.
One operator runs one container (distroless, non-root) for one workspace (assumed); CI builds the image on push to
`main` and publishes it to GHCR through the shared `chainringlabs/ci` workflows. Tools run only for slash
commands: `ChannelConfig.tools` is accepted by config but `MessageHandler` never runs it. The model has no tools
with side effects: its output is only posted as text. Ships: `src/`, `run.py`, and the venv from `uv.lock`.
Does not ship: `tests/`, `docs/`, `setup.sh`, `Makefile`, `*.md`, `config/config.example.yaml`.
Security reports: `CONTRIBUTING.md`, section "Reporting a security issue".

## Principals
- P1 Slack user: any member, guest, or Slack Connect external user (assumed) who can post in a monitored channel,
  or any workspace member who can run a configured slash command in a conversation where the app is available
  (assumed). Controls: message text, attached files (bytes, name, size, declared mimetype), thread placement, the
  timing and number of messages, slash command text. Trusted for: nothing beyond reading replies in channels
  they can read.
- P2 Third-party content source: RSS feed publishers, f1api.dev, api.openweathermap.org, and anyone who controls
  those hosts or the network path to them. Controls: response bodies (XML, JSON), status codes, size, timing.
  Trusted for: nothing; their data goes into the user message, in a `<tool_data>` block, as untrusted input.
- P3 Pull request author: anyone who can open a pull request, including from a fork. Controls: code, tests,
  workflow files, and lockfiles of the PR branch. Trusted for: nothing until a maintainer merges.
- P4 LLM path: OpenRouter and the upstream model provider chosen by `llm.model`. Controls: the completion text.
  Trusted for: receiving the prompts, channel text, and images it is sent (assumed). Its output is untrusted as
  Slack markup.
- P5 Slack platform. Controls: event envelopes and metadata (`channel`, `user`, `bot_id`, `subtype`,
  `files[].url_private`). Trusted for: authenticating users, the authenticity of event metadata, and delivering
  only events of channels the bot belongs to (assumed).
- P6 Operator: deploys the container and writes `config/config.yaml` and `.env`. Controls: every setting, URL
  (`base_url`, `feed_urls`, tool `base_url`), prompt, `data_file`, and secret. Trusted for: everything.
- P7 Maintainer: merges to `main`, which builds and publishes the image. Trusted for: everything in the repository.
- P8 Upstream publishers: PyPI package authors, the Chainguard base image via `chainringlabs/base-images`, and
  authors of GitHub Actions and reusable workflows. Controls: dependency and image contents. Trusted for: code
  that passes the lockfile, the age gates, and the pinned digests or SHAs.

## Assets
- A1 `SLACK_BOT_TOKEN` (xoxb): read files and history of channels the bot is in, post as the bot.
- A2 `SLACK_APP_TOKEN` (xapp): open a Socket Mode connection and receive the app's events.
- A3 `OPENROUTER_API_KEY` and its credit balance: one key funds every channel and command.
- A4 Tool API keys (`OPENWEATHERMAP_API_KEY`): third-party quota and billing.
- A5 Content of monitored channels and slash-command text: may hold confidential or personal data. Only content
  from configured, enabled channels that match the triggers, and command text, should reach P4.
- A6 The bot's voice in Slack: users trust bot posts; a hijacked reply can mislead, phish, or mass-notify.
- A7 Availability of the bot: worker threads, memory, OpenRouter credit balance.
- A8 CI secrets (`OPENROUTER_API_KEY`, `SOCKET_SECURITY_API_KEY`), `packages: write` on GHCR, and the
  attestations of the published image.

## Wanted
- W1 A secret (A1–A4) is sent to a host other than Slack, the configured `base_url`, or the tool's own API, or it
  appears in logs, an LLM prompt, a Slack message, or stdout. Where: S1, S2, S3, S4, S5. (assumed)
- W2 P1 or P2 input makes the bot post more than plain text: special mentions (`<!channel>`, `<!here>`, `<@U…>`),
  disguised links (`<url|text>`), or unfurls. Where: S1, S2, S3, S4. Why: abuses A6. (assumed)
- W3 P2 content or P1 text gains instruction authority over the model beyond the user turn, or reaches any
  operation other than posting text. Where: S2, S3, S4. (assumed)
- W4 A message from a channel that is not configured or not enabled, from a bot, or from the bot itself reaches
  the LLM or triggers a file download with the bot token. Where: S1. Why: A5 and A3. (assumed)
- W5 P1 input changes the host, URL, query, or file path of an outbound tool request, or the path of the RSS
  state file. Where: S2, S3. (assumed)
- W6 One P1 action, or one P2 response, causes unbounded resource use: memory (image size or count, feed size),
  a hung worker thread, or unbounded LLM spend. Where: S1, S2, S3, S4. Why: A3, A7. (assumed)
- W7 Content of a channel or a user's request is shown to someone who could not read it in Slack. Where: S1, S2.
  (assumed)
- W8 P3 content runs with a repository secret or a write-scoped token, or a change reaches the published image
  without a maintainer merge. Where: S6. Why: A8. (assumed)

## Not wanted
- N1 Reports whose remedy is an in-app prompt-injection firewall or classifier in front of the LLM call (for
  example LlamaFirewall). Reason: tried and reverted by the owners. A W2 or W3 effect is still wanted; the
  missing classifier alone is not a finding. Source: owner decision, PR #52.
- N2 Reports that propose routing LLM calls through a gateway or proxy (LiteLLM, `LLM_BASE_URL`), or that target
  that removed route. Reason: removed by the owners on 2026-10-05. Source: owner decision, PR #166 and its removal.

## Validation
- V1 A finding names the principal (P-id), the Slack event, command payload, or feed or API content that it
  sends, and the path in `src/` from the entry point to the sink, with file and line for each step.
- V2 A finding from model steering (W2, W3) shows an effect beyond the wording of the reply: a token or key
  leaves, a mention or disguised link is posted, or a request goes to a new host. An odd or wrong answer alone
  is not a finding. (assumed)
- V3 A cost or availability finding counts when one P1 user without admin rights causes it with ordinary
  messages or commands at a normal rate, or one P2 response causes it. A flood that Slack's own rate limits stop
  is not enough. (assumed)
- V4 A finding that depends on configuration names the setting and shows that a default value or the documented
  example (`config/config.example.yaml`) enables it.
- V5 A CI finding names the workflow file, the trigger event, and the permission or secret exposed. The job
  logic of the reusable workflows is in `chainringlabs/ci` at the pinned SHA, outside this repository.
- V6 Unit tests: `.venv/bin/python -m pytest -o addopts= tests/unit`. Handlers are tested with a patched
  `OpenRouterClient` and Slack client; sample events and configs are in `tests/conftest.py`.

## Surfaces
### S1 Channel message events
- paths: `src/handlers/message_handler.py`, `src/utils/slack_helpers.py`, `src/utils/http.py`, `src/app.py`
- reached by: P1, P5
- input: event `text`, `files[]` (`mimetype`, `url_private`, `name`, size), downloaded image bytes, `channel`,
  `user`, `bot_id`, `subtype`, `ts`
- invariants:
  - I1 Events with `bot_id` (when `ignore_bot_messages`), events from the bot's own user id (when `ignore_self`),
    and the subtypes `message_changed`, `message_deleted`, `channel_join`, `channel_leave` are dropped before any
    other work. Both flags default to true. Enforced: `src/utils/slack_helpers.py` `should_ignore_message`;
    `src/utils/config.py` `GlobalSettings`.
  - I2 Only events whose `channel` equals the `channel_id` of an enabled `channels:` entry go past the lookup.
    Enforced: `src/handlers/message_handler.py` `MessageHandler._get_channel_config`, `MessageHandler.handle_message`.
  - I3 Text longer than `settings.max_message_length` is dropped before any download or LLM call. Enforced:
    `src/handlers/message_handler.py` `MessageHandler.handle_message`.
  - I4 Only files whose declared `mimetype` is on the allowlist (png, jpeg, gif, webp) are downloaded, each
    through the byte cap and total deadline of I35 (30 s). Enforced: `src/utils/slack_helpers.py`
    `select_image_files`, `extract_message_images`, `download_slack_file`.
  - I5 The bot token is used only as the `Authorization` header of the file download; it is not placed in the
    LLM request. Enforced: `src/utils/slack_helpers.py` `download_slack_file`; `src/handlers/message_handler.py`
    `MessageHandler._format_message`.
  - I6 Model output posted to Slack is cut to 3000 characters before escaping. Enforced:
    `src/utils/slack_helpers.py` `format_slack_text`.
  - I31 The bot token is sent only to `https://files.slack.com`. A `url_private` is accepted only when both
    `urlsplit` and urllib3's parser (the one `requests` connects with) read that origin and it holds no
    backslash, whitespace, or control character; any other, including one with a malformed port, is skipped
    without a request. The token is dropped if a redirect leaves that origin. Enforced:
    `src/utils/slack_helpers.py` `is_slack_file_url`, `download_slack_file`; `src/utils/http.py` `url_origin`,
    `fetch_limited_response`.
  - I32 Keywords are checked, and `require_image` is checked against file metadata, before any file is
    downloaded. Enforced: `src/handlers/message_handler.py` `MessageHandler.handle_message`.
  - I33 At most `settings.max_images_per_message` images of an allowed raster type (png, jpeg, gif, webp) are
    downloaded from one message, each at most `settings.max_image_bytes`, checked from metadata and again while
    streaming. The downloaded bytes must start with a png, jpeg, gif, or webp signature, and that type, not
    Slack's label, is sent to the model; other bytes are dropped (and count as no image for `require_image`).
    Enforced: `src/utils/slack_helpers.py` `select_image_files`, `extract_message_images`,
    `sniff_image_mimetype`; `src/utils/http.py` `fetch_limited`.
- sinks: `requests.get(url_private)` with the bot token; base64 image data in the LLM payload; `say()`
  (`chat.postMessage`); `client.reactions_add`.

### S2 Slash commands
- paths: `src/handlers/command_handler.py`, `src/app.py`
- reached by: P1, P5
- input: `command.text`, `command.command`, `user_id`, `channel_id`
- invariants:
  - I7 Only commands listed and enabled in `slash_commands:` are registered, and the handler dispatches only to an
    enabled configured entry. Enforced: `src/app.py` `main`; `src/handlers/command_handler.py`
    `CommandHandler._get_command_config`.
  - I8 Empty text and text longer than `max_message_length` are rejected before any tool or LLM call. Enforced:
    `src/handlers/command_handler.py` `CommandHandler.handle_command`.
  - I9 User text goes only into the `user` message. Enforced: `src/handlers/command_handler.py`
    `CommandHandler._generate_response`.
  - I34 The `system` message holds only the operator's `system_prompt`, plus a fixed notice when tool data is
    present. Tool output goes into the user message inside one `<tool_data>` block; the `<` of any `tool_data`
    tag inside the data (any case, spacing, attributes, closed or not) becomes `[`, so the data cannot open or
    close a block, and the rewrite runs in linear time. Enforced: `src/handlers/command_handler.py`
    `CommandHandler._generate_response`, `TOOL_DATA_NOTICE`, `_TOOL_DATA_TAG_START`.
  - I10 On failure the user sees a fixed error string; exception text is logged, not posted. Enforced:
    `src/handlers/command_handler.py` `CommandHandler.handle_command`.
  - I11 The command is acknowledged before slow work. Enforced: `CommandHandler.handle_command` (`ack()`).
- sinks: tool execution (S3); `OpenRouterClient.generate_response`; `say()` (`chat.postMessage` to the invoking
  channel).

### S3 Enrichment tools and outbound fetches
- paths: `src/tools/**`, `src/utils/http.py`
- reached by: P2 (response content), P1 (triggers execution through S2), P6 (configuration)
- input: RSS/Atom XML; f1api.dev and OpenWeatherMap JSON, status codes, size, timing; the `tools:` config entries
- invariants:
  - I12 Tool hosts, URLs, query parameters, and `data_file` come only from operator config; no tool reads
    `user_input`, `user_id`, or `channel_id` to build a request or a path. Enforced: `src/tools/factory.py`
    `create_tool`; `RSSFeedTool.execute`, `F1Tool.execute`, `OpenWeatherMapTool.execute`.
  - I13 An unknown or missing tool `type` raises; there is no dynamic import by name. Enforced:
    `src/tools/factory.py` `create_tool`.
  - I14 f1api.dev and OpenWeatherMap requests set a per-read timeout. Enforced: `src/tools/implementations/f1.py`
    `F1Tool._safe_fetch`; `src/tools/implementations/openweathermap.py` `OpenWeatherMapTool._fetch_json`.
  - I15 Tool output is bounded: RSS summaries are stripped of HTML tags and cut to 500 characters, at most
    `max_stories` items are returned, and F1 and forecast lists are cut to their top rows. Enforced:
    `RSSFeedTool._clean_summary`, `RSSFeedTool.execute`; `F1Tool._format_*`; `OpenWeatherMapTool._format_weather_data`.
  - I16 A failing tool does not stop the command or the other tools. Enforced: `src/handlers/command_handler.py`
    `CommandHandler._generate_response`.
  - I35 Every tool fetch streams through a byte cap and a total deadline (RSS 5 MB and 20 s; F1 and
    OpenWeatherMap 1 MB). The cap counts bytes both as received and after gzip or deflate decoding; other
    encodings are refused; a compressed body must end with its end marker (an empty one is an error), and every
    gzip member is decoded.
    Redirects (at most 5) are followed by `fetch_limited` itself: a redirect body is never read, the deadline is
    checked at each hop, and `Authorization` and `Cookie` are dropped once the prepared URL's scheme, host, or
    port (as `url_origin` reads it) differs from the first request's. Cookies a redirect sets are kept in the
    fetch's cookie jar, which sends each only to its domain. Any final status outside 2xx is an error.
    The deadline is checked after each socket read of the body, so a server that sends one byte inside each
    per-read timeout still stops at the deadline, and a watchdog shuts the socket down at the deadline (found
    through the response's own file, since `http.client` detaches it from the connection for `Connection:
    close`), so a read that `http.client` keeps open inside one call (endless chunked trailer lines, a long
    chunk-size line) ends there too; a body cut short that way is never returned. The connect and the response headers are
    bounded only by the per-read timeout (and `http.client`'s limits of 100 header lines and 64 KiB per line).
    Enforced: `src/utils/http.py` `fetch_limited_response`, `_send`, `_read_body`, `_start_watchdog`, `_response_socket`,
    `_BodyDecoder`; `RSSFeedTool._fetch_feed`, `F1Tool._safe_fetch`,
    `OpenWeatherMapTool._fetch_json`.
  - I36 The text of a fetch error never reaches the prompt or the logs: tools return a fixed error string and log
    only the exception type, the HTTP status, and the scheme and host of the URL (no user info, path, or query).
    URLs that urllib3 and requests log themselves (a header-parse warning, the DEBUG request line) are rewritten
    the same way before any handler writes them, and a traceback on such a record is replaced by a redacted
    one-line summary of the exception. Enforced: `src/utils/http.py` `safe_error_summary`,
    `redact_url`, `_RedactUrlsFilter` (installed on import); `OpenWeatherMapTool.execute`,
    `RSSFeedTool.execute`, `F1Tool._safe_fetch`, `CommandHandler._generate_response`.
  - I37 RSS input is bounded: `feedparser` parses the whole fetched body, so its cost is bounded only by the
    5 MB byte cap of I35 (measured: 70,000 entries in 4.5 MB take about 1.6 s and 90 MB); of the parsed
    entries, at most 100 per feed are used; titles and source names are stripped of HTML
    (in linear time, `_HTML_TAG`) and cut to 200 characters, links to 500; IDs longer than 256 characters are stored as a SHA-256 digest; the
    seen store keeps at most 5,000 IDs, newest first. Enforced: `src/tools/implementations/rssfeed.py`
    `RSSFeedTool._fetch_feed`, `_get_article_id`, `execute`.
  - I38 `feedparser` gets the fetched body only as a stream (`io.BytesIO`), never as `bytes` or `str`, which it
    would open as a local path or fetch itself. Relative links resolve against the final URL after redirects,
    joined with any `Content-Location`, with any `user:password@` removed; the response `Content-Type` charset is
    passed on. A feed with no title is named by `redact_url` (scheme and host), never by its configured URL. Enforced:
    `src/tools/implementations/rssfeed.py` `RSSFeedTool._fetch_feed`; `src/utils/http.py`
    `fetch_limited_response`, `strip_userinfo`, `redact_url`.
- sinks: tool output placed in the user message inside a `<tool_data>` block (I34); JSON write of seen ids to `data_file`; `requests.get` (through
  `fetch_limited`) and `feedparser.parse`; log lines.

### S4 LLM client and model output
- paths: `src/llm/**`
- reached by: P4 (output), P1 and P2 (prompt content)
- input: completion text; error responses from OpenRouter
- invariants:
  - I17 Every client is built with `settings.llm_timeout`, bounded to 1–300 s. Enforced: `src/llm/openrouter.py`
    `OpenRouterClient.__init__`; `src/utils/config.py` `GlobalSettings`; `src/handlers/*` `_get_client`.
  - I18 `max_tokens` is bounded to 1–100000 and `temperature` to 0–1. Enforced: `src/utils/config.py` `LLMConfig`.
  - I19 Client setup logs the model, `base_url`, and site name, never `api_key`; API errors are logged by status
    and return `None`. Enforced: `src/llm/openrouter.py` `OpenRouterClient.__init__`, `generate_response`.
- sinks: `chat.completions.create` (data to P4, spend); the returned text, posted to Slack by S1 and S2.

### S5 Configuration, secrets, and runtime
- paths: `src/utils/config.py`, `src/app.py`, `run.py`, `config/*.yaml`, `.env.example`, `docker-compose.yml`
- reached by: P6
- input: `config/config.yaml` (path from `CONFIG_PATH`), environment variables, `.env`
- invariants:
  - I20 YAML is parsed with `yaml.safe_load`. Enforced: `src/utils/config.py` `load_config`.
  - I21 `${VAR}` is replaced only with environment values; an unset variable stays literal. Enforced:
    `src/utils/config.py` `expand_env_vars`.
  - I22 `llm:` blocks reject unknown keys (`extra="forbid"`). Enforced: `src/utils/config.py` `LLMConfig`.
  - I23 Slack tokens are read only from the environment; startup exits if either is missing or `auth_test` fails.
    Enforced: `src/app.py` `main`.
  - I24 The config file is mounted read-only. Enforced: `docker-compose.yml` `volumes`.
- sinks: OpenAI client `base_url`; tool URLs; `data_file`; logging setup; startup error output.

### S6 Build, release, and CI
- paths: `.github/workflows/*.yml`, `Dockerfile`, `.dockerignore`, `pyproject.toml`, `uv.lock`, `renovate.json`,
  `osv-scanner.toml`
- reached by: P3, P7, P8
- input: PR branches; dependency and base-image updates
- invariants:
  - I25 Every workflow sets a top-level `permissions:` of `{}` or `contents: read`; each job asks for its own
    scopes. Enforced: `.github/workflows/*.yml`.
  - I26 Every external action and reusable workflow is pinned to a full commit SHA; actionlint and zizmor lint the
    workflows. Enforced: `.github/workflows/*.yml` `uses:`; `.github/workflows/test.yml` job `workflows`.
  - I27 Secrets go to reusable workflows by name, never `secrets: inherit`; checkout uses
    `persist-credentials: false`. Enforced: `.github/workflows/*.yml`.
  - I28 The image is built only on push to `main`, after the supply-chain job passes. Enforced:
    `.github/workflows/docker-publish.yml` `image.needs`.
  - I29 Dependencies install from the lockfile (`uv sync --frozen`), and resolution excludes releases newer than
    7 days. Enforced: `Dockerfile` builder stage; `pyproject.toml` `[tool.uv] exclude-newer`.
  - I30 Base images are pinned by digest; the runtime stage is distroless, runs as uid 65532, and copies only
    `src/`, `run.py`, and the venv; `.dockerignore` excludes `.env*` (except `.env.example`), `config/config.yaml`,
    and `data/*.json`. Enforced: `Dockerfile`; `.dockerignore`.
- sinks: GHCR push with `packages: write` and `id-token: write`; `OPENROUTER_API_KEY` in the Codex review workflow;
  `SOCKET_SECURITY_API_KEY`.

## Global invariants
- G1 There is no inbound network listener: Slack traffic arrives over the outbound Socket Mode WebSocket.
  Enforced: `src/app.py` `main` (`SocketModeHandler`).
- G2 Credentials come from the environment, not from source or the image. Enforced: `src/app.py` `main`
  (`load_dotenv`, `os.getenv`); `src/utils/config.py` `expand_env_vars`; `.dockerignore`.
- G3 Model output is never executed or used to choose an operation; it is only posted as text. Enforced:
  `MessageHandler._send_response`; `CommandHandler.handle_command`.
- G4 An exception while handling one event or command is caught and logged, and the process keeps serving.
  Enforced: `MessageHandler.handle_message`; `CommandHandler.handle_command`.
- G5 Model output is escaped (`&`, `<`, `>`) before it is posted, so it cannot use special mentions, user
  mentions, or labelled links, and it is posted with `unfurl_links` and `unfurl_media` off. Enforced:
  `src/utils/slack_helpers.py` `escape_slack_text`, `format_slack_text`; `MessageHandler._send_response`;
  `CommandHandler.handle_command`.
