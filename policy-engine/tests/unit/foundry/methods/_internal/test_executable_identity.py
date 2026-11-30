"""Executable identity semantics used by Foundry's selected-method caches."""

from __future__ import annotations

import gc
import weakref

from polisyos.foundry.methods._internal.executable_identity import _ExecutableIdentity


class _First:
    pass


def test_identity_does_not_treat_code_marker_as_python_function():
    """An opaque callable cannot obtain cache reuse by exposing a code marker."""

    def operation(state, params):
        return state

    class OpaqueProxy:
        __code__ = operation.__code__

        def __call__(self, state, params):
            return state

    proxy = OpaqueProxy()
    assert _ExecutableIdentity(_First, operation, "sig") == _ExecutableIdentity(
        _First, operation, "sig"
    )
    assert _ExecutableIdentity(_First, proxy, "sig") != _ExecutableIdentity(_First, proxy, "sig")


def test_identity_retains_objects_and_ignores_custom_equality():
    """Identity keys cannot collide by equality or address reuse while cached."""

    class EqualMeta(type):
        def __eq__(cls, other):
            return isinstance(other, EqualMeta)

        def __hash__(cls):
            return 1

    def operation(state, params):
        return state

    one = EqualMeta("One", (), {"pure_step": staticmethod(operation)})
    two = EqualMeta("Two", (), {"pure_step": staticmethod(operation)})
    assert one == two
    key_one = _ExecutableIdentity(one, one.pure_step, "sig")
    key_two = _ExecutableIdentity(two, two.pure_step, "sig")
    assert key_one != key_two
    assert len({key_one, key_two}) == 2
    reference = weakref.ref(one)
    del one
    gc.collect()
    assert reference() is not None
