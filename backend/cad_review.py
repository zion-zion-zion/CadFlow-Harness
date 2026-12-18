"""Structured, read-only review of one validated CadFlow model.

The reviewer is deliberately host-side rather than a DeepAgents subagent.  It
receives the project prompt, the exact model source, deterministic CAD facts,
and hash-bound final renders, then returns a bounded ``pass``/``fail`` result.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import stat
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from .cad_executor import ExecutionResult
from .agent_logging import (
    REVIEWER_AGENT_ID,
    REVIEWER_AGENT_NAME,
    REVIEWER_AGENT_ROLE,
)
from .product_artifact import ProductArtifactError, load_product_artifact


REVIEWER_VERSION = "cad-review-v1"
ALLOWED_CATEGORIES = frozenset(
    {
        "missing_feature",
        "dimensions",
        "alignment",
        "geometry",
        "manufacturability",
        "review_infrastructure",
    }
)
ALLOWED_SEVERITIES = frozenset({"blocking", "major", "minor"})
MAX_FINDINGS = 32
MAX_MODEL_SOURCE_CHARS = 120_000
MAX_REQUEST_CHARS = 32_000
MAX_SOURCE_SNAPSHOT_BYTES = 2 * 1024 * 1024
REVIEWER_REASONING_EFFORT = "low"
REVIEWER_TIMEOUT_SECONDS = 90
REVIEW_JSON_SCHEMA: dict[str, Any] = {
    "title": "cad_review",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["pass", "fail"]},
        "summary": {"type": "string"},
        "checked_requirements": {"type": "array", "items": {"type": "string"}},
        "findings": {
            "type": "array",
            "maxItems": MAX_FINDINGS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "category": {"type": "string", "enum": sorted(ALLOWED_CATEGORIES)},
                    "severity": {"type": "string", "enum": sorted(ALLOWED_SEVERITIES)},
                    "requirement": {"type": "string"},
                    "observed": {"type": "string"},
                    "evidence": {"type": "object"},
                    "confidence": {"type": ["number", "null"]},
                    "recommendation": {"type": ["string", "null"]},
                },
                "required": ["category", "severity", "requirement", "observed"],
            },
        },
    },
    "required": ["status", "summary", "findings", "checked_requirements"],
}


@dataclass(frozen=True)
class ReviewFinding:
    """One bounded, actionable review observation."""

    category: str
    severity: str
    requirement: str
    observed: str
    evidence: dict[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    recommendation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReviewResult:
    """The persisted contract returned by the ``cad_review`` tool."""

    status: str
    summary: str
    findings: tuple[ReviewFinding, ...] = ()
    checked_requirements: tuple[str, ...] = ()
    model_sha256: str | None = None
    evidence_hashes: dict[str, str] = field(default_factory=dict)
    reviewer_version: str = REVIEWER_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "findings": [finding.to_dict() for finding in self.findings],
            "checked_requirements": list(self.checked_requirements),
            "model_sha256": self.model_sha256,
            "evidence_hashes": dict(self.evidence_hashes),
            "reviewer_version": self.reviewer_version,
        }


def _finding(
    *,
    category: str,
    severity: str,
    requirement: str,
    observed: str,
    recommendation: str | None = None,
    evidence: Mapping[str, Any] | None = None,
    confidence: float | None = None,
) -> ReviewFinding:
    if category not in ALLOWED_CATEGORIES:
        category = "geometry"
    if severity not in ALLOWED_SEVERITIES:
        severity = "blocking"
    if confidence is not None:
        confidence = max(0.0, min(float(confidence), 1.0))
    return ReviewFinding(
        category=category,
        severity=severity,
        requirement=requirement[:1000],
        observed=observed[:2000],
        evidence=dict(evidence or {}),
        confidence=confidence,
        recommendation=recommendation[:1000] if recommendation else None,
    )


def _hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _safe_review_root(project_dir: Path, relative: str | None) -> Path | None:
    if not relative:
        return None
    root = project_dir.resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _read_manifest(
    project_dir: Path,
    execution_result: ExecutionResult,
) -> tuple[dict[str, Any] | None, Path | None, list[ReviewFinding]]:
    manifest_path = _safe_review_root(project_dir, execution_result.review_manifest_path)
    review_root = _safe_review_root(project_dir, execution_result.review_artifact_dir)
    if manifest_path is None or review_root is None:
        return None, None, [
            _finding(
                category="review_infrastructure",
                severity="blocking",
                requirement="Final CAD review evidence exists and is hash-bound.",
                observed="The CAD executor did not report a safe review manifest path.",
                recommendation="Run validate_model again to generate final review evidence.",
            )
        ]
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return None, review_root, [
            _finding(
                category="review_infrastructure",
                severity="blocking",
                requirement="Final CAD review evidence exists and is hash-bound.",
                observed="The review manifest is missing.",
                evidence={"path": str(manifest_path)},
            )
        ]
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        return None, review_root, [
            _finding(
                category="review_infrastructure",
                severity="blocking",
                requirement="The review manifest is valid JSON.",
                observed=f"The review manifest could not be read: {type(error).__name__}.",
                evidence={"path": str(manifest_path)},
            )
        ]
    if not isinstance(payload, dict):
        return None, review_root, [
            _finding(
                category="review_infrastructure",
                severity="blocking",
                requirement="The review manifest is a JSON object.",
                observed="The review manifest has an invalid top-level value.",
            )
        ]
    return payload, review_root, []


def _verify_images(
    manifest: Mapping[str, Any],
    review_root: Path,
) -> tuple[dict[str, str], list[ReviewFinding]]:
    hashes: dict[str, str] = {}
    findings: list[ReviewFinding] = []
    for key, label in (("single_render", "single isometric render"), ("contact_sheet", "eight-view contact sheet")):
        metadata = manifest.get(key)
        if not isinstance(metadata, dict):
            findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement=f"A {label} is available for review.",
                    observed=f"Manifest metadata for {label} is missing.",
                )
            )
            continue
        filename = metadata.get("path")
        expected = metadata.get("image_sha256")
        if not isinstance(filename, str) or Path(filename).name != filename:
            findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement=f"The {label} path stays inside its review revision.",
                    observed=f"Manifest path for {label} is invalid.",
                )
            )
            continue
        path = review_root / filename
        if path.is_symlink() or not path.is_file():
            findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement=f"A {label} is available for review.",
                    observed=f"The {label} file is missing.",
                    evidence={"path": str(path)},
                )
            )
            continue
        actual = _hash_file(path)
        if not isinstance(expected, str) or actual != expected:
            findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement=f"The {label} matches the review manifest.",
                    observed=f"The {label} hash does not match the manifest.",
                    evidence={"path": str(path), "expected": expected, "actual": actual},
                )
            )
            continue
        hashes[key] = actual
    return hashes, findings


def _read_source_snapshot(
    project_dir: Path,
    manifest: Mapping[str, Any],
) -> tuple[str | None, list[ReviewFinding]]:
    try:
        product = load_product_artifact(project_dir / "artifacts")
        snapshot_path = product.file_path("source_snapshot")
        raw_records = manifest.get("source_files")
        if not isinstance(raw_records, list) or not raw_records:
            raise ValueError("review manifest source_files are missing")
        expected: dict[str, str] = {}
        for record in raw_records:
            if not isinstance(record, Mapping):
                raise ValueError("review manifest source file record is invalid")
            relative = record.get("path")
            digest = record.get("sha256")
            if (
                not isinstance(relative, str)
                or not relative
                or relative in expected
                or not isinstance(digest, str)
                or len(digest) != 64
            ):
                raise ValueError("review manifest source file identity is invalid")
            expected[relative] = digest

        observed: dict[str, str] = {}
        source_text: dict[str, str] = {}
        total_bytes = 0
        with zipfile.ZipFile(snapshot_path) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise ValueError("source snapshot contains a symbolic link")
                pure_path = PurePosixPath(info.filename)
                if (
                    pure_path.is_absolute()
                    or len(pure_path.parts) < 2
                    or pure_path.parts[0] != "code"
                    or any(part in {"", ".", ".."} for part in pure_path.parts)
                ):
                    raise ValueError("source snapshot contains an unsafe path")
                relative = PurePosixPath(*pure_path.parts[1:]).as_posix()
                if relative in observed:
                    raise ValueError("source snapshot contains a duplicate path")
                total_bytes += info.file_size
                if total_bytes > MAX_SOURCE_SNAPSHOT_BYTES:
                    raise ValueError("source snapshot exceeds the review size limit")
                content = archive.read(info)
                observed[relative] = hashlib.sha256(content).hexdigest()
                source_text[relative] = content.decode("utf-8")
        if observed != expected:
            raise ValueError("source snapshot does not match review source hashes")
        bundled_source = "\n\n".join(
            f"===== code/{relative} =====\n{source_text[relative]}"
            for relative in sorted(source_text)
        )
        return bundled_source, []
    except (
        OSError,
        UnicodeError,
        ValueError,
        zipfile.BadZipFile,
        ProductArtifactError,
    ) as error:
        return None, [
            _finding(
                category="review_infrastructure",
                severity="blocking",
                requirement="Every executed Python source is hash-bound and reviewable.",
                observed=(
                    "The source snapshot could not be verified: "
                    f"{type(error).__name__}: {error}"
                ),
                recommendation="Run validate_model again to rebuild the source snapshot.",
            )
        ]


def _check_dome_profile(request: str, metrics: Mapping[str, Any]) -> list[ReviewFinding]:
    """Block strong STEP evidence of a band proxy only for clear dome requests."""
    dome = re.search(
        r"半球|球冠|球壳|穹顶|圆顶|(?:半圆形?|光滑|平滑|连续|球面|弧形)的?"
        r"(?:锅盖|盖子|盖身|罩壳|灯罩|碗)"
        r"|\b(?:hemisphere|hemispherical|dome|domed|spherical (?:cap|shell|lid))\b",
        request, re.I,
    )
    if not dome:
        return []
    # Do not reinterpret an explicitly faceted or sectional design. Ignore
    # negated qualifiers such as "不要阶梯状" rather than treating them as intent.
    segmentation = (
        r"阶梯|台阶|分层|分段|拼装|独立圆环|多面体|折面|"
        r"\b(?:stepped|faceted|segmented|stacked rings?|separate rings?)\b"
    )
    positive = re.sub(
        r"(?:不要|禁止|不能|避免|不得|不允许|without|not|no)\s*(?:使用|用|做成|a\s+)?"
        rf"(?:{segmentation})", "", request, flags=re.I,
    )
    if re.search(segmentation, positive, re.I):
        return []
    bands = metrics.get("rotational_bands")
    if not isinstance(bands, dict):
        return []
    # Ordinary rims, collars, vents and fasteners are not the dome wall.
    variation = max(
        bands.get("distinct_cone_angles", 0),
        bands.get("distinct_cylinder_radii", 0),
        bands.get("distinct_torus_radii", 0),
    )
    if variation < 4 or bands.get("area_fraction", 0) < 0.50:
        return []
    return [_finding(
        category="geometry", severity="blocking",
        requirement="The requested dome wall is continuous, not a stack of annular bands.",
        observed=(f"STEP contains {bands['full_faces']} coaxial annular faces "
                  f"covering {bands['area_fraction']:.1%} of the surface; "
                  f"solid_count={metrics.get('solid_count')}."),
        evidence=bands,
        recommendation=("Build the wall once from concentric spheres clipped to the opening, "
                        "or revolve a closed section with true arcs. Keep only real fittings separate. "
                        "Do not just fuse rings or increase the segment count."),
    )]


def _deterministic_findings(
    execution_result: ExecutionResult,
    manifest: Mapping[str, Any] | None,
    request_text: str = "",
) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    if execution_result.status != "succeeded":
        findings.append(
            _finding(
                category="geometry",
                severity="blocking",
                requirement="The final CAD execution succeeds.",
                observed=execution_result.error or execution_result.status,
                evidence={"error_type": execution_result.error_type},
            )
        )
        return findings
    if not execution_result.is_validated_product:
        findings.append(
            _finding(
                category="geometry",
                severity="blocking",
                requirement="The semantic CAD product passes deterministic validation.",
                observed=(
                    f"result_kind={execution_result.result_kind}, "
                    f"component_count={execution_result.component_count}, "
                    f"leaf_part_count={execution_result.leaf_part_count}, "
                    f"solid_count={execution_result.solid_count}, "
                    f"validation_status={execution_result.product_validation_status}"
                ),
                evidence={
                    "blocking_failures": list(
                        execution_result.product_validation_failures
                    )
                },
            )
        )
    if execution_result.solid_volume is None or execution_result.solid_volume <= 0:
        findings.append(
            _finding(
                category="geometry",
                severity="blocking",
                requirement="The result has positive volume.",
                observed=f"volume={execution_result.solid_volume}",
            )
        )
    if not execution_result.scene_parse_result.valid:
        findings.append(
            _finding(
                category="geometry",
                severity="blocking",
                requirement="The final Scene Artifact is valid.",
                observed=execution_result.scene_parse_result.error or "invalid scene",
            )
        )
    if manifest is not None:
        metrics = manifest.get("metrics")
        if not isinstance(metrics, dict) or not isinstance(metrics.get("bbox_mm"), list):
            findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement="The review includes deterministic CAD metrics.",
                    observed="The bounding-box metrics are missing or malformed.",
                )
            )
        else:
            findings.extend(_check_dome_profile(request_text, metrics))
    return findings


def _default_reviewer_factory(settings: Any) -> Any:
    from langchain_openai import ChatOpenAI

    arguments: dict[str, Any] = {
        "model": getattr(settings, "review_model_id", None) or settings.model_id,
        "api_key": settings.api_key,
        "max_retries": 1,
        "timeout": REVIEWER_TIMEOUT_SECONDS,
        "use_responses_api": settings.use_responses_api,
    }
    if getattr(settings, "base_url", None):
        arguments["base_url"] = settings.base_url
    if getattr(settings, "use_responses_api", False):
        arguments["reasoning"] = {"effort": REVIEWER_REASONING_EFFORT}
    return ChatOpenAI(**arguments)


def _image_data_uri(path: Path) -> str:
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _review_prompt(
    request_text: str,
    model_source: str,
    manifest: Mapping[str, Any],
    execution_result: ExecutionResult,
) -> str:
    execution_evidence = {
        "result_kind": execution_result.result_kind,
        "component_count": execution_result.component_count,
        "leaf_part_count": execution_result.leaf_part_count,
        "unique_part_count": execution_result.unique_part_count,
        "solid_count": execution_result.solid_count,
        "product_validation_status": execution_result.product_validation_status,
        "product_validation_failures": list(
            execution_result.product_validation_failures
        ),
        "product_validation_checks": list(execution_result.product_validation_checks),
        "scene_parse_result": execution_result.scene_parse_result.to_dict(),
    }
    return (
        "Review the generated CAD model against the user's request. "
        "Only report explicit missing features, visible dimensions, alignment, "
        "geometry, or manufacturability conflicts. Do not invent requirements. "
        "For smooth shells compare STEP surface_types, rotational_bands and part counts "
        "with the requested wall. Reject stacked annuli or faceted substitutes even "
        "when the silhouette looks smooth. Distinguish real rims and separate fittings. "
        "The trusted host executor owns strict Assembly solving, residual checks, "
        "envelope, STEP replay, Scene parsing, and artifact export. "
        "A Passed product_validation_status is authoritative evidence that those "
        "gates passed. Model Source is not required to call solve, validate, render, "
        "or export APIs itself; absence of those calls is not a finding. "
        "Return JSON with status (pass or fail), summary, findings, and "
        "checked_requirements. Any clear conflict is fail; otherwise pass.\n\n"
        f"USER REQUEST:\n{request_text[:MAX_REQUEST_CHARS]}\n\n"
        f"MODEL SOURCES:\n{model_source[:MAX_MODEL_SOURCE_CHARS]}\n\n"
        "DETERMINISTIC EVIDENCE:\n"
        + json.dumps(
            {"execution": execution_evidence, "review_manifest": manifest},
            sort_keys=True,
        )
    )


def _coerce_model_result(raw: Any) -> tuple[str, str, list[ReviewFinding], tuple[str, ...]]:
    if hasattr(raw, "model_dump"):
        payload = raw.model_dump()
    elif isinstance(raw, Mapping):
        payload = dict(raw)
    else:
        content = getattr(raw, "content", raw)
        if isinstance(content, list):
            content = "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in content
            )
        if not isinstance(content, str):
            raise ValueError("reviewer returned no structured content")
        start, end = content.find("{"), content.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("reviewer response was not JSON")
        payload = json.loads(content[start : end + 1])
    if not isinstance(payload, dict) or payload.get("status") not in {"pass", "fail"}:
        raise ValueError("reviewer returned an invalid status")
    findings: list[ReviewFinding] = []
    for item in payload.get("findings", [])[:MAX_FINDINGS] if isinstance(payload.get("findings", []), list) else []:
        if not isinstance(item, Mapping):
            continue
        findings.append(
            _finding(
                category=str(item.get("category", "geometry")),
                severity=str(item.get("severity", "major")),
                requirement=str(item.get("requirement", "User requirement")),
                observed=str(item.get("observed", item.get("message", "Review finding"))),
                evidence=item.get("evidence") if isinstance(item.get("evidence"), Mapping) else {},
                confidence=item.get("confidence") if isinstance(item.get("confidence"), (int, float)) else None,
                recommendation=item.get("recommendation") if isinstance(item.get("recommendation"), str) else None,
            )
        )
    checked = payload.get("checked_requirements", [])
    checked_requirements = tuple(str(item)[:1000] for item in checked[:64]) if isinstance(checked, list) else ()
    summary = str(payload.get("summary") or ("Review passed." if payload["status"] == "pass" else "Review failed."))
    return str(payload["status"]), summary[:2000], findings, checked_requirements


def _model_findings(
    *,
    settings: Any,
    request_text: str,
    model_source: str,
    manifest: Mapping[str, Any],
    execution_result: ExecutionResult,
    review_root: Path,
    reviewer_factory: Callable[[Any], Any] | None,
    reviewer_callbacks: Sequence[Any] | None,
) -> tuple[str, str, list[ReviewFinding], tuple[str, ...]]:
    if settings is None:
        raise RuntimeError("reviewer model settings are not configured")
    factory = reviewer_factory or _default_reviewer_factory
    reviewer = factory(settings)
    messages = [
        {
            "role": "system",
            "content": (
                "You are an independent CAD reviewer. Use the supplied source, "
                "metrics, and images. Return only the requested structured result."
            ),
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": _review_prompt(
                        request_text,
                        model_source,
                        manifest,
                        execution_result,
                    ),
                },
                {"type": "text", "text": "Single isometric evidence:"},
                {"type": "image_url", "image_url": {"url": _image_data_uri(review_root / manifest["single_render"]["path"])}},
                {"type": "text", "text": "Eight-view contact-sheet evidence:"},
                {"type": "image_url", "image_url": {"url": _image_data_uri(review_root / manifest["contact_sheet"]["path"])}},
            ],
        },
    ]
    invoke_config: dict[str, Any] | None = None
    if reviewer_callbacks:
        invoke_config = {
            "callbacks": list(reviewer_callbacks),
            "metadata": {
                "agent_id": REVIEWER_AGENT_ID,
                "agent_name": REVIEWER_AGENT_NAME,
                "agent_role": REVIEWER_AGENT_ROLE,
            },
            "tags": ["cad-reviewer"],
        }
    runnable = (
        reviewer.with_structured_output(REVIEW_JSON_SCHEMA)
        if hasattr(reviewer, "with_structured_output")
        else reviewer
    )
    response = (
        runnable.invoke(messages, config=invoke_config)
        if invoke_config is not None
        else runnable.invoke(messages)
    )
    return _coerce_model_result(response)


def review_cad(
    *,
    project_dir: str | Path,
    request_text: str,
    model_source: str,
    execution_result: ExecutionResult,
    settings: Any = None,
    reviewer_factory: Callable[[Any], Any] | None = None,
    reviewer_callbacks: Sequence[Any] | None = None,
) -> ReviewResult:
    """Review one validated model and persist only the review result."""

    project_path = Path(project_dir).expanduser().resolve()
    manifest, review_root, evidence_findings = _read_manifest(project_path, execution_result)
    evidence_hashes: dict[str, str] = {}
    if manifest is not None and review_root is not None:
        evidence_hashes, image_findings = _verify_images(manifest, review_root)
        evidence_findings.extend(image_findings)
        if manifest.get("model_sha256") != execution_result.review_model_sha256:
            evidence_findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement="Evidence is bound to the complete executed source revision.",
                    observed="The manifest model hash does not match the execution result.",
                )
            )
        bundled_source, source_findings = _read_source_snapshot(project_path, manifest)
        evidence_findings.extend(source_findings)
    else:
        bundled_source = None
    findings = _deterministic_findings(execution_result, manifest, request_text)
    findings.extend(evidence_findings)
    checked = (
        "User-requested CAD features",
        "Visible dimensions and proportions",
        "Alignment and orientation",
        "Basic solid geometry validity",
    )
    summary = "Deterministic review failed."
    if not any(f.severity == "blocking" for f in findings) and manifest is not None and review_root is not None:
        try:
            status, summary, model_findings, model_checked = _model_findings(
                settings=settings,
                request_text=request_text,
                model_source=bundled_source or model_source,
                manifest=manifest,
                execution_result=execution_result,
                review_root=review_root,
                reviewer_factory=reviewer_factory,
                reviewer_callbacks=reviewer_callbacks,
            )
            findings.extend(model_findings)
            checked = model_checked or checked
        except Exception as error:
            status = "fail"
            findings.append(
                _finding(
                    category="review_infrastructure",
                    severity="blocking",
                    requirement="An independent structured CAD review completes.",
                    observed=f"Reviewer failed: {type(error).__name__}: {error}",
                    recommendation="Retry cad_review after the reviewer service is available.",
                )
            )
        else:
            if status == "fail":
                summary = summary or "Reviewer found conflicts with the request."
    else:
        status = "fail"
    if any(f.severity in {"blocking", "major"} for f in findings):
        status = "fail"
    elif status != "pass":
        status = "fail"
    if status == "pass":
        summary = summary or "Review passed."
    result = ReviewResult(
        status=status,
        summary=summary[:2000],
        findings=tuple(findings[:MAX_FINDINGS]),
        checked_requirements=tuple(checked),
        model_sha256=execution_result.review_model_sha256,
        evidence_hashes=evidence_hashes,
    )
    if review_root is not None:
        review_root.mkdir(parents=True, exist_ok=True)
        temporary = review_root / ".result.json.tmp"
        temporary.write_text(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(review_root / "result.json")
    return result


__all__ = [
    "ALLOWED_CATEGORIES",
    "ALLOWED_SEVERITIES",
    "REVIEWER_VERSION",
    "REVIEW_JSON_SCHEMA",
    "ReviewFinding",
    "ReviewResult",
    "review_cad",
]
