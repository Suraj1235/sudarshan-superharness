# Sudarshan 17.0 design: working factory, product surfaces, connectors

Status: approved for implementation on branch `feat/v17-factory-runtime`.
This document is the contract between the parallel implementation streams.
If an implementation must deviate from an interface below, the deviation has
to be minimal and reported explicitly.

## 1. Goals

1. The V16.9 multi-agent factory described in `SUDARSHAN_Guide_V7_Master.md`
   runs for real: nine roles, phases 0-5, gates, strikes, escalation, human
   input, relay baton, observer, heartbeat. A deterministic Python controller
   owns progression; LLM roles only produce artifacts.
2. The standalone engine is safe and reliable enough for unattended,
   multi-hour builds.
3. Product surfaces: live terminal output, a local web dashboard, an MCP
   server, notifications, provider presets including Amazon Bedrock, and web
   research tools for the model.
4. Budgets are enforced across retries, roles, and runs through one
   account-level spend ledger with cache-aware pricing.
5. Every claim in the docs matches code and tests.

Non-goals: OS-level sandboxing beyond the optional run-as user; streaming
token output; GUI installers.

## 2. Global engineering rules

- Python 3.9+ standard library only at runtime. Optional tools (SearXNG,
  Node, Playwright, Spectral) are detected, never required by the core.
- Windows, macOS, and Linux must keep passing CI. Guard POSIX-only features.
- Every new behavior gets success and failure-path tests. No test calls a
  real model provider or the public internet; use local HTTP servers.
- Model output, provider payloads, fetched web pages, paths, and command
  output are untrusted input.
- Secrets come from environment variables or files named by the operator.
  They are never written to state, events, logs, or reports.
- New top-level modules are added to `pyproject.toml` `py-modules` and to
  `install_manifest.json` `required_root_files`.
- Version becomes `17.0.0` at release (docs stream does the bump).

## 3. Provider layer (`providers.py`, `pricing.py`)

### 3.1 ModelResponse and ProviderError

```python
@dataclass(frozen=True)
class ModelResponse:
    text: str
    input_tokens: int = 0              # all prompt tokens, including cached and cache-write
    output_tokens: int = 0             # all completion tokens, including reasoning
    provider: str = "unknown"
    model: str = "unknown"
    cached_input_tokens: int = 0       # subset of input_tokens read from cache
    cache_write_input_tokens: int = 0  # subset of input_tokens written to cache
    reasoning_tokens: int = 0          # subset of output_tokens
    finish_reason: Optional[str] = None
    service_tier: Optional[str] = None
    latency_seconds: Optional[float] = None
```

`ProviderError` keeps its current fields and adds `cached_input_tokens` and
`cache_write_input_tokens` (default 0). Consumers must use `getattr(..., 0)`
when reading the new fields so older objects keep working.

### 3.2 OpenAI-compatible adapter changes

- Parse `usage.prompt_tokens_details.cached_tokens`,
  `usage.prompt_tokens_details.cache_write_tokens`, and
  `usage.completion_tokens_details.reasoning_tokens`.
- Constructor gains `reasoning_effort: Optional[str]`,
  `service_tier: Optional[str]`, `extra_body: Optional[dict]`,
  `omit_temperature: bool = False`, `max_tokens_field: str = "max_tokens"`
  (`"max_completion_tokens"` allowed). `extra_headers` already exists.
- Redirects are refused (auth headers must never follow a redirect).
- `http.client.HTTPException` and `ssl.SSLError` are retryable network errors.
- `Retry-After` and `retry-after-ms` are honored and capped at 3600 seconds.

### 3.3 Amazon Bedrock

`provider kind = "bedrock"`. Two transports:

- `chat` (default): OpenAI-compatible Chat Completions at
  `https://bedrock-runtime.{region}.amazonaws.com/openai/v1/chat/completions`,
  authenticated with a Bedrock API key sent as `Authorization: Bearer`.
  Default key variable `AWS_BEARER_TOKEN_BEDROCK`. Implemented by reusing the
  OpenAI-compatible adapter with Bedrock defaults.
- `converse`: `POST /model/{modelId}/converse` on the same host. Auth is the
  bearer key when present, otherwise SigV4 from `AWS_ACCESS_KEY_ID`,
  `AWS_SECRET_ACCESS_KEY`, optional `AWS_SESSION_TOKEN` (stdlib SigV4).
  Reasoning blocks from the response are ignored for the action text.

```python
class BedrockProvider:
    def __init__(self, *, model: str, region: str, api_key: Optional[str] = None,
                 transport: str = "chat", reasoning_effort: Optional[str] = None,
                 service_tier: Optional[str] = None, timeout_seconds: float = 300.0,
                 endpoint_url: Optional[str] = None,  # tests point this at a local server
                 aws_access_key_id: Optional[str] = None,
                 aws_secret_access_key: Optional[str] = None,
                 aws_session_token: Optional[str] = None,
                 max_response_bytes: int = 4_000_000) -> None: ...
    model: str
    def complete(self, messages, *, temperature=0.1, max_output_tokens=None) -> ModelResponse: ...
```

Verified facts (live probe 2026-12-24): `global.moonshotai.kimi-k3.1` and
`global.moonshotai.kimi-k3` answer on the chat transport in `us-east-1`;
`reasoning_effort` accepts `none|low|medium|high|xhigh|max` (default `max`);
`service_tier` accepts `default|flex|priority` and is echoed back;
`usage.prompt_tokens_details.cache_write_tokens` and `cached_tokens` are
reported; reasoning text arrives in `message.reasoning_content` and its
tokens are included in `completion_tokens`.

### 3.4 Provider presets

`providers.PROVIDER_PRESETS: Dict[str, ProviderPreset]` with at least:
`openai`, `azure-foundry`, `openrouter`, `groq`, `together`, `deepseek`,
`moonshot`, `ollama`, `lmstudio`, `vllm`, `bedrock`, `bedrock-converse`,
`anthropic`, `gemini`, `command`.

```python
@dataclass(frozen=True)
class ProviderPreset:
    name: str
    kind: str                 # openai-compatible | anthropic | gemini | bedrock | command
    base_url: Optional[str]   # may contain {region}
    api_key_env: Optional[str]
    description: str
    defaults: Dict[str, object]   # e.g. {"transport": "chat"} or {"json_response": True}
```

### 3.5 Pricing (`pricing.py`, owned by the engine stream)

```python
@dataclass(frozen=True)
class Pricing:
    input_per_million: Decimal
    output_per_million: Decimal
    cache_read_per_million: Optional[Decimal] = None   # default: input price
    cache_write_per_million: Optional[Decimal] = None  # default: input price
    def cost_usd(self, *, input_tokens: int, output_tokens: int,
                 cached_input_tokens: int = 0, cache_write_input_tokens: int = 0) -> Decimal: ...
    def worst_case_usd(self, *, input_tokens: int, output_tokens: int) -> Decimal: ...
        # all input at max(input, cache_write) price, all output at output price
def lookup_pricing(provider: str, model: str, service_tier: Optional[str] = None) -> Optional[Pricing]
PRICE_TABLE: Dict[str, Pricing]   # keys like "bedrock:global.moonshotai.kimi-k3.1:default"
```

Bedrock Kimi prices (USD per 1M tokens, AWS model cards, 2026-12-24; Flex is
0.5x and Priority 1.75x of Standard):

| Model | Standard in / out / cache read / cache write |
|---|---|
| global.moonshotai.kimi-k3.1 | 4.00 / 20.00 / 0.20 / 5.00 |
| us.moonshotai.kimi-k3.1 | 4.40 / 22.00 / 0.22 / 5.50 |
| global.moonshotai.kimi-k3 | 3.00 / 15.00 / 0.30 / 3.75 |
| us.moonshotai.kimi-k3 | 3.30 / 16.50 / 0.33 / 4.125 |

Cost of one call = uncached input x input price + cached x cache-read price
+ cache-write x cache-write price + output x output price, where uncached =
input - cached - cache_write (never negative).

## 4. Spend ledger (`spend_ledger.py`, engine stream)

One JSON file outside the workspace shared by every run and role.

```python
class BudgetExhausted(RuntimeError): ...
class SpendLedger:
    def __init__(self, path: str, cap_usd: Optional[Decimal] = None, *,
                 clock=time.time, reservation_ttl_seconds: float = 1800.0) -> None: ...
        # the cap is stored in the file on first use; a later different cap raises ValueError
        # unless raise_cap=True is passed explicitly by the operator-facing CLI
    def reserve(self, *, run_id: str, label: str, amount_usd: Decimal) -> str: ...
        # raises BudgetExhausted if spent + live reservations + amount > cap
    def commit(self, reservation_id: str, *, actual_usd: Decimal, details: Dict[str, object]) -> None: ...
    def release(self, reservation_id: str) -> None: ...
    def summary(self) -> Dict[str, object]: ...
        # {"cap_usd","spent_usd","reserved_usd","remaining_usd","calls","by_run","by_label"}
```

- Cross-process safe: exclusive lock file plus atomic replace.
- Expired reservations count as spent at their full amount (conservative).
- The engine reserves `pricing.worst_case_usd(prompt bound, max output)`
  before every provider attempt, including retries, and commits the actual
  cost after the response or failure. If the reservation fails the engine
  stops with `BUDGET_EXCEEDED` and reason `ledger cap reached`.

## 5. Engine (`autonomous_engine.py`, `engine_tools.py`, `quality_gate.py`, `process_runner.py`, `run_lease.py`)

### 5.1 New EngineConfig fields (all optional, defaults keep current behavior)

```python
state_dir: Optional[str] = None            # default <workspace>/.sudarshan
role_prompt: str = ""                      # appended to SYSTEM_PROMPT under "ROLE"
allowed_actions: Optional[Tuple[str, ...]] = None
writable_globs: Optional[Tuple[str, ...]] = None   # fnmatch on POSIX-style relative paths
pinned_context: Tuple[Tuple[str, str], ...] = ()   # (title, text), always in the prompt
pricing: Optional[Pricing] = None          # overrides input/output price floats
ledger_path: Optional[str] = None
ledger_label: str = ""
command_user: Optional[str] = None         # POSIX + root only; model commands run as this user
pass_env: Tuple[str, ...] = ()             # extra env names passed to model commands
legacy_projection: bool = True             # CLI default becomes False; factory sets True
max_prompt_chars: int = 400_000
notes_limit: int = 40
fail_on_zero_tests: bool = True
verification_timeout_seconds: Optional[float] = None
```

### 5.2 Engine API

```python
AutonomousEngine(config, provider, *, sleep=time.sleep, clock=time.time,
                 on_event: Optional[Callable[[Dict[str, object]], None]] = None,
                 tools: Optional[Mapping[str, "EngineTool"]] = None)
engine.run(*, max_new_steps=None, max_runtime_seconds=None) -> Dict[str, object]
engine.provide_human_input(value: str) -> None
engine.reopen(*, max_steps=None, max_cost_usd=None, max_input_tokens=None,
              max_output_tokens=None, reason: str = "") -> None
    # FAILED, BUDGET_EXCEEDED, MAX_STEPS -> READY with new limits; COMPLETED stays final
engine.request_stop() -> None              # writes <state_dir>/STOP; loop pauses before next call
AutonomousEngine.load_state(workspace_root, state_dir=None) -> Optional[Dict[str, object]]
```

- Effective limits live in `state["limits"]` and are updated by `reopen` and
  by resume overrides, so they persist.
- `on_event` receives every recorded event (same dict written to
  `events.jsonl`) plus `{"kind": "status", "from": ..., "to": ...}` on every
  status change. Callback exceptions are swallowed and never stop the run.
- Every event that follows a provider call (`model_action`, and
  `provider_retry` or `provider_failure` when usage was reported) carries a
  top-level `"usage_delta"` object next to `action` and `observation`:
  `{"input_tokens", "output_tokens", "cached_input_tokens",
  "cache_write_input_tokens", "reasoning_tokens", "cost_usd",
  "latency_seconds"}`. Other events omit the key.
- Every event also carries a top-level `"usage_total"` copy of
  `state["usage"]` after the event and `"status"` (the engine status after
  the event).
- Event kinds: `model_action`, `provider_retry`, `provider_failure`,
  `budget_stop`, `budget_warning` (once at 80% of `max_cost_usd`),
  `max_steps`, `paused`, `human_input`, `status`, `reopened`, `stop_requested`.

### 5.3 Tool plug-ins

```python
@dataclass
class ToolContext:
    workspace_root: str
    state_dir: str
    step: int
    record: Callable[[str, Dict[str, object]], None]   # append JSON line to <state_dir>/<name>.jsonl

class EngineTool(Protocol):
    name: str              # action name, e.g. "search_web"
    prompt_example: str    # one JSON example line for the system prompt
    requires_plan: bool
    def validate(self, action: Dict[str, object]) -> None: ...         # raise ValueError
    def run(self, action: Dict[str, object], ctx: ToolContext) -> Dict[str, object]: ...
```

Tool results become `{"ok": True, "result": ...}` observations; exceptions
become `{"ok": False, "error": ...}`.

New built-in action: `{"action":"remember","note":"..."}` stores a short note
(at most 500 characters, at most `notes_limit`). Notes and every human answer
are always included in the prompt.

### 5.4 Prompt layout (cache friendly)

System message: base rules, role prompt, tool examples, pinned context (all
stable for a session). User message: directive first, then notes, human
answers, plan, verification policy, usage, workspace listing, recent events.
The total stays under `max_prompt_chars`; oldest events and the largest
observation payloads are trimmed first and marked as trimmed.

### 5.5 Required fixes (from the 2026-12-24 audit)

1. Reserved paths are checked after resolution: `.sudarshan` and `.git`
   inside the workspace are not writable or deletable by model file tools.
2. Git guard parses global options (`-C`, `-c`, `--git-dir`, `--work-tree`,
   `--no-pager`, `--bare`, `-p`, `--namespace`, `--exec-path`) before the
   subcommand. Blocked: `clean`, `reset`, `restore`, `checkout` with `-f`,
   `--force`, `--`, or `.`, `switch` with discard or force, `push` with force,
   delete, or `:`/`+` refspecs, `branch -D/-d/--delete/-f`,
   `stash drop|clear`, `update-ref -d`, `reflog expire|delete`, `gc --prune`,
   `filter-branch`, `filter-repo`, recursive `rm`, `worktree remove`.
   `-C`, `--git-dir`, and `--work-tree` must resolve inside the workspace.
3. Model commands get an allowlisted environment: PATH, HOME, LANG, LC_*,
   TERM, TZ, TMPDIR/TEMP/TMP, USER/USERNAME/LOGNAME, SHELL, and on Windows
   SYSTEMROOT, COMSPEC, PATHEXT, WINDIR, APPDATA, LOCALAPPDATA, USERPROFILE,
   PROGRAMDATA, plus `pass_env` names. The provider key variable is never
   passed even if listed.
4. `command_user`: when set on POSIX and running as root, model commands run
   as that user (`subprocess` `user=`), with HOME set to
   `<state_dir>/home` owned by that user. Elsewhere the option is rejected
   with a clear error.
5. Verification runs with `PYTHONDONTWRITEBYTECODE=1` and a fresh
   `PYTHONPYCACHEPREFIX` temp directory so stale bytecode can never pass.
   When `fail_on_zero_tests` is set, a test command that ran zero tests fails
   (`Ran 0 tests`, `NO TESTS RAN`, `no tests ran`, pytest exit code 5).
6. Budget is reserved and rechecked before every provider attempt; usage of
   failed calls is committed; usage is saved to state immediately after each
   provider response, before dispatch.
7. Any exception during dispatch becomes an error observation; only
   `KeyboardInterrupt` and `SystemExit` propagate.
8. Terminal states can be reopened (`reopen`). Anthropic 529 and other
   overload codes are retryable (provider stream). The retry window resets
   when a run resumes.
9. Workspace lease (`run_lease.py`, replaces the engine's use of
   `safe_edit`): the lock records PID, hostname, and start time; a lock whose
   PID is dead on the same host is taken over at once; every state save
   verifies the lease token and aborts the run if the lease was lost.
10. Writes preserve the existing file mode and newline style.
11. Output truncation keeps both head and tail.
12. `list_files` skips ignored directories without walking them.
13. Pricing defaults: when prices are zero and a known preset exists,
    `lookup_pricing` fills them; when prices stay zero and `max_cost_usd` is
    set, the engine raises `ValueError("max_cost_usd requires pricing")`.

## 6. Connectors (`web_tools.py`, `evidence_check.py`, `notifier.py`, `mcp_server.py`)

### 6.1 Web research tools (EngineTool implementations)

- `SearchWebTool(searxng_url: str, *, max_queries: int = 40,
  min_interval_seconds: float = 2.0, timeout_seconds: float = 20.0)`, action
  `{"action":"search_web","query":"...","max_results":8}`. Returns results
  `{title,url,snippet,engine}` and `unresponsive_engines`. Logs each query to
  `research_log`. Retries 429 and 5xx with backoff; zero results with every
  engine unresponsive is an error.
- `FetchUrlTool(*, max_fetches: int = 200, max_bytes: int = 2_000_000,
  timeout_seconds: float = 20.0, respect_robots: bool = True,
  allow_private_networks: bool = False, user_agent: str = "SudarshanResearch/17 (+https://github.com/Suraj1235/sudarshan-superharness)")`,
  action `{"action":"fetch_url","url":"https://...","max_chars":8000}`.
  HTTP(S) only; blocks loopback, link-local, private, and multicast targets
  (checked after DNS resolution and after every redirect, at most 5
  redirects); text/html/json/xml only; HTML converted to readable text with
  `html.parser`. Each fetch is logged to `fetch_log` with
  `{url, final_url, status, ok, content_type, sha256, chars, title,
  fetched_at, step}` and the extracted text is stored at
  `<state_dir>/fetch_cache/<sha256>.txt`. Returned text is prefixed with a
  notice that it is untrusted web content.
- `build_web_tools(searxng_url=None, enable_fetch=True, ...) -> Dict[str, EngineTool]`.

### 6.2 Evidence gate

`python -m evidence_check --data PATH [--data PATH ...] --fetch-log PATH_OR_DIR
[--sources-field sources] [--url-field url] [--name-field name]
[--min-sources 1] [--require-name-match] [--json]`

Every record in the data files (JSON arrays, JSON objects with a list
field, or JSONL) must cite at least `min-sources` URLs that appear in a
fetch log with `ok: true`; with `--require-name-match` the record name must
appear (case-insensitive, whitespace-normalized) in at least one cached
fetched text. A directory for `--fetch-log` is searched recursively for
`fetch_log.jsonl`. Exit 0 when every record passes, 1 otherwise, with a
per-record report.

### 6.3 Notifications

`Notifier` sinks: generic JSON webhook, Slack incoming webhook, Discord
webhook, ntfy topic URL, SMTP email (STARTTLS). URLs and credentials come
only from environment variables named on the command line or from
`SUDARSHAN_NOTIFY_*` variables. Triggers: `WAITING_HUMAN`, `FAILED`,
`BUDGET_EXCEEDED`, `MAX_STEPS`, `COMPLETED`, `budget_warning`, factory
signals (`HAAS_REQUEST`, `L1_ESCALATION`, `TASK_COMPLETE`), and an optional
periodic summary. A failing sink never stops a run.

```python
class Notifier:
    @classmethod
    def from_config(cls, config: Dict[str, object], env: Mapping[str, str] = os.environ) -> "Notifier": ...
    def handle_event(self, event: Dict[str, object], state: Optional[Dict[str, object]] = None) -> None: ...
    def send(self, title: str, body: str, *, level: str = "info") -> List[Dict[str, object]]: ...
```

### 6.4 MCP server

`mcp_server.main(argv=None)`: MCP over stdio, JSON-RPC 2.0, protocol
versions `2025-06-18` and `2025-03-26`. Tools: `sudarshan_estimate`,
`sudarshan_build` (starts a detached build process and returns at once),
`sudarshan_status`, `sudarshan_events`, `sudarshan_input`,
`sudarshan_resume`, `sudarshan_stop`, `sudarshan_reopen`,
`sudarshan_factory_status`. Every tool validates its arguments and confines
workspaces to an operator-provided root (`--workspace-root`).

## 7. Product surfaces (`sudarshan_cli.py`, `console_ui.py`, `dashboard.py`, `web/dashboard.html`)

### 7.1 CLI

Existing commands keep working. New and changed:

- `build` and `resume` print one line per event when stderr is a TTY or
  `--progress` is given (`--quiet` suppresses). Lines show step, action,
  target, result, tokens, cost, and budget used. When the engine asks a
  question and stdin is a TTY, the CLI asks inline and continues.
- `watch --workspace W` follows a running build (polls state and events).
- `logs --workspace W [--follow] [--json] [--limit N]`.
- `stop --workspace W` requests a graceful pause.
- `reopen --workspace W [--max-steps N] [--max-cost USD] [...]`.
- `dashboard --workspace W [--port P] [--open]`.
- `budget --ledger PATH` prints the ledger summary.
- `providers` lists presets.
- `mcp --workspace-root DIR` runs the MCP server.
- New build flags: `--preset`, `--provider bedrock`, `--region`,
  `--transport chat|converse`, `--reasoning-effort`, `--service-tier`,
  `--header NAME=ENV_VAR` (header values come from env), `--ledger`,
  `--ledger-cap`, `--price-cache-read`, `--price-cache-write`,
  `--command-user`, `--pass-env`, `--legacy-projection`, `--web-search
  URL`, `--web-fetch`, `--notify-*`, `--max-runtime`, `--no-color`.
- `build` refuses `--max-cost` with zero prices unless a preset price exists.
- A non-TTY stdin never crashes the confirmation prompt (requires `--yes`).

### 7.1a Shared CLI helpers (`cli_common.py`, CLI stream)

The factory CLI reuses these so every command takes the same flags:

```python
def add_provider_arguments(parser, *, resume: bool = False) -> None
def add_budget_arguments(parser, *, resume: bool = False) -> None
def add_runtime_arguments(parser, *, resume: bool = False) -> None
def add_connector_arguments(parser, *, resume: bool = False) -> None
def add_output_arguments(parser) -> None
def load_profile(name: Optional[str]) -> Dict[str, object]          # {} when none
def apply_profile(args, profile: Dict[str, object]) -> None         # fills unset args only
def provider_spec_from_args(args, model: str) -> Dict[str, object]  # secret-free, JSON-serializable
def provider_from_spec(spec: Dict[str, object], *, api_key: Optional[str] = None) -> Provider
def resolve_api_key(args, spec: Dict[str, object]) -> Optional[str]  # env var or --api-key-file
def pricing_from_args(args, spec: Dict[str, object]) -> Optional[Pricing]
def ledger_from_args(args) -> Optional[SpendLedger]
def notifier_from_args(args, workspace: str) -> Optional[Notifier]
def tools_from_args(args) -> Dict[str, EngineTool]
def secret_env_names(spec: Dict[str, object]) -> Tuple[str, ...]
```

`provider_spec` keys: `kind` (preset or kind), `model`, `api_key_env`,
`base_url`, `region`, `options` (`reasoning_effort`, `service_tier`,
`transport`, `timeout_seconds`, `api_version`, `json_response`,
`extra_header_envs`, `command`, `cwd`, ...). It never contains a secret.

Profiles live in `$SUDARSHAN_CONFIG_DIR/profiles.json`, else
`$XDG_CONFIG_HOME/sudarshan/profiles.json`, else `~/.config/sudarshan/`
(`%APPDATA%\\sudarshan\\` on Windows). `sudarshan init` writes one
interactively or from flags. Profiles hold the same secret-free keys.

### 7.2 Dashboard

`dashboard.serve(workspace, *, host="127.0.0.1", port=0, token=None,
open_browser=False)` with stdlib `ThreadingHTTPServer`. A random token is
required on every request (URL query on first load, then header).
Endpoints: `GET /` (HTML), `GET /api/state`, `GET /api/events?after=N`,
`GET /api/stream` (server-sent events), `POST /api/input`,
`POST /api/stop`, `GET /api/factory`, `GET /api/ledger`. The page is one
self-contained HTML file (no CDN) showing status, plan, live events,
budget, verification, human input, and factory phases, gates, agents, and
signals when a factory run exists. Accessible and responsive.

## 8. Legacy toolkit (`taskmanager.py`, `safe_edit.py`, `dag_validator.py`, `dag_subgraph.py`, `observer.py`, `heartbeat_daemon.py`, bridges, installer)

### 8.1 Library APIs the factory uses

```python
# taskmanager.py
@dataclass
class GateResult:
    gate: str
    passed: bool
    exit_code: int                      # 0 pass, 1 fail, 2 escalate (gate 0)
    checks: List[Tuple[str, bool, str]] # (label, ok, detail)
class TaskWorkspace:
    def __init__(self, root: str) -> None: ...
    def init(self, directive: str, *, frontend_only=False, model_id="default", skip_preflight=True) -> Dict[str, object]: ...
    def check_gate(self, gate: str, *, frontend_only: Optional[bool] = None, advance_phase: bool = True) -> GateResult: ...
    def update_phase(self, phase: str, *, force: bool = False) -> None: ...
    def record_strike(self, worker_id: str, description: str) -> Dict[str, object]: ...
    def record_staff(self, summary: str) -> Dict[str, object]: ...
    def record_pm_rejection(self, reason: str) -> Dict[str, object]: ...
    def record_search(self) -> Dict[str, object]: ...
    def tag_phase(self, n: int) -> Dict[str, object]: ...
    def status(self) -> Dict[str, object]: ...
    def check_budget(self) -> Dict[str, object]: ...
    def resume(self) -> Dict[str, object]: ...
    def abort(self) -> None: ...

# safe_edit.py
@contextmanager
def file_lease(path: str, worker_id: str, *, ttl_seconds: int = 180, acquire_timeout_seconds: float = 30.0): ...
def greenlight(paths: Sequence[str], *, message: str, cwd: str) -> Dict[str, object]: ...  # commits only these paths

# dag_validator.py
def validate(dag: Dict[str, object]) -> "DagValidation"   # ok, errors, warnings; no sys.exit
# dag_subgraph.py
def parallel_plan(dag) -> "ParallelPlan"   # batches, unscheduled, max_parallelism, speedup = N / len(batches)
def extract_subgraph(dag, node_id) -> Dict[str, object]

# observer.py / heartbeat_daemon.py
class HostHooks(Protocol):
    def list_subagents(self) -> List[Dict[str, object]]: ...
    def kill_subagent(self, agent_id: str) -> bool: ...
    def kill_all_subagents(self) -> int: ...
ObserverNode(workspace, host: Optional[HostHooks] = None).run_once() -> Dict[str, object]
HeartbeatDaemon(workspace, host: Optional[HostHooks] = None).run_once() -> List[Dict[str, object]]
```

### 8.2 Required fixes

- `--tag-phase` works (commit plus tag `sudarshan/phaseN-complete`).
- Gate `dag` imports the validator instead of searching the workspace.
- Gate 4 ships a Spectral ruleset (`templates/workspace/.spectral.yaml`),
  passes `--ruleset`, runs in the workspace, prefers an installed `spectral`,
  and pins `@stoplight/spectral-cli@6`. `frontend_only` persists in
  `.swarm_lock`.
- Gates reject unchanged template content, empty files, and self-reported
  numbers that disagree with their source files (Gate 0 counts manifest
  sources; Gate 3 requires evidence; Gate 4b requires declared components
  for unknown libraries). The ports gate never advances the phase by itself.
- `update_phase` allows only the next phase or `halted` unless `force`.
  `--force` exists on the CLI.
- 12-strike ceiling: the 4th staff intervention writes
  `BLOCKED_AWAITING_HUMAN` with `blocker_type: "12_strike"`, writes
  `RECOVERY_MANIFEST.json`, prints `[SYSTEM: 12_STRIKE_CEILING_HIT]` and
  `[SYSTEM: HAAS_REQUEST]`, and exits 4. Three PM rejections set
  `blocker_type: "pm_rejections"`.
- `--resume` keeps `created_at` and `session_id`, validates the phase,
  deletes `HUMAN_INPUT.txt` after reading, recovers stale resume locks, and
  exits 2 while still blocked.
- Budget: negative tokens rejected; `hard_kill_on_exceed` honored; `--abort`
  keeps budget and pricing metadata.
- `safe_edit.py` supports create, append, insert; preserves bytes and line
  endings; `--greenlight` commits only the given file and fails on git errors.
- `dag_subgraph` reports unscheduled nodes and exits 1 for them; speedup is
  `N / len(batches)`; ordering is deterministic.
- `dag_validator` catches duplicate ids, null or string dependencies, and
  uses an iterative cycle check.
- Observer keeps file hashes between runs, writes events instead of
  overwriting status, uses locks. Heartbeat implements all six checks via
  `HostHooks` and appends events instead of overwriting status.
- `search.js` retries 429 with `Retry-After`, reports when every engine is
  unresponsive, honors `SEARXNG_URL`, and has a Node test with a mock server.
- SearXNG compose: `searxng` joins a normal network for outbound traffic,
  `valkey` stays internal; a `limiter.toml` passes loopback clients.
- Router bridges: OpenClaw parser uses the generic model heuristic, handles
  `abort` and `--force`, survives apostrophes; `/taskmanager` runs
  `TaskWorkspace.init` and returns its boot payload; `!input` appends
  timestamped entries atomically.
- Installer works from a wheel, `--dry-run` validates, failed installs roll
  back `agent_config.json`, unsupported flags say so.

## 9. Factory runtime (wave B: `factory_host.py`, `factory_worker.py`, `factory_roles.py`, `factory_controller.py`, `factory_signals.py`)

- `LocalHost` implements the eight host capabilities with subprocess
  workers (`python -m factory_worker --spec FILE`), a registry in
  `.sudarshan/factory/agents.json`, log files per agent, output streaming,
  and kill by process group. Dead workers are detected on resume.
- `SignalRouter` scans worker output, taskmanager output, and blackboard
  events for `[SYSTEM: ...]` signals from one registry
  (`SUDARSHAN_HOST_CONTRACT.json`, extended to every signal the code emits)
  and dispatches handlers.
- `FactoryController` is deterministic and resumable. Phase 0: Orchestrator
  (research-commander, web tools), PM (scope-validator), Judge Probe
  (single turn), Gate 0, tag. Phase 1: Gate 1, dag-architect, PM pre-mortem,
  execution plan v2, Gate 2, architecture audit with the rejection loop,
  Gate 3, contracts, Gate 4, Creative Director and Delta-Debate, Gate 4b,
  tag. Phase 2: Gate dag, parallel waves of Grunts with 1-degree subgraph
  context and file ownership. Phase 3: Red Team review per node, strikes,
  Staff Engineer with AUTOPSY, 12-strike halt. Phase 4: full verification
  in a clean copy of the workspace plus end-to-end checks. Phase 5:
  delivery docs, CI, completion report with invoice, port cleanup,
  `TASK_COMPLETE`.
- Observer runs at every phase boundary; heartbeat runs in the controller
  loop; budgets come from the shared ledger with per-phase allocations; the
  same model serves every role (reasoning effort may differ per role).
- `sudarshan factory build|resume|status|input|stop` plus a
  `--max-runtime` option so long runs proceed in resumable chunks.
- A scripted-provider end-to-end test drives every phase, including a PM
  rejection, a Red Team rejection, a staff escalation, a human question, a
  relay baton, and completion.

### 9.0 Factory Python API (wave C wires it into `sudarshan factory`)

```python
@dataclass(frozen=True)
class FactoryConfig:
    workspace: str
    directive: str
    provider_spec: Dict[str, object]          # same shape as cli_common provider_spec
    pricing: Optional[Pricing] = None         # required when budget_cap_usd is set
    ledger_path: Optional[str] = None
    budget_cap_usd: Optional[float] = None    # cap for this factory run
    phase_budget_shares: Dict[str, float] = ...   # fractions of the cap per phase, sum <= 1
    role_reasoning_effort: Dict[str, str] = ...   # per role, e.g. {"judge": "low"}
    max_parallel_workers: int = 2
    allow_host_commands: bool = False         # must be True to run
    command_user: Optional[str] = None
    pass_env: Tuple[str, ...] = ()
    searxng_url: Optional[str] = None
    enable_fetch: bool = True
    frontend_only: Optional[bool] = None
    required_verification_commands: Tuple[Tuple[str, ...], ...] = ()
    e2e_commands: Tuple[Tuple[str, ...], ...] = ()
    max_role_steps: Dict[str, int] = ...
    max_relays_per_task: int = 2
    observer_llm: bool = True
    notify: Optional[Dict[str, object]] = None
    worker_mode: str = "subprocess"           # or "thread" for tests

class FactoryController:
    def __init__(self, config: FactoryConfig, *, api_key: Optional[str] = None,
                 clock=time.time, sleep=time.sleep, on_event=None,
                 provider_factory: Optional[Callable[[Dict[str, object]], Provider]] = None) -> None
    @classmethod
    def load(cls, workspace: str, *, api_key: Optional[str] = None, **overrides) -> "FactoryController"
    def run(self, *, max_runtime_seconds: Optional[float] = None) -> Dict[str, object]   # controller_state
    def answer(self, text: str) -> None
    def request_stop(self) -> None
    def status(self) -> Dict[str, object]
```

The saved, secret-free config lives at `.sudarshan/factory/config.json`.
Workers receive the API key through an inherited pipe or environment
variable that is never written to disk; model commands never see it.

### 9.1 Factory files (read by the dashboard, MCP server, and CLI)

`<workspace>/.sudarshan/factory/controller_state.json`, written atomically:

```json
{
  "schema_version": 1,
  "run_id": "factory_ab12cd34",
  "status": "RUNNING | WAITING_HUMAN | PAUSED | COMPLETED | HALTED | FAILED",
  "phase": "phase_0_research | phase_1_contract | phase_2_execution | phase_3_cicd | phase_4_integration | phase_5_delivery | completed | halted",
  "phase_history": [{"phase": "phase_0_research", "started_at": "ISO", "ended_at": "ISO or null"}],
  "gates": {"0": {"passed": true, "exit_code": 0, "checked_at": "ISO", "checks": [["label", true, "detail"]]}},
  "agents": [{"agent_id": "a7", "role": "grunt", "task": "N3 build search page", "status": "running | done | failed | killed",
              "started_at": "ISO", "ended_at": null, "cost_usd": 0.12, "steps": 9, "state_dir": ".sudarshan/agents/a7"}],
  "signals": [{"at": "ISO", "signal": "HAAS_REQUEST", "source": "taskmanager", "handler": "spawn_observer", "detail": "..."}],
  "strikes": {"by_worker": {"N3": 1}, "staff_interventions": 0, "pm_rejections": 0},
  "human_request": null,
  "budget": {"cap_usd": 60.0, "spent_usd": 3.2, "by_phase": {"phase_0_research": 1.1}},
  "updated_at": "ISO"
}
```

`human_request`, when set, is `{"question": "...", "asked_at": "ISO", "asked_by": "role or controller"}`.

`<workspace>/.sudarshan/factory/events.jsonl`: one JSON object per line with
`event_id`, `timestamp`, `kind`, `phase`, optional `agent_id` and `role`,
and a `detail` object. Kinds include `phase_started`, `phase_completed`,
`gate_checked`, `agent_spawned`, `agent_finished`, `signal`,
`strike_recorded`, `human_request`, `human_answer`, `budget_warning`,
`halted`, `completed`.

Answers and controls use an inbox so any surface can talk to a running
controller without importing it: write
`<workspace>/.sudarshan/factory/inbox/<epoch_ms>-<random>.json` containing
`{"type": "answer", "text": "..."}` or `{"type": "stop"}`. The controller
consumes and deletes inbox files on every loop iteration.
