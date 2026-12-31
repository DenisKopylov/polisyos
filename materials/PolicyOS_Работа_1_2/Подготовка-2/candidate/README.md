# Локальная сборка кандидата

The active candidate is pinned to clean checkout `c0521348594627b31c43299a7643116000053fa2` and Git tree `29b5bdb128851b99eb7fffdc5b84f12be86f99b3`. Two offline builds used the pinned `uv 0.9.21` and produced identical wheel bytes with SHA-256 `d743cb86165a7fa621059b5484dfd4259726a152b918c71cf1769e74c44cb063`.

`verify_candidate.py` checks the clean checkout, build configuration, complete source manifest, every wheel source byte, history bindings, and candidate surface hashes. Each activation archives the prior canonical metadata, verifier, README, constraints, refresh helper, activation helper, and retained wheel under `history/`. Historical archive directories are never overwritten.

Run the guarded plan and stage commands through `local-scale.py`; the scheduler also watches the 3 GiB disk floor:

```sh
python3 -I -B "$HOME/Downloads/PolicyOS_Работа_1_2/Подготовка-2/local-scale.py" test "$HOME/polisyos/policy-engine/.venv/bin/python" -I -B "$HOME/Downloads/PolicyOS_Работа_1_2/Подготовка-2/candidate/activate_candidate.py" plan --expect-head c0521348594627b31c43299a7643116000053fa2
python3 -I -B "$HOME/Downloads/PolicyOS_Работа_1_2/Подготовка-2/local-scale.py" test "$HOME/polisyos/policy-engine/.venv/bin/python" -I -B "$HOME/Downloads/PolicyOS_Работа_1_2/Подготовка-2/candidate/activate_candidate.py" stage --expect-head c0521348594627b31c43299a7643116000053fa2
```

Review the staged release JSON and printed `release_sha256` before invoking `activate --head c0521348594627b31c43299a7643116000053fa2 --release-sha256 RELEASE_SHA256 --apply` through the same `local-scale.py` wrapper. Replace `RELEASE_SHA256` with the printed digest. Without `--apply`, `activate` is read-only. After activation, run `verify_candidate.py verify` through the guarded wrapper. Use `restore --archive-id ARCHIVE_ID --archive-sha256 ARCHIVE_MANIFEST_SHA256 --apply` to restore a retained snapshot. If a transaction marker remains after interruption, hash `.activation-in-progress` and use `recover --transaction-sha256 MARKER_SHA256 --apply`; recovery restores the prior archived files and requires a matching clean checkout before the candidate verifies.

The wheel is `py3-none-any` and does not bundle application dependencies. This local artifact does not establish installation or runtime behavior, Linux packaging, server operation, or cloud Stend 2 results.
