# Configuration

The [version 10 configuration contract](contracts/configuration.md) describes
the upcoming native profile, manifest and job layout. The versioned declarations
and read-only job preparation are available in the development integration.
The current command dispatch in this branch still uses the released layout
until its native state and report producers are connected. The
configuration below describes that released dispatch. See also the
[v10 account access rules](migration.md#account-access) for services sharing files.
The native contract specifies the effective IO limits, session
logging precedence, JSON readiness constraints and UTF-8 BOM support
for manifest and context catalogs.

## What carries over from 1.1.5

The internal v10 command resolves omitted settings with the defaults of
the selected release. A direct 1.1.4 conversion expands both branches
before applying the 1.1.5 mapping. An already separate 1.1.5 profile
keeps its own settings. Compare [source and target profile names](migration.md#profile-names-and-job-selection)
before changing scripts. The public command still uses the released layout.

| Setting | Migrated configuration | Fresh v10 configuration |
| --- | --- | --- |
| Eligible strings | The old `required_content_pattern` becomes `content.include_pattern`. Its omitted value is `\p{L}`. | An empty include pattern admits all nonblank strings. |
| Response checks | The profile inherits the conductor's master switch. Length and script checks stay enabled under it, even with an empty list of scripts. | The master switch is on. Length and script checks are opt-in. |
| Heartbeat | `interval_sec` becomes `interval_seconds`. Omission means 30 seconds in 1.1.4 and five in 1.1.5. Zero keeps urgent events only. The old leaf-count trigger is removed. | Five seconds. |
| Context | The selected catalog keeps rule order, exact paths and the prefix `(inherited from parent) ` including its final space. | The catalog and inherited prefix are empty. |

Each stage keeps both provider settings tables. Changing the provider later
will select the corresponding migrated table. A named API key variable
stays a reference. Its current value is used only in memory. Any literal
fallback key in the old profile remains sensitive in the new profile and
in retained copies.

A legacy template may have produced text with leading or trailing spaces
removed. When v10 expansion would restore those spaces, the affected rule
or override stores the effective instruction as direct text. Later edits
to the template no longer affect that instruction. See the
[field mappings and context rules](contracts/configuration.md#source-mappings).

## Native response validation

In a v10 profile, `validation.enabled` defaults to true. Protected fragments
are checked even when the optional length, scripts and tag nesting groups
are all off, as they are by default. Turning off the master switch skips
content checks. Transport, format, identity and provenance checks still apply.

```toml
[validation.length]
enabled = true
max_ratio = 1.5
extra_chars = 1
```

The rule is `len(restored_core) <= len(input_core) * max_ratio + extra_chars`.
With these settings a two-character input allows four response characters.
Count the restored fragments and exclude the input's outer whitespace.
Refine uses the actual draft.

With `validation.scripts.enabled`, the validator considers the current
input, `validation.scripts.allowed` and translations in the entire active
glossary, including terms omitted from the prompt. For unexpected Latin
characters, `validation.scripts.latin_policy = "warn"` permits reuse and
reports `unexpected_latin`. The `"reject"` setting rejects the answer.

With `validation.tag_nesting.enabled`, list standalone names in
`validation.tag_nesting.void_tags`. Only ASCII letters are folded for
that lookup. For example, `"BR"` covers `<br>`, while `"Ä"` and `"ä"`
are distinct names. If the input has broken nesting, the validator
reports `tag_nesting_skipped` once for the leaf. All other active checks
still apply.

See [native reuse rules](pipeline.md#native-answer-reuse) for the effect of
changing these settings between runs.

## Native context and glossary

In a `schema_version = 10` context catalog, `[[rules]]` uses `match_on = "key"`
or `"path"`. A key rule examines the final segment when it is a string. Array
indices use the ordinary ancestor scan for a matching parent key. A path rule
uses the human-readable structural path. `[[overrides]]` accepts a typed
`key_path`, including `[]` for the root. Exact overrides win their slots and
never inherit. The first applicable regex rule fills each remaining slot.
Nearest ancestors fill unoccupied slots with the existing reduced priority.
The final hints sort by effective descending priority and keep selection order
on ties. Duplicate exact addresses for one slot are configuration errors.

For example, a key rule matching `items` with priority 10 contributes an
inherited hint at `items[0]` with priority 5 and parent `['items']`.

The optional root `inherited_prefix` defaults to the empty string and is
prepended literally once to each inherited instruction. Local and exact
instructions retain their authored text. Template bodies substitute `{value}`
once at each occurrence. Effective nonblank values preserve all decoded
whitespace, punctuation and line breaks.

Glossary matching uses case-insensitive Unicode word lookarounds. Transform
searches the source string, and refine searches a known original string or
its current draft when the original is unavailable. Selected pairs retain
their JSON file order even when different terms have the same value. The
native `{CONTEXT}` and `{GLOSSARY}` markers insert only the selected content.

The [native prefix catalog](contracts/requests.md#2-prepared-prefix-catalog)
binds each file and stage to the original JSON, entire effective context
catalog, ordered glossary and content rules. A catalog differs from an absent
resource even if it is empty. Reordering glossary entries can invalidate a
prepared binding. See [prompts.md](prompts.md#native-v10-prompt-templates).

Configuration files, split by what changes when you switch models:

| File | Role |
|---|---|
| **`llm.toml`** | Model profile: endpoints, keys, prompts, sampling, content rules (`[processing]`), `[validation].allowed_scripts` |
| **`conductor.toml`** | Script behaviour: logging, cache, dedup, resume, heartbeat, limits, resilience, reply-validator thresholds |
| **`context.toml`** | Key-context catalog: `[[rules]]`, optional exact `[[leaves]]` map and `[templates.<name>]`. `init` writes the suffix catalog. A selected file is the whole catalog |

The full key list, types, defaults, and descriptions live in
`llm_conductor/schema.py`. `llm-conductor init` writes commented templates
from that schema.

`publish` uses the same profile/resource/layout resolution as `run`, but it
needs no API key and makes no endpoint probes, even with preflight enabled.
It ignores cache, inference-breaker and heartbeat activity settings. Other
profile/schema checks and selected-stage prompt readiness still apply.
See [publication](cli.md#publish-accepted-results) for request compatibility,
frozen drafts and the separate completeness report.

## Where files live

- `conductor.toml` — next to the entry point (frozen exe → next to
  `sys.executable`), **not** cwd. `LLMC_CONFIG` overrides the path (tests /
  advanced use).
- `llm.toml` — same directory as `conductor.toml`. `--llm-config PATH`
  (relative to cwd) replaces the whole profile.
- Relative `[logging].dir` / `[cache].dir` resolve from the
  `conductor.toml` directory. The shared `result/` tree lives there too
  unless `--result2target`.
- `context.toml` written by `init` sits beside `conductor.toml`. A run uses
  `--context` (JSON targets), `context.toml` beside the target, then that
  program file. A missing catalog means no key context. See [cli.md](cli.md).
- CLI paths (`--target`, `--glossary`, `--context`, `--llm-config`) are from cwd.
  Outputs derived from the target (`glossary.json` beside the target,
  `--result2target`, `--cache2target`) are from the target’s directory.
- **Run manifest** (`.toml` with `[[targets]]`): `original` / `draft` /
  manifest-relative `llm_config` / `glossary` resolve from the **manifest
  directory** and must stay inside it. Job fields are set in the manifest
  only (precedence B); session flags `--verb` / `--no-cache` still apply.
  See [cli.md](cli.md#run-manifest-toml).

Loading is strict: unknown sections/keys and wrong types fail with a full
problem list (and a “did you mean …?” hint). Missing keys take schema
defaults.

## String content rules

In `llm.toml`, `[processing].required_content_pattern` decides whether a nonblank string is
eligible; `[processing].mask_pattern` selects protected fragments. Defaults
retain Unicode-letter eligibility and protection of `{0}`, newlines, and
XML-like tags. Empty strings disable the corresponding rule, not the separate
blank-leaf skip. Custom masking replaces the complete default expression.
Each manifest target uses the rules of its effective `llm_config` profile;
omitted keys take schema defaults, independent of other targets.

See [content.md](content.md) for the contract and copyable recipes: letters
only, numeric normalization, HTML/XML, named/positional placeholders,
double/dollar braces, printf, and combined protection.

## Key-context catalog

`context.toml` is authored configuration, validated by `CONTEXT_SCHEMA` in
`schema.py`. `[[rules]]` rows have `name`, `match` (`last` or `path`),
`pattern` (Python regex), `slot`, `priority`, and exactly one of `text` or
`template` (plus optional `value`, which replaces `{value}` in
`[templates.<name>].text`). The first matching rule in file order fills a
slot. `priority` only orders different slots in the prompt.

`init` writes the current suffix catalog. Loading a file does not put
deleted rows back. `check` validates `context.toml` beside the program when
the file exists; a missing file is fine. An invalid catalog on a run exits 2.
An invalid program file on `check` exits 3.

### Existing installations

To retain the former suffix hints, copy
[`examples/context.example.toml`](../examples/context.example.toml) to
`context.toml` beside `conductor.toml`. Running `init` again creates only
files that are not already on disk and prints `Created` or `Skipped` for
each path. Existing files stay byte for byte; `init` does not repair or
merge their contents. `check` still validates whatever is there. No catalog
is silently created or merged during a run.

## Secrets

Prefer `[*.api].key_env` (environment variable name). `[*.api].key` is a
literal fallback. An API key is required for `type = "openai"`; ignored for
`ollama`. Offline `migrate` (including `--dry-run`) and `publish` do not require
credentials. Version example profiles without literals as `*.example.toml`
(see `.gitignore`).

## Validation scripts (profile)

`llm.toml` → `[validation].allowed_scripts` lists script names the reply
validator treats as always allowed for letters (`latin`, `cyrillic`,
`greek`, `arabic`, `hebrew`, `cjk`, `thai`, …). Empty default means **no**
script is unconditionally allowed — set this for your target writing
system. Length limits, `latin_text_policy`, and `save_rejected_replies` stay
in `conductor.toml` `[validation]` (script behaviour, not language pair).

Characters present in the source string or glossary values are always
allowed; so are punctuation / digits / symbols / separators.

`[validation].save_rejected_replies` (default `false`) writes each
content-validator rejection’s full masked reply under
`[logging].dir/rejected/<operation>/` for offline diagnosis. Names are unique
across input files, leaf paths, and repeated attempts; a `.meta.json` sidecar
records the source file, leaf `report_key`, operation, and usage attempt id.

## Paired-tag validation (global)

To check the nesting of supported tags in both stages, add this setting in
`conductor.toml`. It defaults to `false` and requires
`[validation].enabled = true`.

```toml
[validation]
check_tag_nesting = true
```

By default, ordinary openings named `area`, `base`, `br`, `col`, `embed`, `hr`,
`img`, `input`, `link`, `meta`, `source`, `track`, and `wbr` need no closing
tag. To customize them, edit the `void_tags` array under `[validation]` in
`conductor.toml`. The array replaces the whole default list.

```toml
[validation]
enabled = true
check_tag_nesting = true
void_tags = ["br", "ui:separator"]
```

In this example, `<br>`, `<BR>`, and `<ui:separator size="small">` can stand
alone. Names outside the list require a closing tag or an explicit `/>`, as
in `<wbr/>`. Enter bare names such as `ui:separator`, including any prefix.
Standalone names match ASCII letters without regard to case. Paired names
match exactly.

To keep the defaults and add a name, append it to the full array generated
by `init`. Omit `void_tags` to use the defaults, or set `void_tags = []` to
require pairs or explicit self-closing tags for every name.

See [supported tag syntax and masking](content.md#paired-tag-syntax) and
[validation and reuse](pipeline.md#paired-tag-validation).

## Overrides

**JSON `--target`:** priority **CLI > files > defaults**. There are no CLI
flags to override model URL or name — use another `--llm-config`. Run flags
that affect `conductor.toml` (`--verb`, `--no-cache`, `--cache2target`) apply
via immutable `RunOverrides` on a copy of the loaded data.

**Run manifest `.toml`:** job fields (`stage`, `llm_config`,
`glossary`, `context`, `result2target`, `cache2target`) come only from the manifest;
passed job CLI flags → exit 2. Session flags `--verb` / `--no-cache` /
`--dry-run` / `--preview-prompts` / `--preview-path` / `--preview-limit` /
`--preview-output` still apply (`--verb` overrides manifest `verb`). Per-target
fields win over run-level defaults (`target ?? run ?? default`).
Each entry's effective `llm_config` supplies its allowed writing systems for
both translation and verification.

## Stage profiles and sampling

Translation and verification have the same layout: `[<stage>.api]`,
`[<stage>.prompts]` with `system` and `user`, and independent
`[<stage>.sampling.openai]` / `[<stage>.sampling.ollama]` tables.
`api.type` selects one sampling table. A missing setting takes that table's
schema default; values are never inherited from the other transport or stage.
The profile has one translation behavior, with no style/strict selector.
An OpenAI-compatible endpoint can be local or remote; its location does not
select or change sampling.

Both stages default to temperature `0.1`, reply limit `1024`, and `stop=[]`.
Ollama additionally sends `top_p=0.9`, `top_k=40`, `repeat_penalty=1.05` and
`num_ctx=4096`. OpenAI defaults omit `top_p`, `frequency_penalty` and
`presence_penalty`; Ollama defaults omit the latter two penalties.
Every existing logical sampling control remains available in both tables.
The stored defaults of excluded controls remain editable: `top_p=0.9`,
`top_k=40`, `repeat_penalty=1.05`, `num_ctx=4096`, and frequency/presence
penalties `0.0`. OpenAI always filters Ollama-only fields before serialization.

Each table's `omit_parameters` accepts `temperature`, `top_p`, `num_predict`,
`stop`, `top_k`, `repeat_penalty`, `num_ctx`, `frequency_penalty`, and
`presence_penalty`. Listed values remain type/range checked but are absent
from the HTTP payload, prompt preview and effective sampling identity.
An empty list enables the transport's normal selection. Unknown names fail
configuration loading. This is a per-table choice, not a removal of a parameter.

```toml
[translation.sampling.openai]
temperature = 0.1
num_predict = 1024
omit_parameters = ["top_p", "frequency_penalty", "presence_penalty"]

[translation.sampling.ollama]
temperature = 0.1
num_predict = 1024
top_p = 0.9
top_k = 40
repeat_penalty = 1.05
num_ctx = 4096
omit_parameters = ["frequency_penalty", "presence_penalty"]
```

The logical reply-limit name is `num_predict` for both tables. OpenAI sends
it as `max_tokens` or `max_completion_tokens`, selected by
`[<stage>.api].max_tokens_param`. Ollama sends it in `options.num_predict`.
OpenAI drops `top_k`, `repeat_penalty` and `num_ctx`; editing these stored
values does not change its request identity. Changing the inactive table
also leaves request identity unchanged. Actual transmitted values decide hits.

The preflight probe respects exclusions from the active table of each selected
stage. Different effective probe settings are checked independently, even
when endpoint and model are equal.

## Resume

`[resume].save_interval` counts new or changed accepted leaves and discards
of priors that were skipped, rejected, or no longer match the full request
key. The default is **10**. **0** commits only at stage end and on graceful
interruption. Unchanged resume hits do not count or rewrite rows. This
setting is independent of cache auto-save. A discard may be committed
before its replacement exists; a crash then leaves that leaf to be done
again. Failed writes invalidate any fixed bound on unsaved progress. See
[write failures](pipeline.md#resilience) and
[database ownership and lifecycle](pipeline.md#progress-database).

## Heartbeat

`[heartbeat].interval_sec` controls background publication of
`{cache_dir}/progress_state.json` (default `5` seconds). Zero disables the
timer, retaining urgent events only. Start, accepted stop, file/run errors
and final state wake the single writer. Ordinary leaf, file, stage and
activity updates stay in memory and coalesce into the next snapshot.
Urgent requests can also coalesce; this file is a snapshot, not an event log.
There is no leaf-count publication setting.

The timer delay starts after the previous publication attempt finishes.
Slow IO and retries can delay publication; missed periods do not accumulate.
Heartbeat IO runs outside the state lock and leaf processing does not wait
for it. `[resume].save_interval` independently controls accepted-progress
checkpoints. The timer refreshes
`updated_at` and `elapsed_sec` while a request is outstanding, including
retry backoff and the preflight probe. It does not move `leaves_done` or
`last_progress_at`.

`last_progress_at` is the UTC time of the last completed leaf, or `null`
before the first one. `activity` is `processing` or `waiting_api`.
`schema_version` stays `1`. A `conductor.toml` without `interval_sec`
loads the current default of 5 seconds. Migration of released 1.1.4 inputs
resolves omitted seconds against the source default of 30 instead.

A newer `updated_at` means the process wrote a snapshot. Progress is
`last_progress_at`, `progress.leaves_done`, and `activity`. After the run
finishes or is interrupted the file stops changing. A failed run still
ends as `completed` with a non-zero `exit_code`. A write error is a
warning; the run continues. Normal completion waits for the final publication
attempt, including the existing IO retries, then stops the writer even if the
write failed. Forced repeated stop can skip remaining publication and waiting.

## Related

- [cli.md](cli.md) — commands and result layout
- [prompts.md](prompts.md) — what goes into the model
- [pipeline.md](pipeline.md) — cache, validator, resilience


### Exact sidecar context map

The selected `context.toml` is also the optional sidecar map. Add one
`[[leaves]]` row per structural path and slot. `path` is a JSON-array string:
string elements are literal object keys and non-negative integers are array
indices. `[]` addresses a root string. Thus `'["a.b"]'` and `'["a","b"]'`
address different leaves. Duplicate path/slot pairs and invalid paths fail
before inference. Entries need not exist in every input that shares a catalog;
unmatched entries have no effect.

```toml
[templates.referent]
text = "The third-person referent is {value}. Preserve the roles of other participants."

[[leaves]]
path = '["Dialog.Interpolation.Pronoun.Female.ObjectCase"]'
slot = "gender"
template = "referent"
value = "feminine"

[[leaves]]
path = '["dialogues",0,"text"]'
slot = "speaker"
text = "The speaker is masculine; do not reassign the gender of other participants."
```

Map rows accept `path`, `slot`, `priority`, and exactly one of `text` or
`template`, with optional `value`. A mapped slot wins over all regex rules for
that leaf. Regex rules still fill other slots. Exact mappings never inherit
to descendants. For regex rules, local matches win first; then the nearest
ancestor fills remaining slots before more distant ancestors. Inherited hints
receive a parent annotation and reduced priority/confidence. File order breaks
conflicts inside a regex slot; priority orders different slots only.

### Dotted-key and role recipes

The following replaces the default catalog with referent hints, rather than
assuming that a gender marker always describes the speaker. Patterns use
Python `re.search`; use anchors or boundaries when matching whole segments.
`last` sees the actual last key (an entire dotted key for flat JSON); `path`
sees the human-readable dotted/indexed path and cannot distinguish literal dots
from structural separators. Use `[[leaves]]` when that distinction matters.

```toml
[[rules]]
name = "female-referent"
match = "path"
pattern = '(?i)(?:^|[._])(?:noun_)?female(?:[._]|$)'
slot = "gender"
text = "The third-person referent is feminine; preserve the roles of other participants."

[[rules]]
name = "male-referent"
match = "path"
pattern = '(?i)(?:^|[._])(?:noun_)?male(?:[._]|$)'
slot = "gender"
text = "The third-person referent is masculine; preserve the roles of other participants."
```

These patterns cover `.Male`, `.Noun_Male.134`, and
`Dialog.Interpolation.Pronoun.Female.ObjectCase`. A different project may use
speaker hints instead; role labels are authored text, not inferred semantics.
The final context texts affect cache/dedup identity; exact map paths do not.
A resource path joins that identity only when `{RESOURCE_KEY}` substitutes it
into the user prompt.

## Upgrading from 1.1.4

Use `migrate --target PATH --dry-run` to check the selected upgrade, then repeat
without `--dry-run`. The command converts configurations/manifests together with
compatible accepted progress and reconstructible cache entries. Do not manually
clear caches or replace accepted progress to upgrade.
`init` creates missing current templates; it does not convert existing files.
Both migration modes work without API credentials and make no endpoint probes,
even with preflight enabled. Other profile and schema checks still apply.

The explicit migrator preserves each legacy branch as a separate profile:
`translation.prompts.style` or `.strict` becomes `translation.prompts.user`;
`verification.prompts.edit` becomes `verification.prompts.user`. Combine the
old branch sampling with its shared values into both transport tables, resolving
missing settings against released 1.1.4 defaults. Preserve old `stop` and
`omit_parameters`, including an absent old exclusion list resolving to `[]`.
Never apply the new-init sampling, language markers or empty writing-system
example to migrated profiles. Resolve manifest `strict` per target (including
explicit `false`) before removing the field and rewriting `llm_config`.

Request-key version 6 removes mode from leaf and file identities for both
stages. Compatible state requires explicit mapping using full old and new
request contexts, with collision/conflict checks; equal input strings or short
fingerprints do not prove compatibility. SQLite remains authoritative and old
copies must be retained for recovery. No automatic old-key fallback is provided.

Review-package version 2 uses the new identities. Old packages are not migrated:
import pending edits with the old release before upgrading, or re-export and
transfer edits afterward. Accepted corrections must be carried by state migration;
last-import undo is reset with a warning and a recoverable original snapshot when
legacy accepted state is converted. A mixed current/legacy manifest that only
converts configuration retains the current database and its existing undo.
Pending cache cleanup obligations survive the undo reset. The selected cache
documents are checked for revoked writes before conversion; obligations for
other or unavailable directories retain their original identities for later
reconciliation. See [selection, profiles and recovery](cli.md#explicit-upgrade).

Supported accumulated work is the SQLite v2 format used by released 1.1.4,
including rows previously imported from pilot indexes. Prepare older SQLite
schemas and standalone pilot indexes with the old release first. Unchanged
source inputs and recoverable effective requests are required; missing optional
component digests do not prevent migration when full keys can still be proved.
Unprovable accepted work blocks the entire selected set. Cache-only entries
without matching selected request inputs are reported and retained in original
backups. Enabled-cache conversion retains their original entries too; a later
ordinary cache load/save may discard old-version entries under normal cache
policy. Disabling the cache skips its files entirely.

Source heartbeat seconds are preserved explicitly (omitted seconds resolve to
30, not the new default 5). Migration removes `heartbeat.interval` and reports
the removal of an active leaf publication trigger, including an omitted legacy
trigger that used its source default. Zero seconds always becomes urgent-event-only
publication, even for an old leaf-only setup; no period is selected interactively.
This conversion also applies when the LLM profile has already been upgraded.
The conductor decision is made for the complete selected set before runtime
profiles are constructed; target order does not select defaults. An explicit
legacy `interval` identifies a conductor to convert. Without it, an explicit
`interval_sec` is preserved, including the conductor's bytes, even while legacy
LLM profiles are converted. If both keys are absent, all-legacy profiles select
the source default 30; all-current profiles retain the current default 5 and
the conductor's bytes. A mixed set with neither key is ambiguous and exits 2
before writes. Declare `--source-version 1.1.4` only for a legacy conductor, or
set its intended `interval_sec` explicitly. The source declaration resolves
omitted legacy seconds to 30 without converting current LLM profiles backward.
An all-legacy profile selection or explicit source declaration also reports
the removed source-default leaf trigger when seconds are explicit and the
conductor's bytes remain unchanged.

Provider type case and credential fallback follow the released loader. An
environment key containing non-whitespace characters takes precedence; a blank
environment key falls back to the literal key. Stored values are preserved and
the OpenAI Authorization value is stripped only when constructing the header,
as before. One command-local environment snapshot is used for both sides of
the comparison. No credential values or hashes are included in diagnostics.
Windows environment-variable lookup remains case insensitive in that snapshot.
See [release coordination](https://github.com/Necrofox/llm-conductor/issues/41).
