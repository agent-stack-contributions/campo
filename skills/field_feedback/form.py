"""Load GitHub issue forms, validate synthetic values, and render bodies."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from skills.field_feedback.models import FieldFeedbackError, FormError, FormField

_HEADING_RE = re.compile(r"(?m)^### ([^\r\n]+)$")
_ANY_HEADING_RE = re.compile(r"(?m)^#{1,6}\s")


def _attestation_option_label(attributes: Mapping[str, Any]) -> str:
    """Return the single required checkbox label used for exact attestation."""
    options = attributes.get("options")
    if not isinstance(options, list) or len(options) != 1:
        raise FormError("the redaction attestation must have one option")
    option = options[0]
    if not isinstance(option, dict) or option.get("required") is not True:
        raise FormError("the redaction attestation option must be required")
    raw_option_label = option.get("label")
    if (
        not isinstance(raw_option_label, str)
        or not raw_option_label.strip()
        or "\n" in raw_option_label
    ):
        raise FormError("the redaction attestation option is invalid")
    return raw_option_label.strip()


def load_form(path: Path) -> tuple[FormField, ...]:
    """Read field IDs and labels from the form file, preserving their order."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise FormError("could not read the issue form") from error
    if not isinstance(raw, dict) or not isinstance(raw.get("body"), list):
        raise FormError("the issue form has no valid body")

    fields: list[FormField] = []
    seen_ids: set[str] = set()
    seen_labels: set[str] = set()
    for item in raw["body"]:
        if not isinstance(item, dict) or "id" not in item:
            continue
        field_id = item["id"]
        attributes = item.get("attributes")
        if not isinstance(field_id, str) or not isinstance(attributes, dict):
            raise FormError("the issue form contains an invalid field")
        label = attributes.get("label")
        validations = item.get("validations", {})
        required = (
            validations.get("required", False)
            if isinstance(validations, dict)
            else False
        )
        option_label = (
            _attestation_option_label(attributes)
            if field_id == "redaction_attestation"
            else None
        )
        if (
            not label
            or not isinstance(label, str)
            or "\n" in label
            or label.startswith("#")
            or not isinstance(required, bool)
            or field_id in seen_ids
            or label in seen_labels
        ):
            raise FormError("the issue form contains an invalid field label")
        fields.append(FormField(field_id, label, required, option_label))
        seen_ids.add(field_id)
        seen_labels.add(label)
    if not fields:
        raise FormError("the issue form contains no identifiable fields")
    return tuple(fields)


def load_values(path: Path, fields: Sequence[FormField]) -> dict[str, str]:
    """Read a JSON object of synthetic values keyed by form field ID."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise FieldFeedbackError("could not read the synthetic values file") from error
    if not isinstance(raw, dict):
        raise FieldFeedbackError("the synthetic values file must contain a JSON object")
    allowed = {field.id for field in fields}
    if any(not isinstance(key, str) or key not in allowed for key in raw):
        raise FieldFeedbackError("the synthetic values contain an unknown field")
    values: dict[str, str] = {}
    for form_field in fields:
        value = raw.get(form_field.id, "")
        if not isinstance(value, str):
            raise FieldFeedbackError("every synthetic value must be a string")
        values[form_field.id] = value
    return values


def _explicit_attestation(value: str, option_label: str | None) -> bool:
    """Accept only the exact checked option supplied by the form."""
    return option_label is not None and value == f"[x] {option_label}"


def render_body(fields: Sequence[FormField], values: Mapping[str, str]) -> str:
    """Render exactly one level-three heading for each form field label."""
    allowed = {form_field.id for form_field in fields}
    if any(key not in allowed for key in values):
        raise FormError("the values contain an unknown field")
    chunks: list[str] = []
    for form_field in fields:
        value = values.get(form_field.id, "")
        if not isinstance(value, str):
            raise FormError("every value must be a string")
        if form_field.required and not value.strip():
            raise FormError("a required form value is empty")
        if "\r" in value or _ANY_HEADING_RE.search(value):
            raise FormError(
                "values cannot contain Markdown headings or carriage returns"
            )
        if form_field.id == "redaction_attestation" and not _explicit_attestation(
            value, form_field.option_label
        ):
            raise FormError("the redaction attestation must be explicit")
        chunks.append(f"### {form_field.label}\n\n{value.strip()}\n")
    return "\n".join(chunks)


def heading_labels(body: str) -> tuple[str, ...]:
    """Return the level-three headings that a form body is allowed to contain."""
    return tuple(match.group(1).strip() for match in _HEADING_RE.finditer(body))
