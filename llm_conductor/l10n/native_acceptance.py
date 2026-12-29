"""Read-only candidate selection and dependency proofs for native consumers."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import KW_ONLY, InitVar, dataclass, field
from enum import Enum
from itertools import chain

from llm_conductor.constants import (
    INPUT_ACCEPTED_TRANSFORM,
    INPUT_FROZEN_DRAFT,
    INPUT_ORIGINAL,
    NATIVE_BLOCKED,
    NATIVE_CORRECTION,
    NATIVE_DEPENDENCY_DOMAIN,
    NATIVE_INCOMPATIBLE,
    NATIVE_INVALID_ANSWER,
    NATIVE_KEY_MISMATCH,
    NATIVE_PROGRESS,
    NATIVE_RESULT_RESUME,
    NATIVE_STOPPED,
    NATIVE_UNAVAILABLE,
    PROGRESS_ORIGIN_CACHE,
    PROGRESS_ORIGIN_DEDUP,
    PROGRESS_ORIGIN_MODEL,
    STAGE_REFINE,
    STAGE_TRANSFORM,
    VALIDATION_WARNING_TAG_NESTING_SKIPPED,
)
from llm_conductor.core.api_client import CallOutcome
from llm_conductor.core.native_identity import domain_digest, valid_digest
from llm_conductor.core.paths import valid_native_key_path, valid_native_relative_path
from llm_conductor.l10n.native_identity import (
    input_digest,
    native_request_key,
    output_digest,
)
from llm_conductor.l10n.native_validation import (
    AnswerCheck,
    LeafValidator,
    ResponsePolicy,
    valid_answer_text,
)
from llm_conductor.l10n.validation import ReplyValidationResult


class CandidateSource(Enum):
    """The source of an answer after store-specific reads and revocation checks."""

    PROGRESS = NATIVE_PROGRESS
    CORRECTION = NATIVE_CORRECTION
    CACHE = PROGRESS_ORIGIN_CACHE
    DEDUP = PROGRESS_ORIGIN_DEDUP
    MODEL = PROGRESS_ORIGIN_MODEL


@dataclass(frozen=True)
class LeafAddress:
    """A typed structural path, scoped to one file and stage."""

    relative_path: str
    path: tuple[str | int, ...]
    stage: str

    def __post_init__(self) -> None:
        if (not valid_native_relative_path(self.relative_path) or type(self.path) is not tuple
                or not valid_native_key_path(self.path) or self.stage not in (STAGE_TRANSFORM, STAGE_REFINE)):
            raise ValueError('Invalid native leaf address.')


@dataclass(frozen=True)
class LeafProof(LeafAddress):
    """Identity at an address in a validated work snapshot."""

    stage_fingerprint: str
    request_key: str
    input_digest: str
    input_kind: str
    dependency_digest: str | None
    draft_digest: str | None


@dataclass(frozen=True)
class Candidate:
    """A restored value from an ordered source, with evidence supplied by its reader."""

    source: CandidateSource
    request_key: str
    value: str = field(repr=False)
    proof: LeafProof | None = None
    output_digest: str | None = None
    revoked: bool = False


@dataclass(frozen=True)
class LeafDecision:
    """Evaluate evidence once, without retaining raw replies or accepting detached verdicts."""

    assessment: LeafAssessment | BlockedLeaf = field(repr=False)
    evidence: InitVar[Candidate | CallOutcome | None]
    answer: AnswerCheck = field(init=False)
    source: CandidateSource | None = field(init=False)

    def __post_init__(self, evidence: Candidate | CallOutcome | None) -> None:
        context = self.assessment
        source = None
        if isinstance(context, BlockedLeaf) or context.proof is None:
            answer = _failure(NATIVE_BLOCKED)
        elif isinstance(evidence, Candidate):
            answer = context.check(evidence)
            source = evidence.source
        elif isinstance(evidence, CallOutcome):
            answer = (context.validator.raw(evidence.text) if evidence.success
                      else _failure(evidence.failure_kind or NATIVE_INVALID_ANSWER))
            source = CandidateSource.MODEL
        elif evidence is None:
            answer = _failure(NATIVE_UNAVAILABLE)
        else:
            raise TypeError('Expected candidate or model evidence.')
        object.__setattr__(self, 'answer', answer)
        object.__setattr__(self, 'source', source)


@dataclass(frozen=True)
class Selection:
    """A bound decision, earlier candidate rejections and the stage stop signal."""

    decision: LeafDecision
    rejected: tuple[ReplyValidationResult, ...] = ()
    breaker_tripped: bool = False

    @property
    def assessment(self) -> LeafAssessment | BlockedLeaf:
        """Return the snapshot against which the evidence was evaluated."""
        return self.decision.assessment

    @property
    def answer(self) -> AnswerCheck:
        """Keep the triggering failure distinct from a later stopped attempt."""
        if self.breaker_tripped and self.source is None:
            return _failure(NATIVE_STOPPED)
        return self.decision.answer

    @property
    def source(self) -> CandidateSource | None:
        """Return the selected source or the attempted model."""
        return self.decision.source

    @property
    def proof(self) -> LeafProof | None:
        """Return only the proof derived from this selection's prepared input."""
        return self.assessment.proof

    @property
    def warnings(self) -> tuple[str, ...]:
        """Return safe codes once per leaf, including input defects on a miss."""
        return self.assessment.input_warnings + ((self.answer.result.warning,) if self.answer.result.warning else ())

    @property
    def accepted(self) -> bool:
        """Whether the checked answer can supply an accepted stage result."""
        return (self.proof is not None and self.source is not None and self.answer.result.accepted
                and self.answer.value is not None)

    @property
    def result_source(self) -> str | None:
        """Report acquisition separately from the authorship of a stored correction."""
        if not self.accepted or self.source is None:
            return None
        if self.source in (CandidateSource.PROGRESS, CandidateSource.CORRECTION):
            return NATIVE_RESULT_RESUME
        return self.source.value

    def supplies(self, address: LeafAddress, policy: ResponsePolicy, fingerprint: str) -> bool:
        """Check the complete transform binding before using its text in this snapshot."""
        proof = self.proof
        return (self.accepted and proof is not None and proof.stage == STAGE_TRANSFORM
                and isinstance(self.assessment, LeafAssessment) and self.assessment.validator.policy is policy
                and proof.stage_fingerprint == fingerprint and proof.relative_path == address.relative_path
                and proof.path == address.path)


def _failure(reason: str) -> AnswerCheck:
    return AnswerCheck(None, ReplyValidationResult(False, reason, None))


@dataclass(frozen=True)
class BlockedLeaf:
    """Dependent refine without a usable input. No synthetic request is prepared."""

    address: LeafAddress
    policy: ResponsePolicy = field(repr=False)
    proof: None = field(default=None, init=False)
    input_warnings: tuple[str, ...] = field(default=(), init=False)

    def select(self, candidates: Iterable[Candidate], *, accepted_only: bool = False,
               reuse: Iterable[Candidate] = ()) -> Selection:
        """Return the blocked decision without touching either reader."""
        return Selection(LeafDecision(self, None))


@dataclass(frozen=True)
class LeafAssessment:
    """Bind one prepared input to a stage in the current immutable snapshot.

    Args:
        validator: Prepared request and its entry's resolved policy.
        fingerprint: Full current stage fingerprint from the same entry.
        transform: Current selection for dependent refine.
        transform_fingerprint: Expected transform fingerprint from that entry.
        draft_digest: Verified whole-tree digest for independent refine.

    Raises:
        ValueError: Invalid stage identity or conflicting dependency evidence.
    """

    validator: LeafValidator
    fingerprint: str
    _: KW_ONLY
    transform: Selection | None = field(default=None, repr=False)
    transform_fingerprint: str | None = None
    draft_digest: str | None = None
    address: LeafAddress = field(init=False)
    proof: LeafProof | None = field(init=False)

    def __post_init__(self) -> None:
        request = self.validator.request
        address = LeafAddress(request.relative_path, request.key_path.segments, request.stage)
        object.__setattr__(self, 'address', address)
        object.__setattr__(self, 'proof', self._derive_proof())

    @property
    def policy(self) -> ResponsePolicy:
        """Return the entry policy shared by stages of this snapshot."""
        return self.validator.policy

    @property
    def input_warnings(self) -> tuple[str, ...]:
        """Return the safe diagnostic for a skipped input nesting check."""
        return (VALIDATION_WARNING_TAG_NESTING_SKIPPED,) if self.validator.input_problem else ()

    def _derive_proof(self) -> LeafProof | None:
        validator = self.validator
        request = validator.request
        if not valid_digest(self.fingerprint):
            raise ValueError('Expected a full native stage fingerprint.')
        digest = input_digest(request.input_text)
        dependency = None
        kind = INPUT_ORIGINAL
        transform, draft = self.transform, self.draft_digest
        if request.stage == STAGE_REFINE:
            if draft is not None:
                if not valid_digest(draft) or transform is not None or self.transform_fingerprint is not None:
                    raise ValueError('Ambiguous or invalid frozen draft evidence.')
                kind = INPUT_FROZEN_DRAFT
            else:
                if (transform is None or self.transform_fingerprint is None
                        or not transform.supplies(self.address, validator.policy, self.transform_fingerprint)
                        or transform.answer.value != request.input_text):
                    return None
                kind = INPUT_ACCEPTED_TRANSFORM
            dependency = domain_digest(NATIVE_DEPENDENCY_DOMAIN, {
                'input_kind': kind, 'input_digest': digest, 'draft_digest': draft})
        elif transform is not None or draft is not None or self.transform_fingerprint is not None:
            raise ValueError('Transform cannot depend on a draft.')
        return LeafProof(request.relative_path, self.address.path, request.stage, self.fingerprint,
                         native_request_key(request), digest, kind, dependency, draft)

    def check(self, candidate: Candidate) -> AnswerCheck:
        """Check identity and provenance before applying the recipient's content policy."""
        if self.proof is None:
            return _failure(NATIVE_BLOCKED)
        if candidate.request_key != self.proof.request_key:
            return _failure(NATIVE_KEY_MISMATCH)
        if candidate.revoked:
            return _failure(NATIVE_INCOMPATIBLE)
        if candidate.source in (CandidateSource.PROGRESS, CandidateSource.CORRECTION):
            if (candidate.proof != self.proof or not valid_answer_text(candidate.value)
                    or candidate.output_digest != output_digest(candidate.value)):
                return _failure(NATIVE_INCOMPATIBLE)
        elif candidate.source not in (CandidateSource.CACHE, CandidateSource.DEDUP):
            return _failure(NATIVE_INCOMPATIBLE)
        return self.validator.saved(candidate.value)

    def select(self, candidates: Iterable[Candidate], *, accepted_only: bool = False,
               reuse: Iterable[Candidate] = ()) -> Selection:
        """Search screened candidates in reader precedence order.

        Args:
            candidates: Ordered rows after owner, revision and revocation checks.
                Offline readers must supply only accepted work here.
            accepted_only: Exclude cache and dedup even on a miss.
            reuse: Separate lazy cache and dedup reader, unused for offline reads.

        Returns:
            First accepted answer or a miss with ordered safe rejection reasons.
        """
        if self.proof is None:
            return Selection(LeafDecision(self, None))
        rejected: list[ReplyValidationResult] = []
        for candidate in candidates if accepted_only else chain(candidates, reuse):
            if accepted_only and candidate.source not in (CandidateSource.PROGRESS, CandidateSource.CORRECTION):
                continue
            decision = LeafDecision(self, candidate)
            if decision.answer.result.accepted:
                return Selection(decision, tuple(rejected))
            rejected.append(decision.answer.result)
        return Selection(LeafDecision(self, None), tuple(rejected))


@dataclass(frozen=True)
class RecipientDiagnostic:
    """A safe correction diagnostic, including the recipient outside any filter."""

    index: int
    address: LeafAddress
    code: str


@dataclass(frozen=True)
class CorrectionCheck:
    """Read-only preflight outcome. No partial list of edits is returned."""

    failure: RecipientDiagnostic | None
    warnings: tuple[RecipientDiagnostic, ...]

    @property
    def accepted(self) -> bool:
        """Whether all recipients passed, including any warning-only checks."""
        return self.failure is None


def check_correction(key: str, value: str, recipients: Iterable[LeafAssessment | BlockedLeaf]) -> CorrectionCheck:
    """Preflight one changed answer before any import mutation.

    Args:
        key: Full request key shared by the recipients.
        value: Proposed restored answer.
        recipients: All affected rows, including those outside the filter.

    Returns:
        Addressed warnings and the first blocking failure. The caller must
        reject the whole batch if any correction fails.

    Raises:
        ValueError: No recipient was supplied.
    """
    warnings: list[RecipientDiagnostic] = []
    count = 0
    for index, recipient in enumerate(recipients):
        count += 1
        address = recipient.address
        warnings.extend(RecipientDiagnostic(index, address, code) for code in recipient.input_warnings)
        if isinstance(recipient, BlockedLeaf) or recipient.proof is None:
            result = _failure(NATIVE_BLOCKED).result
        elif recipient.proof.request_key != key:
            result = _failure(NATIVE_KEY_MISMATCH).result
        else:
            result = recipient.validator.saved(value).result
        if not result.accepted:
            failure = RecipientDiagnostic(index, address, result.reason or NATIVE_INVALID_ANSWER)
            return CorrectionCheck(failure, tuple(warnings))
        if result.warning:
            warnings.append(RecipientDiagnostic(index, address, result.warning))
    if not count:
        raise ValueError('A correction requires a verified recipient.')
    return CorrectionCheck(None, tuple(warnings))


@dataclass(frozen=True)
class FinalAnswer:
    """A final leaf and whether all required stages are eligible."""

    value: str = field(repr=False)
    complete: bool


def final_answer(original: str, *, transform: Selection | None = None, refine: Selection | None = None) -> FinalAnswer:
    """Resolve a single eligible address against same-snapshot selections.

    Args:
        original: Original leaf for fallback.
        transform: Required for transform and dependent refine, even in refine-only runs.
        refine: Selected refine, including a blocked or unavailable result.

    Returns:
        The last eligible value and completeness. Missing dependencies are incomplete.

    Raises:
        ValueError: Invalid stages, addresses or mixed independent and dependent inputs.
    """
    if transform is None and refine is None:
        raise ValueError('Expected at least one required stage.')
    value = original
    if transform is not None:
        if transform.assessment.address.stage != STAGE_TRANSFORM:
            raise ValueError('Expected a transform selection.')
        if transform.proof is not None and transform.proof.input_digest != input_digest(original):
            raise ValueError('Transform input differs from the original leaf.')
        if transform.accepted and transform.answer.value is not None:
            value = transform.answer.value
    if refine is None:
        return FinalAnswer(value, transform is not None and transform.accepted)
    context = refine.assessment
    if context.address.stage != STAGE_REFINE:
        raise ValueError('Expected a refine selection.')
    if transform is not None:
        address = transform.assessment.address
        if (address.relative_path, address.path) != (context.address.relative_path, context.address.path):
            raise ValueError('Stages refer to different addresses.')
        if isinstance(context, LeafAssessment) and context.draft_digest is not None:
            raise ValueError('Frozen draft refine is independent of transform.')
        if context.policy is not transform.assessment.policy:
            return FinalAnswer(original, False)
    if not refine.accepted or not isinstance(context, LeafAssessment) or refine.answer.value is None:
        return FinalAnswer(value, False)
    if context.draft_digest is None and (
            transform is None or context.transform is None or context.transform_fingerprint is None
            or transform.proof != context.transform.proof
            or not transform.supplies(context.address, context.validator.policy, context.transform_fingerprint)
            or transform.answer.value != context.validator.request.input_text):
        return FinalAnswer(value, False)
    return FinalAnswer(refine.answer.value, True)
