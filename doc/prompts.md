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
