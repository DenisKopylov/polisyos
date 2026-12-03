"""Compare regional worlds and review protected heads in a local Runtime workspace."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from polisyos.core import artifacts
from polisyos.fabric.world.store import (
    WorldBranchHeadConflictError,
    export_world_branch_governance,
    resolve_world_snapshot,
)
from polisyos.runtime.quality.world_branch_comparison import (
    RegionalBranchError,
    RegionalBranchTrust,
    SignedRegionalBranchApproval,
    SignedRegionalTransfer,
    activate_regional_world_branch,
    compare_regional_world_branches,
    pin_regional_snapshot,
    read_regional_world_comparison,
)


def main(argv: list[str] | None = None) -> int:
    """Use the configured local owner and open native Fabric and Runtime artifacts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("compare", "read", "activate"):
        command = commands.add_parser(action)
        command.add_argument("input", type=Path)
    history = commands.add_parser("history")
    history.add_argument("branch")
    history.add_argument("--as-of-tx-time")
    args = parser.parse_args(argv)
    workspace = args.workspace.resolve(strict=True)
    snapshot_root = workspace / "world"
    store = artifacts.FileSystemCAS(workspace / "cas")

    def trusted_appointment() -> RegionalBranchTrust:
        return RegionalBranchTrust.model_validate_json(
            (workspace / "regional-owner.json").read_bytes()
        )

    try:
        if args.action == "compare":
            signed = SignedRegionalTransfer.model_validate_json(args.input.read_bytes())
            ref = compare_regional_world_branches(
                snapshot_root, store, trusted_appointment(), signed, now=datetime.now(UTC)
            )
            result = ref.model_dump(mode="json")
        elif args.action == "read":
            ref = artifacts.ArtifactRef.model_validate_json(args.input.read_bytes())
            comparison = read_regional_world_comparison(
                snapshot_root, store, trusted_appointment(), ref
            )
            result = comparison.model_dump(mode="json")
        elif args.action == "activate":
            approval = SignedRegionalBranchApproval.model_validate_json(args.input.read_bytes())
            branch = activate_regional_world_branch(
                snapshot_root, store, trusted_appointment, approval
            )
            result = asdict(branch)
        else:
            if args.branch not in trusted_appointment().branches:
                raise RegionalBranchError("regional_scope_not_appointed")
            snapshot = resolve_world_snapshot(
                snapshot_root, branch_name=args.branch, as_of_tx_time=args.as_of_tx_time
            )
            result = {
                "selected": pin_regional_snapshot(snapshot_root, snapshot.snapshot_id).model_dump(
                    mode="json"
                ),
                "governance": export_world_branch_governance(snapshot_root, args.branch),
            }
    except WorldBranchHeadConflictError as exc:
        print(json.dumps({"code": exc.code, "event": asdict(exc.event)}), file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
