# Prompt authoring

Prompts live in `[translation.prompts]` / `[verification.prompts]` of
`llm.toml` (multiline `'''…'''` literals are stored byte-for-byte). The
**language pair is named only in those texts** — see [concepts.md](concepts.md).

## What the model receives

Each JSON string is its own request:

| Role | Source |
|---|---|
| `system` | `[translation.prompts].system` or `[verification.prompts].system` |
| `user` | Stage user prompt (`user`) with injected blocks **plus the leaf string concatenated with no separator** |

End the user prompt so the leaf follows cleanly, usually with a labelled
newline:

```text
...\nText to translate:\n
```

Without that boundary the instruction and the payload blur together.

## Native v10 prompt templates

The [v10 request contract](contracts/requests.md) defines the development
profile format. The native request builder and read-only preview are available
in development integration. The released pipeline described elsewhere on this
page continues to use its existing prompt format until the native cutover.

Place the current stage input explicitly in `[transform.prompts].user` or
`[refine.prompts].user`. Each user template needs an unconditional `{TEXT}`.
Choose the labels, punctuation and line breaks in the authored template.

Two identical requests at different JSON paths can share a request key.
If the template includes `{KEY_PATH}`, the rendered path becomes part of
the provider message. Different rendered paths then produce different keys.
The same rule applies to inserted context, glossary text and prepared prefixes.
Each recipient still applies its own [validation policy](configuration.md#native-response-validation).

| Marker | Inserted content |
| --- | --- |
| `{TEXT}` | Protected current input, source for transform or draft for refine, with outer whitespace peeled. |
| `{CONTEXT}` | Selected instructions joined with `; `. |
| `{GLOSSARY}` | Matching `term = value` pairs joined with `; ` in glossary file order. |
| `{ORIGINAL_TEXT}` | Independently protected reference original, including its outer whitespace. Refine only. |
| `{KEY_PATH}` | Human-readable structural path, for example `items[0].text` or `root`. |
| `{REQUEST_PREFIX}` | Literal prepared prefix for this work, stage and exact structural address. |

An empty substitution inserts an empty string. Optional sections remove their
whole authored body when their condition is false, including labels and line
breaks placed inside the section.

```toml
[transform.prompts]
user = '''
Write a concise support ticket title.
{#CONTEXT}Context: {CONTEXT}
{/CONTEXT}{#GLOSSARY}Glossary: {GLOSSARY}
{/GLOSSARY}Text: {TEXT}
'''
```

`{#CONTEXT|GLOSSARY}...{/CONTEXT|GLOSSARY}` emits its body when either
value is nonempty. Nested sections are allowed. The closing condition must
match the opening condition exactly, including subject order. Whitespace-only
prepared values count as nonempty. Empty, repeated or unknown condition
subjects, mismatched delimiters and conditional-only `{TEXT}` are readiness
errors. The recognized section subjects are `CONTEXT`, `GLOSSARY`,
`ORIGINAL_TEXT` and `ORIGINAL_IS_MASKED`.

For refine, the predicate `ORIGINAL_IS_MASKED` is true only when preparing
the reference original produced actual protected-fragment replacements.
Use it for an optional explanation about the reference markers.

```toml
[refine.prompts]
user = '''
Check the draft and return it unchanged if it already meets the task.
{#ORIGINAL_TEXT}Reference: {ORIGINAL_TEXT}
{/ORIGINAL_TEXT}{#ORIGINAL_IS_MASKED}Reference marker numbers may differ from the draft.
{/ORIGINAL_IS_MASKED}Draft: {TEXT}
'''
```

The predicate is a section condition, and both original-related constructs
are refine-only. A missing, empty or blank original has empty reference text
and a false predicate.

Double braces escape recognized syntax. `{{TEXT}}` emits the literal `{TEXT}`,
and `{{#CONTEXT}}` emits the literal `{#CONTEXT}`. Static system prompts also
decode escapes. Active dynamic constructs in system prompts are configuration
errors. Other braces such as `{0}` and ordinary JSON examples retain their
literal meaning. Inserted text, context, glossary, reference original and
prepared prefixes are never interpreted again as authored syntax.

Readiness checks unresolved task or language setup markers, active markers,
stage restrictions and the complete section grammar before request handling.
Duplicate active markers substitute all occurrences and emit `repeated_marker`.
Selected context or glossary without its marker emits `unused_context` or
`unused_glossary`. A verified prepared prefix satisfies that resource usage.
Warnings alone leave the command successful.

### How a released prompt carries over

The internal migration planner reads the released fields before interpreting
v10 syntax. For example, the following task names a resource and includes
the literal word `{TEXT}`.

```toml
[translation.prompts]
user = "Keep {TEXT} for {RESOURCE_KEY}.{LINGUISTIC_CONTEXT}{GLOSSARY}\nInput "
```

Its ordinary v10 equivalent makes the wrappers and final input explicit.

```toml
[transform.prompts]
user = "Keep {{TEXT}} for {KEY_PATH}.{#CONTEXT}\n[LINGUISTIC CONTEXT]: {CONTEXT}.\n{/CONTEXT}{#GLOSSARY}\n[GLOSSARY DEFINITIONS]: {GLOSSARY}.\n{/GLOSSARY}\nInput {TEXT}"
```

The final space after `Input` belongs to the task. With neither hints nor
matching glossary entries, both optional blocks disappear. Repeated released
anchors use their last occurrence. A lone context or glossary anchor receives
both blocks in that order. Literal v10 constructs in either field retain their
original meaning through escaping. The native renderer inserts data once.

For refine, the reference keeps its own boundary whitespace. The extra
reference note appears only when masking actually replaced part of the
original. Text that merely looks like a numbered marker does not trigger it.

**An incomplete task stays incomplete.** Check the reported stage and field
for setup markers such as `<TARGET_LANGUAGE>`. Fill in the intended instruction
before running that stage. A successful settings conversion alone does not
validate a task.

**Some placements depend on the input.** With no explicit context or glossary
anchor, the old renderer looked for the last `verify` after inserting the
reference. A blank line inside the reference can move the insertion point
inside that text. A single `{ORIGINAL_TEXT}` inserts the whole reference.
Selecting the job lets the verifier compare a candidate against the
individual requests. A candidate alone cannot authorize installation.
See [when migration needs a job](migration.md#when-prompt-migration-needs-a-job).

### Prepared request profiles

A prepared profile may explicitly use `user = '{REQUEST_PREFIX}{TEXT}'`.
Its catalog is `request_prefixes.jsonl` in the selected work directory.
In the v10 migration contract, a separate prepared profile belongs to
one work owner. For JSON, keep the explicit `--profile` path shown by
migration. For a manifest, the operation updates the affected entries
together with the profile and catalog. Other jobs keep the ordinary profile.
The work owner, exact portable input file path, stage and typed JSON key path
select a single prefix, including a valid empty prefix. The current stage's
prepared `{TEXT}` follows the literal prefix.

The catalog is an active, potentially sensitive input. Preserve it when
resetting progress. A missing, corrupt, incomplete or stale required catalog
refuses the selected operation before inference. Changing original JSON,
effective context, ordered glossary or content rules requires updated prepared
inputs or an ordinary authored profile. The catalog producer is responsible
for creating it with closed access by default. See the [catalog and binding contract](contracts/requests.md#2-prepared-prefix-catalog)
and the [prepared profile example](../examples/profile-prepared.example.toml).

| Diagnostic | Meaning and action |
| --- | --- |
| `prefix_missing` | A required catalog, binding or address is absent. Supply a complete prepared catalog for this work and selected stages. |
| `prefix_wrong_owner` | The catalog belongs to another work. Use the matching work or regenerate its prepared inputs. |
| `prefix_duplicate` | The catalog contains duplicate header, binding, address or JSON members. Regenerate the catalog without duplicates. |
| `prefix_invalid_address` | A record, portable file identity, stage, typed key path or physical JSONL line is invalid. Correct the producer input and regenerate the catalog. |
| `prefix_unsupported_version` | The record version is incompatible with the native schema. Use a compatible producer and catalog. |
| `prefix_corrupt` | The UTF-8 catalog is unreadable or prefix bytes disagree with their digest. Restore an intact catalog for this work or regenerate it. |
| `prefix_stale` | A bound source, context, glossary or content dependency changed. Regenerate prepared inputs for the current dependencies or use an ordinary profile. |

The internal v10 command converts ordinary prompts. It cannot yet generate
a catalog for a job-dependent prompt. Keep the original settings and
inputs for that conversion. A configuration preview alone cannot verify
an accepted request or the contents of a future refine input.
An `external_change` diagnostic means that an input, selection or output
path changed during preparation. Retry after the files and directories are
stable.

### Checked native examples

The [ticket manifest](../examples/job-manifest.example.toml) uses the
[ordinary profile](../examples/profile.example.toml) and
[context catalog](../examples/context-v10.example.toml). After native CLI
cutover, with an initialized native conductor configuration, preview just
the first related-ticket leaf:

```text
llm-conductor --config conductor.toml run --job examples/job-manifest.example.toml --dry-run --preview-requests --preview-path '["related",0]'
```

The typed key path is `["related",0]`, the hint origin is `inherited`,
and its parent is `["related"]`. The decoded provider user message is
shown exactly as a JSON string (including two spaces after `Parent:`, a
trailing space after `title`, and the terminal LF):

```json
"Task:\nRewrite the text as a concise support ticket title, preserving its meaning.\n\nContext:\nParent:  Related ticket title \n\nText:\n[T0]Printer[T1] jams again\n"
```

Use the [independent refine manifest](../examples/job-refine.example.toml)
for the same original and a [frozen draft](../examples/tickets-draft.example.json):

```text
llm-conductor --config conductor.toml run --job examples/job-refine.example.toml --dry-run --preview-requests --preview-path '["related",0]'
```

Its [refine profile](../examples/profile-refine.example.toml) gives the original
its own protection map, preserves the original's boundary spaces, and peels
the draft's boundary spaces. The expected user message is:

```json
"Make the draft a concise support ticket title. Keep it unchanged if it is already suitable.\nOriginal:   [T0]Printer[T1] jams again  \nOriginal markers are reference only.\nDraft: [T0]Printer[T1] jam\n"
```

## Formatting markers

By default, before the call, placeholders `{0}`, newlines, and HTML/XML-like
tags become `[T0]`, `[T1]`, … and are restored afterward. The complete rule
can be replaced or disabled with `[processing].mask_pattern` in
`llm.toml`; see [content.md](content.md) for copyable recipes.

- **Do not list sample markers** (`[T0]`, `{0}`, `%s`, …) in the system
  prompt — samples encourage fabricated or mismatched markers. Say only that
  every formatting marker already in the text must be preserved in place.
  The model sees `[Tn]` in place of protected fragments (or another prefix if
  the source already contains literal `[T…]`). Unprotected text stays visible.
- Markers may move with word order; lost or invented markers fail validation
  when the reply validator is enabled ([pipeline.md](pipeline.md)).

## `{LINGUISTIC_CONTEXT}`, `{GLOSSARY}`, and `{RESOURCE_KEY}`

The pipeline injects titled blocks. Prefer **both markers** explicitly,
immediately before the text label. Empty blocks are omitted.

| Markers in the prompt | Placement |
|---|---|
| both | each at its marker |
| only `{LINGUISTIC_CONTEXT}` | context, then glossary after it |
| only `{GLOSSARY}` | context then glossary at the marker |
| none | before the last sentence containing `translate` / `verify`, else appended |

Hints come from `context.toml` ([concepts.md](concepts.md)). Same text
with different hints does not share a cache entry.

`{RESOURCE_KEY}` is optional and belongs in the **user** prompt only. When
the marker is present, it is replaced with the leaf path (`str` of the key
path, such as `items[0].name`) on the request the API sees, and that same
substituted prompt is the one hashed for the cache and in-run dedup. Two
resources that send different keys therefore do not share an entry, and a
repeat of the same request still hits the cache. When the marker is absent,
the path stays in logs and in the preview and does not by itself keep
identical requests apart. A system prompt that contains `{RESOURCE_KEY}` is
rejected: that prompt is shared by every leaf. Entries stored before this
rule, with the marker removed from the hash, are not reused for a request
that now sends the key, including a resource whose key is the empty string.
Keyed requests use a separate cache namespace; requests without the marker
keep their existing hash format. No manual cache wipe is required.

## Glossary

`glossary.json` is `{ "term": "translation" }`. Only terms found in the
**current** leaf (whole-word, case-insensitive) are injected. Terms with
edge punctuation (`C++`, `.NET`) still match. Identity entries pin proper
names: `{"Arasaka": "Arasaka"}`. On verification, terms are matched against
the **original** leaf, not the translation.

## System prompt: output only the result

Common failure mode: chatter, alternatives, or apologies. Useful rules:

- Output **only** the final text — no explanations or alternatives.
- Even a single-word UI label is text to process — output only its result.
- Do not mix source-language words into the target when that would be wrong
  for your pair (spell that out for your languages).

`stop` sequences: with the default protection, real newlines in the source
are already masked, so `\n\n` in the reply is almost always chatter. If your
custom mask leaves newlines editable, adjust `stop` to permit the intended
multiline output. Note that request `stop` **replaces**
the model’s defaults. New profiles use an empty list; add end tokens only
when appropriate for your model. OpenAI-style
APIs allow at most four stop strings.

## Verification prompts

The second stage receives **already translated** text. Say so explicitly
(forbid translating back). Allow “output unchanged if already correct.”

### `{ORIGINAL_TEXT}`

Injects a masked original as a reference block (separate mask map — `[Tn]`
numbers may not align with the leaf). Tell the system prompt not to copy
`[ORIGINAL]` into the answer. Without the marker, the block is inserted
before the `verify` sentence (or at the end). The assembled prompt is part of
the cache key.

## Prompts and cache

The cache key hashes the full request (model, system prompt, assembled user
prompt with hints/glossary/original, operation, value, and generation-affecting
sampling — see [pipeline.md](pipeline.md)). Editing a prompt or sampling
parameter misses the cache automatically — no manual cache wipe for those
changes. Large files mean a full re-run after a prompt edit.

## Checklist

- [ ] Languages named explicitly in the prompts
- [ ] System prompt preserves markers **without** listing samples
- [ ] No-chatter rule; short-string rule if needed
- [ ] `{LINGUISTIC_CONTEXT}{GLOSSARY}` before the text label
- [ ] User prompt ends with a text label + newline
- [ ] Any explicit `stop` fits the protection policy and the selected model
- [ ] Verification forbids reverse translation; includes `{ORIGINAL_TEXT}`
- [ ] `[validation].allowed_scripts` matches the target writing system
- [ ] Spot-check with `examples/sample.json` on real inference


## Inspecting the effective request

`run --dry-run --preview-prompts` prints the actual provider payload built by
the same function used for HTTP submission, including system/user messages,
masked leaf text and sampling. See [cli.md](cli.md#prompt-preview-accuracy)
for the offline verification limitation. Exact context exceptions can be
specified in the [sidecar map](configuration.md#exact-sidecar-context-map).

## Neutral templates

`init` supplies task instructions without a language pair or genre. Replace
`<SOURCE_LANGUAGE>` and `<TARGET_LANGUAGE>` in both stage prompts and configure
`validation.allowed_scripts`. These are literal setup markers, not runtime
variables or language settings. `check` rejects remaining markers in either
stage. Selected-stage runtime validation also rejects them before HTTP.
Both stages use `prompts.system` and `prompts.user`; verification can include
`{ORIGINAL_TEXT}` as before. Different translation behaviors use different
profile files selected through the existing CLI/manifest resolver.
