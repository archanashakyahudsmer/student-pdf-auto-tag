from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import blank, checkbox, document, figure, footer, headline, level, list as list_rules, match_following, paragraph, section, span, table, unscramble_match

ProposalRule = Callable[[dict[str, Any]], list[dict[str, Any]]]


@dataclass(frozen=True)
class RegisteredRule:
    name: str
    module: Any
    description: str


class RuleRegistry:
    """Registry for independent tag-rule modules and optional custom proposal rules.

    Built-in modules are deliberately small and replaceable. A custom proposal
    rule receives a context dictionary and returns ordinary proposal dictionaries.
    """

    def __init__(self) -> None:
        self._rules: dict[str, RegisteredRule] = {}
        self._custom_rules: dict[str, ProposalRule] = {}

    def register_module(self, name: str, module: Any, description: str = "") -> None:
        key = name.strip().casefold()
        if not key:
            raise ValueError("Rule name cannot be empty.")
        self._rules[key] = RegisteredRule(key, module, description or key)

    def get_module(self, name: str) -> Any:
        key = name.strip().casefold()
        if key not in self._rules:
            raise KeyError(f"No tag rule named '{name}' is registered.")
        return self._rules[key].module

    def list_rules(self) -> list[dict[str, str]]:
        return [
            {"name": rule.name, "description": rule.description}
            for rule in self._rules.values()
        ]

    def register_proposal_rule(
        self, name: str, handler: ProposalRule, *, replace: bool = False
    ) -> None:
        key = name.strip().casefold()
        if not key:
            raise ValueError("Custom rule name cannot be empty.")
        if key in self._custom_rules and not replace:
            raise ValueError(f"Custom rule '{name}' is already registered.")
        if not callable(handler):
            raise TypeError("Custom rule handler must be callable.")
        self._custom_rules[key] = handler

    def unregister_proposal_rule(self, name: str) -> None:
        self._custom_rules.pop(name.strip().casefold(), None)

    def build_text_proposals(
        self, blocks: list[dict[str, Any]], page_number: int, baseline: float, page: Any = None
    ) -> dict[str, Any]:
        """Run isolated Match-the-Following exception, then normal text rules."""
        unscramble_result = unscramble_match.detect_unscramble_match(blocks, page_number, page)
        match_result = (
            {"confirmed": False, "reason": "superseded_by_unscramble_match", "proposals": [], "consumed_keys": set()}
            if unscramble_result.get("confirmed")
            else match_following.detect_match_following(blocks, page_number, page)
        )
        rule_blocks = blocks
        if unscramble_result.get("confirmed") or match_result.get("confirmed"):
            consumed = set(
                (unscramble_result if unscramble_result.get("confirmed") else match_result).get("consumed_keys") or set()
            )
            filtered_blocks: list[dict[str, Any]] = []
            for block_index, block in enumerate(blocks):
                kept = []
                for line_index, line in enumerate(block.get("lines", [])):
                    key = (int(line.get("source_block_index", block_index)), int(line.get("source_line_index", line_index)))
                    if key not in consumed:
                        kept.append(dict(line))
                if kept:
                    filtered_blocks.append({**block, "lines": kept, "text": "\n".join(str(row.get("text") or "") for row in kept)})
            rule_blocks = filtered_blocks

        paragraph_module = self.get_module("paragraph")
        page_column_evidence = paragraph_module.annotate_multi_column_page_layout(rule_blocks)

        list_module = self.get_module("list")
        list_result = list_module.build_list_rule_output(rule_blocks, page_number)
        proposals = (
            list(unscramble_result.get("proposals") or [])
            + list(match_result.get("proposals") or [])
            + list(list_result["proposals"])
        )
        remaining = list_result["non_list_items"]

        headline_module = self.get_module("headline")
        span_module = self.get_module("span")

        # Non-list lines are grouped into complete logical paragraphs before
        # assigning P. This prevents one P StructElem per printed/wrapped line.
        paragraph_candidates = paragraph_module.group_paragraph_lines(remaining)
        for index, item in enumerate(paragraph_candidates, start=1):
            proposal = headline_module.build_headline_proposal(item, page_number, index, baseline)
            if proposal is None:
                proposal = paragraph_module.build_paragraph_proposal(item, page_number, index)
            if proposal is None:
                continue
            proposals.append(proposal)
            proposals.extend(span_module.build_inline_span_proposals(
                proposal, page_number=page_number
            ))

        context = {
            "page_number": page_number,
            "baseline": baseline,
            "blocks": rule_blocks,
            "non_list_items": remaining,
            "proposals": list(proposals),
            "page_column_evidence": page_column_evidence,
        }
        for custom_rule in self._custom_rules.values():
            additions = custom_rule(context)
            if additions:
                proposals.extend(additions)
                context["proposals"] = list(proposals)

        return {
            "proposals": proposals,
            "non_list_items": remaining,
            "list_line_count": list_result["list_line_count"],
            "match_following": {key: value for key, value in match_result.items() if key not in {"proposals", "consumed_keys"}},
            "unscramble_match": {key: value for key, value in unscramble_result.items() if key not in {"proposals", "consumed_keys"}},
        }

    def detect_table_proposals(
        self, plumber_page: Any, page_number: int, existing_proposals: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return self.get_module("table").detect_table_rule(
            plumber_page, page_number, existing_proposals
        )

    def reconcile_table_ownership(
        self,
        page_proposals: list[dict[str, Any]],
        table_proposals: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Reconcile table/list hierarchy and assign populated cell content."""
        return self.get_module("table").reconcile_table_content_ownership(
            page_proposals, table_proposals
        )


DEFAULT_RULE_REGISTRY = RuleRegistry()
DEFAULT_RULE_REGISTRY.register_module("blank", blank, "Blank response lines, answer-bearing blank Spans and parent context")
DEFAULT_RULE_REGISTRY.register_module("checkbox", checkbox, "Static checkbox detection, checked state, column label and parent association")
DEFAULT_RULE_REGISTRY.register_module("figure", figure, "PyMuPDF-native raster placements, conservative one-image Forms, and connected vector diagrams become Figure elements; no OpenCV dependency in Figure detection")
DEFAULT_RULE_REGISTRY.register_module("footer", footer, "Recurring footer identification and Pagination/Footer artifact rules")
DEFAULT_RULE_REGISTRY.register_module("paragraph", paragraph, "Paragraph proposals and matching-row overrides")
DEFAULT_RULE_REGISTRY.register_module("headline", headline, "Headline proposals using independent heading-level rules")
DEFAULT_RULE_REGISTRY.register_module("level", level, "H1/H2 level thresholds and evidence")
DEFAULT_RULE_REGISTRY.register_module("list", list_rules, "All list marker, grouping, nesting, L/LI/Lbl/LBody and list-inline Span rules")
DEFAULT_RULE_REGISTRY.register_module("match_following", match_following, "Isolated Match/Connect instruction, two-column and native connector-graph matching exception")
DEFAULT_RULE_REGISTRY.register_module("unscramble_match", unscramble_match, "Exact-instruction, anagram- and native-connector-gated word unscrambling plus definition matching")
DEFAULT_RULE_REGISTRY.register_module("table", table, "Table, row and cell detection proposals")
DEFAULT_RULE_REGISTRY.register_module("section", section, "Top-level Sect structure element")
DEFAULT_RULE_REGISTRY.register_module("document", document, "PDF Document structure root")
DEFAULT_RULE_REGISTRY.register_module("span", span, "Inline Span candidate rules for paragraphs/headlines")


def run_text_rules(
    blocks: list[dict[str, Any]], page_number: int, baseline: float,
    registry: RuleRegistry = DEFAULT_RULE_REGISTRY, page: Any = None,
) -> dict[str, Any]:
    return registry.build_text_proposals(blocks, page_number, baseline, page=page)
