# LLM-Conductor 1.2.0 format contracts

These are the v10 contracts prepared for the 1.2.0 implementation. They
describe the target formats and conformance requirements. The released
1.1.4 and 1.1.5 formats remain separate source contracts.

| Contract | Specification | Machine-readable definition |
| --- | --- | --- |
| Released source interpretation | [Source releases](contracts/source-releases.md) | [Source fixtures](../tests/fixtures/migration/) |
| Configuration and paths | [Configuration](contracts/configuration.md) | [TOML values](contracts/configuration-v10.schema.json), [field mapping](contracts/configuration-field-map.json) |
| Requests and identities | [Requests](contracts/requests.md) | [Golden identity fixtures](../tests/fixtures/contracts/v10/identity.json) |
| Accepted work, review and cache | [State](contracts/state.md) | [SQLite DDL](contracts/progress-v10.sql), [managed JSON](contracts/managed-v10.schema.json) |
| Reports and write effects | [Reports](contracts/reports.md) | [Managed JSON](contracts/managed-v10.schema.json) |
| Migration and recovery | [Migration](contracts/migration.md) and [operator guide](migration.md) | [Managed JSON](contracts/managed-v10.schema.json) |
| Artifact ownership and conversion | [Artifact inventory](contracts/artifacts.md) | [Artifact actions](contracts/artifacts.md) |

Every managed format has its own version, beginning at 10. Managed JSON
documents and every JSONL record contain `kind` and `schema_version`.
SQLite uses `PRAGMA user_version`. TOML has a root `schema_version`.
Request/identity version and the cache file format version are separate.
Versions are checked before interpreting the rest of a document. Unknown
versions and fields are contract errors.

The public integration surface consists of CLI commands and documented
file formats. These specifications do not require a Python API.
User input, draft, output JSON and the glossary term/value object keep
their ordinary JSON structure.

JSON Schema describes individual document shapes. Constraints involving
multiple records, files, effective settings, receipts, and time are
specified in the accompanying text. A conforming implementation checks
both. Examples and rejection cases in
[tests/fixtures/contracts/v10](../tests/fixtures/contracts/v10/) are
deterministic and independent of live inference.

For parsed TOML and JSON integer fields, including schema_version and
typed structural path indices, the decoded type must be an integer.
Reject bool and real values such as 0.0 or 10.0. Generic JSON Schema
validators may treat mathematically integral reals as integers, so
the format readers must enforce the decoded type before indexing or
interpreting any managed document. The conformance checks use this
strict integer interpretation in addition to the machine schemas.

The native configuration declarations and the generated init examples
are implemented from the contract in `llm_conductor/schema.py`.
Subsequent implementation tasks test their actual CLI entry points
against these specifications and fixtures. The 1.2.0 documentation
is updated with each corresponding component.
