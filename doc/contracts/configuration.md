# Configuration and job resolution, version 10

The four managed TOML document roles use root `schema_version = 10`.
They are `conductor.toml`, the selected profile (default `profile.toml`),
`context.toml` and a job manifest. The filename of a custom selected
profile does not determine its format or require a rename.

[configuration-v10.schema.json](configuration-v10.schema.json) specifies
the parsed TOML shapes, all field types, defaults and closed choices.
Select the definition `conductor`, `profile`, `context` or `manifest`
by the document's role. Defaults are the effective values for omitted
keys, not a feature of schema validators. An omitted section takes all
its section defaults. Reject unknown keys, incorrect types and unsupported
versions, including booleans in integer fields. TOML has no null value.
Type and value checks are mandatory even for unselected stages.
Finite numbers only. Real fields accept integers and normalize to
finite real values; integer fields require TOML integers.

The API protocol is case-insensitively resolved to `ollama` or `openai`;
log level is resolved to the existing uppercase choices. The endpoint
and model must be nonempty. Resolve `api_key_env` against the effective
environment, use its untrimmed value when nonblank, otherwise use the
literal api_key (empty becomes absent). OpenAI sends a trimmed Bearer
credential if present. Require credentials only for operations that
can call that endpoint. Offline migrate, review and export do not
require them. Sampling is selected by the endpoint protocol; profiles
are complete units. A stop list for an active OpenAI endpoint has at
most four entries. Unknown omit_parameters names are errors; wire
field names remain provider-specific. Preserve the existing admitted
sampling ranges and positive token/context limits.

`max_attempts` includes the first attempt and is at least one.
`large_file_threshold_mib` uses binary MiB. Relative logging/cache
configuration directories are anchored beside the selected conductor.toml.
`resume.save_every_changes = 0` keeps the existing end/explicit
commit behavior. `heartbeat.interval_seconds = 0` requests urgent-event
publication only; default is 5. Zero cache save frequency disables
periodic saves. Positive cache size/expiry and required operational
limits are checked independently of whether that command uses them.

In the profile, `[content].include_pattern = ""` admits every nonblank
string by default. Compile nonempty include/protect expressions using
the existing regex semantics (regex VERSION0). Whitespace-only strings
skip inference. Empty protect_pattern disables masking. The default
protect expression preserves numeric placeholders, LF and tags.
The profile validation master is true by default, with optional length,
scripts and tag_nesting groups disabled. Their fields retain their
allowed ranges and allowed scripts/Latin policy. Validate void tag
names with the existing XML-like name rules and case normalization.
The diagnostic rejected-response save switch belongs to conductor logging.

## CLI and precedence

The command tree is:

```text
llm-conductor [--config PATH] init
llm-conductor [--config PATH] validate
llm-conductor [--config PATH] run --job PATH [--stage transform|refine|all]
llm-conductor [--config PATH] export --job PATH [--stage transform|refine|all]
llm-conductor [--config PATH] review export --job PATH --package PATH
llm-conductor [--config PATH] review import --job PATH --package PATH
llm-conductor [--config PATH] review undo --job PATH
llm-conductor [--config PATH] migrate [--job PATH ...]
```

The global conductor resolution is explicit --config before the subcommand,
then LLMC_CONFIG, then conductor.toml beside the entry point. Relative
CLI and environment paths resolve from the invocation working directory.
Relative manifest paths resolve from the manifest directory. The default
profile and context fallback beside the conductor use the whole chosen
file. Selection is explicit profile > manifest per-job profile > manifest
common profile > default. For JSON input use explicit profile > default.
Context/glossary select the applicable explicit override, per-job
manifest binding, common manifest binding, file in the job directory
and the applicable program fallback (context only). No implicit merge.
The manifest input/draft/context/glossary/profile paths use existing
relative containment rules. Absolute, drive-rooted and escaping paths
are refused for these manifest input references. Explicit work/cache
paths may be absolute or relative. A job identity is unique after
portable relative-path and filesystem ownership/alias checks.

A manifest has common `work_dir, cache_dir, profile, context, glossary,
stage, log_level` fields as applicable and nonempty `[[jobs]]` entries
with input and optional draft/profile/context/glossary/stage.
Per-job fields override corresponding common values; common work/cache
locations apply to the entire manifest. Explicit draft selects
independent refine and must have the complete compatible JSON structure.
An entry with draft must omit its own stage, as in the released
manifest. Its independent refine choice overrides the common stage.
Transform and refine are independent recorded stages. Choice all means
both applicable stages, not a stored stage name.

For run with a manifest reject CLI --stage, --profile, --glossary,
--context, --work-dir and --cache-dir, because the manifest owns those
bindings. Session flags --resume, --log-level, --no-cache, --dry-run and
preview controls remain applicable. Review/export/migrate preserve the
agreed command-specific restrictions; file/stage filtering for review
export restricts selection only. An omitted filter dimension is
unrestricted. Repeatable --file uses exact case-sensitive portable
relative_path; repeatable --stage accepts transform/refine.

Preview output is selected independently with --preview-requests
(stdout) or --preview-output PATH (JSONL); either or both can be used.
--preview-path JSON is repeatable exact typed structural matching and
--preview-limit N is nonnegative and run-wide, zero selects no records.
Filters require a preview sink. Preview filters never change processing
selection. Run still executes unless --dry-run was selected.
Review import --json and/or --preview-output require --dry-run.

The command-specific options are:

| Command | Additional options |
| --- | --- |
| init | Global configuration selection only |
| validate | --profile |
| run | --stage, --profile, --context, --glossary, --work-dir, --cache-dir, --log-level, --resume, --no-cache, --dry-run, --preview-requests, --preview-output, --preview-path, --preview-limit |
| export | --stage, --profile, --context, --glossary, --work-dir, --log-level, --details |
| review export | --profile, --context, --glossary, --work-dir, --log-level, --file, --stage (repeatable filters) |
| review import | --profile, --context, --glossary, --work-dir, --log-level, --dry-run, --details, --json, --preview-output |
| review undo | --work-dir, --log-level, --dry-run, --details, --no-cache |
| migrate | --profile, --context, --glossary, --work-dir, --cache-dir, --source-version, --dry-run, --no-cache |

The job selectors above are subject to manifest ownership of common
and per-job bindings. CLI --log-level takes precedence over manifest
log_level and conductor logging.level. After conductor bootstrap,
command file operations use limits.file_operation_timeout_seconds and
limits.large_file_threshold_mib. Manifest and context TOML accept an
initial UTF-8 BOM. Conductor and profile TOML retain strict UTF-8 parsing.
Filesystem paths require nonblank text without NUL characters. Invalid
context and content regular expressions, including expressions that
exceed compilation limits, are configuration errors.

Default work root is `result/<input or manifest name>/` beside conductor.
Cache root defaults to the resolved cache.dir. An explicit work_dir
selects another work. Work and cache locations are independent and
verified against ownership, aliases, protected inputs and locks.
The checks distinguish planned file destinations and directories, including
file ancestors of future outputs. Active managed views and lock paths
must preserve their physical locations within the resolved roots.
Existing historical views, retained databases and cache evidence remain
protected within the selected locations, including filesystem aliases.
Work, cache, review packages and explicit preview outputs are checked
against enclosing foreign work roots. Pending migration guards protect
the selected destination at its explicit and resolved addresses.
Existing default context and glossary files are also protected when
the job selects another resource.

Final export, review export/import and review undo dry-run require no
cache access or cache locks. Actual review undo uses the applicable
cache policy and --no-cache switch. Configured cache locations remain
reserved for external package and preview destinations. Run --no-cache
and a disabled conductor cache likewise skip cache artifact checks.
See [Artifact inventory](artifacts.md).

## Context catalog

The init catalog contains schema_version and inherited_prefix with no
rules/overrides/templates. Rule `name`, `match_on` and `slot` are required.
Rule names are unique. `pattern` is a string with default `""`, which
is the empty regex matching any eligible subject. A whitespace-only
pattern is a literal regex with its normal matching behavior.
match_on=key matches the final segment of the current path when it is a
string key. A final array index cannot match a key rule locally; a matching
parent key contributes its inherited hint through the ordinary ancestor scan.
match_on=path matches the human structural path.
Compile regex rules with the existing path-matching semantics.
Each rule or override has priority (default 0) and exactly one
nonblank instruction text or valid template name (and optional value).
The default value is the empty string. Template body substitutes the
literal `{value}` once per occurrence. A textual instruction ignores
the value field and cannot also select a template. A template expansion must yield
a nonblank instruction. Preserve all decoded text and whitespace in valid
native instructions.
Exact overrides use typed key_path arrays, with root [] valid.
Reject duplicates for the same typed path and slot.

## Source mappings

[configuration-field-map.json](configuration-field-map.json) lists
v1.1.5 fixed setting paths and v10 destination field paths. Process
source v1.1.4 using the frozen release schema and its style/strict
translation branches first, producing explicit 1.1.5-equivalent profiles
in the conversion plan. Preserve both source branches, source selection
in legacy manifest strict fields (explicit false overrides inherited
true), edit prompt, shared sampling settings and branch-specific
sampling. This is the existing fixed transition, with no intermediate
publication to disk. v1.1.4 heartbeat defaults interval=100 and
interval_sec=30; remove the leaf trigger and preserve the effective
source timer. Report the removed leaf trigger if it was active. The
1.1.5 schema has no leaf trigger. Its absent timer resolves to five
seconds and an explicit zero preserves urgent-event-only publication.

The 99 fixed mappings cover 22 conductor settings that stay in the
conductor, six validation settings that move into the profile and 71
settings from the released model document. The two derived validation
switches and the document versions are additional fields. Keep the
released system and user text available to the prompt compiler. Resolving
settings alone establishes neither prompt readiness nor request equality.

Normalize the protocol and log level using the released reader. Retain
both the literal key and its environment variable name. Resolve the
effective key on a single environment snapshot, with the literal fallback
when the variable is absent or blank. Never serialize the resolved
environment value. Resolve log and cache directories relative to the
conductor. The large-file threshold keeps the same binary MiB count.

Convert v1.1.5 settings from effective source defaults, including
unselected transport sampling tables. Stage tables translation and
verification become transform and refine. Remap names in omit_parameters
using the same logical names as the destination schema. This includes
`num_predict` → `max_output_tokens`, `num_ctx` → `context_window_tokens`
and `stop` → `stop_sequences` in both the tables and the exclusion lists.
Clamp legacy
max_retries below one to max_attempts=1. Preserve all effective source
validation policy: master enabled value, ratios/slack, length.enabled=true,
scripts.enabled=true (both checks were part of the source master policy,
including an empty allowed_scripts list), nesting enabled from the source option, original
void_tags and Latin policy. Source validation values must not silently
inherit the new opt-in group defaults. Copy content regexes explicitly
to preserve legacy eligibility/protection. The released
`validation.save_rejected_replies` becomes `logging.save_rejected_responses`
in the conductor.

Convert context match=last to match_on=key, preserve path matching and
rule order, convert legacy leaves.path encoded structural JSON to
overrides.key_path arrays, preserve exact duplicates rejection.
Preserve the exact released pattern, including its omitted empty default
and whitespace-only values. Resolve source names, slots, match selectors
and template selectors using released trimming. When direct text is
selected, use its released trimmed value and clear a whitespace-only
unused template selector to the empty string. An unused `value` may
be preserved as data and has no effect on a direct instruction. When a
template is selected, preserve its actual rendered source instruction,
including the source's final trim, using explicit text where required.
Source instruction trimming and inherited prefix behavior must be
preserved through source-aware conversion. Write the inherited prefix
`(inherited from parent) ` explicitly for migrated catalogs. The
new default is empty. The 15 dynamic mappings cover eight rule fields,
six override fields and one text field per named template. Decode each
path once. The root `[]`, the index `[0]` and the string key `["0"]` are
distinct. Detect duplicate path and slot pairs after source normalization.

Reparse the exact UTF-8 output before publication. Require equal types and
values at every level, including array elements. Reject nonfinite numbers
and ambiguous conversions such as an integer becoming a boolean. Check
the resulting documents with the native readers. Existing valid native
documents retain their original bytes.

Convert manifest verb→log_level, targets→jobs, original→input,
llm_config→profile, result2target→work_dir, cache2target→cache_dir,
translate→transform, verify→refine. Legacy true result2target and
cache2target become relative `result` and `cache` respectively; false
retains default resolved location by omission. Existing custom profile
names remain usable. Rewrite old command names/options only in the
documented CLI migration guidance for external scripts.

## Init/readiness

New init writes only absent current-format documents and performs no
probes or model calls. The schema contains the four exact language-neutral
system/user template defaults including one final LF each. The new
context catalog is empty. Generation and schema validation share the
implementation declarations in schema.py when wired into the native
configuration task.

Validate is full-profile readiness, including both stages and SQLite
runtime. It lists all incomplete setup fields/reasons and exits 3.
Run/dry-run validate the entire TOML schema, then check only the
required stages and dependencies for that selected job. Transform-only
can work while the refine task marker remains in the profile.
Independent refine with a valid frozen draft can work while transform
is unconfigured. Export/review check required prompts and dependencies
for their selected data. Init and migrate can create/preserve an
incomplete template; source request conversion and accepted-work proof
cannot hide unresolved setup markers or claim ready requests.

Original and frozen-draft JSON must have a non-null root, finite numbers
and valid Unicode scalar values in keys and strings. Nested null values
and other supported JSON root types remain valid. Duplicate object keys
use the last value; a dry-run emits a warning for each affected file at
the effective console log level. The plain readiness output lists the
effective work and cache locations, cache participation, log level and
each entry's input, stage, profile, context, glossary and draft. It
displays resource paths without credential values or authored prompts.

### Native configuration and job preparation

The versioned declarations in `schema.py` are shared by the native
configuration readers and the template renderer. See the
[example profile](../../examples/profile.example.toml),
[empty context catalog](../../examples/context-v10.example.toml),
[job manifest](../../examples/job-manifest.example.toml) and
[example input](../../examples/tickets.example.json).

After the native pipeline is connected, this example can be checked with
the job-specific readiness command:

```text
llm-conductor --config conductor.toml run --job examples/job-manifest.example.toml --dry-run
```

The manifest selects transform only, using its complete profile and
context catalog. `validate --profile examples/profile.example.toml`
reports the unfinished refine task with exit 3. The selected transform
dry-run checks job readiness without an endpoint probe or work write.

During development integration, the native parser, readiness, request
preparation and stdout payload preview are tested independently of persistent
writers. A native mutating command requires the production identity, state and report components;
the currently connected released pipeline remains available until the
coordinated command cutover. The versioned and released file formats have
separate immutable configuration and path ownership boundaries. Existing
released-source fixtures remain unchanged.
