"""Independent, extensible rules for proposing and writing PDF structure tags.

Each module owns one tag family or structural responsibility. The registry
coordinates text rules without moving PDF writing responsibilities into detectors.
"""

from .registry import DEFAULT_RULE_REGISTRY, RuleRegistry, run_text_rules

__all__ = ["DEFAULT_RULE_REGISTRY", "RuleRegistry", "run_text_rules"]
