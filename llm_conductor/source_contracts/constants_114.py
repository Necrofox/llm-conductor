"""Frozen constants used by the released v1.1.4 source readers."""


CONDUCTOR_CONFIG_FILENAME = 'conductor.toml'

LLM_CONFIG_FILENAME = 'llm.toml'

DEFAULT_LOG_LEVEL = 'INFO'

DEFAULT_LOG_DIR = './logs'

DEFAULT_LOG_RETENTION_DAYS = 7

DEFAULT_LOG_EXTENDED_DIAGNOSTIC = False

DEFAULT_REQUIRED_CONTENT_PATTERN = r'\p{L}'

DEFAULT_MASK_PATTERN = r'(?:\{\d+\})|(?:\n)|(?:<[^>]+>)'

VALID_LOG_LEVELS = ('DEBUG', 'VERBOSE', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')

DEBUG_LOG_LEVELS = ('DEBUG', 'VERBOSE')

DEFAULT_CACHE_ENABLED = True

DEFAULT_CACHE_DIR = './cache'

DEFAULT_CACHE_MAX_SIZE = 10000

DEFAULT_CACHE_EXPIRY_DAYS = 30

DEFAULT_CACHE_AUTO_SAVE_INTERVAL = 100

DEFAULT_GLOSSARY_CACHE_MAX_SIZE = 1000

DEFAULT_DEDUP_ENABLED = True

DEFAULT_HEARTBEAT_INTERVAL = 100

DEFAULT_HEARTBEAT_INTERVAL_SEC = 30

DEFAULT_MAX_RECURSION_DEPTH = 30

DEFAULT_LARGE_FILE_THRESHOLD_MB = 100

DEFAULT_FILE_OPERATION_TIMEOUT = 30

DEFAULT_MAX_ERROR_DISPLAY = 10

DEFAULT_DEDUP_LOG_INTERVAL = 100

DEFAULT_MAX_CONSECUTIVE_FAILURES = 10

DEFAULT_MAX_FAILURE_RATIO = 0.5

DEFAULT_FAIL_ON_ANY_ERROR = False

DEFAULT_VALIDATION_ENABLED = True

DEFAULT_VALIDATION_MAX_LENGTH_RATIO = 3.0

DEFAULT_VALIDATION_MAX_LENGTH_SLACK = 20

DEFAULT_VALIDATION_LATIN_POLICY = 'warn'

DEFAULT_VALIDATION_SAVE_REJECTED_REPLIES = False

VALID_LATIN_POLICIES = ('warn', 'reject')

DEFAULT_VALIDATION_ALLOWED_SCRIPTS = ()

EXAMPLE_EN_RU_ALLOWED_SCRIPTS = ('cyrillic',)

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
    "You are an automated localization tool. Translate the English text to Russian.\n"
    "CRITICAL RULES: Output ONLY the final translated text. NEVER include explanations,\n"
    "comments, alternatives, or apologies. NEVER mix English words into the translation.\n"
    "Even a single word or a short label is text to translate: output only its translation.\n"
    "Preserve every formatting marker exactly as it appears and in its correct position.\n"
)

DEFAULT_TRANSLATION_STRICT_PROMPT = (
    "[CONTEXT: USER INTERFACE TEXT - PRECISE, CONCISE TRANSLATION]{LINGUISTIC_CONTEXT}{GLOSSARY}\n"
    "Text to translate:\n"
)

DEFAULT_TRANSLATION_STYLE_PROMPT = (
    "[CONTEXT: DIALOGUE AND NARRATIVE TEXT - NATURAL, LIVELY STYLE]{LINGUISTIC_CONTEXT}{GLOSSARY}\n"
    "Text to translate:\n"
)

DEFAULT_VERIFICATION_SYSTEM_PROMPT = (
    "You are an automated proofreader. You receive text that is ALREADY translated into Russian.\n"
    "Fix grammar, agreement (gender, number, case) and awkward phrasing; keep the meaning and\n"
    "the length close to the input. CRITICAL RULES: Output ONLY the final Russian text.\n"
    "NEVER translate it into English or any other language. NEVER include explanations or lists\n"
    "of changes. Preserve every formatting marker exactly as it appears and in its correct\n"
    "position. If the text is already correct, output it unchanged. If an [ORIGINAL] block is\n"
    "present, it is the English source given only for reference - never copy it or its markers\n"
    "into your output.\n"
)

DEFAULT_VERIFICATION_EDIT_PROMPT = (
    "[TASK: PROOFREAD TRANSLATED TEXT]{LINGUISTIC_CONTEXT}{GLOSSARY}{ORIGINAL_TEXT}\n"
    "Text to proofread:\n"
)

DEFAULT_STOP_SEQUENCES = ("\n\n", "<|im_end|>", "<|im_start|>")

DEFAULT_TRANSLATION_FREQUENCY_PENALTY = 0.0

DEFAULT_TRANSLATION_PRESENCE_PENALTY = 0.0

DEFAULT_TRANSLATION_STRICT_TEMPERATURE = 0.3

DEFAULT_TRANSLATION_STRICT_TOP_P = 0.15

DEFAULT_TRANSLATION_STRICT_TOP_K = 5

DEFAULT_TRANSLATION_STRICT_REPEAT_PENALTY = 1.1

DEFAULT_TRANSLATION_STRICT_NUM_PREDICT = 150

DEFAULT_TRANSLATION_STRICT_NUM_CTX = 2048

DEFAULT_TRANSLATION_STYLE_TEMPERATURE = 0.8

DEFAULT_TRANSLATION_STYLE_TOP_P = 0.95

DEFAULT_TRANSLATION_STYLE_TOP_K = 60

DEFAULT_TRANSLATION_STYLE_REPEAT_PENALTY = 1.25

DEFAULT_TRANSLATION_STYLE_NUM_PREDICT = 200

DEFAULT_TRANSLATION_STYLE_NUM_CTX = 3072

DEFAULT_VERIFICATION_TEMPERATURE = 0.2

DEFAULT_VERIFICATION_TOP_P = 0.9

DEFAULT_VERIFICATION_TOP_K = 40

DEFAULT_VERIFICATION_REPEAT_PENALTY = 1.1

DEFAULT_VERIFICATION_FREQUENCY_PENALTY = 0.0

DEFAULT_VERIFICATION_PRESENCE_PENALTY = 0.0

DEFAULT_VERIFICATION_NUM_PREDICT = 200

DEFAULT_VERIFICATION_NUM_CTX = 2048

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

MAX_OPENAI_STOP_SEQUENCES = 4

MODE_STRICT = 'strict'      # precise, technical translation

MODE_STYLE = 'style'        # translation with natural style

OPERATION_TRANSLATION = 'translation'

OPERATION_VERIFICATION = 'verification'

RUN_STAGE_ALL = 'all'

RUN_STAGE_TRANSLATE = 'translate'

RUN_STAGE_VERIFY = 'verify'

VALID_RUN_STAGES = (RUN_STAGE_ALL, RUN_STAGE_TRANSLATE, RUN_STAGE_VERIFY)

MANIFEST_EXTENSION = '.toml'

LEGACY_LIST_EXTENSION = '.list'

UTF8_BOM = '\ufeff'

RUN_MANIFEST_RUN_KEYS = frozenset({
    'verb', 'result2target', 'cache2target', 'stage', 'strict',
    'llm_config', 'glossary', 'context', 'targets',
})

RUN_MANIFEST_TARGET_KEYS = frozenset({
    'original', 'draft', 'stage', 'strict', 'llm_config', 'glossary', 'context',
})

RESULT_DIR_NAME = 'result'

DEFAULT_RESUME_SAVE_INTERVAL = 10

GLOSSARY_FILENAME = 'glossary.json'

CONTEXT_FILENAME = 'context.toml'

CONTEXT_MATCH_LAST = 'last'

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

RESOURCE_KEY_MARKER = "{RESOURCE_KEY}"

CACHE_KEY_VERSION = 5
CACHE_FILENAME_TEMPLATE = '{operation}_cache.json'
CACHE_REVIEW_OPERATION = 'review_operation'
