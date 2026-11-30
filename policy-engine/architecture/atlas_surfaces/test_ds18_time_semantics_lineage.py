"""Behavioral falsifiers for the DS18 historical obligation lineage."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import subprocess
import tarfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

ATLAS_DIR = Path(__file__).resolve().parent
CHECKER_PATH = ATLAS_DIR / "check_frontend_disposition_register.py"
TYPED_TASK_D_REGISTER_COMMIT = "ce0d89d75a2639ae652b180e62169addb1cae3e3"

_SPEC = importlib.util.spec_from_file_location(
    "ds18_time_semantics_lineage_checker",
    CHECKER_PATH,
)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - import guard
    raise RuntimeError(f"Unable to import disposition checker from {CHECKER_PATH}")
checker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checker)


def _register() -> dict[str, object]:
    """Load the current-schema migration of the unchanged Task-D lineage."""
    return json.loads(
        checker._ds18_git_blob(
            TYPED_TASK_D_REGISTER_COMMIT,
            checker.DS18_TIME_SEMANTICS_GIT_REGISTER_REF,
        )
    )


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(  # noqa: S603 - controlled Git fixture commands
        ["git", *args],  # noqa: S607 - tests use the repository Git binary
        cwd=repo,
    )


@pytest.fixture(scope="module")
def task_d_workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Materialize the exact old TS tree; share immutable Git objects and the scanner tooling."""
    repo = checker.REPO_ROOT.parent
    target = tmp_path_factory.mktemp("ds18-checkpoint")
    _git(target, "init", "--quiet")
    common = Path(
        _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
    )
    (target / ".git/objects/info/alternates").write_text(
        str(common / "objects") + "\n", encoding="utf-8"
    )
    _, source = checker.DS18_TIME_SEMANTICS_SOURCE_RECONCILIATIONS[0]
    snapshot = _git(
        repo,
        "archive",
        source,
        "--",
        checker.DS18_TIME_SEMANTICS_SOURCE_GIT_ROOT,
        checker.DS18_TIME_SEMANTICS_GENERATED_MANIFEST_GIT_REF,
        checker.DS18_TIME_SEMANTICS_SCANNER_GIT_REF,
    )
    with tarfile.open(fileobj=io.BytesIO(snapshot)) as archive:
        archive.extractall(target, filter="data")
    _git(target, "read-tree", source)
    return target / "policy-engine"


def _fresh_coverage(scan: dict[str, object] | None = None) -> dict[str, object]:
    stored = _register()["ds18_time_semantics_coverage"]
    assert isinstance(stored, dict)  # governed fixture

    fresh = checker._build_ds18_time_semantics_coverage(
        checker._ds18_time_semantics_scan() if scan is None else scan,
        frontend_freeze_commit=stored["frontend_freeze_commit"],
    )
    assert isinstance(fresh, dict)  # typed builder result

    return fresh


def _fixture_role(
    roots: dict[tuple[str, str, int], dict[str, object]],
    selector: tuple[str, str, int],
    classification: str,
    *,
    test_refs: tuple[str, ...] = (),
    binding: str | None = None,
    owner: tuple[str, str, int] | None = None,
    reason: str | None = None,
) -> checker._DS18CurrentRootRole:
    """Bind only named fixture roots to the bytes returned by the actual scanner."""
    return checker._DS18CurrentRootRole(
        selector=selector,
        root_source_sha256=roots[selector]["root_source_sha256"],
        classification=classification,
        behavioral_test_refs=test_refs,
        temporal_binding=binding,
        inherited_owner=(owner, roots[owner]["root_source_sha256"]) if owner else None,
        reason=reason,
    )


def _root(
    coverage: dict[str, object],
    *,
    path: str,
    root_id: str,
) -> dict[str, object]:
    files = coverage["files"]
    assert isinstance(files, list)  # test fixture guard

    for file_row in files:
        assert isinstance(file_row, dict)  # governed fixture

        if file_row["path"] != path:
            continue
        roots = file_row["roots"]
        assert isinstance(roots, list)  # governed fixture

        for root in roots:
            assert isinstance(root, dict)  # governed fixture

            if root["root_id"] == root_id:
                return root
    raise AssertionError(f"missing governed root: {path}#{root_id}")


def _first_nondecision_root(coverage: dict[str, object]) -> dict[str, object]:
    files = coverage["files"]
    assert isinstance(files, list)  # governed fixture

    return next(
        root
        for file_row in files
        if isinstance(file_row, dict)
        for root in file_row["roots"]
        if isinstance(root, dict) and root.get("classification") == "non_decision_bearing"
    )


def _admit_as_unrelated_direct(
    root: dict[str, object],
    *,
    evidence: object,
) -> None:
    root["classification"] = "decision_bearing"
    root["behavioral_evidence"] = copy.deepcopy(evidence)
    root["temporal_binding"] = "strict_non_jsx_projection"
    root["temporal_obligation"] = "as_of_epoch_validity"
    root.pop("non_decision_reason", None)


def test_complete_lineage_pins_the_77_plus_17_plus_32_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_CHECKPOINT", None)
    data = _register()
    assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
    coverage = data["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture
    archived, _ = checker._ds18_task_d_coverage(checker._ds18_git_blob)
    assert coverage["historical_lineage"] == archived["historical_lineage"]

    assert (  # mapping is generated from pinned Git blobs
        checker._build_ds18_time_semantics_lineage(coverage) == coverage["historical_lineage"]
    )
    errors: list[str] = []

    summary = checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert errors == []
    assert summary == {
        "current_obligated_root_count": 126,
        "freeze_obligated_root_count": 77,
        "landing_deltas": {"DS15": 17, "DS17": 32},
        "source_reconciliations": {
            "Task-D-dashboard-freeze": {
                "entered": 0,
                "exited": 0,
                "rebound": 9,
            }
        },
    }


def test_same_total_swap_rejects_loss_of_a_frozen_obligation(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _register()
    coverage = data["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    frozen = _root(
        coverage,
        path=("apps/runtime-dashboard/src/features/artifacts/bureaucratic/export/export-html.ts"),
        root_id="exportBureaucraticHtml:html_template:38:10",
    )
    evidence = frozen["behavioral_evidence"]
    frozen["classification"] = "non_decision_bearing"
    frozen["behavioral_evidence"] = []
    frozen["non_decision_reason"] = "synthetic same-total swap"
    frozen.pop("temporal_binding", None)
    frozen.pop("temporal_obligation", None)
    _admit_as_unrelated_direct(_first_nondecision_root(coverage), evidence=evidence)

    current_only_errors: list[str] = []
    with monkeypatch.context() as fixture_scope:
        fixture_scope.setattr(checker, "REPO_ROOT", task_d_workspace)
        checker._validate_ds18_time_semantics_coverage_core(
            coverage,
            checker._ds18_time_semantics_scan(),
            current_only_errors,
            post_freeze_is_landing_red=True,
        )
    assert current_only_errors == []  # proves the scalar proxy gap

    lineage_errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, lineage_errors)

    assert any(
        error.startswith("ds18_time_semantics_frozen_obligation_missing:")
        for error in lineage_errors
    )


def test_unassigned_post_freeze_obligation_is_rejected() -> None:
    data = _register()
    coverage = data["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    evidence = _root(
        coverage,
        path=("apps/runtime-dashboard/src/features/artifacts/bureaucratic/export/export-html.ts"),
        root_id="exportBureaucraticHtml:html_template:38:10",
    )["behavioral_evidence"]
    _admit_as_unrelated_direct(_first_nondecision_root(coverage), evidence=evidence)
    coverage["decision_bearing_root_count"] = 49
    coverage["obligated_root_count"] = 127
    coverage["covered_root_count"] = 127

    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert any(
        error.startswith("ds18_time_semantics_unreconciled_current_obligation:") for error in errors
    )


def test_forged_historical_coordinate_is_rejected() -> None:
    coverage = _register()["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    lineage = coverage["historical_lineage"]
    assert isinstance(lineage, dict)  # governed fixture

    freeze = lineage["freeze"]
    assert isinstance(freeze, dict)  # governed fixture

    freeze["checkpoint_commit"] = "0" * 40

    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert any(
        error.startswith("ds18_time_semantics_lineage_coordinate_unresolvable:freeze:")
        for error in errors
    )


def test_landing_identity_is_bound_to_the_ratified_composition() -> None:
    coverage = _register()["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    lineage = coverage["historical_lineage"]
    assert isinstance(lineage, dict)  # governed fixture

    landings = lineage["landings"]
    assert isinstance(landings, list)  # governed fixture

    first = landings[0]
    assert isinstance(first, dict)  # governed fixture

    first["slice_id"] = "DS99"

    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert "ds18_time_semantics_lineage_composition_identity_drift" in errors


def test_dashboard_source_freeze_reconciles_exact_mapping_rebindings(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "REPO_ROOT", task_d_workspace)
    monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_CHECKPOINT", None)
    fresh = _fresh_coverage()

    lineage = checker._build_ds18_time_semantics_lineage(fresh)
    reconciliations = lineage["source_reconciliations"]
    assert isinstance(reconciliations, list)  # typed artifact

    assert len(reconciliations) == 1  # one frozen source landing

    reconciliation = reconciliations[0]
    assert reconciliation["landing_id"] == "Task-D-dashboard-freeze"
    assert reconciliation["source_checkpoint_commit"] == (
        "03c5783609271c27d6f3d212b76dda7eddef2074"
    )
    assert reconciliation["source_file_count_summary"] == 623
    assert reconciliation["root_count_summary"] == 759
    assert reconciliation["obligation_count_summary"] == 126
    assert reconciliation["entered_root_count"] == 0
    assert reconciliation["exited_root_count"] == 0
    assert reconciliation["rebound_root_count"] == 9
    assert reconciliation["obligation_manifest_sha256"] == (
        "sha256:296faa4e6569dae3b101a695245eeca2908d98fd923d89a70384170c4c04bc3f"
    )

    fresh["historical_lineage"] = lineage
    errors: list[str] = []
    summary = checker._validate_ds18_time_semantics_lineage(fresh, errors)

    assert errors == []
    assert summary == {
        "current_obligated_root_count": 126,
        "freeze_obligated_root_count": 77,
        "landing_deltas": {"DS15": 17, "DS17": 32},
        "source_reconciliations": {
            "Task-D-dashboard-freeze": {
                "entered": 0,
                "exited": 0,
                "rebound": 9,
            }
        },
    }


def test_source_reconciliation_cannot_substitute_a_different_source_root() -> None:
    coverage = _register()["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    lineage = coverage["historical_lineage"]
    assert isinstance(lineage, dict)  # governed fixture

    reconciliations = lineage["source_reconciliations"]
    assert isinstance(reconciliations, list)  # governed fixture

    reconciliation = reconciliations[0]
    assert isinstance(reconciliation, dict)  # governed fixture

    reconciliation["source_root"] = "apps/runtime-dashboard/src/features"

    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert (
        "ds18_time_semantics_source_summary_drift:Task-D-dashboard-freeze:source_root"
    ) in errors


def test_focused_validator_rejects_a_scalar_composition_rule() -> None:
    coverage = _register()["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    lineage = coverage["historical_lineage"]
    assert isinstance(lineage, dict)  # governed fixture

    lineage["composition_rule"] = "current obligations equal 126"

    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert "ds18_time_semantics_lineage_composition_rule_drift" in errors


def test_focused_validator_rejects_a_selector_identity_proxy() -> None:
    coverage = _register()["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    lineage = coverage["historical_lineage"]
    assert isinstance(lineage, dict)  # governed fixture

    lineage["selector_identity"] = "root count"

    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)

    assert "ds18_time_semantics_lineage_selector_identity_drift" in errors


def test_source_checkpoint_binds_current_scanner_and_manifest_bytes() -> None:
    coverage = _register()["ds18_time_semantics_coverage"]
    assert isinstance(coverage, dict)  # governed fixture

    lineage = coverage["historical_lineage"]
    assert isinstance(lineage, dict)  # governed fixture

    reconciliations = lineage["source_reconciliations"]
    assert isinstance(reconciliations, list)  # governed fixture

    reconciliation = reconciliations[0]
    assert isinstance(reconciliation, dict)  # governed fixture

    try:
        errors = checker._ds18_source_checkpoint_errors(
            reconciliation,
            coverage,
            current_artifact_loader=lambda _path: b"synthetic drift",
        )
    except TypeError:  # missing injection seam is the pre-fix behavior
        errors = []

    assert any(
        error.startswith("ds18_time_semantics_source_current_artifact_drift:") for error in errors
    )


@contextmanager
def _checkpoint_with_source(
    task_d_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_bytes: bytes,
    *,
    source_path: str = checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH,
) -> Iterator[Path]:
    """Bind an actual source-only commit while preserving archive fixture bytes."""
    monkeypatch.setattr(checker, "REPO_ROOT", task_d_workspace)
    adjustment = task_d_workspace / source_path
    original = adjustment.read_bytes()
    repo = task_d_workspace.parent
    _, archived_source = checker.DS18_TIME_SEMANTICS_SOURCE_RECONCILIATIONS[0]
    try:
        adjustment.write_bytes(source_bytes)
        _git(repo, "add", "--", str(adjustment.relative_to(repo)))
        tree = _git(repo, "write-tree").decode().strip()
        current = (
            _git(
                repo,
                "-c",
                "user.name=DS18 fixture",
                "-c",
                "user.email=ds18-fixture@example.invalid",
                "commit-tree",
                tree,
                "-p",
                archived_source,
                "-m",
                "Rebind DS18 source positions",
            )
            .decode()
            .strip()
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_CHECKPOINT", current)
        yield adjustment
    finally:
        adjustment.write_bytes(original)
        _git(repo, "read-tree", archived_source)


@pytest.fixture
def current_checkpoint(
    task_d_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Path, dict[str, object]]]:
    """Create one real source-only commit with the same obligation selectors."""
    panel = task_d_workspace / checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH
    # Move the real render roots without changing their subtrees or ownership.
    with _checkpoint_with_source(
        task_d_workspace, monkeypatch, b"\n" + panel.read_bytes()
    ) as source:
        with_current = _register()
        coverage = _fresh_coverage()
        coverage["historical_lineage"] = checker._build_ds18_time_semantics_lineage(coverage)
        with_current["ds18_time_semantics_coverage"] = coverage
        yield source, with_current


def test_current_checkpoint_preserves_task_d_and_matches_live_scanner(
    current_checkpoint: tuple[Path, dict[str, object]],
) -> None:
    _, data = current_checkpoint
    old = _register()["ds18_time_semantics_coverage"]["historical_lineage"]
    current = data["ds18_time_semantics_coverage"]["historical_lineage"]
    assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
    assert current["freeze"] == old["freeze"]
    assert current["landings"] == old["landings"]
    assert current["source_reconciliations"][0] == old["source_reconciliations"][0]
    receipt = current["source_reconciliations"][1]
    assert receipt["source_checkpoint_commit"] == checker.DS18_CURRENT_SOURCE_CHECKPOINT
    assert receipt["rebound_root_count"] == 17
    assert all(
        row["before"]["root_source_sha256"] == row["after"]["root_source_sha256"]
        for row in receipt["rebindings"]
    )
    errors: list[str] = []
    summary = checker._validate_ds18_time_semantics_coverage(data, errors)
    assert errors == []
    assert summary["current_obligated_root_count"] == 126
    assert summary["source_reconciliations"][checker.DS18_CURRENT_SOURCE_RECONCILIATION_ID] == {
        "entered": 0,
        "exited": 0,
        "rebound": 17,
    }


def test_current_checkpoint_rejects_a_valid_but_unrelated_direct_owner(
    current_checkpoint: tuple[Path, dict[str, object]],
) -> None:
    _, data = current_checkpoint
    coverage = data["ds18_time_semantics_coverage"]
    roots = checker._ds18_coverage_root_index(coverage)
    viewer = (
        "apps/runtime-dashboard/src/features/runs/routes/PublicDecisionViewerPage.tsx",
        "PublicDecisionViewerPage",
        0,
    )
    paper = (
        "apps/runtime-dashboard/src/features/runs/routes/RunReportPage.tsx",
        "RunPaperDocument",
        0,
    )
    assert roots[viewer]["classification"] == "inherits_admitted_dom"
    assert roots[paper]["classification"] == "decision_bearing"
    replacement = {"path": paper[0], "root_id": roots[paper]["root_id"]}
    assert replacement != roots[viewer]["inherited_from"]
    roots[viewer]["inherited_from"] = replacement
    assert roots[viewer]["behavioral_evidence"] != roots[paper]["behavioral_evidence"]
    roots[viewer]["behavioral_evidence"] = roots[paper]["behavioral_evidence"]

    errors: list[str] = []
    checker._validate_ds18_time_semantics_coverage(data, errors)
    label = f"ds18_time_semantics_current_role_drift:{viewer[0]}:{roots[viewer]['root_id']}"
    assert errors == [
        f"{label}:behavioral_evidence",
        f"{label}:inherited_from",
    ]


def test_current_checkpoint_refuses_unreviewed_changed_and_new_render_roots(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "apps/runtime-dashboard/src/features/runs/routes/PublicDecisionViewerPage.tsx"
    opening = (task_d_workspace / path).read_bytes()
    main = b'<main className="mx-auto max-w-7xl px-4 py-6">'
    assert opening.count(main) == 1
    source = opening.replace(main, main[:-1] + b' aria-label="Public decision">') + (
        b'\nexport function ViewerDiagnostic() { return <aside role="status">Pending</aside>; }\n'
    )
    viewer = (path, "PublicDecisionViewerPage", 0)
    diagnostic = (path, "ViewerDiagnostic", 0)
    owner = (
        "apps/runtime-dashboard/src/features/runs/components/PublicationPacketPanel.tsx",
        "PublicationPacketPanel",
        0,
    )
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source, source_path=path):
        with pytest.raises(ValueError, match="unreviewed current root") as receipt:
            checker._refresh_ds18_time_semantics_coverage(_register())
        assert f"{path}:PublicDecisionViewerPage:0" in str(receipt.value)
        assert f"{path}:ViewerDiagnostic:0" in str(receipt.value)

        scan = checker._ds18_time_semantics_scan()
        data = _register()
        errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(data, errors, scan=scan)
        assert any("ds18_time_semantics_current_roles_unresolved:" in error for error in errors)
        roots = checker._ds18_root_selector_index(scan)
        viewer_role = _fixture_role(
            roots,
            viewer,
            "inherits_admitted_dom",
            owner=owner,
            test_refs=tuple(checker.DS18_TIME_SEMANTICS_BEHAVIOR_TESTS[path]),
        )
        diagnostic_role = _fixture_role(
            roots, diagnostic, "non_decision_bearing", reason="Only a query status is rendered."
        )
        for roles, reason in (
            ((viewer_role,), "unreviewed current root"),
            ((viewer_role, diagnostic_role._replace(reason=" ")), "requires only a reason"),
            (
                (
                    viewer_role,
                    diagnostic_role._replace(root_source_sha256=viewer_role.root_source_sha256),
                ),
                "current reviewed root digest disagrees",
            ),
            (
                (viewer_role._replace(behavioral_test_refs=()), diagnostic_role),
                "needs exact Dashboard test refs",
            ),
            (
                (
                    viewer_role._replace(
                        inherited_owner=(diagnostic, diagnostic_role.root_source_sha256)
                    ),
                    diagnostic_role,
                ),
                "current inherited owner is not a direct decision root",
            ),
        ):
            monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_ROLES", roles)
            with pytest.raises(ValueError, match=reason):
                checker._ds18_expected_current_root_roles(scan)
        monkeypatch.setattr(
            checker, "DS18_CURRENT_SOURCE_ROOT_ROLES", (viewer_role, diagnostic_role)
        )
        fresh = checker._refresh_ds18_time_semantics_coverage(data)
        data["ds18_time_semantics_coverage"] = fresh
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
        errors.clear()
        checker._validate_ds18_time_semantics_coverage(data, errors, scan=scan)
        assert errors == []
        roles = checker._ds18_coverage_root_index(fresh)
        assert roles[viewer]["inherited_from"]["root_id"] == roots[owner]["root_id"]
        assert roles[diagnostic]["non_decision_reason"] == diagnostic_role.reason


def test_current_source_cannot_be_validated_by_the_task_d_receipt(
    current_checkpoint: tuple[Path, dict[str, object]],
) -> None:
    # The fixture's real modified TS still exists. The old artifact has no terminal receipt.
    assert current_checkpoint[0].is_file()
    errors: list[str] = []
    checker._validate_ds18_time_semantics_coverage(_register(), errors)
    assert "ds18_time_semantics_current_source_checkpoint_required" in errors
    assert "ds18_time_semantics_source_bytes_drift:Task-D-dashboard-freeze:exit=1" in errors


@pytest.mark.parametrize("remove_source", [False, True], ids=["mutated-file", "removed-file"])
def test_current_checkpoint_refuses_changed_live_source(
    current_checkpoint: tuple[Path, dict[str, object]], remove_source: bool
) -> None:
    source, data = current_checkpoint
    if remove_source:
        source.unlink()
    else:
        source.write_bytes(b"// Changed after the source checkpoint.\n" + source.read_bytes())
    errors: list[str] = []
    checker._validate_ds18_time_semantics_coverage(data, errors)
    assert "ds18_time_semantics_source_bytes_drift:E02-dashboard-current:exit=1" in errors
    assert any(
        error.startswith("ds18_time_semantics_landing_slice_reconciliation_required:")
        for error in errors
    )


@pytest.mark.parametrize("duplicate", [False, True], ids=["wrong-coordinate", "duplicate-stage"])
def test_current_checkpoint_rejects_wrong_or_duplicate_snapshot(
    current_checkpoint: tuple[Path, dict[str, object]], duplicate: bool
) -> None:
    _, data = current_checkpoint
    coverage = data["ds18_time_semantics_coverage"]
    steps = coverage["historical_lineage"]["source_reconciliations"]
    if duplicate:
        steps.append(copy.deepcopy(steps[-1]))
        assert checker._schema_errors(data, checker.SCHEMA_PATH)
    else:
        steps[-1]["source_checkpoint_commit"] = steps[0]["source_checkpoint_commit"]
    errors: list[str] = []
    checker._validate_ds18_time_semantics_lineage(coverage, errors)
    assert "ds18_time_semantics_source_composition_identity_drift" in errors


def test_current_source_checkpoint_requires_a_commit_object(
    current_checkpoint: tuple[Path, dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, data = current_checkpoint
    coverage = data["ds18_time_semantics_coverage"]
    steps = coverage["historical_lineage"]["source_reconciliations"]
    current = steps[-1]["source_checkpoint_commit"]
    tree = _git(checker.REPO_ROOT.parent, "rev-parse", f"{current}^{{tree}}").decode().strip()
    monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_CHECKPOINT", tree)
    steps[-1]["source_checkpoint_commit"] = tree

    errors: list[str] = []
    checker._validate_ds18_time_semantics_coverage(data, errors)
    assert errors == [
        "ds18_time_semantics_source_checkpoint_configuration_invalid:"
        "DS18 current source checkpoint must resolve to its exact Git commit"
    ]


def test_current_checkpoint_relocates_only_the_exact_bound_roots(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH
    panel = task_d_workspace / path
    # One destination is another move's origin. Both logical roots remain.
    source = panel.read_bytes().replace(b"DetailRow", b"MemberDetailRow")
    source = source.replace(b"function ActualRow(", b"function DetailRow(")
    source = source.replace(b"<ActualRow ", b"<DetailRow ")
    actual = (path, "ActualRow", 0)
    detail = (path, "DetailRow", 0)
    member = (path, "MemberDetailRow", 0)
    data = _register()
    historical = data["ds18_time_semantics_coverage"]
    archived_roots = checker._ds18_coverage_root_index(historical)
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source):
        scan = checker._ds18_time_semantics_scan()
        roots = checker._ds18_root_selector_index(scan)
        changed = (
            "MemberDetailRow",
            "DetailRow",
            "ClassSpendRow",
            "InstrumentDefinition",
            "CertificateRoute",
            "AvailableRiskSpend",
            "NonAvailableRiskSpend",
        )
        monkeypatch.setattr(
            checker,
            "DS18_CURRENT_SOURCE_ROOT_ROLES",
            tuple(
                _fixture_role(
                    roots,
                    (path, component, 0),
                    "inherits_admitted_dom",
                    owner=(path, "ConfidenceLedgerRiskSpend", 3),
                    test_refs=tuple(checker.DS18_TIME_SEMANTICS_BEHAVIOR_TESTS[path]),
                )
                for component in changed
            ),
        )
        coverage = _fresh_coverage(scan)
        live_roots = checker._ds18_coverage_root_index(coverage)
        with pytest.raises(ValueError, match="membership requires a new slice"):
            checker._build_ds18_time_semantics_lineage(coverage)

        relocation = checker._DS18RootRelocation
        moves = (
            relocation(
                actual,
                detail,
                archived_roots[actual]["root_source_sha256"],
                live_roots[detail]["root_source_sha256"],
            ),
            relocation(
                detail,
                member,
                archived_roots[detail]["root_source_sha256"],
                live_roots[member]["root_source_sha256"],
            ),
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RELOCATIONS", moves)
        coverage["historical_lineage"] = checker._build_ds18_time_semantics_lineage(coverage)
        data["ds18_time_semantics_coverage"] = coverage
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
        errors: list[str] = []
        summary = checker._validate_ds18_time_semantics_coverage(data, errors)
        assert errors == []
        assert summary["current_obligated_root_count"] == 126

        steps = coverage["historical_lineage"]["source_reconciliations"]
        assert steps[0] == historical["historical_lineage"]["source_reconciliations"][0]
        current = steps[-1]
        assert current["entered_root_count"] == current["exited_root_count"] == 0
        moved_rows = [row for row in current["rebindings"] if "after_selector" in row]
        assert [
            (row["component_identity"], row["after_selector"]["component_identity"])
            for row in moved_rows
        ] == [("ActualRow", "DetailRow"), ("DetailRow", "MemberDetailRow")]

        # A forged pair remains invalid even if an operator can recompute the receipt hash.
        moved_rows[0]["after_selector"], moved_rows[1]["after_selector"] = (
            moved_rows[1]["after_selector"],
            moved_rows[0]["after_selector"],
        )
        current["rebound_manifest_sha256"] = checker._ds18_rebinding_manifest_sha256(
            current["rebindings"]
        )
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert sum("source_rebinding_destination_drift" in error for error in errors) == 2

        with monkeypatch.context() as invalid_configuration:
            invalid_configuration.setattr(
                checker, "DS18_CURRENT_SOURCE_ROOT_RELOCATIONS", (moves[0], moves[0])
            )
            with pytest.raises(ValueError, match="selectors must be unique"):
                checker._build_ds18_time_semantics_lineage(coverage)
            invalid_configuration.setattr(
                checker,
                "DS18_CURRENT_SOURCE_ROOT_RELOCATIONS",
                (moves[0]._replace(after_sha256=moves[1].after_sha256), moves[1]),
            )
            with pytest.raises(ValueError, match="root relocation disagrees"):
                checker._build_ds18_time_semantics_lineage(coverage)


def test_current_checkpoint_admits_only_a_bound_new_obligation(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH
    opening = (task_d_workspace / path).read_bytes()
    body = b'<dd className="min-w-0">{children}</dd>'
    assert opening.count(body) == 1
    source = opening.replace(
        body, b'<dd className="min-w-0"><CurrentDetail payload={children} /></dd>'
    )
    source += (
        b"\nfunction CurrentDetail({payload}: {payload: ReactNode})"
        b" { return <span>{payload}</span>; }\n"
    )
    selector = (path, "CurrentDetail", 0)
    data = _register()
    historical = data["ds18_time_semantics_coverage"]["historical_lineage"]
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source):
        scan = checker._ds18_time_semantics_scan()
        roots = checker._ds18_root_selector_index(scan)
        monkeypatch.setattr(
            checker,
            "DS18_CURRENT_SOURCE_ROOT_ROLES",
            tuple(
                _fixture_role(
                    roots,
                    target,
                    "inherits_admitted_dom",
                    owner=(path, "ConfidenceLedgerRiskSpend", 3),
                    test_refs=tuple(checker.DS18_TIME_SEMANTICS_BEHAVIOR_TESTS[path]),
                )
                for target in ((path, "DetailRow", 0), selector)
            ),
        )
        coverage = _fresh_coverage(scan)
        live = checker._ds18_coverage_root_index(coverage)[selector]
        with pytest.raises(ValueError, match="entered obligation set"):
            checker._build_ds18_time_semantics_lineage(coverage)
        admission = checker._DS18RootAdmission(
            selector, live["root_source_sha256"], "inherits_admitted_dom"
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_ADMISSIONS", (admission,))
        coverage["historical_lineage"] = checker._build_ds18_time_semantics_lineage(coverage)
        data["ds18_time_semantics_coverage"] = coverage
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
        errors: list[str] = []
        summary = checker._validate_ds18_time_semantics_coverage(data, errors)
        assert errors == []
        assert summary["current_obligated_root_count"] == 127
        lineage = coverage["historical_lineage"]
        previous_rule = historical["composition_rule"]
        current_rule = lineage["composition_rule"]
        assert current_rule != previous_rule
        lineage["composition_rule"] = previous_rule
        assert checker._schema_errors(data, checker.SCHEMA_PATH)
        errors.clear()
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert "ds18_time_semantics_lineage_composition_rule_drift" in errors
        lineage["composition_rule"] = current_rule

        steps = lineage["source_reconciliations"]
        assert steps[0] == historical["source_reconciliations"][0]
        current = steps[-1]
        assert current["entered_root_count"] == 1
        assert current["entrants"] == [
            {
                "path": path,
                "component_identity": "CurrentDetail",
                "occurrence": 0,
                "root_id": live["root_id"],
                "root_source_sha256": live["root_source_sha256"],
                "classification": "inherits_admitted_dom",
                "change_kind": "source_added_existing_file",
            }
        ]
        current["entrants"][0]["change_kind"] = "reclassified"
        errors.clear()
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert "ds18_time_semantics_source_admission_receipt_drift:E02-dashboard-current" in errors

        monkeypatch.setattr(
            checker,
            "DS18_CURRENT_SOURCE_ROOT_ADMISSIONS",
            (admission._replace(classification="decision_bearing"),),
        )
        with pytest.raises(ValueError, match="source root admission disagrees"):
            checker._build_ds18_time_semantics_lineage(coverage)


def test_first_render_root_keeps_the_existing_task_d_file_identity(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "apps/runtime-dashboard/src/features/runs/components/MetricCard.tsx"
    data = _register()
    historical = data["ds18_time_semantics_coverage"]
    (old_file,) = [row for row in historical["files"] if row["path"] == path]
    assert old_file["roots"] == []
    source = (
        b"import { epochNonreceipt, TimeSemanticsLabel } from "
        b'"@/shared/ui/temporal/TimeSemanticsLabel";\n'
        + (task_d_workspace / path).read_bytes()
        + b"\nexport function CurrentMetricTiming() {"
        b" return <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />; }\n"
    )
    selector = (path, "CurrentMetricTiming", 0)
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source, source_path=path):
        scan = checker._ds18_time_semantics_scan()
        roots = checker._ds18_root_selector_index(scan)
        review = _fixture_role(
            roots,
            selector,
            "decision_bearing",
            binding="direct_ds4",
            test_refs=tuple(
                checker.DS18_TIME_SEMANTICS_BEHAVIOR_TESTS[
                    checker.DS17_CONFIDENCE_LEDGER_PANEL_PATH
                ]
            ),
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_ROLES", (review,))
        coverage = _fresh_coverage(scan)
        live = checker._ds18_coverage_root_index(coverage)[selector]
        monkeypatch.setattr(
            checker,
            "DS18_CURRENT_SOURCE_ROOT_ADMISSIONS",
            (checker._DS18RootAdmission(selector, live["root_source_sha256"], "decision_bearing"),),
        )
        coverage["historical_lineage"] = checker._build_ds18_time_semantics_lineage(coverage)
        current = coverage["historical_lineage"]["source_reconciliations"][-1]
        (entrant,) = current["entrants"]
        assert entrant["path"] == path
        assert entrant["change_kind"] == "source_added_existing_file"
        data["ds18_time_semantics_coverage"] = coverage
        errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(data, errors)
        assert errors == []


def test_current_checkpoint_only_reclassifies_a_reviewed_bound_root(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "apps/runtime-dashboard/src/features/runs/routes/PublicDecisionViewerPage.tsx"
    selector = (path, "PublicDecisionViewerPage", 0)
    opening = (task_d_workspace / path).read_bytes()
    main = b'<main className="mx-auto max-w-7xl px-4 py-6">'
    assert opening.count(main) == 1
    source = (
        b"import { epochNonreceipt, TimeSemanticsLabel } from "
        b'"@/shared/ui/temporal/TimeSemanticsLabel";\n'
        + opening.replace(
            main,
            main + b"<TimeSemanticsLabel epochSemantics={epochNonreceipt()} />",
        )
    )
    data = _register()
    historical = data["ds18_time_semantics_coverage"]
    old_root = checker._ds18_coverage_root_index(historical)[selector]
    assert old_root["classification"] == "inherits_admitted_dom"
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source, source_path=path):
        scan = checker._ds18_time_semantics_scan()
        roots = checker._ds18_root_selector_index(scan)
        review = _fixture_role(
            roots,
            selector,
            "decision_bearing",
            binding="direct_ds4",
            test_refs=tuple(checker.DS18_TIME_SEMANTICS_BEHAVIOR_TESTS[path]),
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_ROLES", (review,))
        coverage = _fresh_coverage(scan)
        live = checker._ds18_coverage_root_index(coverage)[selector]
        assert live["classification"] == "decision_bearing"
        with pytest.raises(ValueError, match="classification"):
            checker._build_ds18_time_semantics_lineage(coverage)
        reviewed = checker._DS18RootReclassification(
            selector,
            old_root["root_source_sha256"],
            live["root_source_sha256"],
            "inherits_admitted_dom",
            "decision_bearing",
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RECLASSIFICATIONS", (reviewed,))
        coverage["historical_lineage"] = checker._build_ds18_time_semantics_lineage(coverage)
        data["ds18_time_semantics_coverage"] = coverage
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
        errors: list[str] = []
        summary = checker._validate_ds18_time_semantics_coverage(data, errors)
        assert errors == []
        assert summary["current_obligated_root_count"] == 126
        steps = coverage["historical_lineage"]["source_reconciliations"]
        assert steps[0] == historical["historical_lineage"]["source_reconciliations"][0]
        (rebinding,) = steps[-1]["rebindings"]
        assert "after_selector" not in rebinding
        assert rebinding["before"]["classification"] == "inherits_admitted_dom"
        assert rebinding["after"]["classification"] == "decision_bearing"

        # Replaying an otherwise intact receipt without matching reviewed bytes fails.
        changed = reviewed._replace(after_sha256=reviewed.before_sha256)
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RECLASSIFICATIONS", (changed,))
        with pytest.raises(ValueError, match="reclassification disagrees"):
            checker._build_ds18_time_semantics_lineage(coverage)
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert any("source_reclassification_invalid" in error for error in errors)


def test_current_checkpoint_only_retires_a_present_reviewed_nondecision_root(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "apps/runtime-dashboard/src/features/runs/routes/PublicDecisionViewerPage.tsx"
    before = (path, "PublicDecisionViewerPage", 0)
    after = (path, "CurrentViewerFailure", 0)
    source = (
        b"export default function CurrentViewerFailure() {"
        b' return <main role="status">Read unavailable</main>; }\n'
    )
    data = _register()
    historical = data["ds18_time_semantics_coverage"]
    old_root = checker._ds18_coverage_root_index(historical)[before]
    assert old_root["classification"] == "inherits_admitted_dom"
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source, source_path=path):
        scan = checker._ds18_time_semantics_scan()
        roots = checker._ds18_root_selector_index(scan)
        reason = "The failure view renders only an operational status."
        review = _fixture_role(roots, after, "non_decision_bearing", reason=reason)
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_ROLES", (review,))
        coverage = _fresh_coverage(scan)
        live_roots = checker._ds18_coverage_root_index(coverage)
        live = live_roots[after]
        assert live["classification"] == "non_decision_bearing"
        with pytest.raises(ValueError, match="membership requires a new slice"):
            checker._build_ds18_time_semantics_lineage(coverage)

        retirement = checker._DS18RootRetirement(
            before=before,
            after=after,
            before_sha256=old_root["root_source_sha256"],
            after_sha256=live["root_source_sha256"],
            reason=reason,
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RETIREMENTS", (retirement,))
        coverage["historical_lineage"] = checker._build_ds18_time_semantics_lineage(coverage)
        data["ds18_time_semantics_coverage"] = coverage
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
        errors: list[str] = []
        summary = checker._validate_ds18_time_semantics_coverage(data, errors)
        assert errors == []
        assert summary["freeze_obligated_root_count"] == 77
        assert summary["current_obligated_root_count"] == 125
        lineage = coverage["historical_lineage"]
        assert lineage["composition_rule"] == (
            checker.DS18_TIME_SEMANTICS_CURRENT_RETIREMENTS_COMPOSITION_RULE
        )
        reconciliation = lineage["source_reconciliations"]
        assert reconciliation[0] == historical["historical_lineage"]["source_reconciliations"][0]
        current = reconciliation[-1]
        assert current["entered_root_count"] == 0
        assert current["exited_root_count"] == 1
        assert current["retirements"] == [
            {
                **checker._ds18_rebinding_destination(before),
                "before": checker._ds18_obligation_binding(old_root),
                "after_selector": checker._ds18_rebinding_destination(after),
                "after": checker._ds18_obligation_binding(live),
                "reason": retirement.reason,
            }
        ]

        receipt = current.pop("retirements")
        assert checker._schema_errors(data, checker.SCHEMA_PATH)
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert "ds18_time_semantics_source_retirement_receipt_drift:E02-dashboard-current" in errors
        current["retirements"] = receipt

        reconciliation[0]["retirements"] = receipt
        reconciliation[0]["exited_root_count"] = 1
        assert checker._schema_errors(data, checker.SCHEMA_PATH)
        errors.clear()
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert "ds18_time_semantics_archived_source_receipt_drift:Task-D-dashboard-freeze" in errors
        reconciliation[0] = historical["historical_lineage"]["source_reconciliations"][0]

        retained = next(iter(checker._ds18_obligated_roots(live_roots)))
        with monkeypatch.context() as invalid:
            for changed, failure in (
                (retirement._replace(after=before), "retirement disagrees"),
                (retirement._replace(after=retained), "collides with a preserved obligation"),
                (retirement._replace(reason=" "), "retirement disagrees"),
            ):
                invalid.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RETIREMENTS", (changed,))
                with pytest.raises(ValueError, match=failure):
                    checker._build_ds18_time_semantics_lineage(coverage)

        invalid_digest = retirement._replace(after_sha256=old_root["root_source_sha256"])
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RETIREMENTS", (invalid_digest,))
        with pytest.raises(ValueError, match="retirement disagrees"):
            checker._build_ds18_time_semantics_lineage(coverage)
        errors.clear()
        checker._validate_ds18_time_semantics_lineage(coverage, errors)
        assert any("source_retirements_invalid" in error for error in errors)


def test_current_deck_rebinds_owner_and_retires_root_into_its_vacated_selector(
    task_d_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "apps/runtime-dashboard/src/features/runs/routes/RunDeckPage.tsx"
    opening = (task_d_workspace / path).read_bytes()
    error_branch = b"  if (summary.runDetailsQuery.isError) {"
    assert opening.count(error_branch) == 1
    source = opening.replace(
        error_branch,
        b'  if (runId.length === 0) { return <aside role="status">Waiting for run</aside>; }\n'
        + error_branch,
    )
    pending = (path, "RunDeckContent", 0)
    failure = (path, "RunDeckContent", 1)
    empty = (path, "RunDeckContent", 2)
    decision = (path, "RunDeckContent", 3)
    missing_id = (path, "RunDeckPage", 0)
    forwarding = (path, "RunDeckPage", 1)
    data = _register()
    historical = data["ds18_time_semantics_coverage"]
    previous = checker._ds18_coverage_root_index(historical)
    with _checkpoint_with_source(task_d_workspace, monkeypatch, source, source_path=path):
        scan = checker._ds18_time_semantics_scan()
        roots = checker._ds18_root_selector_index(scan)
        assert roots[decision]["root_source_sha256"] == previous[empty]["root_source_sha256"]
        assert roots[empty]["root_source_sha256"] == previous[failure]["root_source_sha256"]
        assert roots[forwarding]["root_source_sha256"] == previous[forwarding]["root_source_sha256"]
        assert previous[forwarding]["inherited_from"]["root_id"] == previous[empty]["root_id"]

        reasons = {
            pending: "Waiting for the run renders an operational status.",
            failure: "A failed query renders no decision.",
            empty: "An unavailable run renders an empty state.",
            missing_id: "Missing route identity prevents rendering a decision.",
        }
        nondecision_reviews = tuple(
            _fixture_role(roots, selector, "non_decision_bearing", reason=reason)
            for selector, reason in reasons.items()
        )
        reviews = (
            *nondecision_reviews,
            _fixture_role(
                roots,
                decision,
                "decision_bearing",
                binding="direct_ds4",
                test_refs=tuple(checker.DS18_TIME_SEMANTICS_BEHAVIOR_TESTS[path]),
            ),
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_ROLES", reviews)
        with pytest.raises(
            ValueError, match="current inherited owner is not a direct decision root"
        ):
            _fresh_coverage(scan)

        move = checker._DS18RootRelocation(
            empty,
            decision,
            previous[empty]["root_source_sha256"],
            roots[decision]["root_source_sha256"],
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RELOCATIONS", (move,))
        coverage = _fresh_coverage(scan)
        current = checker._ds18_coverage_root_index(coverage)
        assert current[forwarding]["inherited_from"] == {
            "path": path,
            "root_id": roots[decision]["root_id"],
        }
        pairs = ((pending, failure), (failure, empty), (missing_id, missing_id))
        retirements = tuple(
            checker._DS18RootRetirement(
                before,
                after,
                previous[before]["root_source_sha256"],
                roots[after]["root_source_sha256"],
                reasons[after],
            )
            for before, after in pairs
        )
        monkeypatch.setattr(checker, "DS18_CURRENT_SOURCE_ROOT_RETIREMENTS", retirements)
        refreshed = checker._refresh_ds18_time_semantics_coverage(data)
        data["ds18_time_semantics_coverage"] = refreshed
        assert checker._schema_errors(data, checker.SCHEMA_PATH) == []
        errors: list[str] = []
        checker._validate_ds18_time_semantics_coverage(data, errors, scan=scan)
        assert errors == []
        archived, live = refreshed["historical_lineage"]["source_reconciliations"]
        assert archived == historical["historical_lineage"]["source_reconciliations"][0]
        assert live["exited_root_count"] == 3
        (vacated,) = [row for row in live["retirements"] if row["occurrence"] == 1]
        assert vacated["after_selector"] == checker._ds18_rebinding_destination(empty)

        forged = retirements[1]._replace(after=decision, after_sha256=move.after_sha256)
        monkeypatch.setattr(
            checker,
            "DS18_CURRENT_SOURCE_ROOT_RETIREMENTS",
            (retirements[0], forged, retirements[2]),
        )
        with pytest.raises(ValueError, match="collides with a preserved obligation"):
            checker._build_ds18_time_semantics_lineage(coverage)
