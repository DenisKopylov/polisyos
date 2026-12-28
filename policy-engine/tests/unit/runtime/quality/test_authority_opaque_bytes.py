"""Opaque bytes must not manufacture authority or bypass the content scan."""

from polisyos.runtime.quality.authority import authority_surface_decision


def test_non_utf8_content_keeps_missing_authority_and_secret_refusals() -> None:
    unsupported = authority_surface_decision(b"\xff", surface="artifact")
    assert unsupported.blocking or unsupported.visible_downgrade

    secret = authority_surface_decision(
        b"\xff Bearer abcdefghijklmnopqrstu",
        surface="artifact",
        secret_pii_scope="raw artifact content/download routes",  # noqa: S106
        block_on_secret_findings=True,
    )
    assert secret.blocking
    assert "bearer_token" in secret.secret_pii_finding_kinds
