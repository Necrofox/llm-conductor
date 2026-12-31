-- Normative SQLite schema for a single owned work in 1.2.0.
-- The native store creates this inside its owning transaction and sets
-- foreign_keys=ON, synchronous=FULL and journal_mode=DELETE on its connection.
PRAGMA user_version = 10;

CREATE TABLE meta (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
);
INSERT INTO meta VALUES ('schema', '10'), ('request_key_version', '10');

CREATE TABLE owner (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    owner_digest TEXT NOT NULL CHECK (length(owner_digest) = 64 AND owner_digest NOT GLOB '*[^0-9a-f]*')
);

CREATE TABLE file_stage (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('transform', 'refine')),
    source_digest TEXT NOT NULL CHECK (length(source_digest) = 64 AND source_digest NOT GLOB '*[^0-9a-f]*'),
    stage_fingerprint TEXT NOT NULL CHECK (length(stage_fingerprint) = 64 AND stage_fingerprint NOT GLOB '*[^0-9a-f]*'),
    components_json TEXT NOT NULL CHECK (json_valid(components_json) AND json_type(components_json) = 'object'),
    PRIMARY KEY (relative_path, stage)
);

CREATE TABLE leaf (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('transform', 'refine')),
    key_path TEXT NOT NULL CHECK (json_valid(key_path) AND json_type(key_path) = 'array'),
    request_key TEXT NOT NULL CHECK (length(request_key) = 64 AND request_key NOT GLOB '*[^0-9a-f]*'),
    input_digest TEXT NOT NULL CHECK (length(input_digest) = 64 AND input_digest NOT GLOB '*[^0-9a-f]*'),
    output_digest TEXT NOT NULL CHECK (length(output_digest) = 64 AND output_digest NOT GLOB '*[^0-9a-f]*'),
    value TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    origin TEXT NOT NULL CHECK (origin IN ('model', 'cache', 'dedup', 'resume', 'legacy', 'import')),
    input_kind TEXT NOT NULL CHECK (input_kind IN ('original', 'accepted_transform', 'frozen_draft')),
    dependency_digest TEXT CHECK (dependency_digest IS NULL OR
        (length(dependency_digest) = 64 AND dependency_digest NOT GLOB '*[^0-9a-f]*')),
    draft_digest TEXT CHECK (draft_digest IS NULL OR
        (length(draft_digest) = 64 AND draft_digest NOT GLOB '*[^0-9a-f]*')),
    fingerprints_json TEXT NOT NULL CHECK (json_valid(fingerprints_json) AND json_type(fingerprints_json) = 'object'),
    PRIMARY KEY (relative_path, stage, key_path),
    FOREIGN KEY (relative_path, stage) REFERENCES file_stage(relative_path, stage) ON DELETE CASCADE,
    CHECK ((stage = 'transform' AND input_kind = 'original'
            AND dependency_digest IS NULL AND draft_digest IS NULL)
        OR (stage = 'refine' AND input_kind = 'accepted_transform'
            AND dependency_digest IS NOT NULL AND draft_digest IS NULL)
        OR (stage = 'refine' AND input_kind = 'frozen_draft'
            AND dependency_digest IS NOT NULL AND draft_digest IS NOT NULL))
);
CREATE INDEX leaf_request_key ON leaf (request_key);

-- These rows survive leaf deletion so a recreated leaf cannot reuse a revision.
CREATE TABLE leaf_revision (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('transform', 'refine')),
    key_path TEXT NOT NULL CHECK (json_valid(key_path) AND json_type(key_path) = 'array'),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    PRIMARY KEY (relative_path, stage, key_path)
);
CREATE TABLE stage_generation (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('transform', 'refine')),
    generation INTEGER NOT NULL CHECK (generation >= 1),
    PRIMARY KEY (relative_path, stage)
);
CREATE TABLE stale_view (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('transform', 'refine')),
    PRIMARY KEY (relative_path, stage)
);
CREATE TABLE review_journal (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    document TEXT NOT NULL CHECK (json_valid(document) AND json_type(document) = 'object')
);

-- A registration describes an actual physical cache address, including
-- unresolved historical addresses. Counterparts identify only proven mappings.
-- It is independent of the last-import journal and survives undo reset.
CREATE TABLE cache_write_obligation (
    operation_id TEXT NOT NULL,
    directory TEXT NOT NULL,
    file_path TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('translation', 'verification', 'transform', 'refine')),
    cache_schema_version INTEGER CHECK (cache_schema_version IS NULL OR cache_schema_version = 10),
    request_key_version INTEGER NOT NULL CHECK (request_key_version IN (5, 6, 10)),
    request_key TEXT NOT NULL CHECK (request_key NOT GLOB '*[^0-9a-f]*' AND
        ((request_key_version = 10 AND length(request_key) = 64)
        OR (request_key_version IN (5, 6) AND length(request_key) = 32))),
    counterparts_json TEXT NOT NULL CHECK (json_valid(counterparts_json) AND json_type(counterparts_json) = 'array'),
    confirmed INTEGER NOT NULL CHECK (confirmed IN (0, 1)),
    revoked INTEGER NOT NULL CHECK (revoked IN (0, 1)),
    value_digest TEXT CHECK (value_digest IS NULL OR
        (length(value_digest) = 64 AND value_digest NOT GLOB '*[^0-9a-f]*')),
    revoked_value_digest TEXT CHECK (revoked_value_digest IS NULL OR
        (length(revoked_value_digest) = 64 AND revoked_value_digest NOT GLOB '*[^0-9a-f]*')),
    resolution TEXT NOT NULL CHECK (resolution IN ('pending', 'confirmed', 'revoked_pending', 'resolved', 'conflict')),
    PRIMARY KEY (operation_id, file_path, operation, request_key_version, request_key),
    CHECK ((request_key_version = 10 AND cache_schema_version IS 10 AND operation IN ('transform', 'refine'))
        OR (request_key_version IN (5, 6) AND cache_schema_version IS NULL AND operation IN ('translation', 'verification'))),
    CHECK (request_key_version != 10 OR value_digest IS NOT NULL),
    CHECK (revoked = 1 OR revoked_value_digest IS NULL),
    CHECK (request_key_version != 10 OR revoked = 0 OR
        (revoked_value_digest IS NOT NULL AND revoked_value_digest = value_digest)),
    CHECK ((resolution = 'pending' AND confirmed = 0 AND revoked = 0)
        OR (resolution = 'confirmed' AND confirmed = 1 AND revoked = 0)
        OR (resolution = 'revoked_pending' AND revoked = 1)
        OR resolution IN ('resolved', 'conflict'))
);

CREATE TRIGGER leaf_insert_revision AFTER INSERT ON leaf
BEGIN
    UPDATE leaf SET revision = MAX(NEW.revision, COALESCE((
        SELECT revision + 1 FROM leaf_revision
        WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND key_path = NEW.key_path
    ), 1))
    WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND key_path = NEW.key_path;
    INSERT INTO leaf_revision
    SELECT relative_path, stage, key_path, revision FROM leaf
    WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND key_path = NEW.key_path
    ON CONFLICT(relative_path, stage, key_path) DO UPDATE SET revision = excluded.revision;
END;

CREATE TRIGGER leaf_update_revision AFTER UPDATE ON leaf
WHEN NEW.value != OLD.value OR NEW.request_key != OLD.request_key OR NEW.origin != OLD.origin
    OR NEW.input_digest != OLD.input_digest OR NEW.output_digest != OLD.output_digest
    OR NEW.input_kind != OLD.input_kind OR NEW.dependency_digest IS NOT OLD.dependency_digest
    OR NEW.draft_digest IS NOT OLD.draft_digest
BEGIN
    UPDATE leaf SET revision = MAX(NEW.revision, OLD.revision + 1)
    WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND key_path = NEW.key_path;
    INSERT INTO leaf_revision
    SELECT relative_path, stage, key_path, revision FROM leaf
    WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND key_path = NEW.key_path
    ON CONFLICT(relative_path, stage, key_path) DO UPDATE SET revision = excluded.revision;
END;

CREATE TRIGGER leaf_keep_revision AFTER UPDATE ON leaf
WHEN NEW.revision < OLD.revision
BEGIN
    UPDATE leaf SET revision = MAX(revision, OLD.revision)
    WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND key_path = NEW.key_path;
END;

CREATE TRIGGER leaf_revision_raised AFTER UPDATE OF revision ON leaf
WHEN NEW.revision > OLD.revision
BEGIN
    INSERT INTO leaf_revision VALUES (NEW.relative_path, NEW.stage, NEW.key_path, NEW.revision)
    ON CONFLICT(relative_path, stage, key_path) DO UPDATE SET revision = MAX(revision, excluded.revision);
END;

CREATE TRIGGER stage_new_generation AFTER INSERT ON file_stage
BEGIN
    INSERT INTO stage_generation VALUES (NEW.relative_path, NEW.stage, 1)
    ON CONFLICT(relative_path, stage) DO UPDATE SET generation = generation + 1;
END;
