"""Exercise SQLite generation selection across actual writer process death."""

from __future__ import annotations

import hashlib
import json
import os
import select
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from polisyos.runtime.http.services.control_plane_store import (
        GenericModelInputEvaluationFrontierRecord,
        GenericModelInputEvaluationFrontierValue,
    )

_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_CUTS_KEEP_PREVIOUS = ("before_write", "before_commit")
_CUTS_SELECT_NEXT = ("after_commit_before_reply", "after_return")
_CONTROL = "uninterrupted"
_ACTION = "generic-generation-successor"


def _selected_fields(
    row: GenericModelInputEvaluationFrontierValue | GenericModelInputEvaluationFrontierRecord,
) -> dict[str, Any]:
    return {
        "basis": row.basis_ref.model_dump(mode="json"),
        "basis_sha256": row.basis_content_hash,
        "selection": row.selected_evaluation.model_dump(mode="json"),
        "decision": row.selection_decision_ref.model_dump(mode="json"),
    }


def _write_generation(root: Path, cut: str) -> None:
    import polisyos.runtime.http.services.control_plane_store as store_module
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from tests.unit.runtime.http.test_control_plane_store_evaluation_frontier import (
        _commit_generic_initial,
        _prepare_generic_comparison,
    )

    store = ControlPlaneStore(backend="sqlite", sqlite_path=root / "control.sqlite3")
    source, key, old_job, *_, previous = _commit_generic_initial(store, root)
    job, worker, attempt, *_, cas = _prepare_generic_comparison(
        store,
        root,
        source_job_id=source.job_id,
        prior=previous,
        action_job_id=_ACTION,
        result="different",
    )
    assert previous.revision == 1 and cas.replacement is not None
    previous_outbox = store.get_job_completed_outbox_event(old_job.job_id)
    assert previous_outbox is not None
    prepared = {
        "writer_pid": os.getpid(),
        "previous_frontier_ref": previous.frontier_ref,
        "previous": _selected_fields(previous),
        "previous_job_id": old_job.job_id,
        "previous_outbox_id": previous_outbox.event_id,
        "successor": _selected_fields(cas.replacement),
        "attempt": attempt,
    }
    (root / "prepared.json").write_text(json.dumps(prepared, sort_keys=True), encoding="utf-8")

    def stop_at(boundary: str) -> None:
        if boundary == cut:
            print(boundary, flush=True)
            sys.stdin.read(1)
            raise AssertionError(f"writer resumed past {cut}")

    real_write = store_module._control_sqlite_write

    @contextmanager
    def observe_write(
        conn: sqlite3.Connection, *, commit_admission: Callable[[], None] | None
    ) -> Iterator[None]:
        def before_commit() -> None:
            if commit_admission is not None:
                commit_admission()
            if cut == "before_commit":
                assert conn.in_transaction
                staged = store.read_generic_model_input_frontier(key)
                assert staged is not None and staged.revision == 2
                assert _selected_fields(staged) == prepared["successor"]
                assert store.get_generic_model_input_use(key=key, action_job_id=_ACTION)
                assert store.get_job_completed_outbox_event(_ACTION) is not None
                stop_at("before_commit")

        with real_write(conn, commit_admission=before_commit):
            yield
        if cut == "after_commit_before_reply":
            assert not conn.in_transaction
            stop_at("after_commit_before_reply")

    with (
        pytest.MonkeyPatch.context() as patch,
        store.job_execution_fence(job_id=job.job_id, worker_id=worker, attempt=attempt),
    ):
        if cut in {"before_commit", "after_commit_before_reply"}:
            patch.setattr(store_module, "_control_sqlite_write", observe_write)
        stop_at("before_write")
        store.complete_job(
            job_id=job.job_id, run_id=job.run_id, generic_model_input_frontier_cas=cas
        )
        stop_at("after_return")
    assert cut == _CONTROL, f"writer missed {cut}"


def _read_generation(root: Path, cut: str) -> None:
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from tests.unit.runtime.http.test_control_plane_store_evaluation_frontier import (
        _generic_model_input_key,
    )

    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert os.getpid() != prepared["writer_pid"]
    path = root / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=path, _bootstrap_schema=False)
    key = _generic_model_input_key()
    current = store.read_generic_model_input_frontier(key)
    previous = store.get_generic_model_input_frontier_by_ref(prepared["previous_frontier_ref"])
    assert previous is not None and previous.revision == 1
    assert _selected_fields(previous) == prepared["previous"]
    previous_job_id = prepared["previous_job_id"]
    previous_use = store.get_generic_model_input_use(key=key, action_job_id=previous_job_id)
    assert previous_use is not None and previous_use.frontier_ref == previous.frontier_ref
    previous_outbox = store.get_job_completed_outbox_event(previous_job_id)
    assert (
        previous_outbox is not None and previous_outbox.event_id == prepared["previous_outbox_id"]
    )

    cas = FileSystemCAS(root / "generic-frontier-artifacts")
    for value in (prepared["previous"], prepared["successor"]):
        ref = ArtifactRef.model_validate(value["selection"]["result_ref"])
        assert f"sha256:{hashlib.sha256(cas.get_bytes(ref)).hexdigest()}" == str(ref.artifact_id)

    publish = cut not in _CUTS_KEEP_PREVIOUS
    action = store.get_job(_ACTION)
    use = store.get_generic_model_input_use(key=key, action_job_id=_ACTION)
    assert action is not None and action.attempt == prepared["attempt"]
    assert current is not None
    expected_history = [(previous.revision, previous.frontier_ref)]
    if publish:
        assert current.revision == 2 and _selected_fields(current) == prepared["successor"]
        assert action.state == "completed"
        assert use is not None and use.comparison_result == "different"
        assert (use.frontier_revision, use.frontier_ref) == (current.revision, current.frontier_ref)
        assert use.decision_ref == current.selection_decision_ref
        checkpoint = action.progress["generic_model_input_current_use"]
        terminal = store.get_job_terminal_source_event_record(_ACTION)
        outbox = store.get_job_completed_outbox_event(_ACTION)
        assert terminal.event_type == "job_completed" and outbox is not None
        assert terminal.payload["generic_model_input_current_use"] == checkpoint
        assert outbox.payload["generic_model_input_current_use"] == checkpoint
        assert (checkpoint["frontier_revision"], checkpoint["frontier_ref"]) == (
            current.revision,
            current.frontier_ref,
        )
        expected_history.append((current.revision, current.frontier_ref))
    else:
        assert current == previous
        assert action.state == "running" and use is None
        assert "generic_model_input_current_use" not in action.progress

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        versions = connection.execute(
            "SELECT revision, frontier_ref "
            "FROM runtime_generic_model_input_evaluation_frontier_versions ORDER BY revision"
        ).fetchall()
        completion = connection.execute(
            "SELECT event_id FROM control_job_events WHERE job_id = ? AND event_type = ?",
            (_ACTION, "job_completed"),
        ).fetchall()
        deliveries = connection.execute(
            "SELECT event_id FROM control_outbox_events WHERE job_id = ? AND topic = ?",
            (_ACTION, "control.job.completed"),
        ).fetchall()
    assert versions == expected_history
    assert len(completion) == len(deliveries) == int(publish)
    print(
        json.dumps(
            {
                "cut": cut,
                "reader_pid": os.getpid(),
                "history": versions,
                "selected_revision": current.revision,
                "selected_frontier": current.frontier_ref,
                "selected_result": current.selected_evaluation.result_ref.model_dump(mode="json"),
                "completed_event_ids": [row[0] for row in completion],
                "completed_outbox_ids": [row[0] for row in deliveries],
            },
            sort_keys=True,
        ),
        flush=True,
    )


@pytest.mark.skipif(
    sys.platform == "win32", reason="requires POSIX process kill and pipe readiness"
)
@pytest.mark.parametrize("cut", [*_CUTS_KEEP_PREVIOUS, *_CUTS_SELECT_NEXT, _CONTROL])
def test_sqlite_generation_reopens_after_writer_death(tmp_path: Path, cut: str) -> None:
    """A fresh reader sees the exact previous or next generation and its matching effects."""
    command = [sys.executable, "-B", str(Path(__file__).resolve())]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (_PROJECT_ROOT / "src", _PROJECT_ROOT))),
    }
    crash = cut != _CONTROL
    diagnostics = tmp_path / "writer.stderr"
    with (
        diagnostics.open("wb") as stderr,
        subprocess.Popen(
            [*command, "write", str(tmp_path), cut],
            cwd=_PROJECT_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
        ) as writer,
    ):
        try:
            if crash:
                assert writer.stdout is not None
                ready, _, _ = select.select([writer.stdout], [], [], 90)
                assert ready and writer.stdout.readline().decode().strip() == cut, (
                    diagnostics.read_text(encoding="utf-8")
                )
                writer.kill()
            expected_exit = -signal.SIGKILL if crash else 0
            assert writer.wait(timeout=30 if crash else 90) == expected_exit, diagnostics.read_text(
                encoding="utf-8"
            )
        finally:
            if writer.poll() is None:
                writer.kill()

    receipt = tmp_path / "reader.json"
    with receipt.open("w", encoding="utf-8") as stdout:
        reader = subprocess.run(
            [*command, "read", str(tmp_path), cut],
            cwd=_PROJECT_ROOT,
            env=env,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=90,
            check=False,
        )
    assert reader.returncode == 0, reader.stderr.decode()
    trace = json.loads(receipt.read_text(encoding="utf-8"))
    assert trace["cut"] == cut and trace["reader_pid"] != writer.pid
    print(json.dumps({**trace, "writer_pid": writer.pid, "writer_exit": writer.returncode}))


if __name__ == "__main__":
    operation, root, cut = sys.argv[1:]
    {"write": _write_generation, "read": _read_generation}[operation](Path(root), cut)
