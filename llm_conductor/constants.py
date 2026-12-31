# -*- coding: utf-8 -*-
import errno
import re

# A source checkout without generated build metadata has no known version.
UNKNOWN_VERSION = '0.0.0+unknown'

# Binary size units and formatting shared by file writes and diagnostics.
BYTES_PER_MIB = 1024 * 1024
JSON_FILE_INDENT = 4

# ============================================================================
# CONFIGURATION FILES
# ============================================================================
# conductor.toml lives next to the executable; LLMC_CONFIG overrides its path
# (meant for tests, not documented as a user-facing switch). llm.toml defaults
# to the directory of conductor.toml and is replaced by --llm-config.
CONDUCTOR_CONFIG_FILENAME = 'conductor.toml'
LLM_CONFIG_FILENAME = 'llm.toml'
CONFIG_PATH_ENV_VAR = 'LLMC_CONFIG'

# ============================================================================
# conductor.toml DEFAULTS
# ============================================================================
# [logging]
DEFAULT_LOG_LEVEL = 'INFO'
DEFAULT_LOG_DIR = './logs'
DEFAULT_LOG_RETENTION_DAYS = 7
DEFAULT_LOG_EXTENDED_DIAGNOSTIC = False

# [processing]
DEFAULT_REQUIRED_CONTENT_PATTERN = r'\p{L}'
DEFAULT_MASK_PATTERN = r'(?:\{\d+\})|(?:\n)|(?:<[^>]+>)'
DEFAULT_CONTENT_IDENTITY = (DEFAULT_REQUIRED_CONTENT_PATTERN, DEFAULT_MASK_PATTERN)
CONTENT_MASK_REPLACEMENT = ' '
# Levels accepted in [logging].level; VERBOSE is an alias that turns on the
# debug-only diagnostics while the console handler still prints INFO.
VALID_LOG_LEVELS = ('DEBUG', 'VERBOSE', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
DEBUG_LOG_LEVELS = ('DEBUG', 'VERBOSE')
# Levels at which the per-stage processing statistics are printed.
STATISTICS_LOG_LEVELS = ('INFO', 'DEBUG', 'VERBOSE')

# TRACE is finer than DEBUG and never selectable through [logging].level: it
# is switched on only by [logging].extended_diagnostic and always goes to
# its own file (full prompts, cache-key hashes), never to the console.
TRACE_LOG_LEVEL = 5
TRACE_LOG_LEVEL_NAME = 'TRACE'
TRACE_LOG_FILE_PREFIX = 'trace'

# [cache]
DEFAULT_CACHE_ENABLED = True
DEFAULT_CACHE_DIR = './cache'
DEFAULT_CACHE_MAX_SIZE = 10000
DEFAULT_CACHE_EXPIRY_DAYS = 30
DEFAULT_CACHE_AUTO_SAVE_INTERVAL = 100
DEFAULT_GLOSSARY_CACHE_MAX_SIZE = 1000

# [dedup]
DEFAULT_DEDUP_ENABLED = True

# [heartbeat]
DEFAULT_HEARTBEAT_INTERVAL_SEC = 5
HEARTBEAT_WAIT_POLL_SEC = 0.05
PROGRESS_STATE_FILENAME = 'progress_state.json'
HEARTBEAT_SCHEMA_VERSION = 1
HEARTBEAT_STATUS_RUNNING = 'running'
HEARTBEAT_STATUS_COMPLETED = 'completed'
HEARTBEAT_STATUS_INTERRUPTED = 'interrupted'
HEARTBEAT_ACTIVITY_PROCESSING = 'processing'
HEARTBEAT_ACTIVITY_WAITING_API = 'waiting_api'
# Additive heartbeat ``stop.wait`` values. schema_version stays 1.
STOP_WAIT_CURRENT_RESPONSE = 'current_response'
STOP_WAIT_REPEATED = 'repeated_stop'
STOP_WAIT_CHECKPOINT = 'checkpoint'
STOP_PHASE_RUNNING = 'running'
STOP_PHASE_FINISH = 'finish_current'
STOP_PHASE_ABANDON = 'abandon_wait'
STOP_PHASE_FORCED = 'forced'
# How often the main thread polls an in-flight HTTP worker. This is not a
# model timeout and does not shorten api_timeout.
HTTP_WAIT_POLL_SEC = 0.05

# [limits]
DEFAULT_MAX_RECURSION_DEPTH = 30
DEFAULT_LARGE_FILE_THRESHOLD_MB = 100
DEFAULT_FILE_OPERATION_TIMEOUT = 30
DEFAULT_MAX_ERROR_DISPLAY = 10
DEFAULT_DEDUP_LOG_INTERVAL = 100

# errno values that FileOperations treats as transient (retry with backoff).
# Permanent path errors (FileNotFoundError, NotADirectoryError, …) are never
# retried even though they subclass OSError; PermissionError / TimeoutError
# are retried by type, not by this set.
RETRYABLE_IO_ERRNOS = frozenset({errno.EAGAIN, errno.EBUSY, errno.EIO})

# [resilience]
DEFAULT_MAX_CONSECUTIVE_FAILURES = 10
DEFAULT_MAX_FAILURE_RATIO = 0.5
DEFAULT_FAIL_ON_ANY_ERROR = False

# [validation]
DEFAULT_VALIDATION_ENABLED = True
DEFAULT_VALIDATION_CHECK_TAG_NESTING = False
DEFAULT_VALIDATION_VOID_TAGS = (
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
    'meta', 'source', 'track', 'wbr',
)
TAG_NESTING_SETTING_NAMES = ('check_tag_nesting', 'void_tags')
DEFAULT_VALIDATION_MAX_LENGTH_RATIO = 3.0
DEFAULT_VALIDATION_MAX_LENGTH_SLACK = 20
DEFAULT_VALIDATION_LATIN_POLICY = 'warn'
DEFAULT_VALIDATION_SAVE_REJECTED_REPLIES = False
VALID_LATIN_POLICIES = ('warn', 'reject')
# Writing systems always allowed in replies ([validation].allowed_scripts of
# llm.toml). Empty = none; the engine does not assume a target alphabet.
# The init template writes EXAMPLE_EN_RU_ALLOWED_SCRIPTS to match the EN→RU
# example prompts (template_default), while an absent key still resolves empty.
DEFAULT_VALIDATION_ALLOWED_SCRIPTS = ()
EXAMPLE_EN_RU_ALLOWED_SCRIPTS = ('cyrillic',)
VALID_ALLOWED_SCRIPTS = (
    'latin', 'cyrillic', 'greek', 'arabic', 'hebrew', 'cjk', 'thai',
)
# Under [logging].dir when [validation].save_rejected_replies is on.
REJECTED_REPLIES_SUBDIR = 'rejected'

# ============================================================================
# llm.toml DEFAULTS - a fully local profile: Ollama on both stages, no key
# ============================================================================
DEFAULT_PROFILE_NAME = 'Local Ollama (qwen2.5:14b)'
DEFAULT_PROFILE_DESCRIPTION = 'Translation and verification on a local Ollama server'

# [preflight]
DEFAULT_PREFLIGHT_CHECK_AVAILABILITY = True
DEFAULT_PREFLIGHT_TIMEOUT = 30

# [translation.api] / [verification.api]
VALID_API_TYPES = ['openai', 'ollama']
DEFAULT_TRANSLATION_API_URL = 'http://localhost:11434/api/chat'
DEFAULT_TRANSLATION_API_TYPE = 'ollama'
DEFAULT_TRANSLATION_MODEL = 'qwen2.5:14b'
DEFAULT_TRANSLATION_API_TIMEOUT = 90
DEFAULT_TRANSLATION_MAX_RETRIES = 3
DEFAULT_TRANSLATION_RETRY_BACKOFF_FACTOR = 2.0

DEFAULT_VERIFICATION_API_URL = 'http://localhost:11434/api/chat'
DEFAULT_VERIFICATION_API_TYPE = 'ollama'
DEFAULT_VERIFICATION_MODEL = 'qwen2.5:14b'
DEFAULT_VERIFICATION_API_TIMEOUT = 60
DEFAULT_VERIFICATION_MAX_RETRIES = 3
DEFAULT_VERIFICATION_RETRY_BACKOFF_FACTOR = 2.0

# Ollama how long to keep the model in VRAM after a reply. Empty string =
# omit the field and let the server use its own default (usually 5m).
# OpenAI-compatible endpoints ignore this key. Values follow Ollama's
# duration syntax: "5m", "1h", "0" (unload immediately), "-1" (forever).
DEFAULT_API_KEEP_ALIVE = ''
DEFAULT_MAX_TOKENS_PARAM = 'max_tokens'
VALID_MAX_TOKENS_PARAMS = ('max_tokens', 'max_completion_tokens')
# OpenAI preflight must request more than 1 token: reasoning models (GPT-5 /
# o-series) return HTTP 400 when max_completion_tokens is too small to finish
# even a hidden reasoning step. Classic chat models accept the higher cap.
DEFAULT_OPENAI_PREFLIGHT_MAX_TOKENS = 16

# [translation.prompts] / [verification.prompts] - written by the rules of
# doc/prompts.md: the model sees [Tn] markers instead of the original tags,
# the leaf value is glued to the prompt without a separator, so every user
# prompt ends with a label and a newline.
DEFAULT_TRANSLATION_SYSTEM_PROMPT = (
    "You are an automated localization tool. Translate text from <SOURCE_LANGUAGE> to <TARGET_LANGUAGE>.\n"
    "CRITICAL RULES: Output ONLY the final translated text. NEVER include explanations,\n"
    "comments, alternatives, or apologies. Use the target language consistently.\n"
    "Even a single word or a short label is text to translate: output only its translation.\n"
    "Preserve every formatting marker exactly as it appears and in its correct position.\n"
)
DEFAULT_TRANSLATION_USER_PROMPT = (
    "[TASK: TRANSLATE TEXT]{LINGUISTIC_CONTEXT}{GLOSSARY}\n"
    "Text to translate:\n"
)
DEFAULT_VERIFICATION_SYSTEM_PROMPT = (
    "You are an automated proofreader. The text is already translated into <TARGET_LANGUAGE>.\n"
    "Fix grammar and awkward phrasing; preserve meaning and formatting markers.\n"
    "Output ONLY the corrected text, without explanations, alternatives or comments.\n"
    "If already correct, return it unchanged. The [ORIGINAL] block is <SOURCE_LANGUAGE>\n"
    "reference text only: never copy its markers into the output or translate back.\n"
)
DEFAULT_VERIFICATION_USER_PROMPT = (
    "[TASK: PROOFREAD TRANSLATED TEXT]{LINGUISTIC_CONTEXT}{GLOSSARY}{ORIGINAL_TEXT}\n"
    "Text to proofread:\n"
)
LANGUAGE_SETUP_MARKERS = ('<SOURCE_LANGUAGE>', '<TARGET_LANGUAGE>')
DEFAULT_STOP_SEQUENCES = ()
DEFAULT_SAMPLING_TEMPERATURE = 0.1
DEFAULT_SAMPLING_TOP_P = 0.9
DEFAULT_SAMPLING_TOP_K = 40
DEFAULT_SAMPLING_REPEAT_PENALTY = 1.05
DEFAULT_SAMPLING_NUM_PREDICT = 1024
DEFAULT_SAMPLING_NUM_CTX = 4096
DEFAULT_SAMPLING_FREQUENCY_PENALTY = 0.0
DEFAULT_SAMPLING_PRESENCE_PENALTY = 0.0
DEFAULT_OPENAI_OMIT_PARAMETERS = ('top_p', 'frequency_penalty', 'presence_penalty')
DEFAULT_OLLAMA_OMIT_PARAMETERS = ('frequency_penalty', 'presence_penalty')
PROFILE_MIGRATION_HINT = (
    'Use the explicit 1.1.4 to 1.1.5 migration before running this work; '
    'select the converted profile with --llm-config or manifest llm_config. '
    'See doc/configuration.md#upgrading-from-114.'
)

# Valid ranges of sampling parameters, checked by SamplingConfig.validate().
MIN_TEMPERATURE = 0.0
MAX_TEMPERATURE = 2.0
MIN_TOP_P = 0.0
MAX_TOP_P = 1.0

# Logical sampling names a profile may list in omit_parameters. These are the
# config names, not the provider JSON keys: num_predict drops whichever
# reply-length field the transport selected. Request identity fields (model,
# messages, credentials, URL, keep_alive, max_tokens_param) are not here.
SAMPLING_OMITTABLE_PARAMETERS = (
    "temperature",
    "top_p",
    "num_predict",
    "stop",
    "top_k",
    "repeat_penalty",
    "num_ctx",
    "frequency_penalty",
    "presence_penalty",
)
SAMPLING_OMITTABLE_NAMES = frozenset(SAMPLING_OMITTABLE_PARAMETERS)

# Unknown keys in a TOML file are reported with the closest known name when
# difflib similarity reaches this ratio.
CONFIG_KEY_SUGGESTION_CUTOFF = 0.6

# ============================================================================
# TRANSPORT
# ============================================================================
# Regex of the formatting tags masked before a model call.
TAG_MASK_PATTERN = re.compile(DEFAULT_MASK_PATTERN)

# Default letter prefix for mask_tags() markers ("[T0]", "[T1]", ...). Tried
# first; a different prefix is chosen only if the source text already
# contains a literal "[T<digits>]"-shaped substring.
DEFAULT_MARKER_PREFIX = "T"

# Fallback transport defaults for make_request_with_retry() when runtime_config
# omits a key - actual values normally come from [translation.api] /
# [verification.api]; these are a last-resort safety net.
DEFAULT_API_REQUEST_TIMEOUT = 90
DEFAULT_API_MAX_RETRIES = 3
DEFAULT_API_BACKOFF_FACTOR = 2

# HTTP status codes used by the retry policy and preflight diagnostics.
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_PAYMENT_REQUIRED = 402
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_PAYLOAD_TOO_LARGE = 413
HTTP_UNPROCESSABLE_ENTITY = 422
HTTP_TOO_MANY_REQUESTS = 429

# 4xx codes that make_request_with_retry() treats as fatal on the first
# attempt - retrying reproduces the same client error (402 is an empty
# balance, 413 an oversized body; neither fixes itself between attempts).
NON_RETRYABLE_HTTP_STATUS_CODES = frozenset({
    HTTP_BAD_REQUEST, HTTP_UNAUTHORIZED, HTTP_PAYMENT_REQUIRED, HTTP_FORBIDDEN,
    HTTP_NOT_FOUND, HTTP_PAYLOAD_TOO_LARGE, HTTP_UNPROCESSABLE_ENTITY,
})

# Upper bound on a server-requested Retry-After wait, in seconds; a larger
# value (or a misbehaving proxy) must not stall the pipeline indefinitely.
MAX_RETRY_AFTER_SECONDS = 60

# The OpenAI Chat Completions API accepts at most this many stop sequences.
MAX_OPENAI_STOP_SEQUENCES = 4

# Max characters of a non-JSON error body kept by describe_http_error().
HTTP_ERROR_BODY_PREVIEW_LENGTH = 200

# MetricsCollector failure classification - each kind is a different
# problem, fixed in a different place (transport, parsing, provider-signaled
# truncation/refusal, or the local reply validator).
FAILURE_KIND_NETWORK = 'network'
FAILURE_KIND_INTERRUPTED = 'interrupted'
FAILURE_KIND_PARSE = 'parse'
FAILURE_KIND_TRUNCATED = 'truncated'
FAILURE_KIND_REFUSAL = 'refusal'
FAILURE_KIND_REJECTED = 'rejected'

# Provider-reported finish/done reason meaning "the reply was cut off by a
# token limit". Shared by Ollama's done_reason and OpenAI's finish_reason.
FINISH_REASON_LENGTH = 'length'

# Reasons validate_model_reply() (llm_conductor/l10n/validation.py) rejects a reply;
# short machine slugs, used in log messages and metrics.
VALIDATION_REASON_NEWLINE_IN_REPLY = 'newline_in_reply'
VALIDATION_REASON_TAG_MARKER_MISMATCH = 'tag_marker_mismatch'
VALIDATION_REASON_FABRICATED_TAG = 'fabricated_tag'
VALIDATION_REASON_INVALID_TAG_NESTING = 'invalid_tag_nesting'
VALIDATION_WARNING_TAG_NESTING_SKIPPED = 'tag_nesting_skipped'
VALIDATION_REASON_RESPONSE_TOO_LONG = 'response_too_long'
VALIDATION_REASON_FOREIGN_SCRIPT = 'foreign_script'
VALIDATION_REASON_UNEXPECTED_LATIN = 'unexpected_latin'

# Max characters of a rejected model reply kept in the WARNING log line, so
# the actual bad text (not just its rejection reason) survives for diagnosis.
# Full body persistence is opt-in via [validation].save_rejected_replies.
REJECTED_REPLY_LOG_LENGTH = 200
# Dump filenames under rejected/<operation>/: each label has a UTF-8 byte budget
# so two labels, attribution suffixes and atomic temporary names fit filesystem
# component limits, including UTF-16 filenames on Windows.
# leaf identity is the digest of KeyPath.report_key(), not str(path).
REJECTED_REPLY_LABEL_MAX_BYTES = 64
REJECTED_REPLY_LEAF_DIGEST_LENGTH = 12
REJECTED_REPLY_META_SUFFIX = '.meta.json'
REJECTED_REPLY_NO_FILE_LABEL = '_nofile'
REJECTED_REPLY_FILENAME_UNSAFE = ('/', '\\', ':', '*', '?', '"', '<', '>', '|', '[', ']')

# ============================================================================
# EXIT CODES
# ============================================================================
# A scheduler sees only the exit code, so every outcome of a run has its own.
EXIT_SUCCESS = 0
EXIT_INTERNAL_ERROR = 1         # unexpected failure, traceback in the log
EXIT_USAGE_ERROR = 2            # bad command line or unusable run inputs (argparse also exits with 2)
EXIT_CONFIG_ERROR = 3           # missing or invalid conductor.toml / llm.toml
EXIT_API_UNAVAILABLE = 4        # preflight check of an endpoint failed
EXIT_FAILURE_RATIO_EXCEEDED = 5 # share of failed requests or failed files above the threshold
EXIT_CONSECUTIVE_FAILURES = 6   # run aborted by the consecutive-failure circuit breaker
EXIT_TARGET_LOCKED = 7          # target, cache or result root locked by another command
EXIT_MANDATORY_WRITE = 8
EXIT_INTERRUPTED = 130          # stopped by a signal (128 + SIGINT); the results are incomplete

PUBLICATION_REPORT_FILENAME = 'publication_report.json'
PUBLICATION_KIND = 'llm-conductor.publication'
PUBLICATION_SCHEMA_VERSION = 1
PUBLICATION_IN_PROGRESS = 'in_progress'
PUBLICATION_SUCCESS = 'success'
PUBLICATION_ERROR = 'error'
PUBLICATION_ACCEPTED = 'accepted'
PUBLICATION_SKIPPED = 'skipped'
PUBLICATION_MISSING = 'missing'
PUBLICATION_BLOCKED = 'blocked'
PUBLICATION_ACCEPTED_MISSING = 'accepted_missing'
PUBLICATION_INPUT_MISSING = 'verification_input_missing'
PUBLICATION_UNUSABLE = 'saved_answer_unusable'
PUBLICATION_DEPTH_LIMIT = 'depth_limit'
PUBLICATION_ORIGINAL = 'original'
PUBLICATION_TRANSLATION = 'translation'
PUBLICATION_VERIFICATION = 'verification'

# When one run hits several problems, the first code of this tuple that
# occurred wins, including errors during migration recovery.
EXIT_CODE_PRIORITY = (
    EXIT_INTERNAL_ERROR,
    EXIT_MANDATORY_WRITE,
    EXIT_CONFIG_ERROR,
    EXIT_USAGE_ERROR,
    EXIT_API_UNAVAILABLE,
    EXIT_TARGET_LOCKED,
    EXIT_CONSECUTIVE_FAILURES,
    EXIT_FAILURE_RATIO_EXCEEDED,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
)

# ============================================================================
# PIPELINE
# ============================================================================
# Operation types - each has its own cache
OPERATION_TRANSLATION = 'translation'
OPERATION_VERIFICATION = 'verification'

# Pipeline stages, used as result/ subdirectory names
STAGE_TRANSLATED = 'translated'
STAGE_REDACTED = 'redacted'
STAGE_FINAL = 'final'

# ============================================================================
# RUN COMMAND
# ============================================================================
# Values of `run --stage`.
RUN_STAGE_ALL = 'all'
RUN_STAGE_TRANSLATE = 'translate'
RUN_STAGE_VERIFY = 'verify'
VALID_RUN_STAGES = (RUN_STAGE_ALL, RUN_STAGE_TRANSLATE, RUN_STAGE_VERIFY)

# A target with this extension is a TOML run manifest ([[targets]]).
MANIFEST_EXTENSION = '.toml'
# Former line-oriented batch format; rejected with a migration hint.
LEGACY_LIST_EXTENSION = '.list'
UTF8_BOM = '\ufeff'
# A drive prefix ("D:\x.json", "D:x.json") is rejected on every OS, so one
# manifest behaves the same on Windows and POSIX.
MANIFEST_DRIVE_PATTERN = re.compile(r'^[A-Za-z]:')

# Allowed top-level keys of a run manifest (unknown → exit 2).
RUN_MANIFEST_RUN_KEYS = frozenset({
    'verb', 'result2target', 'cache2target', 'stage',
    'llm_config', 'glossary', 'context', 'targets',
})
RUN_MANIFEST_TARGET_KEYS = frozenset({
    'original', 'draft', 'stage', 'llm_config', 'glossary', 'context',
})

# Results go to <root>/result/{translated,redacted,final}/<relative path>.
RESULT_DIR_NAME = 'result'
# Per-leaf stage status sidecars live under <result_root>/leaves/<relative>.json
LEAVES_DIR_NAME = 'leaves'
# Pilot JSON indexes under this directory are migrated once into the progress database.
RESUME_DIR_NAME = 'resume'
RESUME_RETIRED_DIR_NAME = 'resume.retired'
# Newest retired pilot directories kept after a successful move. Older ones are removed.
RESUME_RETIRED_KEEP = 3
RESUME_SCHEMA_VERSION = 1
# Accepted progress for one result root. Authoritative for --continue.
PROGRESS_DB_FILENAME = 'progress.sqlite'
PROGRESS_SNAPSHOT_FILENAME = 'progress.sqlite.previous'
PROGRESS_CORRUPT_PREFIX = 'progress.sqlite.corrupt-'
# Newest corrupt-database copies kept. The live database is never deleted here.
PROGRESS_CORRUPT_KEEP = 3
PROGRESS_SCHEMA_VERSION = 2
PROGRESS_MIGRATION_SNAPSHOT_FILENAME = 'progress.sqlite.pre-migration'
INPUT_UNKNOWN = 'unknown'
INPUT_ACCEPTED_TRANSLATION = 'accepted_translation'
INPUT_TRANSLATED_VIEW = 'translated_view'
INPUT_FROZEN_DRAFT = 'frozen_draft'
CACHE_REVIEW_OPERATION = 'review_operation'
CACHE_FILENAME_TEMPLATE = '{operation}_cache.json'
PROGRESS_BUSY_TIMEOUT_MS = 5000
# VACUUM once after a run only when both thresholds hold. A failed VACUUM
# leaves accepted rows in place.
PROGRESS_VACUUM_MIN_FREELIST = 1000
PROGRESS_VACUUM_FREELIST_RATIO = 4
# Commit after this many new or changed accepts, or discards of priors that
# were skipped, rejected, or no longer match ([resume].save_interval).
# 0 commits only at stage end and on graceful interruption. Unchanged resume
# hits are not counted. This is not a bound on loss after a failed write.
DEFAULT_RESUME_SAVE_INTERVAL = 10
# How an accepted leaf was obtained.
PROGRESS_ORIGIN_MODEL = 'model'
PROGRESS_ORIGIN_CACHE = 'cache'
PROGRESS_ORIGIN_DEDUP = 'dedup'
PROGRESS_ORIGIN_RESUME = 'resume'
PROGRESS_ORIGIN_LEGACY = 'legacy'
PROGRESS_ORIGIN_IMPORT = 'import'
PROGRESS_META_LEGACY_MIGRATED = 'legacy_migrated'
# Explicit review interchange. Distinct from nested stage JSON.
REVIEW_SCHEMA_VERSION = 2
REVIEW_KIND = 'llm-conductor.review'
REVIEW_PREVIEW_SCHEMA_VERSION = 1
REVIEW_PREVIEW_KIND = 'llm-conductor.review-preview'
REVIEW_STAGES = (STAGE_TRANSLATED, STAGE_REDACTED)
RUN_REPORT_FILENAME = 'run_report.json'
USAGE_REPORT_FILENAME = 'usage.json'
LEAF_REPORT_SCHEMA_VERSION = 2
USAGE_REPORT_SCHEMA_VERSION = 1

# Per-leaf outcome statuses (machine report / verify-skip contract).
LEAF_STATUS_OK = 'ok'
LEAF_STATUS_SKIPPED = 'skipped'
LEAF_STATUS_CACHE_HIT = 'cache_hit'
LEAF_STATUS_DEDUP = 'dedup'
LEAF_STATUS_DEGRADED = 'degraded'
LEAF_STATUS_VERIFY_SKIPPED = 'verify_skipped'

# Why verification was skipped for a leaf (never inferred from string equality).
LEAF_SKIP_REASON_TRANSLATION_DEGRADED = 'translation_degraded'
LEAF_SKIP_REASON_TRANSLATION_MISSING = 'translation_missing'

# Verification degraded because translated/sidecar English no longer matches.
LEAF_ERROR_KIND_SOURCE_STALE = 'source_stale'

# UsageLedger attempt outcomes and the separate preflight bucket.
USAGE_OUTCOME_SUCCESS = 'success'
USAGE_OUTCOME_FAILED = 'failed'
# HTTP succeeded but content validation rejected the reply (tokens still count).
USAGE_OUTCOME_REJECTED = 'rejected'
USAGE_STAGE_PREFLIGHT = 'preflight'
USAGE_NON_API_CACHE_HIT = 'cache_hit'
USAGE_NON_API_DEDUP = 'dedup'
USAGE_NON_API_RESUME = 'resume'
# Cache directory created next to the target by --cache2target.
TARGET_CACHE_DIR_NAME = 'cache'
# Glossary looked up next to the target when --glossary is not given; the
# origin labels name the level of that lookup chain in the log.
GLOSSARY_FILENAME = 'glossary.json'
GLOSSARY_ORIGIN_OPTION = '--glossary'
GLOSSARY_ORIGIN_TARGET = 'next to the target'
# Key-context catalog. init writes it beside the profile; a file next to the
# target or a manifest field replaces that catalog entirely.
CONTEXT_FILENAME = 'context.toml'
CONTEXT_ORIGIN_OPTION = '--context'
CONTEXT_ORIGIN_TARGET = 'next to the target'
CONTEXT_ORIGIN_PROGRAM = 'next to the program'
CONTEXT_MATCH_LAST = 'last'
CONTEXT_MATCH_PATH = 'path'
CONTEXT_MATCHES = (CONTEXT_MATCH_LAST, CONTEXT_MATCH_PATH)
# One rule of the init catalog: name, match, pattern, slot, priority, text.
# Speaker rules precede the generic suffix of the same slot.
DEFAULT_CONTEXT_RULES = (
    ("speaker-male", CONTEXT_MATCH_LAST, r"(?i)^speaker_(?:.*_)?male$", "gender", 10,
     "Speaker is MALE - use masculine verb endings and pronouns if the target language marks gender there"),
    ("speaker-female", CONTEXT_MATCH_LAST, r"(?i)^speaker_(?:.*_)?female$", "gender", 10,
     "Speaker is FEMALE - use feminine verb endings and pronouns if the target language marks gender there"),
    ("suffix-masculine", CONTEXT_MATCH_LAST, r"(?i)(?:_male|_m|_masculine)$", "gender", 10,
     "Use MASCULINE grammatical forms if the target language has grammatical gender (male speaker/subject)"),
    ("suffix-feminine", CONTEXT_MATCH_LAST, r"(?i)(?:_female|_f|_feminine)$", "gender", 10,
     "Use FEMININE grammatical forms if the target language has grammatical gender (female speaker/subject)"),
    ("suffix-neuter", CONTEXT_MATCH_LAST, r"(?i)(?:_neutral|_n|_neuter)$", "gender", 10,
     "Use NEUTER grammatical forms if the target language has grammatical gender"),
    ("suffix-plural", CONTEXT_MATCH_LAST, r"(?i)(?:_plural|_many|_multiple)$", "plural", 5,
     "Translate in PLURAL form (many items) if the target language distinguishes number"),
    ("suffix-singular", CONTEXT_MATCH_LAST, r"(?i)(?:_single|_one|_singular)$", "plural", 5,
     "Translate in SINGULAR form (one item) if the target language distinguishes number"),
    ("suffix-few", CONTEXT_MATCH_LAST, r"(?i)_few$", "plural", 5,
     "Translate for FEW items (a small count, e.g. 2-4) if the target language has a dedicated form for it"),
    ("suffix-zero", CONTEXT_MATCH_LAST, r"(?i)(?:_zero|_none|_empty)$", "plural", 5,
     "Translate for ZERO items (no items) if the target language has a distinct form for it"),
    ("prefix-count", CONTEXT_MATCH_LAST, r"(?i)^count_", "plural", 3,
     "Translate as a COUNTABLE noun"),
    ("suffix-formal", CONTEXT_MATCH_LAST, r"(?i)(?:_formal|_polite|_respectful)$", "formality", 7,
     "Use FORMAL address forms if the target language distinguishes formal/informal address (formal tone)"),
    ("suffix-informal", CONTEXT_MATCH_LAST, r"(?i)(?:_informal|_casual|_friendly)$", "formality", 7,
     "Use INFORMAL address forms if the target language distinguishes formal/informal address (casual tone)"),
)

# Log file name: conductor_<target name>_<start time>.log
LOG_FILE_PREFIX = 'conductor'
LOG_TIMESTAMP_FORMAT = '%Y%m%d_%H%M%S'

# OS-level locks. The cache directory and every result root are locked
# through this file inside them; a target is locked on the
# file itself. On Windows the locked byte lies far beyond the end of any
# realistic input file, so locking it never blocks reading the content
# (Windows byte-range locks are mandatory). The offset stays below 2 GiB to
# remain valid for 32-bit file offsets.
CACHE_LOCK_FILENAME = '.llmc.lock'
# Owner marker of a shared result/<target name>/ directory: one line with
# the absolute, case-folded path of the target that claimed it.
RESULT_OWNER_FILENAME = '.llmc.target'
LOCK_REGION_OFFSET = 0x7FFFFFF0
LOCK_REGION_LENGTH = 1

# Prompt injection markers (user places these in prompt templates)
LINGUISTIC_CONTEXT_MARKER = "{LINGUISTIC_CONTEXT}"
GLOSSARY_MARKER = "{GLOSSARY}"
# Verification-only marker: the masked source, inserted for
# alignment reference. Empty for translation - never present.
ORIGINAL_TEXT_MARKER = "{ORIGINAL_TEXT}"
# Optional per-leaf path inserted into the user prompt sent to the API.
# When the marker is present, the substituted path is part of the request
# hashed for the cache and in-run dedup. When it is absent, the path stays
# diagnostic and does not split otherwise identical requests.
RESOURCE_KEY_MARKER = "{RESOURCE_KEY}"
# How a winning context hint was chosen. Preview reports these; they do not
# change slot resolution order.
HINT_ORIGIN_EXACT = "exact"
HINT_ORIGIN_RULE = "rule"
HINT_ORIGIN_INHERITED = "inherited"
# Offline verification preview while stage all still has no translation.
PREVIEW_VERIFICATION_PRELIMINARY_NOTE = (
    "Future translation is not yet known; this editor request is preliminary "
    "and uses the original text as a placeholder."
)
TRANSLATION_TEXT_MARKER = "Text to translate:\n"
VERIFICATION_TEXT_MARKER = "Text to proofread:\n"

# Prompt block labels the engine inserts at the markers above.
# Not user-configurable: changing a label requires matching system-prompt
# wording (e.g. "If an [ORIGINAL] block is present...").
LINGUISTIC_CONTEXT_BLOCK_TEMPLATE = "\n[LINGUISTIC CONTEXT]: {instructions}.\n"
GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE = "\n[GLOSSARY DEFINITIONS]: {entries}.\n"
ORIGINAL_TEXT_BLOCK_TEMPLATE = "\n[ORIGINAL]: {masked_original}\n"
# Appended after ORIGINAL_TEXT_BLOCK_TEMPLATE only when the masked original
# actually contains markers (non-empty tag_map). Without markers the note
# is noise and can provoke fabricated_tag / tag_marker_mismatch.
ORIGINAL_TEXT_BLOCK_NOTE = (
    "(reference only - marker numbers may not align with the text below)\n"
)

# Cache key schema version. Written into every new cache entry; load()
# discards entries without it or with another value, so a key format change
# never needs a manual cleanup of cache_dir.
# v2: generation-affecting sampling parameters join the key identity.
# v5: invalidate replies accepted before marker-origin fragment validation.
CACHE_KEY_VERSION = 6
LEGACY_MIGRATION_KEY_VERSION = 5
MIGRATION_BASELINE_COMMIT = '35626c23a7a058ef97c4509a52548cc8960259c9'
MIGRATION_SOURCE_VERSION = '1.1.4'
MIGRATION_GUARD_SUFFIX = '.migration.json'
MIGRATION_DIRECTORY = '.conductor-migrations'
NATIVE_JOURNAL_VERSION = 10
# Closed migration documents; checked against the published schema in meta tests.
JOURNAL_FIELDS = {
    'migration_journal': frozenset([
        'kind', 'schema_version', 'operation_id', 'state', 'commit_receipt', 'source_bindings', 'archives',
        'artifacts', 'guards', 'locks', 'prior_archives', 'causes'
    ]),
    'migration_artifact': frozenset([
        'artifact_id', 'artifact_kind', 'owner_digest', 'action', 'old_path', 'new_path', 'before_digest',
        'after_digest', 'backup', 'prepared', 'original_access', 'installed_access', 'dependencies', 'receipt'
    ]),
    'archive_reference': frozenset(['operation_id', 'archive_id', 'digest']),
    'archive_entry': frozenset([
        'archive_id', 'relative_path', 'roles', 'digest', 'size_bytes', 'source_version', 'source_path',
        'owner_digest', 'access'
    ]),
    'guard': frozenset(['path', 'journal_path', 'operation_id']),
    'source_binding': frozenset([
        'binding_id', 'source_version', 'original_path', 'artifact_kind', 'source_digest', 'source_ref',
        'target_path', 'target_digest', 'owner_digest', 'dependencies'
    ]),
    'posix_access': frozenset(['platform', 'uid', 'gid', 'mode', 'access_acl', 'default_acl']),
    'windows_access': frozenset([
        'platform', 'owner_sid', 'group_sid', 'dacl_sddl', 'dacl_protected', 'dacl_auto_inherited',
        'file_attributes'
    ]),
    'receipt': frozenset([
        'operation_id', 'path', 'action', 'effect', 'written', 'durability', 'before_digest', 'after_digest',
        'error_code', 'reason_code'
    ]),
    'commit_receipt': frozenset(['operation_id', 'commit', 'rollback', 'error_code', 'reason_code']),
    'cause': frozenset([
        'exit_code', 'error_code', 'reason_code', 'message', 'relative_path', 'stage', 'key_path'
    ]),
}
NATIVE_ARTIFACT_KINDS = frozenset([
    'conductor', 'profile', 'context', 'manifest', 'glossary', 'source', 'draft', 'work_owner', 'work_lock',
    'cache_lock', 'progress', 'cache', 'stage_view', 'final_output', 'leaf_sidecar', 'review_package',
    'review_preview', 'request_preview', 'run_report', 'usage_report', 'export_report', 'heartbeat',
    'prefix_catalog', 'migration_journal', 'migration_guard', 'archive', 'prepared', 'temporary',
    'diagnostic_log', 'legacy_resume', 'progress_backup', 'progress_quarantine', 'rejected_reply',
    'rejected_reply_metadata'
])
NATIVE_ERROR_CODES = frozenset([
    'internal_error', 'invalid_argument', 'invalid_input', 'invalid_configuration', 'unsupported_version',
    'invalid_format', 'invalid_path', 'path_conflict', 'owner_conflict', 'lock_unavailable',
    'api_unavailable', 'network', 'parse', 'truncated', 'refusal', 'rejected', 'failure_ratio_exceeded',
    'consecutive_failures', 'mandatory_write_failed', 'read_failed', 'cache_cleanup_failed', 'interrupted',
    'write_failed', 'replace_failed', 'durability_failed', 'commit_unknown', 'rollback_failed',
    'recovery_required', 'permission_denied', 'access_unverified', 'source_unavailable', 'source_conflict',
    'request_incompatible', 'invalid_dependency', 'prefix_invalid', 'invalid_review', 'stale_review',
    'conflicting_answers'
])
NATIVE_REASON_CODES = frozenset([
    'empty_input', 'whitespace_only', 'excluded_content', 'format_only', 'depth_limit', 'transform_missing',
    'transform_degraded', 'refine_missing', 'input_missing', 'original_missing', 'draft_missing',
    'dependency_missing', 'dependency_changed', 'provenance_unavailable', 'provenance_changed',
    'source_changed', 'profile_changed', 'request_key_mismatch', 'stage_fingerprint_mismatch',
    'invalid_identity', 'accepted_missing', 'candidate_unavailable', 'candidate_rejected', 'newline_in_reply',
    'tag_marker_mismatch', 'fabricated_tag', 'invalid_tag_nesting', 'tag_nesting_skipped',
    'response_too_long', 'foreign_script', 'unexpected_latin', 'response_type_invalid', 'network', 'parse',
    'truncated', 'refusal', 'interrupted', 'cache_expired', 'cache_revoked', 'cache_conflict',
    'cache_disabled', 'cache_not_checked', 'prefix_missing', 'prefix_duplicate', 'prefix_stale',
    'prefix_corrupt', 'prefix_wrong_owner', 'prefix_unsupported_version', 'prefix_invalid_address',
    'missing_marker', 'repeated_marker', 'unresolved_setup_marker', 'invalid_template', 'unused_context',
    'unused_glossary', 'source_version_ambiguous', 'unsupported_source', 'source_evidence_missing',
    'payload_mismatch', 'accepted_identity_mismatch', 'review_revision_changed', 'review_unchanged',
    'review_conflict', 'path_alias', 'owner_mismatch', 'foreign_guard', 'external_change', 'missing_backup',
    'permission_conflict', 'permission_unverified', 'commit_unknown', 'recovery_pending', 'not_selected',
    'not_checked', 'forced_stop', 'write_failed', 'replace_failed', 'durability_failed', 'rollback_failed',
    'internal_error'
])
# Migration effects are a strict subset of the persisted artifact inventory.
MIGRATION_WRITABLE_KINDS = frozenset({
    'conductor', 'profile', 'context', 'manifest', 'work_owner', 'progress',
    'cache', 'stage_view', 'leaf_sidecar', 'prefix_catalog',
})
MIGRATION_REMOVABLE_KINDS = frozenset({'work_owner', 'profile', 'cache', 'manifest', 'context'})
MIGRATION_PROFILE_SOURCE_KINDS = frozenset({'conductor', 'profile'})
MIGRATION_READ_ONLY_KINDS = frozenset({
    'source', 'draft', 'glossary', 'progress_backup', 'progress_quarantine',
    'legacy_resume', 'rejected_reply', 'rejected_reply_metadata', 'final_output',
    'review_package', 'review_preview', 'request_preview', 'run_report', 'usage_report',
    'export_report', 'heartbeat', 'diagnostic_log',
})
SQLITE_SIDE_SUFFIXES = ('-wal', '-shm', '-journal')
NATIVE_JOURNAL_KIND = 'migration_journal'
NATIVE_GUARD_KIND = 'migration_guard'
ARCHIVE_SOURCE = 'source'
ARCHIVE_RECOVERY = 'recovery'
ARCHIVE_PREPARED = 'prepared'
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
STAGING_TOKEN_LENGTH = 16
WINDOWS_BUSY_ERRORS = (32, 33)
MIGRATION_PROFILE_VERSION = '1.1.5'
MIGRATION_PREPARED_SUFFIX = '.prepared.toml'
MIGRATED_CONTEXT_PREFIX = '(inherited from parent) '
MIGRATION_TRANSLATE_KEYWORD = 'translate'
MIGRATION_VERIFY_KEYWORD = 'verify'
NATIVE_CONTEXT_MATCH_KEY = 'key'
NATIVE_SOURCE_VERSIONS = (MIGRATION_SOURCE_VERSION, MIGRATION_PROFILE_VERSION)
PRIVATE_WINDOWS_DIRECTORY_DACL = 'D:P(A;OICI;FA;;;{sid})'
POSIX_ACL_VERSION = 2
POSIX_ACL_TAGS = {1: 'user', 2: 'user', 4: 'group', 8: 'group', 16: 'mask', 32: 'other'}
POSIX_ACL_UNDEFINED_ID = 0xFFFFFFFF
PRIVATE_WINDOWS_DACL = 'D:P(A;;FA;;;{sid})'
WINDOWS_SECURITY_REVISION = 1
WINDOWS_SECURITY_OWNER = 1
WINDOWS_SECURITY_GROUP = 2
WINDOWS_SECURITY_DACL = 4
WINDOWS_TOKEN_QUERY = 8
WINDOWS_TOKEN_USER = 1
WINDOWS_TOKEN_OWNER = 4
WINDOWS_CREATE_NEW = 1
WINDOWS_GENERIC_RW = 0xC0000000
WINDOWS_FILE_ATTRIBUTE_NORMAL = 0x80
WINDOWS_PROTECT_DACL = 0x80000000
WINDOWS_INHERIT_DACL = 0x20000000
MIGRATION_JOURNAL_FILENAME = 'journal.json'
MIGRATION_FORMAT_VERSION = 1
MIGRATION_DIGEST_CHUNK_SIZE = 1024 * 1024
MIGRATION_STYLE_BRANCH = 'style'
MIGRATION_STRICT_BRANCH = 'strict'
MIGRATION_CURRENT_PROFILE = 'current'
MIGRATION_BRANCHES = (MIGRATION_STYLE_BRANCH, MIGRATION_STRICT_BRANCH)
MIGRATION_STRICT_PROFILE_SUFFIX = '.strict.toml'
MIGRATION_PHASE_PLANNED = 'PLANNED'
MIGRATION_PHASE_PREPARED = 'PREPARED'
MIGRATION_PHASE_APPLYING = 'APPLYING'
MIGRATION_PHASE_COMMITTED = 'COMMITTED'
MIGRATION_PHASE_RESTORING = 'RESTORING'
MIGRATION_PHASE_RESTORED = 'RESTORED'
MIGRATION_PROOF_IDENTICAL = 'identical'
MIGRATION_PROOF_DIFFERENT = 'different'
MIGRATION_PROOF_NOT_CHECKED = 'not_checked'
MIGRATION_PROOF_SELECTED = 'selected'
MIGRATION_PROOF_ACCEPTED = 'accepted'
MIGRATION_FUTURE_INPUT_UNAVAILABLE = 'verification_input_unavailable'
CACHE_SECONDS_PER_DAY = 86400
# Separate keyed requests from legacy prompts hashed with the marker removed,
# including the empty-string resource key. Unkeyed hashes stay compatible.
RESOURCE_KEY_CACHE_NAMESPACE = "resource-key-v1"
OPENAI_SAMPLING_CACHE_NAMESPACE = "openai-sampling-v1"

# Logical sampling fields and their runtime_config keys. OpenAI identity uses
# the same transport projection as HTTP: unsupported fields disappear and
# max_tokens_param selects the actual reply-length field. keep_alive is not
# generation-affecting. Ollama keeps the legacy logical-field identity.
CACHE_SAMPLING_IDENTITY_FIELDS = (
    ('temperature', 'temp'),
    ('top_p', 'top_p'),
    ('top_k', 'top_k'),
    ('repeat_penalty', 'repeat_penalty'),
    ('frequency_penalty', 'frequency_penalty'),
    ('presence_penalty', 'presence_penalty'),
    ('num_predict', 'num_predict'),
    ('num_ctx', 'num_ctx'),
    ('stop', 'stop'),
)

# Length (in hex characters) of the request component fingerprints stored in
# a cache entry's metadata. They only explain cache misses
# (CacheManager.diagnose_miss) and are not part of the cache key, so the
# truncated MD5 does not affect caching correctness.
CACHE_FINGERPRINT_LENGTH = 12
# Native 1.2 configuration and artifact names. Released source contracts
# retain their own version-specific constants.
NATIVE_SCHEMA_VERSION = 10
NATIVE_IDENTITY_VERSION = 10
SQLITE_AUXILIARY_SUFFIXES = ('-wal', '-shm', '-journal')
WINDOWS_DRIVE_REMOTE = 4
# Directory enumeration access activates Windows sharing restrictions on renames.
WINDOWS_FILE_LIST_DIRECTORY = 0x1
WINDOWS_FILE_READ_ATTRIBUTES = 0x80
WINDOWS_FILE_SHARE_READ_WRITE = 0x3
WINDOWS_OPEN_EXISTING = 3
WINDOWS_DIRECTORY_NO_REPARSE = 0x02200000
PROFILE_FILENAME = 'profile.toml'
STAGE_TRANSFORM = 'transform'
STAGE_REFINE = 'refine'
NATIVE_STAGES = (STAGE_TRANSFORM, STAGE_REFINE)
INPUT_ORIGINAL = 'original'
INPUT_ACCEPTED_TRANSFORM = 'accepted_transform'
NATIVE_PROTOCOL_OLLAMA = 'ollama'
NATIVE_REQUEST_DOMAIN = 'request'
NATIVE_STAGE_DOMAIN = 'stage'
NATIVE_INPUT_DOMAIN = 'leaf_input'
NATIVE_OUTPUT_DOMAIN = 'leaf_output'
NATIVE_DEPENDENCY_DOMAIN = 'refine_dependency'
NATIVE_SOURCE_DOMAIN = 'source'
NATIVE_INVALID_ANSWER = 'response_type_invalid'
NATIVE_INCOMPATIBLE = 'invalid_identity'
NATIVE_BLOCKED = 'dependency_missing'
NATIVE_UNAVAILABLE = 'candidate_unavailable'
NATIVE_STOPPED = 'forced_stop'
NATIVE_KEY_MISMATCH = 'request_key_mismatch'
NATIVE_PROGRESS = 'progress'
NATIVE_CORRECTION = 'correction'
NATIVE_RESULT_RESUME = 'resume'
NATIVE_RUN_STAGES = (*NATIVE_STAGES, RUN_STAGE_ALL)
NATIVE_SAMPLING_OMITTABLE_PARAMETERS = (
    'temperature', 'top_p', 'top_k', 'repeat_penalty', 'frequency_penalty',
    'presence_penalty', 'max_output_tokens', 'context_window_tokens', 'stop_sequences',
)
WORK_OWNER_FILENAME = '.llmc.owner'
NATIVE_EXPORT_REPORT_FILENAME = 'export_report.json'
NATIVE_USAGE_REPORT_FILENAME = 'usage_report.json'
NATIVE_HEARTBEAT_FILENAME = 'heartbeat.json'
REQUEST_PREFIXES_FILENAME = 'request_prefixes.jsonl'
NATIVE_PREFIX_CATALOG_KIND = 'request_prefix_catalog'
NATIVE_PREFIX_BINDING_KIND = 'request_prefix_binding'
NATIVE_PREFIX_KIND = 'request_prefix'
NATIVE_PREVIEW_KIND = 'request_preview'
NATIVE_MASK_FORMAT_VERSION = 10
NATIVE_PROMPT_TEXT = 'TEXT'
NATIVE_PROMPT_CONTEXT = 'CONTEXT'
NATIVE_PROMPT_GLOSSARY = 'GLOSSARY'
NATIVE_PROMPT_ORIGINAL = 'ORIGINAL_TEXT'
NATIVE_PROMPT_PATH = 'KEY_PATH'
NATIVE_PROMPT_PREFIX = 'REQUEST_PREFIX'
NATIVE_PROMPT_ORIGINAL_MASKED = 'ORIGINAL_IS_MASKED'
NATIVE_PROMPT_MARKERS = frozenset((NATIVE_PROMPT_TEXT, NATIVE_PROMPT_CONTEXT, NATIVE_PROMPT_GLOSSARY,
                                  NATIVE_PROMPT_ORIGINAL, NATIVE_PROMPT_PATH, NATIVE_PROMPT_PREFIX))
NATIVE_PROMPT_CONDITIONS = frozenset((NATIVE_PROMPT_CONTEXT, NATIVE_PROMPT_GLOSSARY,
                                     NATIVE_PROMPT_ORIGINAL, NATIVE_PROMPT_ORIGINAL_MASKED))
NATIVE_REFERENCE_SUBJECTS = frozenset((NATIVE_PROMPT_ORIGINAL, NATIVE_PROMPT_ORIGINAL_MASKED))
NATIVE_CONTENT_SEPARATOR = '; '
NATIVE_GLOSSARY_SEPARATOR = ' = '
INHERITED_PRIORITY_REDUCTION = 5
INHERITED_MIN_PRIORITY = 1
INHERITED_CONFIDENCE_FACTOR = 0.8
NATIVE_PREFIX_DOMAINS = ('source', 'context', 'glossary', 'content')
SHA256_HEX_LENGTH = 64
NATIVE_REFINE_PRELIMINARY_NOTE = (
    'Future transformed text is not yet known; this refine request is preliminary '
    'and uses the original text as a placeholder.'
)
NATIVE_PROFILE_DESCRIPTION = 'Text transformation and refinement on a local Ollama server'
TRANSFORM_TASK_MARKER = '<TRANSFORM_TASK>'
REFINE_TASK_MARKER = '<REFINE_TASK>'
NATIVE_SETUP_MARKERS = (*LANGUAGE_SETUP_MARKERS, TRANSFORM_TASK_MARKER, REFINE_TASK_MARKER)
DEFAULT_TRANSFORM_SYSTEM_PROMPT = (
    'You transform one text value according to the task in the user message.\n'
    'Return only the resulting text, without explanations, alternatives, or Markdown fences.\n'
    'Preserve every protected-fragment marker exactly once. Do not invent markers.\n'
)
DEFAULT_TRANSFORM_USER_PROMPT = (
    f'Task:\n{TRANSFORM_TASK_MARKER}\n\nContext:\n{{CONTEXT}}\n\n'
    'Glossary:\n{GLOSSARY}\n\nText:\n{TEXT}\n'
)
DEFAULT_REFINE_SYSTEM_PROMPT = (
    'You refine one draft text value according to the task in the user message.\n'
    'If the draft already satisfies the task, return it unchanged.\n'
    'Return only the resulting text, without explanations, alternatives, or Markdown fences.\n'
    'Preserve every protected-fragment marker exactly once. Do not invent markers.\n'
    'Original text is reference material only; do not copy its markers into the result.\n'
)
DEFAULT_REFINE_USER_PROMPT = (
    f'Task:\n{REFINE_TASK_MARKER}\n\nContext:\n{{CONTEXT}}\n\n'
    'Glossary:\n{GLOSSARY}\n\nOriginal text (reference only):\n{ORIGINAL_TEXT}\n\nDraft:\n{TEXT}\n'
)
