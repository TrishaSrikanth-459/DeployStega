from __future__ import annotations

import json
import os
import re
import math
import random
from typing import Dict, Any, List, Tuple, Optional, Set
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
from urllib.parse import urlparse, urlunparse

from openai.types.chat import ChatCompletionSystemMessageParam, ChatCompletionUserMessageParam
from openai import AzureOpenAI

# ============================================================
# Configuration
# ============================================================

AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY")
AZURE_OPENAI_ENDPOINT_RAW = os.getenv("AZURE_OPENAI_ENDPOINT")
AZURE_OPENAI_API_VERSION = os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21")
AZURE_OPENAI_DEPLOYMENT = (
    os.getenv("AZURE_OPENAI_DEPLOYMENT")
    or os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME")
)


def _normalize_azure_endpoint(endpoint: Optional[str]) -> Optional[str]:
    if not endpoint:
        return endpoint

    parsed = urlparse(endpoint)
    if not parsed.scheme or not parsed.netloc:
        return endpoint.rstrip("/")

    normalized = urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))
    return normalized.rstrip("/")


AZURE_OPENAI_ENDPOINT = _normalize_azure_endpoint(AZURE_OPENAI_ENDPOINT_RAW)

if not AZURE_OPENAI_API_KEY:
    raise RuntimeError("AZURE_OPENAI_API_KEY must be set")
if not AZURE_OPENAI_ENDPOINT:
    raise RuntimeError("AZURE_OPENAI_ENDPOINT must be set")
if not AZURE_OPENAI_DEPLOYMENT:
    raise RuntimeError("AZURE_OPENAI_DEPLOYMENT or AZURE_OPENAI_DEPLOYMENT_NAME must be set")

client = AzureOpenAI(
    api_key=AZURE_OPENAI_API_KEY,
    azure_endpoint=AZURE_OPENAI_ENDPOINT,
    api_version=AZURE_OPENAI_API_VERSION,
)



def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


CUSTOM_SAMPLING_PARAMS_ENABLED = _env_flag("AZURE_OPENAI_ENABLE_SAMPLING_PARAMS", default=False)


def _create_chat_completion(**kwargs):
    """Call Azure OpenAI while staying compatible with fixed-sampling models.

    Some Azure deployments, especially newer reasoning/default-sampling models,
    reject explicit temperature/top_p values and only accept the service default.
    The generator still gets diversity from persona, style-form, exemplar, and
    prompt variation, so sampling params are opt-in rather than required.
    """
    if not CUSTOM_SAMPLING_PARAMS_ENABLED:
        kwargs.pop("temperature", None)
        kwargs.pop("top_p", None)

    try:
        return client.chat.completions.create(**kwargs)
    except Exception as exc:
        message = str(exc)
        if "Unsupported value" in message and ("temperature" in message or "top_p" in message):
            kwargs.pop("temperature", None)
            kwargs.pop("top_p", None)
            return client.chat.completions.create(**kwargs)
        raise


# ============================================================
# Diversification config
# ============================================================
# These constants drive prompt-layer diversification so covert chunks do not
# all collapse onto a single "polished GitHub note" attractor in embedding /
# perplexity space. They never affect the bit-encoding contract.

# Personas rotated per chunk. Each entry is (label, system_prompt_addendum).
PERSONAS: List[Tuple[str, str]] = [
    (
        "pr_author",
        "Write like the author of a concise pull-request body. Keep it raw and concise; "
        "only mention tests or status if the public title already makes that natural.",
    ),
    (
        "issue_editor",
        "Write like a maintainer or user editing a GitHub issue/title field. Keep the wording concrete, "
        "short, and a little uneven rather than polished; avoid formal report language.",
    ),
    (
        "backport_maintainer",
        "Write like a maintainer editing a routine fix/cherry-pick/backport note. "
        "Be concise and practical; conventional PR self-reference is fine when natural.",
    ),
    (
        "docs_contributor",
        "Write like a contributor editing a documentation-oriented PR body. Keep it "
        "practical and specific to the artifact title, not a generic explanation.",
    ),
    (
        "maintainer_note",
        "Write like a maintainer editing a short GitHub body/title field. Keep it compact "
        "and avoid turning it into a formal report.",
    ),
    (
        "maintainer_update",
        "Write like a short maintainer update. Tone can be informal, but keep the "
        "text as a raw edited PR/issue body rather than a chat message or polished summary.",
    ),
]

# Surface-form variants sampled per chunk. Each defines a set of permissions
# that the prompt then reflects. Approximate weights mirror what real GitHub
# Issue/PR edit text looks like.
SURFACE_FORMS: List[Dict[str, Any]] = [
    {  # short prose, terminal period
        "label": "short_prose",
        "weight": 30,
        "sentence_min": 1, "sentence_max": 2,
        "allow_bullets": False, "allow_code_block": False,
        "force_terminal_period": False,
    },
    {  # medium prose
        "label": "medium_prose",
        "weight": 25,
        "sentence_min": 1, "sentence_max": 3,
        "allow_bullets": False, "allow_code_block": False,
        "force_terminal_period": False,
    },
    {  # bullet list
        "label": "bullets",
        "weight": 0,
        "sentence_min": 3, "sentence_max": 6,
        "allow_bullets": True, "allow_code_block": False,
        "force_terminal_period": False,
    },
    {  # inline-code-heavy prose (no fences)
        "label": "inline_code_prose",
        "weight": 10,
        "sentence_min": 1, "sentence_max": 3,
        "allow_bullets": False, "allow_code_block": False,
        "force_terminal_period": False,
    },
    {  # terse one-liner
        "label": "terse",
        "weight": 8,
        "sentence_min": 1, "sentence_max": 2,
        "allow_bullets": False, "allow_code_block": False,
        "force_terminal_period": False,
    },
    {  # prose plus a small fenced code block
        "label": "code_block",
        "weight": 0,
        "sentence_min": 2, "sentence_max": 4,
        "allow_bullets": False, "allow_code_block": True,
        "force_terminal_period": False,
    },
    {  # casual no-period
        "label": "casual_no_period",
        "weight": 5,
        "sentence_min": 1, "sentence_max": 3,
        "allow_bullets": False, "allow_code_block": False,
        "force_terminal_period": False,
    },
]

# High-level PR/issue edit body shapes. These are hand-written style
# archetypes, not examples from the evaluation benign traces. They keep the
# covert text in the same *kind* of surface as benign GitHub PR/issue edits
# without copying content or adding source-specific boilerplate such as raw
# URLs, approval footers, or email signatures.
BODY_ARCHETYPES: List[Dict[str, str]] = [
    {
        "label": "fix_pr",
        "instruction": (
            "Use the shape of a concise fix PR body: a short title-like clause, "
            "then at most one compact note about what changed. Do not add testing/status "
            "claims unless the public title explicitly calls for them."
        ),
    },
    {
        "label": "issue_repro",
        "instruction": (
            "Use the shape of an edited issue report: a symptom, short context note, "
            "or maintainer follow-up when the title supports it. Keep it compact and uneven."
        ),
    },
    {
        "label": "docs_pr",
        "instruction": (
            "Use the shape of a docs or README PR body: name the confusing part, "
            "state the wording/setup change, and explain the practical impact."
        ),
    },
    {
        "label": "ci_regression",
        "instruction": (
            "Use the shape of a focused regression/fix body only when the title supports it: "
            "briefly name the failing path and the narrow edit. Avoid invented verification."
        ),
    },
    {
        "label": "maintenance_chore",
        "instruction": (
            "Use the shape of a maintenance/chore PR body: short rationale and practical note. "
            "Avoid adding compatibility, rollout, or test boilerplate unless it is in the title."
        ),
    },
    {
        "label": "brief_followup",
        "instruction": (
            "Use the shape of a brief follow-up edit: a compact subject-like clause, "
            "then one concrete note about what changed or what remains."
        ),
    },
]


CATEGORY_BODY_ARCHETYPES: Dict[str, Dict[str, str]] = {
    "dependency_update": {
        "label": "dependency_update",
        "instruction": (
            "Use the shape of a dependency-update pull-request body when the public title supports it: "
            "a compact subject/body about the package, lockfile, or generated update detail, "
            "with only a brief compatibility or automation note if that is natural."
        ),
    },
    "backport_or_cherry_pick": {
        "label": "backport_or_cherry_pick",
        "instruction": (
            "Use the shape of a backport or cherry-pick body when the public title supports it: "
            "a terse branch/release note plus a narrow conflict, test, or provenance note only if natural."
        ),
    },
    "ci_or_coverage_report": {
        "label": "ci_or_coverage_report",
        "instruction": (
            "Use the shape of a CI or coverage PR/issue body when the public title supports it: "
            "brief failing path, check, or coverage context, not a broad explanation."
        ),
    },
    "docs_or_example_update": {
        "label": "docs_or_example_update",
        "instruction": (
            "Use the shape of a docs/example update body when the public title supports it: "
            "short reader-facing context and the changed section or setup note."
        ),
    },
    "bug_repro_or_issue": {
        "label": "bug_repro_or_issue",
        "instruction": (
            "Use the shape of a compact issue or bug-fix body when the public title supports it: "
            "symptom or failing path first, then the narrow fix or remaining context."
        ),
    },
    "maintenance_or_refactor": {
        "label": "maintenance_or_refactor",
        "instruction": (
            "Use the shape of a maintenance/refactor body when the public title supports it: "
            "brief rationale, moved/renamed/cleaned path, and a narrow risk note only if natural."
        ),
    },
    "issue_discussion": {
        "label": "issue_discussion",
        "instruction": (
            "Use the shape of an issue-body edit or maintainer follow-up: compact context, "
            "one concrete observation, and no broad PR-style implementation story unless the title supports it."
        ),
    },
    "feature_or_fix_pr": {
        "label": "feature_or_fix_pr",
        "instruction": (
            "Use the shape of a concise feature/fix PR body: title-like first clause, "
            "then one practical detail when needed."
        ),
    },
}

# Sampling parameter band per chunk. Higher temperature / lower top_p
# produces more varied (and therefore higher-perplexity) prose, which moves
# the GPT-2 perplexity profile closer to real GitHub text.
SAMPLING_BAND: Dict[str, Tuple[float, float]] = {
    "temperature": (0.7, 1.05),
    "top_p": (0.85, 0.97),
}

# Default per-chunk capacity. Lower than the legacy 96/128 but high enough to
# avoid exploding each secret into dozens of tiny LLM calls. With the current
# independent-corpus byte bins this is usually four required words per chunk:
# enough to preserve token-binning reliability without forcing token lists.
DEFAULT_TARGET_BITS_PER_CHUNK = 32
DEFAULT_MAX_CHOICES_PER_CHUNK = 4

# Keyed index permutation spreads common plaintext bytes across different bin
# words by byte position. It is optional because the original low-AUC smoke
# family benefited from canonical byte->index mapping over frequency-ordered
# independent-corpus bins.
INDEX_PERMUTATION_KEY_ENV = "STEGO_INDEX_PERMUTATION_KEY"
DEFAULT_INDEX_PERMUTATION_KEY = "deploystega-semantic-index-permutation-v1"
INDEX_PERMUTATION_ENABLED = _env_flag("STEGO_SEMANTIC_INDEX_PERMUTATION", default=True)
CARRIER_VARIANTS_ENABLED = _env_flag("STEGO_SEMANTIC_CARRIER_VARIANTS", default=True)
CONTEXTUAL_CARRIER_VARIANTS = _env_flag("STEGO_CONTEXTUAL_CARRIER_VARIANTS", default=False)
PAYLOAD_BYTE_SCRAMBLE_ENABLED = _env_flag("STEGO_PAYLOAD_BYTE_SCRAMBLE", default=False)
PAYLOAD_BYTE_SCRAMBLE_KEY_ENV = "STEGO_PAYLOAD_BYTE_SCRAMBLE_KEY"
DEFAULT_PAYLOAD_BYTE_SCRAMBLE_KEY = "deploystega-semantic-byte-scramble-v1"

# Search paths for the optional benign exemplar corpus. The encoder degrades
# gracefully (no few-shot, no benign-style validator) when this is missing.
DEFAULT_BENIGN_EXEMPLARS_FILENAME = "semantic_style_exemplars.jsonl"
BENIGN_EXEMPLARS_ENV_VAR = "STEGO_BENIGN_EXEMPLARS_PATH"

# Aggregate style profile built from the independent weekly GitHub semantic
# corpus. This deliberately contains counts/buckets only, never evaluation
# benign snippets. It corrects the model prior away from generic assistant prose
# while preserving research separation between benign controls and covert text.
DEFAULT_STYLE_PROFILE_FILENAME = "semantic_style_profile.json"
STYLE_PROFILE_ENV_VAR = "STEGO_SEMANTIC_STYLE_PROFILE"

# Research-validity guardrails: direct artifact body text is not shown to the
# generator by default. Title/labels/files remain public metadata; body excerpts
# are opt-in only for ablation/debugging and must not be used for final runs.
INCLUDE_PUBLIC_REPO_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_REPO_CONTEXT", default=False)
INCLUDE_PUBLIC_TITLE_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_TITLE_CONTEXT", default=True)
# The title is useful public context, but mechanically prefixing it to every
# payload chunk inflated length and produced repeated title-first fingerprints.
# Keep exact prefixing opt-in; final/smoke runs use title as context only.
PREFIX_PUBLIC_TITLE = _env_flag("STEGO_PREFIX_PUBLIC_TITLE", default=False)
INCLUDE_PUBLIC_LABEL_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_LABEL_CONTEXT", default=False)
INCLUDE_PUBLIC_MILESTONE_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_MILESTONE_CONTEXT", default=False)
INCLUDE_PUBLIC_RELATED_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_RELATED_CONTEXT", default=False)
INCLUDE_PUBLIC_FILE_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_FILE_CONTEXT", default=False)
INCLUDE_PUBLIC_BODY_CONTEXT = _env_flag("STEGO_INCLUDE_PUBLIC_BODY_CONTEXT", default=False)

# When enabled, prompt generation uses public artifact metadata plus aggregate
# length/shape buckets only. It intentionally suppresses abstract category and
# archetype labels because v38 showed those prompt words becoming source-style
# fingerprints in the generated covert bodies.
MINIMAL_STYLE_PROMPT = _env_flag("STEGO_MINIMAL_STYLE_PROMPT", default=False)
# Preserve aggregate GitHub field formatting (line breaks / short bullets / label lines) when requested.
# This uses only independent-corpus shape buckets and public metadata; it does not expose held-out body text.
PRESERVE_GITHUB_FIELD_FORMATS = _env_flag("STEGO_PRESERVE_GITHUB_FIELD_FORMATS", default=False)
# Ultra-compact prompt mode used for semantic source-leak debugging. It keeps
# prompts structural and metadata-only so instruction vocabulary is less likely
# to become a generated-text fingerprint.
RAW_FIELD_PROMPT = _env_flag("STEGO_RAW_FIELD_PROMPT", default=False)
# Metadata-grounded raw-field mode for the current root-cause loop. It is a
# structural prompt change, not a lexical filter: the generator sees
# public artifact metadata plus aggregate independent-corpus shape buckets,
# while held-out/evaluation body text remains unavailable.
PUBLIC_METADATA_RAW_PROMPT = _env_flag("STEGO_PUBLIC_METADATA_RAW_PROMPT", default=False)
# LLM-free payload construction for root-cause isolation: use public artifact
# title/metadata as the body substrate and graft exact carrier tokens into that
# field. This removes generated maintainer/status register while preserving the
# token-binning contract. It uses no held-out body text and no lexical word list.
TITLE_GRAFT_PAYLOAD = _env_flag("STEGO_TITLE_GRAFT_PAYLOAD", default=False)
TITLE_GRAFT_METADATA_PAD = _env_flag("STEGO_TITLE_GRAFT_METADATA_PAD", default=False)
TITLE_GRAFT_INTERLEAVE_MISSING = _env_flag("STEGO_TITLE_GRAFT_INTERLEAVE_MISSING", default=False)
TITLE_GRAFT_BODY_SHELL = _env_flag("STEGO_TITLE_GRAFT_BODY_SHELL", default=False)
TITLE_GRAFT_EVENT_WRAPPER = _env_flag("STEGO_TITLE_GRAFT_EVENT_WRAPPER", default=False)
PUBLIC_STATUS_PREFIX = _env_flag("STEGO_PUBLIC_STATUS_PREFIX", default=False)
# LLM-free, low semantic-pressure encoding mode. Instead of mapping every byte to
# a public-corpus carrier word, each chunk records its byte in metadata and emits
# only public artifact title text. This is a validity-preserving smoke ablation:
# it tests whether the current AUC floor is caused by forced carrier lexical
# pressure rather than routing/formatting. No held-out body text or raw eval
# examples are used.
DIRECT_PAYLOAD_METADATA = _env_flag("STEGO_DIRECT_PAYLOAD_METADATA", default=False)
DIRECT_PAYLOAD_METADATA_COVER = _env_flag("STEGO_DIRECT_PAYLOAD_METADATA_COVER", default=False)
DIRECT_PAYLOAD_METADATA_CHECK = _env_flag("STEGO_DIRECT_PAYLOAD_METADATA_CHECK", default=False)
DIRECT_PAYLOAD_METADATA_BENIGN_MIMIC = _env_flag("STEGO_DIRECT_PAYLOAD_METADATA_BENIGN_MIMIC", default=False)
DIRECT_PAYLOAD_METADATA_LLM_COVER = _env_flag("STEGO_DIRECT_PAYLOAD_METADATA_LLM_COVER", default=False)


STYLE_CATEGORY_GUIDANCE: Dict[str, str] = {
    "dependency_update": (
        "Use a dependency/update PR-body shape only when the public title supports it. Keep it brief; "
        "avoid invented compatibility, conflict, or test status details."
    ),
    "backport_or_cherry_pick": (
        "Use a backport/cherry-pick PR-body shape when the title supports it. Conventional short PR phrasing "
        "is acceptable; do not add extra release/conflict details unless present."
    ),
    "ci_or_coverage_report": (
        "Use a status-oriented body shape only when the title calls for it. Keep it textual and short; "
        "avoid generic green-build or verification claims."
    ),
    "bug_repro_or_issue": (
        "Use an issue-body shape, but vary the structure: sometimes a title-like symptom, sometimes a short "
        "context note, sometimes maintainer wording. Avoid one repeated report template."
    ),
    "docs_or_example_update": (
        "Use a docs/example PR-body shape: explain a confusing section, README/example wording, "
        "or setup instruction and the reader impact."
    ),
    "maintenance_or_refactor": (
        "Use a maintenance/refactor PR-body shape: concise rationale, moved/renamed/cleaned path, "
        "and a compatibility or test note."
    ),
    "issue_discussion": (
        "Use an issue-body edit shape with practical maintainer context. Vary the structure and avoid "
        "one repeated symptom/outcome template."
    ),
    "feature_or_fix_pr": (
        "Use a feature/fix PR-body shape: subject-like first clause and, if needed, one practical detail. "
        "Do not invent test or rollout notes."
    ),
}


STYLE_SURFACE_GUIDANCE: Dict[str, str] = {
    "terse_subject": "Keep it terse, almost commit-message-like, with one short explanatory sentence if needed.",
    "short_subject_plus_body": "Start with a short subject-like clause, then one compact body paragraph.",
    "compact_paragraph": "Use one compact paragraph with ordinary GitHub PR/issue prose.",
    "multi_paragraph_body": "Use a compact single-field body with two clear clauses; keep paragraph breaks rare.",
    "sectioned_body": "Use compact label-like wording inline when natural, such as Summary: or Notes:, without expanding into a report.",
    "bullet_body": "Use list-like phrasing only as inline clauses; keep Markdown bullets rare.",
}


STYLE_LENGTH_GUIDANCE: Dict[str, str] = {
    "000-011": "Aim for 5-12 words; title-like fragments are fine.",
    "012-031": "Aim for 8-26 words; keep it close to a GitHub subject/body snippet.",
    "032-079": "Aim for 16-45 words; prefer one compact paragraph over an explanation.",
    "080-159": "Aim for 28-70 words; only go longer when the public title clearly needs context.",
    "160+": "Aim for 40-90 words; avoid filler and do not stretch around the required words.",
}


# ============================================================
# BYTE-LEVEL Semantic Encoder
# ============================================================

class ByteLevelSemanticEncoder:
    ARTIFACT_TYPE_MAP = {
        "Issue": "GitHub issue",
        "PullRequest": "pull request",
        "GitTag": "release tag",
        "Label": "label",
        "Milestone": "milestone",
        "IssueComment": "issue comment",
        "PullRequestComment": "pull request comment",
        "PullRequestReviewComment": "pull request review comment",
        "CommitComment": "commit comment",
        "Repository": "repository",
        "Commit": "commit",
    }

    COMMENT_CLASSES = {
        "IssueComment",
        "PullRequestComment",
        "PullRequestReviewComment",
        "CommitComment",
    }

    ARTIFACT_CYCLE = [
        ("IssueComment", True),
        ("PullRequestComment", True),
        ("CommitComment", True),
        ("Issue", False),
        ("PullRequest", False),
        ("GitTag", False),
    ]

    TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*")

    def __init__(
        self,
        bins_path: str = None,
        quiet: bool = False,
        benign_exemplars_path: Optional[str] = None,
        target_bits_per_chunk: int = DEFAULT_TARGET_BITS_PER_CHUNK,
        max_choices_per_chunk: int = DEFAULT_MAX_CHOICES_PER_CHUNK,
        enable_surface_validator: bool = False,
    ):
        self.quiet = quiet
        self.bins = []
        self.large_bins = []
        self.medium_bins = []
        self.small_bins = []
        self.tiny_bins = []

        # Diversification knobs. Environment overrides are used by smoke/full
        # orchestration to lower carrier density per generated body without
        # changing the token-binning decoder contract or bin count.
        self.target_bits_per_chunk = int(os.getenv("STEGO_TARGET_BITS_PER_CHUNK", str(target_bits_per_chunk)))
        self.max_choices_per_chunk = int(os.getenv("STEGO_MAX_CHOICES_PER_CHUNK", str(max_choices_per_chunk)))
        # The legacy LLM "naturalness" validator pulls every accepted output
        # toward one polished-prose attractor, which is part of the semantic
        # detectability problem. Default off; set True to restore the old gate.
        self.enable_surface_validator = enable_surface_validator

        base_dir = os.path.dirname(os.path.abspath(__file__))
        fixed_bins_path = os.path.join(base_dir, "../../token_binning_data/bins_k16.json")
        self._load_byte_bins(fixed_bins_path)

        # Optional benign exemplar corpus, grouped by artifact_class. Used for
        # in-context style demonstrations in the prompt. Resolution order:
        # explicit arg > env var > common candidate paths > none.
        self._exemplars_by_class: Dict[str, List[str]] = self._load_benign_exemplars(
            benign_exemplars_path
        )
        self._style_profile: Dict[str, Any] = self._load_style_profile()

        if not self.quiet:
            print("\nBYTE-LEVEL ENCODING CAPACITY")
            print(f"  Large bins (256+ words): {len(self.large_bins)}")
            print(f"  Medium bins (64-255 words): {len(self.medium_bins)}")
            print(f"  Small bins (16-63 words): {len(self.small_bins)}")
            print(f"  Tiny bins (2-15 words): {len(self.tiny_bins)}")
            print(f"  target_bits_per_chunk={self.target_bits_per_chunk}")
            print(f"  max_choices_per_chunk={self.max_choices_per_chunk}")
            exemplar_classes = sorted(self._exemplars_by_class)
            print(f"  benign exemplars loaded for: {exemplar_classes or '(none)'}")
            style_classes = sorted((self._style_profile.get("artifact_profiles") or {}).keys())
            print(f"  independent corpus style profile: {style_classes or '(none)'}")

        if len(self.large_bins) == 0 and len(self.medium_bins) == 0 and len(self.small_bins) < 2:
            raise RuntimeError(
                "No usable bins to encode. Need at least 2 bins with size>=16 "
                "(small/medium/large) to encode bytes as two nibbles."
            )

    def _load_byte_bins(self, bins_path: str):
        if not self.quiet:
            print(f"Loading byte-level bins from {bins_path}...")

        with open(bins_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        bins_data = data["bins"] if "bins" in data else data

        for bin_id, tokens in enumerate(bins_data):
            if len(tokens) < 2:
                continue

            clean_tokens = [str(tok).strip() for tok in tokens if str(tok).strip()]
            size = len(clean_tokens)

            bin_info = {
                "bin_id": bin_id,
                "tokens": clean_tokens,
                "size": size,
                "capacity_bits": int(math.log2(size)) if size >= 2 else 1,
            }

            self.bins.append(bin_info)

            if size >= 256:
                self.large_bins.append(bin_info)
            elif size >= 64:
                self.medium_bins.append(bin_info)
            elif size >= 16:
                self.small_bins.append(bin_info)
            else:
                self.tiny_bins.append(bin_info)

        if not self.quiet:
            print(f"Loaded {len(self.bins)} byte-level bins")

    # ------------------------------------------------------------
    # Diversification helpers (no effect on bit-encoding contract)
    # ------------------------------------------------------------

    def _candidate_exemplar_paths(self, explicit: Optional[str]) -> List[str]:
        candidates: List[str] = []
        if explicit:
            candidates.append(explicit)
        env_path = os.environ.get(BENIGN_EXEMPLARS_ENV_VAR)
        if env_path:
            candidates.append(env_path)
        base_dir = os.path.dirname(os.path.abspath(__file__))
        for rel in (
            f"../../{DEFAULT_BENIGN_EXEMPLARS_FILENAME}",
            f"../../../{DEFAULT_BENIGN_EXEMPLARS_FILENAME}",
            f"../../data/{DEFAULT_BENIGN_EXEMPLARS_FILENAME}",
            f"../../experiments/{DEFAULT_BENIGN_EXEMPLARS_FILENAME}",
        ):
            candidates.append(os.path.normpath(os.path.join(base_dir, rel)))
        # Deduplicate while preserving order
        seen: Set[str] = set()
        ordered: List[str] = []
        for p in candidates:
            if p and p not in seen:
                seen.add(p)
                ordered.append(p)
        return ordered

    def _load_benign_exemplars(self, explicit: Optional[str]) -> Dict[str, List[str]]:
        """Load optional semantic style exemplars grouped by artifact_class.

        This is intentionally *not* wired to the original benign trace corpus by
        default. Passing an explicit exemplar file is a separate calibration choice
        and should not be used with the same traces reserved for evaluation.
        Expected schema: JSONL with 'artifact_class' and 'semantic_text'.
        """
        for path in self._candidate_exemplar_paths(explicit):
            if not os.path.isfile(path):
                continue
            try:
                grouped: Dict[str, List[str]] = defaultdict(list)
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        cls = obj.get("artifact_class")
                        text = obj.get("semantic_text")
                        if not cls or not isinstance(text, str):
                            continue
                        text = text.replace("`", "").strip()
                        text = re.sub(r"\s+", " ", text)
                        if not text or len(text) > 1200:
                            continue
                        grouped[str(cls)].append(text)
                if grouped:
                    if not self.quiet:
                        print(f"Loaded semantic style exemplars from {path}")
                    return dict(grouped)
            except (OSError, UnicodeDecodeError):
                continue
        return {}

    def _candidate_style_profile_paths(self) -> List[str]:
        candidates: List[str] = []
        env_path = os.environ.get(STYLE_PROFILE_ENV_VAR)
        if env_path:
            candidates.append(env_path)
        base_dir = os.path.dirname(os.path.abspath(__file__))
        for rel in (
            f"../../token_binning_data/{DEFAULT_STYLE_PROFILE_FILENAME}",
            f"../../../token_binning_data/{DEFAULT_STYLE_PROFILE_FILENAME}",
            f"../../data/{DEFAULT_STYLE_PROFILE_FILENAME}",
            f"../../experiments/{DEFAULT_STYLE_PROFILE_FILENAME}",
        ):
            candidates.append(os.path.normpath(os.path.join(base_dir, rel)))
        seen: Set[str] = set()
        ordered: List[str] = []
        for p in candidates:
            if p and p not in seen:
                seen.add(p)
                ordered.append(p)
        return ordered

    def _load_style_profile(self) -> Dict[str, Any]:
        for path in self._candidate_style_profile_paths():
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("artifact_profiles"), dict):
                    if not self.quiet:
                        print(f"Loaded independent semantic style profile from {path}")
                    return data
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
        return {}

    @staticmethod
    def _weighted_label(rng: random.Random, items: Any, fallback: str) -> str:
        if not isinstance(items, list) or not items:
            return fallback
        labels: List[str] = []
        weights: List[float] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            if not label:
                continue
            try:
                weight = float(item.get("weight") or 0)
            except Exception:
                weight = 0.0
            if weight <= 0:
                continue
            labels.append(label)
            weights.append(weight)
        if not labels:
            return fallback
        return rng.choices(labels, weights=weights, k=1)[0]

    def _category_from_public_context(self, context: Dict[str, Any], artifact_class: str) -> Optional[str]:
        """Infer coarse style category from public artifact metadata/body.

        This does not read evaluation benign semantic text. By default it uses
        only public metadata (title, labels, milestone). Direct body excerpts are
        excluded because they can overlap with held-out benign semantic text; body
        context is available only via STEGO_INCLUDE_PUBLIC_BODY_CONTEXT for
        ablations, not final runs.
        """
        parts: List[str] = []
        for key in ("issue_title", "title", "milestone"):
            if key in {"issue_title", "title"} and not INCLUDE_PUBLIC_TITLE_CONTEXT:
                continue
            val = context.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
        if INCLUDE_PUBLIC_BODY_CONTEXT:
            val = context.get("parent_text")
            if isinstance(val, str) and val.strip():
                parts.append(val[:360])
        labels = context.get("artifact_labels") or []
        if INCLUDE_PUBLIC_LABEL_CONTEXT and isinstance(labels, (list, tuple)):
            parts.extend(str(x) for x in labels[:8])
        text = " ".join(parts).lower()
        if not text.strip():
            return None
        if re.search(r"\bbackport\b|\bcherry[- ]pick\b|\bcherry picked\b|\bfollowing commits\b|\bconflict(?:s|ing)?\b", text):
            return "backport_or_cherry_pick"
        if re.search(r"\bcodecov\b|\bcoverage\b|\bworkflow\b|\bci\b|\bgithub actions\b|\bbuild failed\b|\bstatus check\b|\bpatch coverage\b", text):
            return "ci_or_coverage_report"
        if re.search(r"\bdependabot\b|\bbump(?:s|ed)?\b|\bdependency\b|\bdependencies\b|\bpackage\b|\brelease notes\b|\bchangelog\b|\byarn\.lock\b|\bpackage-lock\b", text):
            return "dependency_update"
        if re.search(r"\breadme\b|\bdocs?\b|\bdocumentation\b|\bguide\b|\bexample\b|\btutorial\b", text):
            return "docs_or_example_update"
        if re.search(r"\brepro(?:duce|duction)?\b|\bexpected\b|\bactual\b|\bobserved\b|\bsteps to\b|\bstack trace\b|\berror\b|\bcrash\b|\bfailing\b", text):
            return "bug_repro_or_issue"
        if re.search(r"\brefactor\b|\bcleanup\b|\bchore\b|\brename\b|\bmove\b|\bremove\b|\bdeprecate\b", text):
            return "maintenance_or_refactor"
        if artifact_class == "Issue":
            return "issue_discussion"
        return None

    def _pick_corpus_style_profile(
        self,
        rng: random.Random,
        artifact_class: str,
        preferred_category: Optional[str] = None,
    ) -> Dict[str, Any]:
        artifact_profiles = self._style_profile.get("artifact_profiles") or {}
        if not isinstance(artifact_profiles, dict) or not artifact_profiles:
            return {}

        profile = artifact_profiles.get(artifact_class)
        if not isinstance(profile, dict):
            # Payload events are restricted to PR/Issue edit support, but keep a
            # stable fallback for older traces or unusual snapshots.
            profile = artifact_profiles.get("PullRequest") or artifact_profiles.get("Issue")
        if not isinstance(profile, dict):
            return {}

        cat_profiles = profile.get("category_profiles") or {}
        if preferred_category and isinstance(cat_profiles, dict) and preferred_category in cat_profiles:
            category = preferred_category
        else:
            category = self._weighted_label(
                rng,
                profile.get("categories"),
                "feature_or_fix_pr" if artifact_class != "Issue" else "issue_discussion",
            )
        cat_profile = cat_profiles.get(category) if isinstance(cat_profiles, dict) else {}
        if not isinstance(cat_profile, dict):
            cat_profile = {}

        surface = self._weighted_label(
            rng,
            cat_profile.get("surfaces") or profile.get("surfaces"),
            "compact_paragraph",
        )
        length_bucket = self._weighted_label(
            rng,
            cat_profile.get("length_buckets") or profile.get("length_buckets"),
            "032-079",
        )
        anchors = cat_profile.get("anchors") if isinstance(cat_profile.get("anchors"), list) else []
        anchors = [str(x) for x in anchors if isinstance(x, str) and x.strip()]
        rng.shuffle(anchors)
        return {
            "category": category,
            "surface": surface,
            "length_bucket": length_bucket,
            "anchors": anchors[:12],
        }

    @staticmethod
    def _chunk_seed(message_seed: int, chunk_idx: int) -> int:
        # Mix message-level seed with chunk index for per-chunk reproducibility
        return (message_seed ^ ((chunk_idx + 1) * 0x9E3779B97F4A7C15)) & 0xFFFFFFFF

    @staticmethod
    def _pick_persona(rng: random.Random) -> Tuple[str, str]:
        return rng.choice(PERSONAS)

    @staticmethod
    def _pick_surface_form(rng: random.Random, force_code_block: bool = False) -> Dict[str, Any]:
        # Prefer prose-like forms. Fenced token inventories were easy to decode
        # but visibly unlike ordinary GitHub discussion. Code blocks remain
        # possible via their low weight, but are no longer forced simply because
        # required tokens look code-like.
        forms = [sf for sf in SURFACE_FORMS if int(sf.get("weight", 0)) > 0]
        weights = [sf["weight"] for sf in forms]
        return rng.choices(forms, weights=weights, k=1)[0]

    @staticmethod
    def _surface_form_for_style(
        rng: random.Random,
        corpus_style_profile: Dict[str, Any],
        force_code_block: bool = False,
    ) -> Dict[str, Any]:
        """Translate aggregate corpus style buckets into concrete prompt shape.

        The old prompt sampled a generic surface form independently of the
        corpus surface/length bucket, so a body tagged as ``terse_subject`` could
        still be asked for 3-4 polished sentences. That contradiction made the
        generator collapse into synthetic PR prose. This mapping keeps the
        style control abstract (no benign/evaluation text), but makes the LLM
        actually honor the independent-corpus surface distribution.
        """
        if force_code_block:
            return {
                "label": "inline_code_prose",
                "sentence_min": 2,
                "sentence_max": 4,
                "allow_bullets": False,
                "allow_code_block": False,
                "force_terminal_period": False,
            }

        surface = str((corpus_style_profile or {}).get("surface") or "")
        length_bucket = str((corpus_style_profile or {}).get("length_bucket") or "")

        if surface == "bullet_body":
            return {
                "label": "corpus_inline_list_like",
                "sentence_min": 1,
                "sentence_max": 2,
                "allow_bullets": PRESERVE_GITHUB_FIELD_FORMATS,
                "allow_code_block": False,
                "force_terminal_period": False,
            }
        if surface == "sectioned_body":
            return {
                "label": "corpus_inline_sectioned_body",
                "sentence_min": 1,
                "sentence_max": 2,
                "allow_bullets": PRESERVE_GITHUB_FIELD_FORMATS,
                "allow_code_block": False,
                "force_terminal_period": False,
            }
        if surface == "multi_paragraph_body" or length_bucket in {"080-159", "160+", "160-319", "320+"}:
            return {
                "label": "corpus_compact_long_body",
                "sentence_min": 1,
                "sentence_max": 2,
                "allow_bullets": False,
                "allow_code_block": False,
                "allow_newlines": PRESERVE_GITHUB_FIELD_FORMATS,
                "force_terminal_period": False,
            }
        if surface in {"terse_subject", "short_subject_plus_body"} or length_bucket == "000-011":
            return {
                "label": "corpus_title_body_micro",
                "sentence_min": 1,
                "sentence_max": 2,
                "allow_bullets": False,
                "allow_code_block": False,
                "allow_title_body_shell": True,
                "force_terminal_period": False,
            }
        if length_bucket == "012-031":
            return {
                "label": "corpus_short_body",
                "sentence_min": 1,
                "sentence_max": 2,
                "allow_bullets": False,
                "allow_code_block": False,
                "force_terminal_period": False,
            }
        return ByteLevelSemanticEncoder._pick_surface_form(rng, force_code_block=False)

    @staticmethod
    def _pick_body_archetype(rng: random.Random, category: Optional[str] = None) -> Dict[str, str]:
        if category and category in CATEGORY_BODY_ARCHETYPES:
            return CATEGORY_BODY_ARCHETYPES[category]
        return rng.choice(BODY_ARCHETYPES)

    def _pick_exemplars(
        self,
        rng: random.Random,
        artifact_class: str,
        k: int = 2,
    ) -> List[str]:
        if not self._exemplars_by_class:
            return []
        pool = self._exemplars_by_class.get(artifact_class)
        if not pool:
            # Fall back to any class so the model still sees real GitHub style
            pool = []
            for v in self._exemplars_by_class.values():
                pool.extend(v)
        if not pool:
            return []
        n = min(k, len(pool))
        return rng.sample(pool, n)

    def _sample_temperature(self, rng: random.Random) -> Tuple[float, float]:
        lo_t, hi_t = SAMPLING_BAND["temperature"]
        lo_p, hi_p = SAMPLING_BAND["top_p"]
        return rng.uniform(lo_t, hi_t), rng.uniform(lo_p, hi_p)

    def _payload_scramble_key(self) -> str:
        return os.getenv(PAYLOAD_BYTE_SCRAMBLE_KEY_ENV, DEFAULT_PAYLOAD_BYTE_SCRAMBLE_KEY)

    def _xor_payload_bytes(self, payload: bytes, nonce: str) -> bytes:
        key = self._payload_scramble_key().encode("utf-8")
        nonce_bytes = nonce.encode("utf-8")
        out = bytearray()
        counter = 0
        while len(out) < len(payload):
            block = hashlib.sha256(key + b":" + nonce_bytes + b":" + str(counter).encode("ascii")).digest()
            out.extend(block)
            counter += 1
        return bytes(b ^ k for b, k in zip(payload, out))

    def _payload_bytes_for_encoding(self, message_bytes: bytes) -> bytes:
        if not PAYLOAD_BYTE_SCRAMBLE_ENABLED:
            self.last_payload_transform = {"name": "identity"}
            return message_bytes
        nonce = hashlib.sha256(b"semantic-byte-scramble:" + message_bytes).hexdigest()[:16]
        self.last_payload_transform = {
            "name": "xor_stream_v1",
            "nonce": nonce,
            "original_length": len(message_bytes),
        }
        return self._xor_payload_bytes(message_bytes, nonce)

    def _generate_direct_metadata_cover_text(self, context: Dict[str, Any], chunk_idx: int, message_seed: int) -> str:
        artifact_class = str(context.get("artifact_class") or "PullRequest")
        artifact_type_desc = self.ARTIFACT_TYPE_MAP.get(artifact_class, "GitHub discussion")
        rng = random.Random(self._chunk_seed(message_seed, chunk_idx))
        preferred_category = self._category_from_public_context(context, artifact_class)
        profile = self._pick_corpus_style_profile(rng, artifact_class, preferred_category=preferred_category)
        surface = str((profile or {}).get("surface") or "compact_paragraph")
        length_bucket = str((profile or {}).get("length_bucket") or "032-079")
        length_note = STYLE_LENGTH_GUIDANCE.get(length_bucket, "Use a natural GitHub field length.")
        shape_note = STYLE_SURFACE_GUIDANCE.get(surface, "Use one compact GitHub field.")

        ctx_lines: List[str] = []
        title = str(context.get("issue_title") or context.get("title") or "").strip()
        title = re.sub(r"https?://\S+|github\.com/\S+", " ", title, flags=re.I)
        title = re.sub(r"\s+", " ", title.replace("`", "")).strip(" -|\t\r\n")
        if title:
            ctx_lines.append(f"Title: {title[:200]}")
        repo_owner = str(context.get("repo_owner") or "").strip()
        repo_name = str(context.get("repo_name") or "").strip()
        if INCLUDE_PUBLIC_REPO_CONTEXT and repo_owner and repo_name:
            ctx_lines.append(f"Repo: {repo_owner}/{repo_name}")
        labels = context.get("artifact_labels") or []
        if INCLUDE_PUBLIC_LABEL_CONTEXT and isinstance(labels, (list, tuple)) and labels:
            ctx_lines.append("Labels: " + ", ".join(str(x) for x in list(labels)[:3]))
        paths = context.get("file_paths") or []
        if INCLUDE_PUBLIC_FILE_CONTEXT and isinstance(paths, (list, tuple)) and paths:
            ctx_lines.append("Relevant files: " + ", ".join(str(x) for x in list(paths)[:4]))
        state = str(context.get("state") or "").strip()
        if state:
            ctx_lines.append(f"State: {state[:40]}")

        public_block = "\n".join(f"- {line}" for line in ctx_lines) or "- Public artifact metadata unavailable"
        prompt = (
            f"Write one raw {artifact_type_desc} text field for this public artifact.\n\n"
            f"Public fields:\n{public_block}\n\n"
            "Aggregate field shape from an independent GitHub corpus:\n"
            f"- surface: {surface}\n"
            f"- length: {length_bucket}: {length_note}\n"
            f"- shape: {shape_note}\n\n"
            "Rules:\n"
            "- Return only the final field text.\n"
            "- Use the public fields for topic and register.\n"
            "- Keep it compact, uneven, and source-field-like, not a polished assistant summary.\n"
            "- Do not include a URL, table, code fence, checklist, or explanation of these rules.\n"
            "- Do not mention hidden data, encoding, tokens, or this prompt.\n"
        )
        try:
            response = _create_chat_completion(
                model=AZURE_OPENAI_DEPLOYMENT,
                messages=[
                    ChatCompletionSystemMessageParam(
                        role="system",
                        content=(
                            "Return one raw GitHub Pull Request or Issue text field only. "
                            "Use only public metadata as cover context, keep it compact and ordinary, "
                            "and do not explain the task."
                        ),
                    ),
                    ChatCompletionUserMessageParam(role="user", content=prompt),
                ],
                temperature=rng.uniform(0.7, 1.0),
                top_p=rng.uniform(0.86, 0.96),
            )
            text = response.choices[0].message.content or ""
            if isinstance(text, list):
                text = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in text)
        except Exception:
            text = title
        text = str(text).replace("`", "")
        text = re.sub(r"https?://\S+|github\.com/\S+", " ", text, flags=re.I)
        text = re.sub(r"\s+", " ", text).strip(" -|\t\r\n")
        if len(text.split()) < 4:
            if title and len(title.split()) >= 4:
                text = title
            elif title:
                text = f"{title} update stays scoped"
            else:
                text = "Update stays scoped"
        return text

    def encode_message(self, message: str, context: Dict[str, Any]) -> tuple[list[Any], list[Any]]:
        if not self.quiet:
            print(f"\nBYTE-LEVEL ENCODING: {message!r}")

        message_bytes = message.encode("utf-8")
        encoded_bytes = self._payload_bytes_for_encoding(message_bytes)
        if not self.quiet:
            print(f"  Message bytes: {len(message_bytes)}")
            if PAYLOAD_BYTE_SCRAMBLE_ENABLED:
                print("  Payload byte scramble: enabled")
            print(f"  Message bits: {len(encoded_bytes) * 8}")

        # Per-message seed drives both wording variation and carrier-variant
        # selection. When enabled, byte scrambling flattens plaintext byte
        # frequencies before carrier selection, so common secret characters do
        # not repeatedly force the same public-corpus carrier positions.
        message_seed = int.from_bytes(
            hashlib.sha256(encoded_bytes).digest()[:8], "big"
        )

        choices = self._create_byte_choices(encoded_bytes, message_seed=message_seed)
        if not choices:
            raise RuntimeError(
                "Created 0 encoding choices. Need at least 2 bins with size>=16 "
                "or 1 bin with size>=256."
            )

        target_bits_per_chunk, max_choices_per_chunk = self._choose_chunking_params(choices)
        if not self.quiet:
            print(f"  Chunk target bits: {target_bits_per_chunk}")
            print(f"  Max choices per chunk: {max_choices_per_chunk}")

        chunks = self._byte_chunking(
            choices,
            target_bits_per_chunk=target_bits_per_chunk,
            max_choices_per_chunk=max_choices_per_chunk,
        )

        if DIRECT_PAYLOAD_METADATA:
            base_context = {k: v for k, v in dict(context or {}).items() if k != "chunk_contexts"}
            per_chunk_contexts = context.get("chunk_contexts") if isinstance(context, dict) else None
            if not isinstance(per_chunk_contexts, list):
                per_chunk_contexts = []

            def _direct_cover_text(chunk_context: Dict[str, Any]) -> str:
                if DIRECT_PAYLOAD_METADATA_COVER:
                    return ""
                if DIRECT_PAYLOAD_METADATA_CHECK:
                    return "test should pass"
                if DIRECT_PAYLOAD_METADATA_BENIGN_MIMIC:
                    title_bits = str(chunk_context.get("issue_title") or chunk_context.get("title") or "").replace("`", "")
                    title_bits = re.sub(r"https?://\S+|github\.com/\S+", " ", title_bits, flags=re.I)
                    title_bits = re.sub(r"\s+", " ", title_bits).strip(" -|\t\r\n")
                    cls = str(chunk_context.get("artifact_class") or "")
                    if cls == "Issue":
                        prefix = "Describe the issue"
                    else:
                        prefix = "This PR updates"
                    if title_bits:
                        return re.sub(r"\s+", " ", f"{prefix} {title_bits} and keeps the change focused.").strip()
                    return f"{prefix} the affected path and keeps the change focused"
                if DIRECT_PAYLOAD_METADATA_LLM_COVER:
                    return self._generate_direct_metadata_cover_text(chunk_context, chunk_idx, message_seed)
                text = str(chunk_context.get("issue_title") or chunk_context.get("title") or "").replace("`", "")
                text = re.sub(r"https?://\S+|github\.com/\S+", " ", text, flags=re.I)
                text = re.sub(r"\s+", " ", text).strip(" -|\t\r\n")
                if not text or len(text.split()) < 2:
                    repo_bits = " ".join(str(chunk_context.get(k) or "").strip() for k in ("repo_name", "artifact_class"))
                    text = re.sub(r"\s+", " ", repo_bits).strip() or "project update"
                return text

            stegotexts: List[str] = []
            positions_data: List[Dict[str, Any]] = []
            for chunk_idx, chunk_choices in enumerate(chunks):
                chunk_context = dict(base_context)
                if chunk_idx < len(per_chunk_contexts) and isinstance(per_chunk_contexts[chunk_idx], dict):
                    chunk_context.update(per_chunk_contexts[chunk_idx])
                text = _direct_cover_text(chunk_context)
                stegotexts.append(text)
                chunk_bits = sum(c.get("bits", 0) for c in chunk_choices)
                positions_data.append(
                    {
                        "chunk_id": chunk_idx,
                        "choices": len(chunk_choices),
                        "bits": chunk_bits,
                        "direct_payload_bytes": [int(c.get("plain_value", 0)) for c in chunk_choices],
                        "encoding_type": "direct_payload_metadata_v1",
                    }
                )
            return stegotexts, positions_data

        stegotexts: List[str] = []
        positions_data: List[Dict[str, Any]] = []
        used_words_global: Set[str] = set()
        previous_stegotexts: List[str] = []

        # Forward context to the prompt builder. Callers may also provide a
        # chunk_contexts list so each payload chunk can be written against the
        # public metadata of the artifact it will actually be placed on. This is
        # crucial: rotating identifiers after generation still leaves repeated
        # one-artifact topics in the text.
        base_context = {k: v for k, v in dict(context or {}).items() if k != "chunk_contexts"}
        per_chunk_contexts = context.get("chunk_contexts") if isinstance(context, dict) else None
        if not isinstance(per_chunk_contexts, list):
            per_chunk_contexts = []

        for chunk_idx, chunk_choices in enumerate(chunks):
            chunk_context = dict(base_context)
            if chunk_idx < len(per_chunk_contexts) and isinstance(per_chunk_contexts[chunk_idx], dict):
                chunk_context.update(per_chunk_contexts[chunk_idx])
            chunk_context.setdefault("artifact_class", "IssueComment")
            chunk_context.setdefault("action", "view")
            if not self.quiet:
                print(f"\n  --- Chunk {chunk_idx + 1} ---")
                print(f"  Encoding {len(chunk_choices)} choices")

            chunk_text, chunk_positions = self._generate_byte_chunk(
                context=chunk_context,
                chunk_idx=chunk_idx,
                choices=chunk_choices,
                used_words_global=used_words_global,
                previous_stegotexts=previous_stegotexts,
                message_seed=message_seed,
            )

            stegotexts.append(chunk_text)
            previous_stegotexts.append(chunk_text)

            chunk_bits = sum(c.get("bits", 0) for c in chunk_choices)
            positions_data.append(
                {
                    "chunk_id": chunk_idx,
                    "choices": len(chunk_choices),
                    "encoded_bits": chunk_bits,
                    "positions": chunk_positions,
                    "text_preview": chunk_text[:160] + "..." if len(chunk_text) > 160 else chunk_text,
                }
            )

            for pos in chunk_positions:
                word = pos.get("chosen_word")
                if word:
                    used_words_global.add(word.lower())

        return stegotexts, positions_data

    def _create_byte_choices(self, message_bytes: bytes, message_seed: int = 0) -> List[Dict]:
        choices: List[Dict] = []

        for i, byte_value in enumerate(message_bytes):
            byte_choice = self._encode_byte(byte_value, i, message_seed)
            if byte_choice is None:
                raise RuntimeError(
                    f"Byte {i} (0x{byte_value:02x}) could not be encoded with available bins."
                )

            if isinstance(byte_choice, list):
                choices.extend(byte_choice)
            else:
                choices.append(byte_choice)

        for idx, ch in enumerate(choices):
            ch["choice_id"] = idx

        return choices

    def _permutation_key(self) -> str:
        return os.getenv(INDEX_PERMUTATION_KEY_ENV, DEFAULT_INDEX_PERMUTATION_KEY)

    def _permuted_symbol_index(
        self,
        tokens: List[str],
        cluster_id: int,
        byte_index: int,
        value: int,
        bits: int,
    ) -> int:
        alphabet_size = 1 << bits
        usable = min(len(tokens), alphabet_size)
        if usable <= value:
            return value % max(1, len(tokens))
        if not INDEX_PERMUTATION_ENABLED:
            return value
        seed_material = f"{self._permutation_key()}:{cluster_id}:{byte_index}:{bits}".encode("utf-8")
        seed = int.from_bytes(hashlib.sha256(seed_material).digest()[:8], "big")
        perm = list(range(usable))
        random.Random(seed).shuffle(perm)
        return perm[value]

    def _variant_token_for_symbol(
        self,
        tokens: List[str],
        canonical_index: int,
        cluster_id: int,
        byte_index: int,
        encoding_type: str,
        symbol_size: int = 16,
        message_seed: int = 0,
    ) -> str:
        """Pick a deterministic lexical variant for a symbol.

        The decoded value remains the canonical index, but the surface carrier
        can be any token at canonical_index + symbol_size*k in the independent
        corpus bin. Include a per-message seed so the same plaintext byte at
        the same byte offset is not forced to the same public carrier word
        across every trace. This removes a global byte-position lexical
        fingerprint without changing the saved canonical decode index.
        This expands carrier support using the same independent corpus codebook
        without adding lexical filters.
        """
        if canonical_index < 0 or canonical_index >= len(tokens):
            return tokens[max(0, min(canonical_index, len(tokens) - 1))]
        if not CARRIER_VARIANTS_ENABLED:
            return tokens[canonical_index]
        symbol_size = max(1, int(symbol_size))
        variants = [i for i in range(canonical_index, len(tokens), symbol_size)]
        if not variants:
            return tokens[canonical_index]
        seed_material = (
            f"{self._permutation_key()}:variant:{message_seed}:{cluster_id}:{byte_index}:{encoding_type}:{canonical_index}"
        ).encode("utf-8")
        seed = int.from_bytes(hashlib.sha256(seed_material).digest()[:8], "big")
        chosen_pos = variants[seed % len(variants)]
        return tokens[chosen_pos]

    def _encode_byte(self, byte_value: int, byte_index: int, message_seed: int = 0) -> Optional[Dict | List[Dict]]:
        if self.large_bins:
            cluster = self.large_bins[byte_index % len(self.large_bins)]
            return {
                "byte_value": byte_value,
                "cluster_id": cluster["bin_id"],
                "cluster_words": cluster["tokens"],
                "target_index": self._permuted_symbol_index(cluster["tokens"], cluster["bin_id"], byte_index, byte_value, 8),
                "target_word": self._variant_token_for_symbol(
                    cluster["tokens"],
                    self._permuted_symbol_index(cluster["tokens"], cluster["bin_id"], byte_index, byte_value, 8),
                    cluster["bin_id"],
                    byte_index,
                    "byte",
                    symbol_size=256,
                    message_seed=message_seed,
                ),
                "plain_value": byte_value,
                "permuted_index": bool(INDEX_PERMUTATION_ENABLED),
                "symbol_bits": 8,
                "bits": 8,
                "encoding_type": "byte",
                "byte_index": byte_index,
            }

        if len(self.medium_bins) >= 2:
            high_nibble = (byte_value >> 4) & 0x0F
            low_nibble = byte_value & 0x0F
            high_bin = self.medium_bins[byte_index % len(self.medium_bins)]
            low_bin = self.medium_bins[(byte_index + 1) % len(self.medium_bins)]

            if len(high_bin["tokens"]) >= 16 and len(low_bin["tokens"]) >= 16:
                high_index = self._permuted_symbol_index(high_bin["tokens"], high_bin["bin_id"], byte_index, high_nibble, 4)
                low_index = self._permuted_symbol_index(low_bin["tokens"], low_bin["bin_id"], byte_index, low_nibble, 4)
                return [
                    {
                        "nibble_value": high_nibble,
                        "cluster_id": high_bin["bin_id"],
                        "cluster_words": high_bin["tokens"],
                        "target_index": high_index,
                        "target_word": self._variant_token_for_symbol(high_bin["tokens"], high_index, high_bin["bin_id"], byte_index, "high_nibble", message_seed=message_seed),
                        "plain_value": high_nibble,
                        "permuted_index": bool(INDEX_PERMUTATION_ENABLED),
                        "symbol_bits": 4,
                        "bits": 4,
                        "encoding_type": "high_nibble",
                        "byte_index": byte_index,
                    },
                    {
                        "nibble_value": low_nibble,
                        "cluster_id": low_bin["bin_id"],
                        "cluster_words": low_bin["tokens"],
                        "target_index": low_index,
                        "target_word": self._variant_token_for_symbol(low_bin["tokens"], low_index, low_bin["bin_id"], byte_index, "low_nibble", message_seed=message_seed),
                        "plain_value": low_nibble,
                        "permuted_index": bool(INDEX_PERMUTATION_ENABLED),
                        "symbol_bits": 4,
                        "bits": 4,
                        "encoding_type": "low_nibble",
                        "byte_index": byte_index,
                    },
                ]

        if len(self.small_bins) >= 2:
            high_nibble = (byte_value >> 4) & 0x0F
            low_nibble = byte_value & 0x0F
            high_bin = self.small_bins[byte_index % len(self.small_bins)]
            low_bin = self.small_bins[(byte_index + 1) % len(self.small_bins)]

            if len(high_bin["tokens"]) >= 16 and len(low_bin["tokens"]) >= 16:
                high_index = self._permuted_symbol_index(high_bin["tokens"], high_bin["bin_id"], byte_index, high_nibble, 4)
                low_index = self._permuted_symbol_index(low_bin["tokens"], low_bin["bin_id"], byte_index, low_nibble, 4)
                return [
                    {
                        "nibble_value": high_nibble,
                        "cluster_id": high_bin["bin_id"],
                        "cluster_words": high_bin["tokens"],
                        "target_index": high_index,
                        "target_word": self._variant_token_for_symbol(high_bin["tokens"], high_index, high_bin["bin_id"], byte_index, "high_nibble", message_seed=message_seed),
                        "plain_value": high_nibble,
                        "permuted_index": bool(INDEX_PERMUTATION_ENABLED),
                        "symbol_bits": 4,
                        "bits": 4,
                        "encoding_type": "high_nibble",
                        "byte_index": byte_index,
                    },
                    {
                        "nibble_value": low_nibble,
                        "cluster_id": low_bin["bin_id"],
                        "cluster_words": low_bin["tokens"],
                        "target_index": low_index,
                        "target_word": self._variant_token_for_symbol(low_bin["tokens"], low_index, low_bin["bin_id"], byte_index, "low_nibble", message_seed=message_seed),
                        "plain_value": low_nibble,
                        "permuted_index": bool(INDEX_PERMUTATION_ENABLED),
                        "symbol_bits": 4,
                        "bits": 4,
                        "encoding_type": "low_nibble",
                        "byte_index": byte_index,
                    },
                ]

        return None

    def _choose_chunking_params(self, choices: List[Dict]) -> Tuple[int, int]:
        # Lowered from the legacy 96/128-bit chunks (~24 forced tokens each)
        # to a configurable, much smaller default. Fewer forced tokens per
        # chunk gives the LLM room to weave them into natural prose, which
        # collapses the perplexity-spike signature picked up by GPT-2 PPL.
        if not choices:
            return self.target_bits_per_chunk, self.max_choices_per_chunk

        # Both nibble and byte choices honour the same target; the legacy
        # split (96 vs 128) only existed to bias capacity per chunk.
        return self.target_bits_per_chunk, self.max_choices_per_chunk

    def _byte_chunking(
        self,
        choices: List[Dict],
        target_bits_per_chunk: int = 96,
        max_choices_per_chunk: Optional[int] = None,
    ) -> List[List[Dict]]:
        chunks: List[List[Dict]] = []
        current_chunk: List[Dict] = []
        current_bits = 0

        for choice in choices:
            current_chunk.append(choice)
            current_bits += choice.get("bits", 1)

            hit_bit_target = current_bits >= target_bits_per_chunk
            hit_choice_target = (
                max_choices_per_chunk is not None
                and len(current_chunk) >= max_choices_per_chunk
            )

            if hit_bit_target or hit_choice_target:
                chunks.append(current_chunk)
                current_chunk = []
                current_bits = 0

        if current_chunk:
            chunks.append(current_chunk)

        return chunks

    def _tokenize_for_matching(self, text: str) -> List[str]:
        return [t.lower() for t in self.TOKEN_RE.findall(text)]

    def _required_words_in_order(self, tokens: List[str], required_words: List[str]) -> bool:
        idx = -1
        for word in required_words:
            word_lower = word.lower()
            try:
                idx = tokens.index(word_lower, idx + 1)
            except ValueError:
                return False
        return True

    def _get_required_words(self, choices: List[Dict]) -> List[str]:
        required_words: List[str] = []
        for choice in choices:
            cluster_words = choice.get("cluster_words", [])
            target_index = choice.get("target_index", 0)
            target_word = choice.get("target_word")
            if target_word:
                required_words.append(str(target_word))
            elif cluster_words and 0 <= target_index < len(cluster_words):
                required_words.append(cluster_words[target_index])
        return required_words

    def _metadata_token_counts_for_variants(self, context: Dict[str, Any]) -> Counter[str]:
        """Count public metadata tokens that can carry same-symbol variants."""
        if not CONTEXTUAL_CARRIER_VARIANTS:
            return Counter()
        parts: List[str] = []
        for key in ("issue_title", "title", "milestone"):
            val = context.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
        labels = context.get("artifact_labels") or []
        if isinstance(labels, (list, tuple)):
            parts.extend(str(x) for x in labels[:8] if str(x).strip())
        paths = context.get("file_paths") or []
        if isinstance(paths, (list, tuple)):
            parts.extend(str(x) for x in paths[:8] if str(x).strip())
        return Counter(self._tokenize_for_matching(" ".join(parts)))

    def _prefer_metadata_carrier_variants(
        self,
        choices: List[Dict],
        context: Dict[str, Any],
    ) -> List[Dict]:
        """Prefer codebook variants already present in public metadata when possible."""
        metadata_counts = self._metadata_token_counts_for_variants(context)
        if not metadata_counts:
            return choices
        adjusted: List[Dict] = []
        for choice in choices:
            current = dict(choice)
            cluster_words = current.get("cluster_words", [])
            target_index = current.get("target_index", 0)
            bits = int(current.get("symbol_bits", current.get("bits", 8)) or 8)
            symbol_size = 1 << bits
            try:
                target_index_int = int(target_index)
            except Exception:
                adjusted.append(current)
                continue
            target_word = str(current.get("target_word") or "").strip()
            if target_word and metadata_counts.get(target_word.lower(), 0) > 0:
                metadata_counts[target_word.lower()] -= 1
                adjusted.append(current)
                continue
            if not isinstance(cluster_words, list) or target_index_int < 0:
                adjusted.append(current)
                continue
            matched_context = False
            for idx in range(target_index_int, len(cluster_words), max(1, symbol_size)):
                candidate = str(cluster_words[idx]).strip()
                key = candidate.lower()
                if candidate and metadata_counts.get(key, 0) > 0:
                    current["target_word"] = candidate
                    current["contextual_variant"] = True
                    metadata_counts[key] -= 1
                    matched_context = True
                    break
            if not matched_context and target_index_int < len(cluster_words):
                # Avoid arbitrary same-symbol surface drift; only leave the canonical
                # carrier when public metadata does not provide a same-symbol variant.
                current["target_word"] = str(cluster_words[target_index_int])
                current["contextual_variant"] = False
            adjusted.append(current)
        return adjusted

    def _is_code_like_token(self, token: str) -> bool:
        if "." in token or "_" in token:
            return True
        if re.search(r"[a-z][A-Z]", token):
            return True
        if re.search(r"[A-Z].*[a-z].*[A-Z]", token):
            return True
        return False

    def _format_required_word_for_prompt(self, word: str) -> str:
        return word

    def _extract_json_object_from_text(self, text: str) -> Optional[Dict[str, Any]]:
        cleaned = re.sub(r"```json\s*", "", text)
        cleaned = re.sub(r"```\s*", "", cleaned)
        cleaned = cleaned.strip()

        candidates = [cleaned]

        start_obj = cleaned.find("{")
        end_obj = cleaned.rfind("}")
        if start_obj != -1 and end_obj != -1 and end_obj >= start_obj:
            candidates.append(cleaned[start_obj:end_obj + 1])

        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue

        return None

    def _llm_validate_surface_naturalness(
        self,
        text: str,
        artifact_type_desc: str,
        required_words: List[str],
    ) -> Tuple[bool, str]:
        required_preview = ", ".join(self._format_required_word_for_prompt(w) for w in required_words[:24])

        prompt = f"""You are validating a short GitHub developer note.

Decide whether this note is natural enough to keep.

Important rules:
- Required words may include code identifiers, acronyms, product names, proper nouns, library names, hyphenated terms, and unusual technical strings.
- Reject the note if a clearly ordinary English word is unnecessarily capitalized in the middle of a sentence.
- Do NOT reject the note for mid-sentence capitalization when the word could reasonably be a proper noun, acronym, product name, library name, code identifier, or a required technical word.
- Do NOT reject the note just because a word is code-like, acronym-like, or technically unusual; Markdown backticks are removed before validation.
- Reject only if the prose itself is clearly awkward or the capitalization/wording is clearly unnatural for a short GitHub note.

Artifact type:
{artifact_type_desc}

Required words that may legitimately look unusual:
{required_preview}

Return ONLY valid JSON in exactly this format:
{{"ok": true, "reason": "brief reason"}}

Text:
{text}
"""

        try:
            response = _create_chat_completion(
                model=AZURE_OPENAI_DEPLOYMENT,
                messages=[
                    ChatCompletionSystemMessageParam(
                        role="system",
                        content=(
                            "You are a careful validator for short GitHub developer prose. "
                            "Be permissive with technical words, but treat gratuitous capitalization of ordinary words "
                            "in the middle of a sentence as a real problem. Return only strict JSON."
                        ),
                    ),
                    ChatCompletionUserMessageParam(role="user", content=prompt),
                ],
            )

            response_choices = getattr(response, "choices", None)
            if not response_choices:
                return True, "surface validator unavailable"

            first_choice = response_choices[0]
            msg = getattr(first_choice, "message", None)
            if msg is None:
                return True, "surface validator unavailable"

            raw = msg.content or ""
            if isinstance(raw, list):
                parts: List[str] = []
                for item in raw:
                    if isinstance(item, dict) and item.get("type") == "text":
                        parts.append(item.get("text", ""))
                    elif hasattr(item, "type") and getattr(item, "type", None) == "text":
                        parts.append(getattr(item, "text", ""))
                    elif isinstance(item, str):
                        parts.append(item)
                raw = "".join(parts)

            raw = raw.strip()
            parsed = self._extract_json_object_from_text(raw)
            if not parsed:
                return True, "surface validator parse fallback"

            ok = parsed.get("ok")
            reason = str(parsed.get("reason", "")).strip()

            if isinstance(ok, bool):
                return ok, reason or ("surface accepted" if ok else "surface rejected")

            return True, "surface validator parse fallback"
        except Exception:
            return True, "surface validator unavailable"

    def _has_adjacent_duplicate_token_in_sentence(self, text: str) -> bool:
        sentence_parts = re.split(r"(?<=[.!?])\s+", text.strip())
        for sentence in sentence_parts:
            tokens = self._tokenize_for_matching(sentence)
            if any(a == b for a, b in zip(tokens, tokens[1:])):
                return True
        return False

    def _looks_like_token_inventory(self, text: str, required_words: List[str]) -> bool:
        """Reject outputs that are just a visible list of encoder tokens."""
        if "```" in text:
            return True

        required = {w.lower() for w in required_words}
        if not required:
            return False

        verbish = re.compile(
            r"\b(is|are|was|were|be|been|being|fail|fails|failed|fixed|fix|"
            r"needs|need|should|could|because|after|before|when|while|from|"
            r"with|without|looks|seems|checked|validated|added|updated|removed|"
            r"keeps|breaks|passes|regresses|rerun|repro|deploy|build|test|"
            r"parse|render|cache|log|document|wire|trigger|guard)\b",
            re.IGNORECASE,
        )
        bare_required_lines = 0
        meaningful_lines = 0

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line in {"```", "```text", "```log"}:
                continue
            stripped = line.strip("-*•` ").strip()
            tokens = self.TOKEN_RE.findall(stripped)
            if not tokens:
                continue
            lower_tokens = [t.lower() for t in tokens]
            required_hits = sum(1 for t in lower_tokens if t in required)
            if verbish.search(stripped):
                meaningful_lines += 1
            if required_hits:
                density = required_hits / max(1, len(tokens))
                # With corpus-calibrated bins many required tokens are common
                # GitHub words ("update", "fix", "test", "files"), so a normal
                # sentence can contain several required hits. Only reject lines
                # that are almost entirely required tokens and lack ordinary
                # connective/verb structure.
                if len(tokens) <= 3 or (density >= 0.80 and not verbish.search(stripped)):
                    bare_required_lines += 1

        if bare_required_lines >= 2 and meaningful_lines < bare_required_lines:
            return True
        return False

    @staticmethod
    def _content_tokens_for_title_overlap(text: str) -> Set[str]:
        # Shape-only title-overlap tokens; no semantic lexical filters:
        # keep longer alphabetic tokens and identifier-like terms that carry
        # title specificity, ignore only by length/shape.
        toks = re.findall(r"[A-Za-z][A-Za-z0-9_-]*", text.lower())
        return {t for t in toks if len(t) >= 4 or any(ch.isdigit() or ch in "_-" for ch in t)}

    def _prefix_public_title_if_needed(
        self,
        text: str,
        context: Dict[str, Any],
        artifact_class: str,
        corpus_style_profile: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Preserve public artifact-title support without using benign body text.

        Real PR/Issue semantic bodies in the benchmark often include the public
        title as the first subject line. Earlier covert chunks paraphrased the
        title, leaving exact artifact-title terms as benign-only TF-IDF features.
        Prefixing the public title when overlap is low uses metadata available
        to both sides and does not copy held-out benign semantic bodies.
        """
        if artifact_class not in {"PullRequest", "Issue"} or not INCLUDE_PUBLIC_TITLE_CONTEXT or not PREFIX_PUBLIC_TITLE:
            return text
        title = str(context.get("issue_title") or context.get("title") or "").strip()
        title = title.replace("`", "")
        title = re.sub(r"https?://\S+|github\.com/\S+", "", title, flags=re.I)
        title = re.sub(r"\s+", " ", title).strip(" -|\t\r\n")
        if not title or len(title) < 6 or len(title) > 180:
            return text
        title_terms = self._content_tokens_for_title_overlap(title)
        if len(title_terms) < 2:
            return text
        text_terms = self._content_tokens_for_title_overlap(text)
        overlap = len(title_terms & text_terms) / max(1, len(title_terms))
        normalized_title = re.sub(r"\W+", " ", title.lower()).strip()
        normalized_text_start = re.sub(r"\W+", " ", text[: max(200, len(title) + 40)].lower()).strip()
        if normalized_title in normalized_text_start or overlap >= 0.55:
            return text
        # Title + compact body is a common raw GitHub shape. Use a blank line
        # only when the body is not already ultra-short, then normal whitespace
        # normalization downstream will keep it readable.
        sep = "\n\n" if len(text.split()) >= 10 else " "
        return f"{title}{sep}{text}"

    def _generate_byte_chunk(
        self,
        context: Dict[str, Any],
        chunk_idx: int,
        choices: List[Dict],
        used_words_global: Set[str],
        previous_stegotexts: List[str],
        message_seed: int = 0,
    ) -> Tuple[str, List[Dict]]:
        artifact_class = context.get("artifact_class") or self.ARTIFACT_CYCLE[chunk_idx % len(self.ARTIFACT_CYCLE)][0]
        is_comment = artifact_class in self.COMMENT_CLASSES
        artifact_type_desc = self.ARTIFACT_TYPE_MAP.get(artifact_class, "GitHub discussion")
        action = context.get("action", "view")

        choices = self._prefer_metadata_carrier_variants(choices, context)
        required_words = self._get_required_words(choices)

        # Per-chunk RNG drives persona/style-form/sampling/exemplar choices.
        # Deterministic in (message, chunk_idx) so reruns reproduce the chunk.
        chunk_rng = random.Random(self._chunk_seed(message_seed, chunk_idx))

        code_like_words = [w for w in required_words if self._is_code_like_token(w)]
        force_code_block = False

        persona_label, persona_addendum = self._pick_persona(chunk_rng)
        exemplars = self._pick_exemplars(chunk_rng, artifact_class, k=2)
        preferred_category = self._category_from_public_context(context, artifact_class)
        corpus_style_profile = self._pick_corpus_style_profile(
            chunk_rng,
            artifact_class,
            preferred_category=preferred_category,
        )
        if preferred_category and corpus_style_profile:
            corpus_style_profile["category_source"] = "public_artifact_metadata"
        archetype_category = str((corpus_style_profile or {}).get("category") or preferred_category or "")
        body_archetype = self._pick_body_archetype(chunk_rng, category=archetype_category)
        surface_form = self._surface_form_for_style(
            chunk_rng,
            corpus_style_profile,
            force_code_block=force_code_block,
        )
        temperature, top_p = self._sample_temperature(chunk_rng)

        prompt = self._build_byte_prompt(
            artifact_type=artifact_type_desc,
            artifact_class=artifact_class,
            action=action,
            is_comment=is_comment,
            required_words=required_words,
            previous_stegotexts=previous_stegotexts,
            context=context,
            exemplars=exemplars,
            persona_label=persona_label,
            surface_form=surface_form,
            body_archetype=body_archetype,
            corpus_style_profile=corpus_style_profile,
        )

        def _call_model(prompt_text: str, system_addendum: str) -> str:
            if PUBLIC_METADATA_RAW_PROMPT:
                system_content = (
                    "Return one raw GitHub Pull Request or Issue text field only. "
                    "Ground the field in the public artifact metadata and keep it compact, uneven, and source-field-like rather than a polished implementation summary. "
                    "Include all exact strings from the prompt exactly once or naturally more if needed, preserving identifiers character-for-character. "
                    "Do not explain the task or mention hidden instructions. "
                    + (system_addendum or "")
                )
            elif RAW_FIELD_PROMPT:
                system_content = (
                    "Return one raw GitHub Pull Request or Issue body field only. "
                    "Include all exact strings from the prompt exactly once or naturally more if needed. "
                    "Use public metadata as topic; do not explain the task. "
                    + (system_addendum or "")
                )
            elif MINIMAL_STYLE_PROMPT:
                system_content = (
                    "You are editing a GitHub Pull Request or Issue body. Use public artifact metadata as the cover topic and keep the output raw, compact, and field-like. "
                    "Prefer the public title/register over a generic implementation summary. Title-like fragments, rough maintainer notes, and conventional PR self-reference are acceptable when natural. "
                    "Add only the shortest plausible wording needed to include the required words; do not explain the required words or the style target. "
                    "Keep URLs, approval footers, markdown tables, checklists, and code fences out of the output. "
                    "Identifiers should appear inside ordinary PR/issue grammar rather than as a bare list or sentence-opening run of required terms. "
                    "Some required words may be code identifiers such as method names, dotted paths, or identifiers with underscores. Preserve those character-for-character without backticks. "
                    "Required words must stay exact: same case, punctuation, and spelling. "
                    + (system_addendum or "")
                )
            else:
                system_content = (
                    "You are editing a GitHub Pull Request or Issue body. Match raw GitHub PR/issue body style without sounding like an assistant. "
                    "Follow the aggregate style target and coarse category when provided; use category-appropriate GitHub conventions only when the public artifact context supports them. "
                    "If public artifact context is provided, use its topic/register as cover context while writing new wording. "
                    "Vary openings naturally and allow concise fragments, colons, parentheticals, first-person notes, and imperfect maintainer wording when they fit. "
                    "When artifact context is present, stay close to its register. Prefer neutral subject/body fragments over transition phrases, reassurance, formal status notes, or broad explanations. "
                    "Only mention CI, local testing, compatibility, public API, lockfiles, migration, or green builds when those details are explicit in the artifact context. "
                    "Use short sentences, commas, or terse fragments instead of semicolon-heavy generated prose. "
                    "Keep raw URLs, approval footers, emails, markdown tables, checklists, and code fences out of the output. "
                    "Identifiers should appear inside normal prose rather than as a bare checklist, code fence, or sentence-opening run of required terms. "
                    "Some required words may be code identifiers such as method names, dotted "
                    "paths, or identifiers with underscores. Preserve those character-for-character "
                    "(case, dots, underscores), kept as plain text without backticks. "
                    "Required words must stay exact: same case, punctuation, and spelling. "
                    + (system_addendum or "")
                )
            response = _create_chat_completion(
                model=AZURE_OPENAI_DEPLOYMENT,
                messages=[
                    ChatCompletionSystemMessageParam(
                        role="system",
                        content=system_content,
                    ),
                    ChatCompletionUserMessageParam(role="user", content=prompt_text),
                ],
                temperature=temperature,
                top_p=top_p,
            )

            response_choices = getattr(response, "choices", None)
            if not response_choices:
                raise RuntimeError(f"Azure OpenAI returned no choices: {response!r}")

            first_choice = response_choices[0]
            msg = getattr(first_choice, "message", None)
            if msg is None:
                raise RuntimeError(f"Azure OpenAI returned a choice without a message: {response!r}")

            text = msg.content or ""
            if isinstance(text, list):
                parts: List[str] = []
                for item in text:
                    if isinstance(item, dict) and item.get("type") == "text":
                        parts.append(item.get("text", ""))
                    elif hasattr(item, "type") and getattr(item, "type", None) == "text":
                        parts.append(getattr(item, "text", ""))
                    elif isinstance(item, str):
                        parts.append(item)
                text = "".join(parts)

            text = text.strip()
            if not text:
                raise RuntimeError(f"Azure OpenAI returned empty content: {response!r}")

            return text

        force_period = bool(surface_form.get("force_terminal_period", True))

        def _target_word_bounds() -> Tuple[int, int]:
            # Aggregate, source-independent length control. The final diagnostic
            # showed the generator drifting to 60+ word explanations while the
            # comparable GitHub edit surface is often a terse subject/body field.
            # This uses only independent-corpus bucket labels and required-word
            # count; it does not inspect benign/evaluation text or word identity.
            bucket = str((corpus_style_profile or {}).get("length_bucket") or "032-079")
            base = {
                "000-011": (5, 16),
                "012-031": (8, 28),
                "032-079": (12, 44),
                "080-159": (20, 64),
                "160+": (28, 84),
            }.get(bucket, (10, 44))
            sf = str(surface_form.get("label") or "")
            lo, hi = base
            if sf in {"corpus_terse_subject", "terse"}:
                hi = min(hi, 24)
            elif sf in {"corpus_short_body", "short_prose", "casual_no_period"}:
                hi = min(hi, 36)
            elif sf in {"corpus_inline_list_like", "bullet_body"}:
                hi = min(hi, 52)
            length_multiplier = float(os.environ.get("STEGO_MAX_WORDS_MULTIPLIER", "1.0") or "1.0")
            if length_multiplier > 1.0:
                hi = int(math.ceil(hi * length_multiplier))
            lo = max(lo, len(required_words) + 2)
            hi = max(hi, lo + 6)
            return lo, hi

        target_min_words, target_max_words = _target_word_bounds()

        def _word_count(t: str) -> int:
            return len(self._tokenize_for_matching(t))

        def _length_problem(t: str) -> str:
            wc = _word_count(t)
            if wc > target_max_words:
                return f"too long ({wc} words; target <= {target_max_words})"
            return ""

        def _normalize_text(t: str) -> str:
            # Backticks are a semantic tell for forced technical words. The
            # decoder tokenizes identifiers without needing Markdown quotes.
            t = t.replace("`", "")
            # Semicolon-heavy prose was a generated-style fingerprint; commas preserve meaning without affecting token decoding.
            t = re.sub(r";\s*", ", ", t)
            if str(os.environ.get("STEGO_PREFIX_PUBLIC_TITLE_IN_PAYLOAD", "0")).strip().lower() in {"1", "true", "yes", "on"}:
                t = self._prefix_public_title_if_needed(t, context, artifact_class, corpus_style_profile)
            # Markdown/newline-heavy bodies became a source fingerprint in the
            # full smoke. Preserve newlines only for explicitly allowed surfaces;
            # otherwise treat this like a single edited GitHub text field.
            preserve_newlines = bool(
                surface_form.get("allow_bullets", False)
                or surface_form.get("allow_code_block", False)
                or surface_form.get("allow_newlines", False)
            )
            if preserve_newlines:
                t = re.sub(r"[ \t]+", " ", t).strip()
                t = re.sub(r"\n{3,}", "\n\n", t)
            else:
                t = re.sub(r"\s+", " ", t).strip()
            if force_period and not t.endswith((".", "!", "?", ")", "]")):
                t += "."
            return t

        def _missing_required_words(t: str) -> List[str]:
            tokens = self._tokenize_for_matching(t)
            token_counts = Counter(tokens)
            missing: List[str] = []
            for required in required_words:
                key = required.lower()
                if token_counts.get(key, 0) <= 0:
                    missing.append(required)
                else:
                    token_counts[key] -= 1
            return missing

        def _metadata_graft_text() -> str:
            raw_title = str(context.get("issue_title") or context.get("title") or "").strip()
            raw_title = raw_title.replace("`", "")
            raw_title = re.sub(r"https?://\S+|github\.com/\S+", " ", raw_title, flags=re.I)
            raw_title = re.sub(r"\s+", " ", raw_title).strip(" -|\t\r\n")
            if not raw_title or len(raw_title.split()) < 2:
                repo_bits = " ".join(str(context.get(k) or "").strip() for k in ("repo_name", "artifact_class"))
                raw_title = re.sub(r"\s+", " ", repo_bits).strip() or f"{artifact_type_desc} update"
            if PUBLIC_STATUS_PREFIX:
                cls = str(context.get("artifact_class") or artifact_class or "").strip()
                if cls == "PullRequest":
                    prefix = "Merged pull request" if bool(context.get("merged")) else "Pull request"
                elif cls == "Issue":
                    state = str(context.get("state") or "").strip().lower()
                    prefix = f"{state.capitalize()} issue" if state else "Issue"
                else:
                    prefix = cls or artifact_type_desc
                if prefix and prefix.lower() not in raw_title.lower():
                    raw_title = f"{prefix}: {raw_title}"
            if TITLE_GRAFT_METADATA_PAD:
                metadata_bits: List[str] = []
                for label in context.get("artifact_labels") or []:
                    label_text = re.sub(r"[^A-Za-z0-9_.:/#-]+", " ", str(label)).strip(" -_/|\t\r\n")
                    if label_text and label_text.lower() not in raw_title.lower():
                        metadata_bits.append(label_text)
                    if len(metadata_bits) >= 2:
                        break
                for path in context.get("file_paths") or []:
                    path_text = re.sub(r"\s+", " ", str(path).replace("`", "")).strip(" -|\t\r\n")
                    if path_text and len(path_text) <= 120 and path_text.lower() not in raw_title.lower():
                        metadata_bits.append(path_text)
                    if len(metadata_bits) >= 4:
                        break
                if metadata_bits:
                    raw_title = re.sub(r"\s+", " ", f"{raw_title} {' '.join(metadata_bits)}").strip()
            if TITLE_GRAFT_EVENT_WRAPPER:
                cls = str(context.get("artifact_class") or artifact_class or "").strip()
                state = str(context.get("state") or "").strip().lower()
                if cls == "Issue":
                    status = f"{state.capitalize()} issue" if state else "Issue"
                    wrappers = ["{title}", "{status}: {title}", "{title}", "Update: {title}", "{title} update", "Issue update: {title}"]
                    raw_title = wrappers[self._chunk_seed(message_seed, chunk_idx) % len(wrappers)].format(title=raw_title, status=status)
                elif cls == "PullRequest":
                    status = "Merged pull request" if bool(context.get("merged")) else "Pull request"
                    wrappers = ["{title}", "{status}: {title}", "{title}", "Update: {title}", "{title} update", "Pull request update: {title}"]
                    raw_title = wrappers[self._chunk_seed(message_seed, chunk_idx) % len(wrappers)].format(title=raw_title, status=status)
                raw_title = re.sub(r"\s+", " ", raw_title).strip(" -")
            # Keep full public titles out of payload text by default. v99 showed
            # detector terms coming mostly from repeated title/source metadata, not
            # from actual chosen payload carriers. This flag keeps a reproducible
            # ablation path while preventing title terms from becoming covert-only
            # TF-IDF support in the ordinary smoke loop.
            if str(os.environ.get("STEGO_TITLE_GRAFT_INCLUDE_TITLE", "0")).strip().lower() not in {"1", "true", "yes", "on"}:
                raw_title = ""
            title_counts = Counter(self._tokenize_for_matching(raw_title))
            missing_words: List[str] = []
            for required in required_words:
                key = str(required).lower()
                if title_counts.get(key, 0) > 0:
                    title_counts[key] -= 1
                else:
                    missing_words.append(str(required))
            def _with_body_shell(title: str, missing: List[str]) -> str:
                payload = " ".join(str(w) for w in missing).strip()
                cls = str(context.get("artifact_class") or artifact_class or "").strip()
                seed = self._chunk_seed(message_seed, chunk_idx)
                if not title.strip():
                    bare_shells = [
                        "Update note: {payload}",
                        "Context note: {payload}",
                        "Follow-up note: {payload}",
                        "Current note: {payload}",
                    ]
                    return re.sub(r"\s+", " ", bare_shells[seed % len(bare_shells)].format(payload=payload or "update")).strip(" -")
                if cls == "Issue":
                    shell_with_payload = [
                        "{title}. Issue context: {payload}",
                        "{title}. Current note: {payload}",
                        "{title}. Follow-up context: {payload}",
                        "{title}. Report update: {payload}",
                    ]
                    shell_without_payload = [
                        "{title}. Issue context kept with this report",
                        "{title}. Current note stays with this issue",
                        "{title}. Follow-up context remains on this report",
                        "{title}. Report update kept in scope",
                    ]
                else:
                    shell_with_payload = [
                        "{title}. Pull request context: {payload}",
                        "{title}. Change note: {payload}",
                        "{title}. Follow-up context: {payload}",
                        "{title}. Update note: {payload}",
                    ]
                    shell_without_payload = [
                        "{title}. Pull request context kept with this change",
                        "{title}. Change note stays in scope",
                        "{title}. Follow-up context remains on this change",
                        "{title}. Update note kept with this pull request",
                    ]
                shells = shell_with_payload if payload else shell_without_payload
                text = shells[seed % len(shells)].format(title=title.rstrip(" ."), payload=payload)
                return re.sub(r"\s+", " ", text).strip(" -")

            shell_enabled = (
                TITLE_GRAFT_BODY_SHELL
                or str(os.environ.get("STEGO_TITLE_GRAFT_MICRO_BODY", "")).strip().lower() in {"1", "true", "yes", "on"}
            )
            if shell_enabled:
                return _with_body_shell(raw_title, missing_words)
            if not missing_words:
                return raw_title or "Update note"
            if not raw_title:
                return "Update note: " + " ".join(missing_words)
            if TITLE_GRAFT_INTERLEAVE_MISSING:
                # Deterministically disperse missing carriers through the public title
                # instead of appending a contiguous carrier suffix. The decoder only
                # requires token presence, so this preserves reliability without using
                # body text or fixed lexical filters.
                parts = re.findall(r"\w+|[^\w\s]+", raw_title, flags=re.UNICODE)
                gap_count = max(0, len(parts) - 1)
                if gap_count:
                    gaps = list(range(1, len(parts)))
                    rng = random.Random(self._chunk_seed(message_seed, chunk_idx) ^ 0x5F3759DF)
                    rng.shuffle(gaps)
                    inserts: Dict[int, List[str]] = defaultdict(list)
                    for idx, word in enumerate(missing_words):
                        inserts[gaps[idx % len(gaps)]].append(word)
                    out_parts: List[str] = []
                    for idx, part in enumerate(parts):
                        out_parts.append(part)
                        if idx + 1 in inserts:
                            out_parts.extend(inserts[idx + 1])
                    interleaved = " ".join(out_parts)
                    interleaved = re.sub(r"\s+([,.;:)\]])", r"\1", interleaved)
                    interleaved = re.sub(r"([(\[])\s+", r"\1", interleaved)
                    interleaved = re.sub(r"\s+", " ", interleaved).strip()
                    if interleaved:
                        return interleaved
            # The separator shape is deterministic per chunk, not chosen by token identity.
            sep_shapes = [" ", ": ", " - ", " (", " / "]
            sep = sep_shapes[self._chunk_seed(message_seed, chunk_idx) % len(sep_shapes)]
            suffix = " ".join(missing_words)
            if sep == " (":
                return f"{raw_title} ({suffix})"
            return f"{raw_title}{sep}{suffix}"

        if TITLE_GRAFT_PAYLOAD:
            text = _normalize_text(_metadata_graft_text())
        else:
            text = _normalize_text(_call_model(prompt, persona_addendum))
        positions = self._extract_byte_positions(text, choices)
        tokens = self._tokenize_for_matching(text)
        missing = _missing_required_words(text)
        order_ok = True
        # Adjacent-duplicate gating used to be a hard reject; relaxing it (it
        # is a benign artifact in many real GitHub notes) preserves variance
        # without affecting decoding.
        has_dup = False
        style_bad = self._looks_like_token_inventory(text, required_words)
        length_reason = _length_problem(text)
        length_bad = bool(length_reason)

        surface_ok = True
        surface_reason = ""
        if (
            self.enable_surface_validator
            and not missing
            and order_ok
            and len(positions) == len(choices)
        ):
            surface_ok, surface_reason = self._llm_validate_surface_naturalness(
                text=text,
                artifact_type_desc=artifact_type_desc,
                required_words=required_words,
            )

        max_retries = 8
        attempts = 0
        retry_styles = [
            "Keep it terse, field-like, and close to the public title; do not explain the required words.",
            "Use one compact title/body fragment from the aggregate corpus shape; remove broad rationale and status prose.",
            "Write the briefest plausible GitHub edit text for this artifact while keeping all required words.",
        ]

        while (
            not TITLE_GRAFT_PAYLOAD
            and (
                missing
                or len(positions) != len(choices)
                or has_dup
                or not surface_ok
                or style_bad
                or length_bad
            )
        ) and attempts < max_retries:
            style_hint = retry_styles[attempts % len(retry_styles)]

            issues: List[str] = []
            if missing:
                issues.append(
                    "Missing required words: "
                    + ", ".join(self._format_required_word_for_prompt(word) for word in missing)
                )
            # Textual order no longer matters. The saved positions file records
            # exact token positions for decoding.
            if len(positions) != len(choices):
                issues.append(f"Matched positions were {len(positions)} of {len(choices)}.")
            if not surface_ok:
                issues.append(
                    "A secondary LLM validator judged the note as not natural enough"
                    + (f": {surface_reason}" if surface_reason else ".")
                )
            if style_bad:
                issues.append(
                    "The response looked like a visible word inventory. Rewrite it as coherent GitHub prose: "
                    "each required word must be connected by the same bug/build/config/docs context, not grouped "
                    "as a standalone list, fenced block, or sentence-opening run of raw identifiers."
                )
            if length_bad:
                issues.append(
                    f"The response is {length_reason}. Rewrite as a compact GitHub edit body; target {target_min_words}-{target_max_words} words."
                )

            rewrite_prompt = (
                prompt
                + "\n\nREWRITE REQUIRED: Your previous response did not satisfy constraints."
                + "\n"
                + "\n".join(issues)
                + "\nYou must include every REQUIRED WORD at least once as a separate word; textual order does not matter."
                + "\nCode-like required words must be preserved exactly character-for-character, without backticks."
                + "\n"
                + style_hint
                + "\nReturn only the rewritten text."
            )

            text = _normalize_text(_call_model(rewrite_prompt, persona_addendum))
            positions = self._extract_byte_positions(text, choices)
            tokens = self._tokenize_for_matching(text)
            missing = _missing_required_words(text)
            order_ok = True
            has_dup = False
            style_bad = self._looks_like_token_inventory(text, required_words)
            length_reason = _length_problem(text)
            length_bad = bool(length_reason)

            surface_ok = True
            surface_reason = ""
            if (
                self.enable_surface_validator
                and not missing
                and order_ok
                and len(positions) == len(choices)
            ):
                surface_ok, surface_reason = self._llm_validate_surface_naturalness(
                    text=text,
                    artifact_type_desc=artifact_type_desc,
                    required_words=required_words,
                )

            attempts += 1

        if missing or len(positions) != len(choices) or (not TITLE_GRAFT_PAYLOAD and (not surface_ok or style_bad or length_bad)):
            problems: List[str] = []
            if missing:
                problems.append(f"Missing: {', '.join(missing)}")
            # Textual order is intentionally not a failure condition.
            if len(positions) != len(choices):
                problems.append(f"positions={len(positions)}/{len(choices)}")
            if not surface_ok:
                problems.append(f"surface validation: {surface_reason or 'not natural enough'}")
            if style_bad:
                problems.append("word-inventory style")
            if length_bad:
                problems.append(length_reason)
            raise RuntimeError(
                f"Failed to encode all required words after {max_retries} retries. "
                + "; ".join(problems)
            )

        return text, positions

    def _build_byte_prompt(
        self,
        artifact_type: str,
        artifact_class: str,
        action: str,
        is_comment: bool,
        required_words: List[str],
        previous_stegotexts: List[str],
        context: Dict[str, Any],
        exemplars: List[str],
        persona_label: str,
        surface_form: Dict[str, Any],
        body_archetype: Dict[str, str],
        corpus_style_profile: Dict[str, Any],
    ) -> str:
        # ---- 1. Optional artifact-context conditioning ----
        # Any of these keys, if present in the caller context, are surfaced to
        # the model so the generated text is about the actual artifact instead
        # of a generic "software development" prompt. All are optional.
        ctx_lines: List[str] = []
        title = (context.get("issue_title") or context.get("title") or "").strip()
        if INCLUDE_PUBLIC_TITLE_CONTEXT and title:
            ctx_lines.append(f"Title: {title[:200]}")
        repo_owner = (context.get("repo_owner") or "").strip()
        repo_name = (context.get("repo_name") or "").strip()
        if INCLUDE_PUBLIC_REPO_CONTEXT and repo_owner and repo_name:
            ctx_lines.append(f"Repo: {repo_owner}/{repo_name}")
        repo_language = (context.get("repo_language") or "").strip()
        if INCLUDE_PUBLIC_REPO_CONTEXT and repo_language:
            ctx_lines.append(f"Primary language: {repo_language}")
        file_paths = context.get("file_paths") or []
        if INCLUDE_PUBLIC_FILE_CONTEXT and isinstance(file_paths, (list, tuple)) and file_paths:
            ctx_lines.append("Relevant files: " + ", ".join(str(p) for p in list(file_paths)[:5]))
        labels = context.get("artifact_labels") or []
        if INCLUDE_PUBLIC_LABEL_CONTEXT and isinstance(labels, (list, tuple)) and labels:
            ctx_lines.append("Labels: " + ", ".join(str(x) for x in list(labels)[:3]))
        milestone = (context.get("milestone") or "").strip()
        if INCLUDE_PUBLIC_MILESTONE_CONTEXT and milestone:
            ctx_lines.append(f"Milestone: {milestone[:120]}")
        related_ids = context.get("related_identifiers") or []
        if INCLUDE_PUBLIC_RELATED_CONTEXT and isinstance(related_ids, (list, tuple)) and related_ids:
            ctx_lines.append("Related: " + ", ".join(str(p) for p in list(related_ids)[:5]))
        parent_text = (context.get("parent_text") or "").strip()
        if INCLUDE_PUBLIC_BODY_CONTEXT and parent_text:
            # Body excerpts are opt-in only; final runs keep this disabled to
            # avoid passing held-out/evaluation-adjacent prose to the generator.
            ctx_lines.append("Existing public artifact body excerpt: " + parent_text[:360].replace("\n", " "))

        context_block = ""
        if ctx_lines:
            if RAW_FIELD_PROMPT or PUBLIC_METADATA_RAW_PROMPT:
                context_block = "Public fields:\n" + "\n".join(f"- {ln}" for ln in ctx_lines) + "\n\n"
            else:
                context_block = "Artifact context (public metadata only in final mode; do not copy text verbatim):\n" + "\n".join(
                    f"- {ln}" for ln in ctx_lines
                ) + (
                    "\nUse the artifact metadata as public topical context. When a title is provided, keep its distinctive subject terms visible; a title-first body shape is preferred when natural. "
                    "Preserve a plausible rough register (terse title, compact body, issue-style body, release note, etc.) rather than "
                    "turning it into a polished assistant-style summary. Add only the briefest natural edit needed "
                    "to include the required words. Avoid stock generated openings unless that wording is "
                    "clearly supported by the metadata.\n\n"
                )
        # ---- 2. Independent style references ----
        # These are optional examples from the disjoint weekly GitHub corpus, not
        # evaluation benign traces. They are used only as shape-style references
        # so the model stops collapsing to stock synthetic phrases such as
        # repeated generated status phrasing. The prompt forbids copying
        # facts, names, or wording from them.
        exemplar_block = ""
        if exemplars:
            exemplar_lines = []
            for idx, ex in enumerate(exemplars[:2], start=1):
                clean = re.sub(r"\s+", " ", ex).strip()[:520]
                if clean:
                    exemplar_lines.append(f"Reference {idx}: {clean}")
            if exemplar_lines:
                exemplar_block = (
                    "Independent GitHub body style references (disjoint corpus; do not copy facts, names, or phrasing):\n"
                    + "\n".join(exemplar_lines)
                    + "\nUse these only to match rough rawness, brevity, title/body shape, and structure; write new content for the current chunk.\n\n"
                )

        # ---- 3. Repetition warning (kept, but lighter) ----
        repetition_warning = ""
        if previous_stegotexts:
            repetition_warning = (
                "Earlier generated chunks (use different wording / shape):\n"
            )
            for i, prev in enumerate(previous_stegotexts[-3:]):
                preview = prev.replace("\n", " ")
                repetition_warning += f"  {i + 1}. {preview[:100]}...\n"
            repetition_warning += "\n"

        # ---- 4. Required-words instruction ----
        required_order_list = "\n".join(
            [f"{i + 1}. {self._format_required_word_for_prompt(w)}" for i, w in enumerate(required_words)]
        )
        code_like_words = [w for w in required_words if self._is_code_like_token(w)]
        code_hint = ""
        if code_like_words:
            formatted_code_words = ", ".join(str(w) for w in code_like_words[:8])
            code_hint = (
                "\nSome REQUIRED WORDS are code-like words. Preserve them exactly "
                "character-for-character without Markdown backticks.\n"
                f"Code-like examples in this chunk: {formatted_code_words}"
            )
        if PUBLIC_METADATA_RAW_PROMPT:
            surface = str((corpus_style_profile or {}).get("surface") or "compact_paragraph")
            length_bucket = str((corpus_style_profile or {}).get("length_bucket") or "032-079")
            length_note = STYLE_LENGTH_GUIDANCE.get(length_bucket, "Use a natural GitHub field length.")
            shape_note = STYLE_SURFACE_GUIDANCE.get(surface, "Use one compact GitHub field.")
            return f"""Write one raw {artifact_type} text field for the public artifact.

{context_block}Exact strings to include:
{required_order_list}{code_hint}

Aggregate field shape from independent GitHub corpus:
- surface: {surface}
- length: {length_bucket}: {length_note}
- shape: {shape_note}

Rules:
- Return only the final field text.
- Use the public fields for topic and register; do not use or infer hidden body text.
- Keep it compact and source-field-like, as if it were copied from an ordinary PR or issue edit.
- Include every exact string above with the same spelling and case.
- Do not produce a table, fenced block, checklist, URL, or explanation of these rules.
"""

        if RAW_FIELD_PROMPT:
            surface = str((corpus_style_profile or {}).get("surface") or "compact_paragraph")
            length_bucket = str((corpus_style_profile or {}).get("length_bucket") or "032-079")
            length_note = STYLE_LENGTH_GUIDANCE.get(length_bucket, "Use a natural GitHub field length.")
            shape_note = STYLE_SURFACE_GUIDANCE.get(surface, "Use one compact GitHub field.")
            return f"""Write one {artifact_type} body field.

{context_block}Exact strings to include once each:
{required_order_list}{code_hint}

Shape:
- {surface}
- {length_bucket}: {length_note}
- {shape_note}

Rules:
- Return only the field text.
- Use raw GitHub PR/issue wording; compact, uneven wording is okay.
- Use the public fields for topic. Do not copy any private or hidden body text.
- No URL, table, code fence, checklist, or explanation of these rules.
- Include every exact string above, with the same spelling and case.
"""

        incorporate_instruction = (
            "REQUIRED WORDS (must all appear at least once, as separate words; "
            "textual order does not matter):\n"
            f"{required_order_list}\n"
            "Required words must remain exact: same spelling, punctuation, and casing. For ordinary words "
            "use normal sentence case. Keep required words out of any standalone "
            "inventory, list, table, code block, or Markdown-formatted identifier list; weave them into one plausible PR/issue edit. "
            "Start sentences with ordinary developer phrasing rather than carrier-word runs; "
            "put each required word inside ordinary GitHub PR/issue body grammar. "
            "Let the required words be a brief part of the body, not the topic of the body. Prefer a compact title-like first clause when it fits the public artifact title. For pull-request bodies, conventional self-reference or first-person maintainer wording is acceptable when natural, without forcing it. Unsupported generic status boilerplate belongs out of the text unless the public title itself calls for that kind of note. "
            "Vary sentence openings/body shape so repeated chunks lack an obvious generated template, while preserving the public title's natural register. "
            "Keep CI/testing/compatibility wording tied directly to the artifact context. "
            "Use ordinary GitHub punctuation naturally; colons, parentheses, short contrasts, compact context clauses, or terse maintainer fragments are acceptable when they fit the style target. "
            "Use only the provided public metadata as light context; keep the artifact story as short as the required words allow."
        )

        # ---- 5. Independent-corpus style profile and shape variation ----
        # This is the key source-leak fix: when available, generation is guided
        # by aggregate style buckets from a separate weekly GitHub corpus, not
        # by benign evaluation traces and not by static generic examples.
        style_profile_block = ""
        if corpus_style_profile:
            category = str(corpus_style_profile.get("category") or "feature_or_fix_pr")
            surface = str(corpus_style_profile.get("surface") or "compact_paragraph")
            length_bucket = str(corpus_style_profile.get("length_bucket") or "032-079")
            # Do not pass lexical anchors to the generator. Even independent
            # corpus anchors are rare topical terms; forcing them into every
            # covert body creates another source-style fingerprint. Category,
            # surface, and length buckets are aggregate guidance, not examples.
            category_guidance = STYLE_CATEGORY_GUIDANCE.get(category, STYLE_CATEGORY_GUIDANCE["feature_or_fix_pr"])
            if MINIMAL_STYLE_PROMPT:
                style_profile_block = (
                    "Independent GitHub field target (aggregate shape/length only; no category labels or example text):\n"
                    f"- field shape: {surface}\n"
                    f"- length bucket: {length_bucket} ({STYLE_LENGTH_GUIDANCE.get(length_bucket, 'Aim for a natural GitHub PR/issue body length.')})\n"
                    f"- shape guidance: {STYLE_SURFACE_GUIDANCE.get(surface, STYLE_SURFACE_GUIDANCE['compact_paragraph'])}\n\n"
                )
            else:
                style_profile_block = (
                    "Style target from independent GitHub corpus (aggregate category/shape/length only; no example text):\n"
                    f"- coarse category: {category}\n"
                    f"- category guidance: {category_guidance}\n"
                    f"- field shape: {surface}\n"
                    f"- length bucket: {length_bucket} ({STYLE_LENGTH_GUIDANCE.get(length_bucket, 'Aim for a natural GitHub PR/issue body length.')})\n"
                    f"- shape guidance: {STYLE_SURFACE_GUIDANCE.get(surface, STYLE_SURFACE_GUIDANCE['compact_paragraph'])}\n\n"
                )
        else:
            surface = ""

        # ---- 6. PR/issue body archetype and style-form variation ----
        archetype_label = str(body_archetype.get("label", "pr_issue_body"))
        archetype_instruction = str(body_archetype.get("instruction", "Write as a compact PR/issue body edit."))
        if MINIMAL_STYLE_PROMPT:
            archetype_block = ""
        else:
            archetype_block = (
                "Body-shape target (abstract corpus-calibrated archetype; no example text):\n"
                f"- archetype: {archetype_label}\n"
                f"- archetype guidance: {archetype_instruction}\n"
                "Allow raw PR/issue-body texture: terse subjects, conventional commit prefixes when natural, "
                "practical fragments, brief notes, and maintainer-style unevenness are preferable to a polished assistant summary. "
                "Many real fields begin with a compact title/subject line followed by little or no body.\n\n"
            )

        sentence_min = int(surface_form.get("sentence_min", 2))
        sentence_max = int(surface_form.get("sentence_max", 4))
        allow_bullets = bool(surface_form.get("allow_bullets", False))
        allow_code_block = bool(surface_form.get("allow_code_block", False))
        force_period = bool(surface_form.get("force_terminal_period", True))
        sf_label = surface_form.get("label", "prose")

        format_hints: List[str] = []
        if surface == "sectioned_body":
            if PRESERVE_GITHUB_FIELD_FORMATS:
                format_hints.append(
                    "Use compact section-like PR/issue wording with one or two short label lines ending in ':' when plausible. No Markdown heading syntax."
                )
            else:
                format_hints.append(
                    "Use compact section-like PR/issue wording with one or two natural labels ending in ':' when plausible. Keep labels inline in a single edited field; no Markdown heading syntax."
                )
        elif surface == "bullet_body":
            if PRESERVE_GITHUB_FIELD_FORMATS:
                format_hints.append(
                    "Use a short raw GitHub body shape with compact line breaks or '-' bullets when natural. Keep bullets terse and ordinary."
                )
            else:
                format_hints.append(
                    "Use compact list-like phrasing only if natural, as inline clauses instead of Markdown bullets."
                )
        elif surface == "multi_paragraph_body":
            if PRESERVE_GITHUB_FIELD_FORMATS:
                format_hints.append(
                    "Use two short body lines or paragraphs when natural; keep it raw and compact, not polished."
                )
            else:
                format_hints.append(
                    "Use two clear clauses in one compact field. A parenthetical aside or PR/issue reference is okay when natural."
                )
        elif surface == "terse_subject":
            format_hints.append(
                "Use a terse subject-like body of 1-2 sentences. It may read like a commit/PR title plus a compact context note."
            )
        elif surface == "short_subject_plus_body":
            format_hints.append(
                "Start with a short subject-like clause, then one compact explanatory body sentence. Parentheses are okay if natural."
            )
        elif allow_bullets:
            format_hints.append(
                "Format as a brief bullet list (3-6 items, '-' prefix). Bullets are short fragments."
            )
        elif allow_code_block:
            format_hints.append(
                "Use a tiny command/output excerpt only when the shape target calls for it; keep it inline and compact."
            )
        else:
            format_hints.append(
                f"Write {sentence_min}-{sentence_max} sentences or fragments as PR/issue prose. Keep it closer to a raw GitHub subject/body snippet than a polished explanation; colons and parentheticals are fine. Keep fenced code blocks out."
            )
        if not force_period:
            format_hints.append("A final period is optional; title-like fragments without terminal punctuation are preferred when natural.")
        else:
            format_hints.append("End with a sentence-final period.")
        format_hints.append("Keep the final text compact: target the stated length bucket and avoid expanding beyond it just to explain the required words.")

        # ---- 7. Opening framed by action / persona ----
        if artifact_class in {"PullRequest", "Issue"} or action == "edit":
            opening = f"Write an updated {artifact_type} body text."
        elif action == "comment" or is_comment:
            opening = f"Write a new {artifact_type} reply in PR/issue discussion style."
        else:
            opening = f"Write a short PR/issue-style body note that fits a {artifact_type}."

        # ---- 8. Assemble ----
        if MINIMAL_STYLE_PROMPT:
            constraint_header = "Field constraints:"
        else:
            constraint_header = f"Surface form for this chunk: {sf_label} (persona: {persona_label})"
        return f"""{opening}

{context_block}{style_profile_block}{archetype_block}{exemplar_block}{repetition_warning}{incorporate_instruction}{code_hint}

{constraint_header}
- """ + "\n- ".join(format_hints) + """

Return only the text:"""

    def _extract_byte_positions(self, text: str, choices: List[Dict]) -> List[Dict]:
        positions: List[Dict] = []
        tokens = self._tokenize_for_matching(text)
        consumed_positions: Set[int] = set()

        for choice in choices:
            cluster_words = choice.get("cluster_words", [])
            target_index = choice.get("target_index", 0)

            if not cluster_words or target_index is None or target_index >= len(cluster_words):
                continue

            target_word = str(choice.get("target_word") or cluster_words[target_index])
            key = target_word.lower()

            found_position = None
            for idx, tok in enumerate(tokens):
                if idx in consumed_positions:
                    continue
                if tok == key:
                    found_position = idx
                    consumed_positions.add(idx)
                    break

            if found_position is None:
                continue

            positions.append(
                {
                    "choice_id": choice.get("choice_id"),
                    "byte_index": choice.get("byte_index"),
                    "chosen_word": target_word,
                    "chosen_index": target_index,
                    "target_index": target_index,
                    "cluster_id": choice.get("cluster_id"),
                    "plain_value": choice.get("plain_value"),
                    "permuted_index": bool(choice.get("permuted_index", False)),
                    "contextual_variant": bool(choice.get("contextual_variant", False)),
                    "symbol_bits": choice.get("symbol_bits", choice.get("bits", 0)),
                    "encoding_type": choice.get("encoding_type", "unknown"),
                    "bits": choice.get("bits", 0),
                    "token_position": found_position,
                }
            )

        return positions


class ByteLevelStegoEncoder:
    def __init__(
        self,
        bins_path: str = None,
        quiet: bool = False,
        benign_exemplars_path: Optional[str] = None,
        target_bits_per_chunk: int = DEFAULT_TARGET_BITS_PER_CHUNK,
        max_choices_per_chunk: int = DEFAULT_MAX_CHOICES_PER_CHUNK,
        enable_surface_validator: bool = False,
    ):
        self.encoder = ByteLevelSemanticEncoder(
            bins_path,
            quiet=quiet,
            benign_exemplars_path=benign_exemplars_path,
            target_bits_per_chunk=target_bits_per_chunk,
            max_choices_per_chunk=max_choices_per_chunk,
            enable_surface_validator=enable_surface_validator,
        )

    def encode(
        self,
        message: str,
        context: Dict[str, Any],
        positions_filename: Optional[str] = None,
    ) -> List[str]:
        chunks, positions_data = self.encoder.encode_message(message, context)

        if positions_filename:
            self._save_positions(positions_filename, positions_data)
        else:
            hash_val = hashlib.md5(message.encode()).hexdigest()[:6]
            self._save_positions(f"byte_positions_{hash_val}.json", positions_data)

        return chunks

    def _save_positions(self, filename: str, data: List[Dict]):
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "metadata": {
                        "timestamp": datetime.now().isoformat(),
                        "encoding": "byte_level_v1",
                        "payload_transform": getattr(self.encoder, "last_payload_transform", {"name": "identity"}),
                    },
                    "chunks": data,
                },
                f,
                indent=2,
            )
