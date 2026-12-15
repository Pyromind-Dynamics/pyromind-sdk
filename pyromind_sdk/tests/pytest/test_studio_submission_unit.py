import pytest
from pydantic import ValidationError

from pyromind_sdk.client.models import TrainingTaskCreateRequest, WorkflowRunRequest


def test_studio_graph_submission_serializes_business_fields_in_workflow_execution_argos():
    execution_argos = [{"out_id": "agent#run", "metadata": {"run": "r1"}}]
    request = TrainingTaskCreateRequest(
        name="train",
        workflow={"nodes": [], "execution_argos": execution_argos},
    )

    assert request.model_dump() == {
        "name": "train",
        "workflow": {"nodes": [], "execution_argos": execution_argos},
    }
    assert "out_id" not in TrainingTaskCreateRequest.model_fields


@pytest.mark.parametrize("out_id", ["agent#run", "", None, 123])
def test_studio_graph_submission_rejects_top_level_out_id(out_id) -> None:
    with pytest.raises(ValidationError, match=r"workflow\.execution_argos"):
        TrainingTaskCreateRequest(name="train", workflow={"nodes": []}, out_id=out_id)


def test_studio_named_submission_serializes_business_fields_in_execution_argos():
    execution_argos = [{"out_id": "agent#run", "metadata": {"run": "r1"}}]
    request = WorkflowRunRequest(workflow_name="train", execution_argos=execution_argos)

    assert request.model_dump()["execution_argos"] == execution_argos


def test_studio_named_submission_allows_missing_execution_argos():
    request = WorkflowRunRequest(workflow_name="train")

    assert request.model_dump()["execution_argos"] is None
