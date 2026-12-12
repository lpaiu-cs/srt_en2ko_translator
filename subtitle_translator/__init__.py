from importlib import import_module

from .config import RuntimeConfig, load_runtime_config, positive_int
from .blocks import hydrate_translation_block
from .glossary import GlossaryStore
from .metrics import TranslationMetrics, append_metrics_log
from .models import (
    Cue,
    EmittedCue,
    GlossaryEntry,
    PhaseTranslationResult,
    QualityGateResult,
    RepairRequest,
    SchemaValidationResult,
    SentenceGroup,
    TranslationBlock,
    TranslationRequest,
)
from .quality import post_wrap_gate, pre_wrap_gate, validate_phase_structure
from .srt_io import read_srt, write_srt

__all__ = [
    "BaseTranslator",
    "Cue",
    "EmittedCue",
    "GlossaryEntry",
    "GlossaryStore",
    "hydrate_translation_block",
    "OpenAIChatTranslator",
    "OpenAIBatchClient",
    "PhaseTranslationResult",
    "QualityGateResult",
    "RepairRequest",
    "RuntimeConfig",
    "SchemaValidationResult",
    "SentenceGroup",
    "TranslationMetrics",
    "TranslationBlock",
    "TranslationRequest",
    "append_metrics_log",
    "build_translator",
    "create_glossary_store",
    "load_runtime_config",
    "post_wrap_gate",
    "positive_int",
    "pre_wrap_gate",
    "read_srt",
    "translate_srt",
    "validate_phase_structure",
    "write_srt",
]

# Subscription projects use only the standard library. Load API dependencies
# on demand while preserving existing imports from subtitle_translator.
_OPTIONAL = {
    "BaseTranslator": "translators",
    "OpenAIChatTranslator": "translators",
    "build_translator": "translators",
    "OpenAIBatchClient": "openai_batch",
    "create_glossary_store": "pipeline",
    "translate_srt": "pipeline",
}


def __getattr__(name):
    if name not in _OPTIONAL:
        raise AttributeError(name)
    value = getattr(import_module(f".{_OPTIONAL[name]}", __name__), name)
    globals()[name] = value
    return value
