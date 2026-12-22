# Request preparation and identity, version 10

## 1. Authoring grammar

The system and user strings are separate. Only the user template has
dynamic syntax. Parsing occurs before any data is inserted. A literal
string inserted by a token is never parsed again. Preserve all decoded
characters, including leading and trailing spaces and LF or CRLF.

The reserved textual tokens are:

| Token | Decoded value |
| --- | --- |
| `{TEXT}` | Protected current-stage input, with boundary whitespace separated as in content processing |
| `{CONTEXT}` | Selected context instructions joined by ASCII `; ` |
| `{GLOSSARY}` | Selected glossary pairs formatted as `term = value` and joined by ASCII `; ` |
| `{ORIGINAL_TEXT}` | Protected reference original, retaining its boundary whitespace (refine only) |
| `{KEY_PATH}` | Human structural path display, as specified below |
| `{REQUEST_PREFIX}` | Exact literal prepared prefix at the selected address |

The grammar is case-sensitive. Braces that do not form reserved syntax are
literal. The following grammar describes reserved constructs; literals are
scanned left to right with escaped reserved constructs recognized first.

```ebnf
template     = { literal | escaped | token | section } ;
token        = "{" text_name "}" ;
section      = "{#" condition "}" template "{/" condition "}" ;
condition    = subject { "|" subject } ;
subject      = "CONTEXT" | "GLOSSARY" | "ORIGINAL_TEXT" | "ORIGINAL_IS_MASKED" ;
text_name    = "TEXT" | "CONTEXT" | "GLOSSARY" | "ORIGINAL_TEXT"
             | "KEY_PATH" | "REQUEST_PREFIX" ;
escaped      = "{{" text_name "}}" | "{{#" condition "}}" | "{{/" condition "}}" ;
```

In an escaped construct, remove one outer brace at each end and emit the
literal reserved construct. For example, `{{TEXT}}` emits `{TEXT}` in either
authored field. The system field decodes escapes as static text; active
dynamic constructs there are configuration errors. The actual sent system
string also follows the provider's existing empty/blank message policy.
Section closing conditions must match the opening literal condition
exactly, including order. Conditions may nest; there is no else, loop,
or expression evaluation. Empty, duplicate or unrecognized subjects in
a section condition are configuration errors. An unterminated or mismatched
reserved section is a configuration error. Text with other brace
sequences remains literal, such as a JSON example or `{0}`.

Each condition name is true if the corresponding text is nonempty
(comparison with the empty string, without trim), or if its predicate
is true. The section body is emitted when any listed subject is true.
`ORIGINAL_IS_MASKED` is a predicate only. It is true when the actual
reference original's replacement map contains at least one entry.
Missing, empty or whitespace-only originals give false. Literal strings
looking like protection markers do not establish this predicate.
Original-related tokens and conditions are refine-only.
`{ORIGINAL_IS_MASKED}` as a textual token is invalid; the predicate
is valid only in a section condition. Authored section delimiters
with unknown conditions are diagnosed as invalid templates.

Readiness rejects unresolved setup markers `<TRANSFORM_TASK>`,
`<REFINE_TASK>`, `<SOURCE_LANGUAGE>`, and `<TARGET_LANGUAGE>` in
authored system or user prompts. It rejects dynamic constructs in the
system prompt and requires at least one active, unconditional `TEXT`
token in the user template. An escaped token or a token inside a
conditional body cannot satisfy this last requirement. Multiple
occurrences of an active textual token produce `repeated_marker` and
all are substituted. Selected context/glossary without the matching
token produces `unused_context`/`unused_glossary`; an explicitly
prepared prefix with proved dependencies counts as their use.
Readiness precedes probes, model calls and even all-cache/resume paths.

Boundary whitespace is extracted from the current input before masking;
only the core is submitted as TEXT. Restore protected fragments and
boundary whitespace on the response. A blank current input is skipped.
For a reference original, apply the same masking rules to its core and
join the original prefix, masked core and suffix. An absent, empty or
whitespace-only original gives an empty ORIGINAL_TEXT block. Context
selection uses the current key/path, first matching rule per slot,
exact overrides before regex matches for their slots, and stable
descending priority between slots. Exact overrides do not inherit.
For `match_on=key`, the current path's final segment must be a string;
array indices retain ordinary ancestor matching and inherited provenance.
For each inherited selected instruction prepend `inherited_prefix` once.
Glossary matches use the original when a string original exists in
refine; otherwise use the current input. Terms match case-insensitively
using Unicode word-boundary lookarounds, in glossary file order.

No automatic headers, punctuation, trimming or separators surround
substitutions. The authored template includes any such formatting.
When the value is empty a plain token inserts the empty string; only
its surrounding conditional section can omit authored wrapping.

KEY_PATH display joins string segments by dots and appends integer
indices as `[n]`; the root is `root`. The string is for prompt and
human diagnostics. All storage and catalog paths use typed JSON arrays.

## 2. Prepared prefix catalog

The file is `work_dir/request_prefixes.jsonl`, UTF-8 JSONL, one object
per line separated by LF or CRLF. A bare CR separator is invalid.
The first object is the single `request_prefix_catalog`
header with the native `owner_digest`. Each subsequent
`request_prefix_binding` associates source, context, glossary and
content digests with exactly one (relative_path, stage).
Each `request_prefix` associates one prefix and its digest with exactly
one (relative_path, stage, key_path). Binding records precede their
prefix records. A prefix cannot be used without its binding.

The address is scoped to the work owner. There is no basename, stage,
or textual-path fallback. Duplicate headers, bindings or records
are errors, including exact duplicate values, diagnosed as prefix_duplicate.
A missing or noninitial header is prefix_invalid_address. A prefix with
no preceding binding is prefix_missing. A real index such as 0.0,
bool or negative integer is prefix_invalid_address, before lookup.
Empty prefix is a valid record. Missing record is an error. Verify every required selected
address, owner and live binding before any model calls or mutation of
accepted state. Corrupt prefix bytes, invalid version/path or stale
dependencies refuse the selection. Catalog producers can include valid
unused entries; extra entries cannot silently satisfy other addresses.
The loader uses the native schema and one index per invocation. Duplicate
JSON object member names and malformed physical JSONL lines are rejected.
An unsupported strict integer schema version is diagnosed before validating
the other fields of an unambiguous JSON object. The native file identity is
an exact slash-separated UTF-8 path without empty/dot/drive components,
literal backslash or C0 control characters.

Only a profile with active REQUEST_PREFIX uses the catalog. A refine
prefix intended for future draft variations must have a known original
and independently proved prefix that is invariant across that draft
input. The current TEXT and full request still require independent
proof once the draft exists. Source archives and source renderers are
used by migration to prepare/prove inputs. Native request preparation
uses only native profile/content/context/glossary, dependency checks
and literal prefix lookup. It never implicitly recompiles historical
prompts for unknown inputs.

## 3. Canonical serialization and SHA-256 domains

Native identity values are 64 lowercase hexadecimal characters. They
are SHA-256 digests and have no algorithm prefix. The following
specification defines the exact input bytes. Hash version is 10,
independent of file format versions.

Define C(v) as the UTF-8 encoding of a compact JSON representation:
equivalent to Python 3.11+ `json.dumps(v, ensure_ascii=False,
sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')`.
Object keys are sorted by Unicode code point. Arrays preserve order.
The JSON material must use actual JSON types (no `default=str`);
reject nonfinite numbers and invalid Unicode surrogates. No BOM,
trailing newline, text trimming, Unicode normalization, line-ending
conversion or escape of non-ASCII Unicode is applied. JSON escaping
uses the prescribed representations for quote, backslash and
control characters. Parsed strings with different escape spelling
have the same material. Integer and real source JSON values retain
their parsed numeric representation. For effective numeric
configuration fields, convert the value to its specified numeric
type first (real fields to finite floats, normalize -0.0 to 0.0);
equivalent effective settings share the same material.

For compound identities write H(domain, v) =
SHA256(C([domain, 10, v])). Domain names below are literal ASCII strings.
Array position is significant. An absent optional value is omitted
from an object where absence is meaningful; a required nullable field
is present with JSON null. Empty array, empty map, null, empty string
and an absent mapping entry are distinct. All materials are constructed
from resolved structured data, with explicitly represented absence
for dependencies that may be missing.

| Domain | Exact material v |
| --- | --- |
| `source` | Parsed original JSON tree, including keys, nonstrings and array order |
| `leaf_input` | Unmasked current stage input string, including boundary whitespace |
| `leaf_output` | Restored accepted/output leaf string, including boundary whitespace |
| `output_tree` | Parsed complete derived output JSON tree, including keys, nonstrings and array order |
| `content` | Object with effective `include_pattern`, `protect_pattern` and `mask_format_version` (10) |
| `context` | Null for no selected catalog; otherwise resolved object `{inherited_prefix,rules,overrides,templates}` described below |
| `glossary` | Null for no selected glossary; otherwise array of two-element string arrays in file order |
| `request` | Object `{stage,protocol,endpoint,payload,input_text,content_digest}`, defined below |
| `stage` | Object `{stage,protocol,endpoint,model,system,prompt,sampling,content_digest,source_digest}`, defined below |
| `request_component` | Array [component name, effective component value] |
| `stage_component` | Array [component name, effective component value] |
| `owner` | Object `{job_kind,job_path,work_dir}` with actual canonical absolute path spellings |
| `refine_dependency` | Object `{input_kind,input_digest,draft_digest}`; draft_digest is null for accepted transform, source digest of the parsed explicit draft for frozen draft |

The raw prefix_digest is SHA-256 of exact decoded prefix UTF-8 bytes.
Snapshot, backup, prepared artifact and external-file precondition
digests are SHA-256 of exact file bytes, with absence represented
separately as null. They are distinct in purpose from canonicalized
source tree digests. Source and target evidence cannot be substituted
for one another on the basis of an old truncated/MD5 value.

### Context canonical material

A resolved non-null context catalog is an object containing exactly
`inherited_prefix` (string), `rules` (array), `overrides` (array),
and `templates` (map). Normalize schema defaults and expand template
references to their effective text for rule/override records. Preserve
the raw decoded text of each effective instruction and prefix.
Each rule material has `name,match_on,pattern,slot,priority,text`;
each override has `key_path,slot,priority,text`. Maintain authored
rule order and override array order, since stable selection and
equal-priority ordering can affect a request. Templates map names to
resolved template text; mapping key order alone is irrelevant.
Absent catalog is null; a selected empty catalog has empty arrays/maps
and the effective inherited_prefix. Glossary absence is null, while a
selected empty glossary is []. For glossary, pair order is always
preserved; sorting term keys would silently change the catalog proof.

### Request and stage material

The native request payload is the actual prepared provider JSON body
with generation-relevant fields; remove Ollama's top-level keep_alive
from its identity projection (it controls connection/model residency).
Use the actual protocol, model, ordered messages and supported transmitted
sampling options, including the selected token-limit wire field and
stop order. Unsupported, omitted or non-sent parameters do not enter
this projection. No credentials, authentication headers, retries,
timeouts, diagnostic switches, work paths or validation fields enter it.
Endpoint is the exact effective API endpoint string, distinct from
credentials and never printed from identity material in diagnostics.
Input_text is the unmasked input string. Content_digest is H(content,
effective content rules), not the active response policy.

The stage material uses the effective generation settings before
leaf-specific insertion: model, effective transmitted system string
(null if not sent), authored user prompt, effective sampling wire object
(Ollama options or OpenAI sampling fields, without keep_alive), endpoint,
stage, protocol, content digest and source digest. Context and glossary
selection that affect a leaf join the full request through its actual
payload. Prepared prefix text also joins the actual request. File/path
addresses are not request material on their own; a substituted KEY_PATH
is already part of the payload.

For component diagnostics compute H(request_component, [name,value])
for `protocol,endpoint,model,system,prompt,sampling,content,input_text`
using effective protocol, endpoint, payload.model, sent system string
or null, complete prepared user string, sampling wire object,
content_digest and unmasked input respectively. Stage components use
H(stage_component, [name,value]) for each stage material field. They are
full hashes used for diagnostics, while the full request/stage digest
decides identity.

Validation alone, including master/group switches, scripts, ratios and
tag policy, changes neither request_key nor stage_fingerprint. There is
no validation fingerprint for reuse. Every fresh, saved, cache,
deduplicated or imported candidate is evaluated under current applicable
validation before it becomes eligible. Master enabled checks protected
fragment integrity independent of optional groups. Disabled master
retains data type, transport/format, identity and provenance checks.
Length uses the current stage input with the existing boundary-whitespace
handling; reject output exceeding input_length * max_ratio + extra_chars.
Malformed input nesting diagnoses and disables that nesting check for the
leaf while retaining others. Compare restored protected fragments for saved
answers; do not require raw model markers in unmasked text.

Cache and accepted-state proof requires full key, actual stage input,
source/stage compatibility and eligibility. Reject a known ineligible or
unproved candidate, search remaining sources and generate only if the
command allows it. Candidate rejection alone does not count as an HTTP
attempt or degraded-leaf event. A warning-only finding is not rejection.
