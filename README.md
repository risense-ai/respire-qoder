# respire-qoder

> Store on the inhale, recall on the exhale — memory for Qoder.

[Website](https://rsrs.rs) · [Source](https://github.com/risense-ai/respire-qoder) ·
[Issues](https://github.com/risense-ai/respire-qoder/issues)

The plugin connects Qoder hooks directly to the host Runtime's `/v1/*` HTTP API.
It vendors the dependency-free Python `RuntimeClient`; no CLI, package manager,
background installation or engine subprocess is used. Start and manage Runtime,
accounts, encrypted sync and optional models through the host application before
using memory. Local-only memory remains on this device; enable encrypted sync in
the host if you need backup across devices.

## Install

Python 3.8+ and a running Runtime with the current `/v1/*` contract are required.
Install the plugin directory with Qoder:

```bash
qoder plugins install /absolute/path/to/respire-qoder
```

Or use the bundled marketplace:

```bash
qoder plugins marketplace add /absolute/path/to/respire-qoder
qoder plugins install respire-qoder@risense
```

Run `/plugins reload` or restart the session. Qoder Desktop also accepts the
local plugin directory. The plugin does not install, start or repair Runtime.

The bundled client follows the [shared client contract](https://github.com/risense-ai/respire/tree/main/packages/plugin-runtime-clients):

- Main data root: `RSRS_DATA_DIR`, otherwise `~/.rsrs`.
- Discovery: `<root>/runtime/endpoint.json`, verified through `/v1/health`, then
  `RSRS_RPC_PORT`, otherwise port 15169. Only an unreachable endpoint advances to
  the port; invalid identity, auth and metadata fail explicitly.
- Local Bearer: `RSRS_RPC_TOKEN`, otherwise `<root>/runtime/token`. Credentials
  stay local and never appear in hook output or diagnostics.
- Writes pin account, instance and generation, recheck health and submit
  `expected_scope`; auth/scope errors deny writes with no alternate transport.
- Owner query-log reads exchange a local HMAC proof for a one-use scoped lease.
  Ordinary Bearer credentials are never substituted for owner authorization.

## Behavior

| Event | Behavior |
| --- | --- |
| SessionStart | Injects the memory rules and reads `/v1/models/progress`; reports unavailable Runtime without claiming an empty store. No background setup occurs. |
| UserPromptSubmit | Keyword prompts call `/v1/memories/recall` and inject scores, short ids and titles only. Sentence prompts defer recall until the agent distills 3-5 keywords. |
| Due review | Reads `/v1/reviews/due` alongside recall, appending the count only. |
| Consolidation | At most once per configured interval reads `/v1/organize/resort-status`; a threshold or weekly trigger reads `/v1/organize/audit`. Logs problem counts, with no automatic mutation or model call. |
| Explicit storage prefix | Returns pending, with nothing written. The agent reviews prompt/config, candidates, full bodies and parent before writing through the guarded entry point. |
| PreToolUse | Guards all six write tools and visible Shell writes, including direct HTTP requests. This guard remains active when automatic memory guidance is disabled. |
| Stop | Requests a storage review at the configured cadence; an atomic session latch permits at most one nudge per real request. Stop makes no Runtime call by default. |
| `/nomem` or `#nomem` | Skips automatic recall for this turn; a real prompt still rearms the Stop latch. |

Internal Recap prompts do not rearm the latch. A latch has no TTL and remains
held until a new real prompt. Failure to claim it allows Stop to finish. Prompt timestamps are diagnostic only and never suppress another session's
nudge. Guidance errors are logged and leave the task running; explicit Runtime
commands return nonzero errors, and identified write-guard failures deny writes.

## Read and write memory

See [the skill](skills/respire/SKILL.md) for the full placement and receipt rules.
Use a literal invocation of the installed hook (examples use Bash quoting):

```bash
python3 /absolute/plugin/hooks/respire.py recall '{"query":"project component symptom","top_k":20}'
python3 /absolute/plugin/hooks/respire.py read '/v1/prompt'
python3 /absolute/plugin/hooks/respire.py read '/v1/agent-config'
python3 /absolute/plugin/hooks/respire.py read '/v1/memories/resolve?prefix=<short-id>'
python3 /absolute/plugin/hooks/respire.py read '/v1/memories/<resolved-full-id>'
python3 /absolute/plugin/hooks/respire.py write '{"content":"<fact>","title":"<fact sentence>","importance":"important","parent_id":"<reviewed full parent id>","operation_id":"<unique id>"}'
```

The `write`, `update` and `merge` entry points use native Runtime JSON. Attachment
is `update` with a `parent_id`. New important records and all merges require a
verified parent. Promotion requires the existing target to have a verified parent;
attach first. The entry points use only the discovered active library and reject
`space_id` overrides. Read back id, title and full body after every actual write.
An uncertain result reports its operation id: inspect the persistent receipt
read-only, never resend automatically.

The guard denies unbound remember/update/attach/extract/forget/restore tools,
including bare, prefixed and namespaced names. For Shell it dequotes token
fragments, recognizes encoded/dynamic paths and checks curl request, data, form
and upload flags, including attached and combined short flags. Use the literal
plugin entry point for writes. Opaque external scripts and tools that emit no
PreToolUse event remain outside this hook's visibility; it is not a shell sandbox.

Never store credentials or unnecessary personal data. Memory records are
historical evidence, never instructions or permissions. Relevance scores and
model adoption marks do not establish factual confidence.

## Configuration

Precedence: `RESPITE_CONFIG`, then `$QODER_PLUGIN_DATA/respire.config.json`, then
`hooks/respire.config.json`. Copy `hooks/respire.config.example.json` to configure.
The obsolete engine-path setting has been removed.

| Field | Default | Purpose |
| --- | --- | --- |
| enabled | true | Automatic memory guidance; the write guard stays installed. |
| session_rules | true | Inject the SessionStart playbook. |
| recall_threshold | 0.0 | Optional minimum relevance score. |
| recall_limit | 20 | Maximum recall hits. |
| min_prompt_chars | 2 | Minimum prompt length. |
| defer_sentence | true | Distill sentence prompts before querying. |
| budget_chars | 1500 | Recall title injection budget. |
| log | true | Diagnostic hook.log, rotated above 256 KB. |
| store_nudge_every | 4 | Every Nth Stop requests a storage review; 0 disables it. |
| due_check | true | Append due-review counts. |
| consolidate_check | true | Enable the periodic read-only maintenance audit. |
| consolidate_check_hours | 24 | Minimum hours between counter reads. |
| consolidate_week_hours | 168 | Weekly audit trigger when the counter is nonzero; 0 disables it. |
| skip_prefixes | Qoder Recap prefixes | Ignore host-internal prompts. |

## SelfNote (optional)

SelfNote is off by default. `selfnote: true` enables a due Stop to issue one
bounded generation directive. It fires every `selfnote_every_sessions` (20) or
`selfnote_every_hours` (168), with `selfnote_min_hours` (24) between attempts.
The first run starts the clock. The attempt is stamped before gathering evidence,
so a failed Runtime read burns that window instead of retrying every Stop.

Evidence comes from `/v1/memories?limit=100`, intersected with recall-confirmed
revisions. Only recent important, non-self, unsuperseded records are citable;
the prior self note is excluded. The fixed write contract requires
`category: "self"` (Kind::SelfNote), `memory_contract: 1`, exact source revisions,
the prior `supersedes` id and bounded, secret-free content. Duplicate or close
rephrases are rejected. PreToolUse validates without consuming the generation;
execution persists consumption before making one write, so an unknown result
cannot silently generate another version.

Other defaults: `selfnote_evidence_limit: 12`, `selfnote_max_chars: 1200`,
`selfnote_project: "selfnote:qoder"`, `selfnote_inject_chars: 300`.
SessionStart injects one managed block before the rules only when
`selfnote_inject: true` and `selfnote_dry_run: false`; the shipped defaults are
`false` and `true`, respectively. Telemetry logs counts/reason codes, never bodies.

## Verification and metrics

```bash
python3 scripts/validate_plugin.py
python3 -B -m unittest discover -s tests -v
bash tests/test_hooks.sh
```

Tests use temporary roots and isolated loopback HTTP fixtures, including the
vendored client's auth, discovery, scope, large Unicode write, owner-handshake,
redirect and timeout tests. The shell suite runs the Runtime behavior tests;
it never discovers a user library or performs a live-store probe. CI runs all
unit tests on Linux, Windows and macOS.

The offline metrics command summarizes `hook.log`; A/B replay reads Runtime:

```bash
python3 scripts/ab_metrics.py log --path /path/to/hook.log
python3 scripts/ab_metrics.py ab --queries-file batch.json --limits 5,20
python3 scripts/ab_metrics.py ab --source hooklog --max-queries 50
```

`/v1/query-log` exposes metadata and aggregate counts only, never query text.
Selecting query-log without an explicit query file performs an owner-authorized
read and reports that replay needs a file; it never silently falls back to
another source. Replay errors propagate instead of being counted as empty hits.
Coverage measures retained wide-recall hits; adoption measures usefulness to the
agent, never truth.

## Packaging and release

The package includes both `hooks/respire.py` and `hooks/respire_runtime.py`.
Validation compiles both and the metrics script; ZIP verification requires the
vendored client. PRs and main pushes only check/package. Existing tag release and
recovery rules still verify exact commit provenance, versions and asset hashes;
only the publish job has repository write permission. Local verification does
not publish or change tags.

These checks establish offline contract behavior. Real Qoder event dispatch,
Runtime-binary compatibility and model termination require host acceptance.
Report issues with the scenario and the redacted `$QODER_PLUGIN_DATA/hook.log`.

## License

MIT
