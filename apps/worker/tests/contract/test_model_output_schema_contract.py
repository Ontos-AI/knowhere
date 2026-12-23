"""Every parse model call states its reply's JSON Schema.

A JSON call passes the schema of the shape its prompt asks for; a free-text
call passes ``output_schema=None``. The local agent validates JSON replies
against the schema, so a call that left it out would go unchecked there.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

from jsonschema import Draft7Validator

_WORKER_SERVICES = Path(__file__).resolve().parents[2] / "app" / "services"
_SHARED_AI = (
    Path(__file__).resolve().parents[4]
    / "packages"
    / "shared-python"
    / "shared"
    / "services"
    / "ai"
)
_CALL_ROOTS = (
    _WORKER_SERVICES / "document_parser",
    _WORKER_SERVICES / "document_agent",
    _WORKER_SERVICES / "page_memory",
    _WORKER_SERVICES / "connect_builder",
    _SHARED_AI / "summary",
)

# Module-level output schemas, checked to be valid JSON Schema.
_SCHEMA_CONSTANTS = (
    ("app.services.document_agent.coarse_profile.prompts", "COARSE_PROFILE_OUTPUT_SCHEMA"),
    ("app.services.document_agent.page_screen.prompts", "SCREEN_OUTPUT_SCHEMA"),
    ("app.services.document_agent.slide_structure.prompts", "STRUCTURE_OUTPUT_SCHEMA"),
    ("app.services.document_agent.slide_structure.prompts", "GAP_OUTPUT_SCHEMA"),
    ("app.services.document_agent.tools.extract_toc_with_boundaries", "_CONFIRM_OUTPUT_SCHEMA"),
    ("app.services.document_agent.tools.vlm_toc_extractor", "VLM_TOC_BATCH_OUTPUT_SCHEMA"),
    ("app.services.document_agent.tools.judge_toc_source", "_OUTPUT_SCHEMA"),
    ("app.services.document_agent.structure.null_page_react", "_REACT_OUTPUT_SCHEMA"),
    ("app.services.document_agent.structure.toc_pairing", "_NESTING_OUTPUT_SCHEMA"),
    ("app.services.document_parser.formats.excel.header_detect", "_LOCATE_OUTPUT_SCHEMA"),
    ("app.services.document_parser.formats.excel.header_detect", "_HEADERS_OUTPUT_SCHEMA"),
    ("app.services.document_parser.formats.media.chapters", "_BOUNDARIES_OUTPUT_SCHEMA"),
)


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def test_every_model_request_states_its_output_schema() -> None:
    missing: list[str] = []
    for root in _CALL_ROOTS:
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or _call_name(node) != "ModelRequest":
                    continue
                if not any(keyword.arg == "output_schema" for keyword in node.keywords):
                    missing.append(f"{path.relative_to(root.parent)}:{node.lineno}")
    assert missing == []


def test_module_output_schemas_are_valid_json_schema() -> None:
    for module_name, attribute in _SCHEMA_CONSTANTS:
        schema = getattr(importlib.import_module(module_name), attribute)
        Draft7Validator.check_schema(schema)


def test_calibration_answer_keys_are_valid_json_schema() -> None:
    from app.services.document_agent.calibration.prompts import title_start_signal_keys
    from shared.services.ai.model_call import object_schema

    answer_keys = title_start_signal_keys("Appendix", 3)
    for value_schema in answer_keys.values():
        assert isinstance(value_schema["description"], str)
    Draft7Validator.check_schema(object_schema({"answer": {"type": "string"}, **answer_keys}))
