"""Hrm TaskModel.Radius là int? (TaskModel.cs:348): JSON 0.0 bị System.Text.Json từ chối, nên planner phải gửi số nguyên."""
import json

from pydantic import TypeAdapter

from taskflow_ai.planner.models import PlanStep


def test_radius_field_is_integer_typed():
    ann = str(PlanStep.model_fields["radius"].annotation)
    assert "float" not in ann and "int" in ann


def test_radius_float_input_serialises_as_integer():
    ta = TypeAdapter(PlanStep.model_fields["radius"].annotation)
    for raw in (0, 0.0, 150, 150.0):
        v = ta.validate_python(raw)
        assert isinstance(v, int)
        assert "." not in json.dumps(v)
