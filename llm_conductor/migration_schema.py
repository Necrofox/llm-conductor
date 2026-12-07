"""Frozen fixed settings from released 1.1.4; source commit is recorded below.

Only the explicit upgrade adapter uses these absent-key defaults.
"""

from typing import Any

from llm_conductor.schema import FileSchema, Section, Setting, ValueKind

SOURCE_COMMIT = '35626c23a7a058ef97c4509a52548cc8960259c9'
_SETTINGS: dict[str, Any] = {
    'llm.toml': (
        (('processing',), (
            ('required_content_pattern', 'string', '\\p{L}'),
            ('mask_pattern', 'string', '(?:\\{\\d+\\})|(?:\\n)|(?:<[^>]+>)'),
        )),
        (('meta',), (
            ('name', 'string', 'Local Ollama (qwen2.5:14b)'),
            ('description', 'string', 'Translation and verification on a local Ollama server'),
        )),
        (('preflight',), (
            ('check_availability', 'boolean', True),
            ('timeout', 'integer', 30),
        )),
        (('translation', 'api'), (
            ('url', 'string', 'http://localhost:11434/api/chat'),
            ('type', 'string', 'ollama'),
            ('key_env', 'string', ''),
            ('key', 'string', ''),
            ('timeout', 'integer', 90),
            ('max_retries', 'integer', 3),
            ('retry_backoff_factor', 'number', 2.0),
            ('model', 'string', 'qwen2.5:14b'),
            ('keep_alive', 'string', ''),
            ('max_tokens_param', 'string', 'max_tokens'),
        )),
        (('translation', 'prompts'), (
            ('system', 'string', 'You are an automated localization tool. Translate the English text to Russian.\nCRITICAL RULES: Output ONLY the final translated text. NEVER include explanations,\ncomments, alternatives, or apologies. NEVER mix English words into the translation.\nEven a single word or a short label is text to translate: output only its translation.\nPreserve every formatting marker exactly as it appears and in its correct position.\n'),
            ('strict', 'string', '[CONTEXT: USER INTERFACE TEXT - PRECISE, CONCISE TRANSLATION]{LINGUISTIC_CONTEXT}{GLOSSARY}\nText to translate:\n'),
            ('style', 'string', '[CONTEXT: DIALOGUE AND NARRATIVE TEXT - NATURAL, LIVELY STYLE]{LINGUISTIC_CONTEXT}{GLOSSARY}\nText to translate:\n'),
        )),
        (('translation', 'sampling'), (
            ('frequency_penalty', 'number', 0.0),
            ('presence_penalty', 'number', 0.0),
            ('stop', 'list of strings', ['\n\n', '<|im_end|>', '<|im_start|>']),
            ('omit_parameters', 'list of strings', []),
        )),
        (('translation', 'sampling', 'strict'), (
            ('temperature', 'number', 0.3),
            ('top_p', 'number', 0.15),
            ('top_k', 'integer', 5),
            ('repeat_penalty', 'number', 1.1),
            ('num_predict', 'integer', 150),
            ('num_ctx', 'integer', 2048),
        )),
        (('translation', 'sampling', 'style'), (
            ('temperature', 'number', 0.8),
            ('top_p', 'number', 0.95),
            ('top_k', 'integer', 60),
            ('repeat_penalty', 'number', 1.25),
            ('num_predict', 'integer', 200),
            ('num_ctx', 'integer', 3072),
        )),
        (('verification', 'api'), (
            ('url', 'string', 'http://localhost:11434/api/chat'),
            ('type', 'string', 'ollama'),
            ('key_env', 'string', ''),
            ('key', 'string', ''),
            ('timeout', 'integer', 60),
            ('max_retries', 'integer', 3),
            ('retry_backoff_factor', 'number', 2.0),
            ('model', 'string', 'qwen2.5:14b'),
            ('keep_alive', 'string', ''),
            ('max_tokens_param', 'string', 'max_tokens'),
        )),
        (('verification', 'prompts'), (
            ('system', 'string', 'You are an automated proofreader. You receive text that is ALREADY translated into Russian.\nFix grammar, agreement (gender, number, case) and awkward phrasing; keep the meaning and\nthe length close to the input. CRITICAL RULES: Output ONLY the final Russian text.\nNEVER translate it into English or any other language. NEVER include explanations or lists\nof changes. Preserve every formatting marker exactly as it appears and in its correct\nposition. If the text is already correct, output it unchanged. If an [ORIGINAL] block is\npresent, it is the English source given only for reference - never copy it or its markers\ninto your output.\n'),
            ('edit', 'string', '[TASK: PROOFREAD TRANSLATED TEXT]{LINGUISTIC_CONTEXT}{GLOSSARY}{ORIGINAL_TEXT}\nText to proofread:\n'),
        )),
        (('verification', 'sampling'), (
            ('temperature', 'number', 0.2),
            ('top_p', 'number', 0.9),
            ('top_k', 'integer', 40),
            ('repeat_penalty', 'number', 1.1),
            ('num_predict', 'integer', 200),
            ('num_ctx', 'integer', 2048),
            ('frequency_penalty', 'number', 0.0),
            ('presence_penalty', 'number', 0.0),
            ('stop', 'list of strings', ['\n\n', '<|im_end|>', '<|im_start|>']),
            ('omit_parameters', 'list of strings', []),
        )),
        (('validation',), (
            ('allowed_scripts', 'list of strings', []),
        )),
    ),
    'conductor.toml': (
        (('logging',), (
            ('level', 'string', 'INFO'),
            ('dir', 'string', './logs'),
            ('retention_days', 'integer', 7),
            ('extended_diagnostic', 'boolean', False),
        )),
        (('cache',), (
            ('enabled', 'boolean', True),
            ('dir', 'string', './cache'),
            ('max_size', 'integer', 10000),
            ('expiry_days', 'integer', 30),
            ('auto_save_interval', 'integer', 100),
            ('glossary_patterns_max_size', 'integer', 1000),
        )),
        (('dedup',), (
            ('enabled', 'boolean', True),
        )),
        (('resume',), (
            ('save_interval', 'integer', 10),
        )),
        (('heartbeat',), (
            ('interval', 'integer', 100),
            ('interval_sec', 'integer', 30),
        )),
        (('limits',), (
            ('max_recursion_depth', 'integer', 30),
            ('large_file_threshold_mb', 'integer', 100),
            ('file_operation_timeout', 'integer', 30),
            ('max_error_display', 'integer', 10),
            ('dedup_log_interval', 'integer', 100),
        )),
        (('resilience',), (
            ('max_consecutive_failures', 'integer', 10),
            ('max_failure_ratio', 'number', 0.5),
            ('fail_on_any_error', 'boolean', False),
        )),
        (('validation',), (
            ('enabled', 'boolean', True),
            ('max_length_ratio', 'number', 3.0),
            ('max_length_slack', 'integer', 20),
            ('latin_text_policy', 'string', 'warn'),
            ('save_rejected_replies', 'boolean', False),
        )),
    ),
}


def legacy_schema(name: str) -> FileSchema:
    """Build the pinned source schema, independently of current defaults."""
    return FileSchema(name, "", tuple(Section(path, "", tuple(
        Setting(key, ValueKind(kind), default, "") for key, kind, default in settings
    )) for path, settings in _SETTINGS[name]))
