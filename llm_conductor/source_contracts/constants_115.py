"""Frozen constants used by the released v1.1.5 source readers."""

import re

CONDUCTOR_CONFIG_FILENAME = 'conductor.toml'

LLM_CONFIG_FILENAME = 'llm.toml'

DEFAULT_LOG_LEVEL = 'INFO'

DEFAULT_LOG_DIR = './logs'

DEFAULT_LOG_RETENTION_DAYS = 7

DEFAULT_LOG_EXTENDED_DIAGNOSTIC = False

DEFAULT_REQUIRED_CONTENT_PATTERN = r'\p{L}'

DEFAULT_MASK_PATTERN = r'(?:\{\d+\})|(?:\n)|(?:<[^>]+>)'

DEFAULT_CONTENT_IDENTITY = (DEFAULT_REQUIRED_CONTENT_PATTERN, DEFAULT_MASK_PATTERN)

CONTENT_MASK_REPLACEMENT = ' '

VALID_LOG_LEVELS = ('DEBUG', 'VERBOSE', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')

DEBUG_LOG_LEVELS = ('DEBUG', 'VERBOSE')

DEFAULT_CACHE_ENABLED = True

DEFAULT_CACHE_DIR = './cache'

DEFAULT_CACHE_MAX_SIZE = 10000

DEFAULT_CACHE_EXPIRY_DAYS = 30

DEFAULT_CACHE_AUTO_SAVE_INTERVAL = 100

DEFAULT_GLOSSARY_CACHE_MAX_SIZE = 1000

DEFAULT_DEDUP_ENABLED = True

DEFAULT_HEARTBEAT_INTERVAL_SEC = 5

DEFAULT_MAX_RECURSION_DEPTH = 30

DEFAULT_LARGE_FILE_THRESHOLD_MB = 100

DEFAULT_FILE_OPERATION_TIMEOUT = 30

DEFAULT_MAX_ERROR_DISPLAY = 10

DEFAULT_DEDUP_LOG_INTERVAL = 100

DEFAULT_MAX_CONSECUTIVE_FAILURES = 10

DEFAULT_MAX_FAILURE_RATIO = 0.5

DEFAULT_FAIL_ON_ANY_ERROR = False

DEFAULT_VALIDATION_ENABLED = True

DEFAULT_VALIDATION_CHECK_TAG_NESTING = False

DEFAULT_VALIDATION_VOID_TAGS = (
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
    'meta', 'source', 'track', 'wbr',
)

DEFAULT_VALIDATION_MAX_LENGTH_RATIO = 3.0

DEFAULT_VALIDATION_MAX_LENGTH_SLACK = 20

DEFAULT_VALIDATION_LATIN_POLICY = 'warn'

DEFAULT_VALIDATION_SAVE_REJECTED_REPLIES = False

VALID_LATIN_POLICIES = ('warn', 'reject')

DEFAULT_VALIDATION_ALLOWED_SCRIPTS = ()

VALID_ALLOWED_SCRIPTS = (
    'latin', 'cyrillic', 'greek', 'arabic', 'hebrew', 'cjk', 'thai',
)

DEFAULT_PROFILE_NAME = 'Local Ollama (qwen2.5:14b)'

DEFAULT_PROFILE_DESCRIPTION = 'Translation and verification on a local Ollama server'

DEFAULT_PREFLIGHT_CHECK_AVAILABILITY = True

DEFAULT_PREFLIGHT_TIMEOUT = 30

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

DEFAULT_API_KEEP_ALIVE = ''

DEFAULT_MAX_TOKENS_PARAM = 'max_tokens'

VALID_MAX_TOKENS_PARAMS = ('max_tokens', 'max_completion_tokens')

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

MIN_TEMPERATURE = 0.0

MAX_TEMPERATURE = 2.0

MIN_TOP_P = 0.0

MAX_TOP_P = 1.0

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

CONFIG_KEY_SUGGESTION_CUTOFF = 0.6

DEFAULT_MARKER_PREFIX = "T"

MAX_OPENAI_STOP_SEQUENCES = 4

VALIDATION_REASON_NEWLINE_IN_REPLY = 'newline_in_reply'

VALIDATION_REASON_TAG_MARKER_MISMATCH = 'tag_marker_mismatch'

VALIDATION_REASON_FABRICATED_TAG = 'fabricated_tag'

VALIDATION_REASON_INVALID_TAG_NESTING = 'invalid_tag_nesting'

VALIDATION_WARNING_TAG_NESTING_SKIPPED = 'tag_nesting_skipped'

VALIDATION_REASON_RESPONSE_TOO_LONG = 'response_too_long'

VALIDATION_REASON_FOREIGN_SCRIPT = 'foreign_script'

VALIDATION_REASON_UNEXPECTED_LATIN = 'unexpected_latin'

OPERATION_TRANSLATION = 'translation'

OPERATION_VERIFICATION = 'verification'

RUN_STAGE_ALL = 'all'

RUN_STAGE_TRANSLATE = 'translate'

RUN_STAGE_VERIFY = 'verify'

VALID_RUN_STAGES = (RUN_STAGE_ALL, RUN_STAGE_TRANSLATE, RUN_STAGE_VERIFY)

MANIFEST_EXTENSION = '.toml'

LEGACY_LIST_EXTENSION = '.list'

UTF8_BOM = '\ufeff'

MANIFEST_DRIVE_PATTERN = re.compile(r'^[A-Za-z]:')

RUN_MANIFEST_RUN_KEYS = frozenset({
    'verb', 'result2target', 'cache2target', 'stage',
    'llm_config', 'glossary', 'context', 'targets',
})

RUN_MANIFEST_TARGET_KEYS = frozenset({
    'original', 'draft', 'stage', 'llm_config', 'glossary', 'context',
})

RESULT_DIR_NAME = 'result'

PROGRESS_DB_FILENAME = 'progress.sqlite'

PROGRESS_SCHEMA_VERSION = 2

INPUT_UNKNOWN = 'unknown'

RESUME_DIR_NAME = 'resume'

CACHE_FILENAME_TEMPLATE = '{operation}_cache.json'
CACHE_REVIEW_OPERATION = 'review_operation'
CACHE_SECONDS_PER_DAY = 86400

DEFAULT_RESUME_SAVE_INTERVAL = 10

GLOSSARY_FILENAME = 'glossary.json'

CONTEXT_FILENAME = 'context.toml'

CONTEXT_MATCH_LAST = 'last'

CONTEXT_MATCH_PATH = 'path'

CONTEXT_MATCHES = (CONTEXT_MATCH_LAST, CONTEXT_MATCH_PATH)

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

LINGUISTIC_CONTEXT_MARKER = "{LINGUISTIC_CONTEXT}"

GLOSSARY_MARKER = "{GLOSSARY}"

ORIGINAL_TEXT_MARKER = "{ORIGINAL_TEXT}"

RESOURCE_KEY_MARKER = "{RESOURCE_KEY}"

HINT_ORIGIN_EXACT = "exact"

HINT_ORIGIN_RULE = "rule"

HINT_ORIGIN_INHERITED = "inherited"

TRANSLATION_TEXT_MARKER = "Text to translate:\n"

VERIFICATION_TEXT_MARKER = "Text to proofread:\n"

LINGUISTIC_CONTEXT_BLOCK_TEMPLATE = "\n[LINGUISTIC CONTEXT]: {instructions}.\n"

GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE = "\n[GLOSSARY DEFINITIONS]: {entries}.\n"

ORIGINAL_TEXT_BLOCK_TEMPLATE = "\n[ORIGINAL]: {masked_original}\n"

ORIGINAL_TEXT_BLOCK_NOTE = (
    "(reference only - marker numbers may not align with the text below)\n"
)

CACHE_KEY_VERSION = 6

MIGRATION_GUARD_SUFFIX = '.migration.json'

MIGRATION_DIRECTORY = '.conductor-migrations'

MIGRATION_JOURNAL_FILENAME = 'journal.json'

MIGRATION_FORMAT_VERSION = 1

MIGRATION_STYLE_BRANCH = 'style'

MIGRATION_STRICT_BRANCH = 'strict'

MIGRATION_BRANCHES = (MIGRATION_STYLE_BRANCH, MIGRATION_STRICT_BRANCH)

TAG_NESTING_SETTING_NAMES = ('check_tag_nesting', 'void_tags')

MIGRATION_PHASE_PLANNED = 'PLANNED'

MIGRATION_PHASE_PREPARED = 'PREPARED'

MIGRATION_PHASE_APPLYING = 'APPLYING'

MIGRATION_PHASE_COMMITTED = 'COMMITTED'

MIGRATION_PHASE_RESTORING = 'RESTORING'

MIGRATION_PHASE_RESTORED = 'RESTORED'

RESOURCE_KEY_CACHE_NAMESPACE = "resource-key-v1"

OPENAI_SAMPLING_CACHE_NAMESPACE = "openai-sampling-v1"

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

CACHE_FINGERPRINT_LENGTH = 12
