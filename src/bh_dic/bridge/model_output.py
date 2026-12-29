"""Single strict output schema shared by every bridge backend."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictFloat,
    StrictStr,
    model_validator,
)

from bh_dic.bridge.contracts import BoundedJsonObject
from bh_dic.policies.catalog import get_function_spec
from bh_dic.query.decision import PlanningDecisionVariant

_DECISION_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class PublicHrBridgeOutput(BaseModel):
    """Bounded, data-free answer for non-operational HR conversation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["public_hr_response"]
    text: StrictStr = Field(min_length=1, max_length=1_500)


BridgeModelOutputVariant = Annotated[
    PlanningDecisionVariant | PublicHrBridgeOutput,
    Field(discriminator="kind"),
]


class BridgeModelOutput(RootModel[BridgeModelOutputVariant]):
    model_config = ConfigDict(frozen=True, strict=True)


class PlanningDecisionBridgeOutput(BaseModel):
    """Provider-compatible flat decision, expanded locally from the catalog."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["single_intent", "clarification", "unsupported"]
    function_id: StrictStr | None
    confidence: StrictFloat | None
    question: StrictStr | None
    code: StrictStr | None
    reason: StrictStr | None

    @model_validator(mode="after")
    def validate_decision(self) -> PlanningDecisionBridgeOutput:
        if self.kind == "single_intent":
            if (
                self.function_id is None
                or not 0.0 <= (self.confidence if self.confidence is not None else -1.0) <= 1.0
                or any(value is not None for value in (self.question, self.code, self.reason))
            ):
                raise ValueError("single intent bridge output is inconsistent")
            return self
        if self.kind == "clarification":
            if (
                self.question is None
                or not 1 <= len(self.question) <= 300
                or any(
                    value is not None
                    for value in (self.function_id, self.confidence, self.code, self.reason)
                )
            ):
                raise ValueError("clarification bridge output is inconsistent")
            return self
        if (
            self.code is None
            or _DECISION_CODE.fullmatch(self.code) is None
            or self.reason is None
            or not 1 <= len(self.reason) <= 300
            or any(
                value is not None for value in (self.function_id, self.confidence, self.question)
            )
        ):
            raise ValueError("unsupported bridge output is inconsistent")
        return self


def output_model_for_task(
    configured_model: type[BaseModel],
    payload: BoundedJsonObject,
) -> type[BaseModel]:
    """Narrow the shared bridge schema to the exact request task."""

    if configured_model is not BridgeModelOutput:
        return configured_model
    task = payload.root.get("task")
    if task == "hr_planning":
        return PlanningDecisionBridgeOutput
    if task == "public_hr_response":
        return PublicHrBridgeOutput
    raise ValueError("bridge payload contains an unsupported task")


def normalized_output_payload(
    output: BaseModel,
    request_payload: BoundedJsonObject,
) -> BoundedJsonObject:
    """Remove transport-only envelopes before returning a bridge result."""

    value: dict[str, object]
    if isinstance(output, PlanningDecisionBridgeOutput):
        if output.kind == "single_intent":
            if output.function_id is None or output.confidence is None:
                raise ValueError("single intent output omitted required values")
            function_id = output.function_id
            confidence = output.confidence
            candidates = request_payload.root.get("functions")
            if not isinstance(candidates, list) or function_id not in {
                item.get("function_id") for item in candidates if isinstance(item, dict)
            }:
                raise ValueError("bridge selected a function outside the request scope")
            spec = get_function_spec(function_id)
            if spec is None or not spec.expose_to_model:
                raise ValueError("bridge selected an unknown function")
            value = {
                "kind": "single_intent",
                "intent": {
                    "intent": "bridge_selected_function",
                    "function_id": spec.function_id,
                    "action_class": spec.action_class.value,
                    "employee_id": None,
                    "query": None,
                    "parameters": {},
                    "date_from": None,
                    "date_to": None,
                    "requires_clarification": False,
                    "clarification_question": None,
                    "sensitivity": spec.sensitivity.value,
                    "confidence": confidence,
                },
            }
        elif output.kind == "clarification":
            if output.question is None:
                raise ValueError("clarification output omitted the question")
            question = output.question
            value = {
                "kind": "clarification",
                "question": question,
            }
        else:
            if output.code is None or output.reason is None:
                raise ValueError("unsupported output omitted its reason")
            code = output.code
            reason = output.reason
            value = {
                "kind": "unsupported",
                "code": code,
                "reason": reason,
            }
    else:
        value = output.model_dump(mode="json")
    return BoundedJsonObject.model_validate(value)


__all__ = [
    "BridgeModelOutput",
    "BridgeModelOutputVariant",
    "PlanningDecisionBridgeOutput",
    "PublicHrBridgeOutput",
    "normalized_output_payload",
    "output_model_for_task",
]
