"""Shared, in-memory DSL submission preparation and response handling."""

import ast
import math
import re
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    NoReturn,
    Optional,
    Tuple,
    Type,
    Union,
)
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from ..log_redaction import MASK, is_sensitive_key, redact_text
from .async_base import PyroMindAsyncAPIError
from .base import ERROR_MESSAGE_MAX_LENGTH, PyroMindAPIError, extract_trace_id
from .models import TrainingTaskCreateRequest, TrainingTaskCreateResponse
from .trace import current_trace_id
from .workflow.dsl_converter import DslConverter
from .workflow.validator import CanvasSlotError, DuplicateCanvasNodeError

_StudioAPIError = Union[PyroMindAPIError, PyroMindAsyncAPIError]
_VALIDATION_FAILED = "WORKFLOW_VALIDATION_FAILED"
_OUT_ID_MAX_LENGTH = 255  # Middleware t_task.out_id
_NODE_CODE_MAX_LENGTH = 32  # Middleware t_node.node_code


@dataclass(frozen=True)
class _PreparedDslSubmission:
    request: TrainingTaskCreateRequest
    out_id: str
    node_sources: Dict[str, Tuple[str, int]]


class DslSubmissionMessage(BaseModel):
    """One message in a DSL submission diagnostic."""

    message: str
    truncated: bool


class DslSubmissionValidationIssue(BaseModel):
    """A validation issue and its location in the submitted DSL, if known."""

    scope: Literal["node", "workflow"]
    node_code: Optional[str] = None
    dsl_variable: Optional[str] = None
    dsl_line: Optional[int] = None
    issue_code: Optional[str] = None
    field: Optional[str] = None
    error: List[DslSubmissionMessage]


class DslSubmissionValidationReport(BaseModel):
    """Machine-readable diagnostic for a rejected DSL submission."""

    stage: Literal["dsl_validation", "platform_validation"]
    code: str
    task_id: Optional[str] = None
    out_id: Optional[str] = None
    trace_id: Optional[str] = None
    errors: List[DslSubmissionValidationIssue]


class DslSubmissionValidationError(ValueError):
    """A DSL or Studio workflow validation failure with a structured report."""

    def __init__(self, report: DslSubmissionValidationReport):
        self.report = report
        super().__init__(f"DSL submission validation failed ({report.code})")


class DslSubmissionUnknownError(RuntimeError):
    """Studio may have accepted the request. Use out_id to check its outcome."""

    def __init__(self, out_id: str, trace_id: Optional[str] = None):
        self.out_id = out_id
        self.trace_id = trace_id
        super().__init__(f"DSL submission outcome is unknown (out_id={out_id})")


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() else None


def _message(value: str, secrets: Tuple[str, ...] = ()) -> DslSubmissionMessage:
    for secret in secrets:
        value = value.replace(secret, MASK)
    safe = redact_text(value)
    return DslSubmissionMessage(
        message=safe[:ERROR_MESSAGE_MAX_LENGTH],
        truncated=len(safe) > ERROR_MESSAGE_MAX_LENGTH,
    )


def _secret_values(value: Any, sensitive: bool = False) -> Iterator[str]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _secret_values(child, sensitive or is_sensitive_key(key))
    elif isinstance(value, list):
        for child in value:
            yield from _secret_values(child, sensitive)
    elif sensitive and isinstance(value, str) and value:
        yield value


def _strict_json_literal(value: ast.AST) -> Any:
    """Read JSON values without dropping dynamic items or duplicate keys."""
    if isinstance(value, ast.List):
        return [_strict_json_literal(item) for item in value.elts]
    if isinstance(value, ast.Dict):
        result = {}
        for key, item in zip(value.keys, value.values):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in result:
                raise ValueError
            result[key.value] = _strict_json_literal(item)
        return result
    literal = ast.literal_eval(value)
    if literal is None or type(literal) in (str, bool, int):
        return literal
    if isinstance(literal, float) and math.isfinite(literal):
        return literal
    raise ValueError


def _normalize_node_id(raw: Any) -> str:
    if type(raw) not in (str, int):
        raise ValueError
    # Match the node IDs that Middleware returns in validation results.
    code = str(raw)
    if re.fullmatch(r"0\d+", code):
        code = str(int(code))
    if not code.strip() or len(code) > _NODE_CODE_MAX_LENGTH:
        raise ValueError
    return code


def _convert_dsl(
    dsl: str, name: str, out_id: Optional[str]
) -> Tuple[dict, Dict[str, Tuple[str, int]]]:
    """Check the original AST before passing it to the shared Xyflow converter."""
    sources: Dict[str, Tuple[str, int]] = {}
    variables: Dict[str, str] = {}
    literals: Dict[ast.keyword, Any] = {}

    def fail(
        code: str, message: str, line: Optional[int] = None,
        variable: Optional[str] = None, node_id: Optional[str] = None,
        *, field: Optional[str] = None, previous: Optional[str] = None,
    ) -> NoReturn:
        positions = [(node_id, variable, line)]
        if previous is not None:
            positions.insert(0, (previous, *sources[previous]))
        raise DslSubmissionValidationError(
            DslSubmissionValidationReport(
                stage="dsl_validation",
                code="DSL_VALIDATION_FAILED",
                out_id=out_id,
                errors=[
                    DslSubmissionValidationIssue(
                        scope="node" if var else "workflow",
                        node_code=node_code, dsl_variable=var, dsl_line=lineno,
                        issue_code=code, field=field, error=[_message(message)],
                    )
                    for node_code, var, lineno in positions
                ],
            )
        ) from None

    try:
        # Keep original line numbers and indentation inside multiline literals.
        tree = ast.parse(dsl)
    except (SyntaxError, ValueError) as exc:
        message = exc.msg if isinstance(exc, SyntaxError) else "Invalid DSL syntax"
        fail("INVALID_SYNTAX", message, getattr(exc, "lineno", None))
    if not tree.body:
        fail("EMPTY_WORKFLOW", "DSL must declare at least one node")

    for node in tree.body:
        line = node.lineno
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            fail("UNSUPPORTED_STATEMENT", "Expected a top-level node assignment", line)
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            fail("UNSUPPORTED_ASSIGNMENT", "Expected exactly one variable per node assignment", line)

        call, variable = node.value, node.targets[0].id
        id_arg = next((kw for kw in call.keywords if kw.arg == "id"), None)
        node_id = str(line)
        if id_arg is not None:
            try:
                node_id = _normalize_node_id(ast.literal_eval(id_arg.value))
            except (TypeError, ValueError):
                fail(
                    "INVALID_NODE_ID",
                    "Node id must be a nonempty string or integer of at most "
                    f"{_NODE_CODE_MAX_LENGTH} characters after normalization",
                    line, variable, field="id",
                )
            literals[id_arg] = node_id

        location = (line, variable, node_id)
        if variable in variables:
            fail("DUPLICATE_VARIABLE", "Duplicate DSL variable", *location, previous=variables[variable])
        if node_id in sources:
            fail(
                "DUPLICATE_NODE_ID", "Duplicate node id after normalization",
                *location, field="id", previous=node_id,
            )

        callee = call.func
        while isinstance(callee, ast.Attribute):
            callee = callee.value
        if not isinstance(callee, ast.Name):
            fail("UNSUPPORTED_NODE_TYPE", "Expected a node type name", *location)
        if call.args:
            fail("POSITIONAL_ARGUMENT", "Node arguments must be named", *location)

        seen = set()
        for kw in call.keywords:
            if kw.arg is None:
                fail("UNSUPPORTED_UNPACKING", "Node arguments cannot use ** unpacking", *location)
            if kw.arg in seen:
                fail("DUPLICATE_PARAMETER", "Node argument is specified twice", *location, field=kw.arg)
            seen.add(kw.arg)
            if kw.arg == "id":
                continue
            ref = kw.value.value if isinstance(kw.value, ast.Attribute) else kw.value
            if isinstance(ref, ast.Name):
                if ref.id not in variables:
                    fail("UNDEFINED_REFERENCE", f"Undefined variable: {ref.id}", *location, field=kw.arg)
                continue
            try:
                literals[kw] = _strict_json_literal(kw.value)
            except (TypeError, ValueError):
                fail(
                    "UNSUPPORTED_ARGUMENT", "Expected a JSON-compatible literal or node reference",
                    *location, field=kw.arg,
                )
        variables[variable] = node_id
        sources[node_id] = (variable, line)

    try:
        workflow = DslConverter()._from_ast(tree, name, literals)["workflow"]
    except DuplicateCanvasNodeError as exc:
        variable, line = sources[exc.duplicate_id]
        fail(
            exc.issue_code, str(exc), line, variable, exc.duplicate_id,
            previous=exc.first_id,
        )
    except CanvasSlotError as exc:
        variable, line = sources[exc.node_id]
        fail(exc.issue_code, str(exc), line, variable, exc.node_id, field=exc.field)
    return workflow, sources


def prepare_dsl_submission(
    dsl: str, name: str, out_id: Optional[str]
) -> _PreparedDslSubmission:
    if not isinstance(dsl, str):
        raise TypeError("dsl must be a source string")
    if _text(name) is None:
        raise ValueError("name must be a non-empty string")
    if out_id is not None and (not isinstance(out_id, str) or len(out_id) > _OUT_ID_MAX_LENGTH):
        raise ValueError(f"out_id must be a string of at most {_OUT_ID_MAX_LENGTH} characters")

    workflow, node_sources = _convert_dsl(dsl, name, out_id or None)
    out_id = out_id or f"sdk-dsl:{uuid4()}"
    workflow["id"] = str(uuid4())
    workflow["execution_argos"] = [{"out_id": out_id}]
    return _PreparedDslSubmission(
        request=TrainingTaskCreateRequest(name=name, workflow=workflow),
        out_id=out_id,
        node_sources=node_sources,
    )


def _object(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_identifier(value: Any, secrets: Tuple[str, ...]) -> Optional[str]:
    identifier = _text(value)
    if identifier is not None and _message(identifier, secrets).message == identifier:
        return identifier
    return None


def _platform_validation_issues(
    result: Dict[str, Any],
    submission: _PreparedDslSubmission,
    secrets: Tuple[str, ...],
) -> List[DslSubmissionValidationIssue]:
    errors = result.get("errors")
    if not isinstance(errors, list):
        return []

    issues = []
    for item in errors:
        issue = _object(item)
        message = _text(issue.get("message"))
        if message is None:
            continue
        # Match against the submitted graph before filtering identifiers for display.
        raw_id = issue.get("node_id")
        node_id = str(raw_id) if type(raw_id) is int else _text(raw_id)
        source = submission.node_sources.get(node_id) if node_id is not None else None
        variable, line = source if source is not None else (None, None)
        issues.append(
            DslSubmissionValidationIssue(
                scope="node" if node_id is not None else "workflow",
                node_code=_safe_identifier(node_id, secrets),
                dsl_variable=_safe_identifier(variable, secrets),
                dsl_line=line,
                issue_code=_safe_identifier(issue.get("code"), secrets),
                field=_safe_identifier(issue.get("field"), secrets),
                error=[_message(message, secrets)],
            )
        )
    return issues


def _platform_validation_report(
    failure: _StudioAPIError,
    submission: _PreparedDslSubmission,
) -> Optional[DslSubmissionValidationReport]:
    body = _object(failure.response)
    envelope = _object(body.get("detail")) or body
    error = _object(envelope.get("error"))
    code = error.get("code") or envelope.get("error_code")
    if code != _VALIDATION_FAILED:
        return None

    secrets = tuple(sorted(set(_secret_values(submission.request.workflow)), key=len, reverse=True))
    details = _object(error.get("details"))
    data = _object(envelope.get("data"))
    task_id = details.get("task_id", data.get("task_id"))
    result = _object(details.get("validation_result")) or _object(data.get("validation_result"))
    issues = _platform_validation_issues(result, submission, secrets)
    if not issues:
        message = _text(error.get("message")) or _text(envelope.get("message"))
        issues = [DslSubmissionValidationIssue(
            scope="workflow",
            error=[_message(message or "Workflow validation failed", secrets)],
        )]
    return DslSubmissionValidationReport(
        stage="platform_validation",
        code=_VALIDATION_FAILED,
        task_id=str(task_id) if type(task_id) is int else _text(task_id),
        out_id=submission.out_id,
        trace_id=extract_trace_id(failure.headers),
        errors=issues,
    )


def handle_dsl_submission_error(
    failure: _StudioAPIError, submission: _PreparedDslSubmission
) -> None:
    status = failure.status_code
    if status is None or status >= 500:
        raise DslSubmissionUnknownError(
            submission.out_id, failure.trace_id or current_trace_id()
        ) from None
    report = _platform_validation_report(failure, submission)
    if report is not None:
        raise DslSubmissionValidationError(report) from None


def parse_dsl_submission_response(
    response: Any,
    submission: _PreparedDslSubmission,
    error_type: Type[_StudioAPIError],
) -> TrainingTaskCreateResponse:
    if isinstance(response, dict) and response.get("success") is False:
        error = _object(response.get("error"))
        message = _text(error.get("message")) or _text(response.get("message"))
        failure = error_type(
            message or "Studio creation was rejected",
            status_code=200,
            response=response,
        )
        handle_dsl_submission_error(failure, submission)
        raise failure
    data = response.get("data", response) if isinstance(response, dict) else None
    try:
        result = TrainingTaskCreateResponse.model_validate(data)
    except ValidationError:
        raise DslSubmissionUnknownError(submission.out_id, current_trace_id()) from None
    if not result.task_id.strip():
        raise DslSubmissionUnknownError(submission.out_id, current_trace_id())
    return result
