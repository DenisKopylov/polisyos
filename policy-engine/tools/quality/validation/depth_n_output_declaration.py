"""Read the canonical Depth-N output declaration without executing its owner."""

from __future__ import annotations

import ast

DEPTH_N_GENERATED_FAMILY = "policy-design-case-layer3-gy-depth-n-universality-contract"
DEPTH_N_WORKFLOW = "tools/quality/validation/check_layer3_gy_depth_n_universality_contract.py"


def read_depth_n_declared_output(module: ast.Module) -> str:
    """Read the literal OUTPUT_PATH returned by the canonical zero-argument API."""
    outputs = []
    declarations = []
    for statement in module.body:
        match statement:
            case ast.Assign(targets=targets, value=value) if any(
                isinstance(target, ast.Name) and target.id == "OUTPUT_PATH" for target in targets
            ):
                if len(targets) != 1:
                    raise ValueError("Depth-N OUTPUT_PATH must have one direct assignment")
                outputs.append(value)
            case (
                ast.AnnAssign(target=ast.Name(id="OUTPUT_PATH"))
                | ast.AugAssign(target=ast.Name(id="OUTPUT_PATH"))
            ):
                raise ValueError("Depth-N OUTPUT_PATH must have one direct assignment")
            case (
                ast.FunctionDef(name="declared_outputs")
                | ast.AsyncFunctionDef(name="declared_outputs")
            ):
                declarations.append(statement)
            case (
                ast.FunctionDef(name="declared_output_schema_versions")
                | ast.AsyncFunctionDef(name="declared_output_schema_versions")
            ):
                raise ValueError("Depth-N output schema declaration requires separate validation")

    match declarations:
        case [
            ast.FunctionDef(
                args=ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kwarg=None),
                decorator_list=[],
            ) as declaration
        ]:
            body = declaration.body
        case _:
            raise ValueError("Depth-N must define one plain declared_outputs function")
    if ast.get_docstring(declaration, clean=False) is not None:
        body = body[1:]

    match outputs, body:
        case (
            [ast.Constant(value=str() as output)],
            [ast.Return(value=ast.List(elts=[ast.Name(id="OUTPUT_PATH")]))],
        ):
            return output
        case _:
            raise ValueError("Depth-N declared_outputs must return the literal OUTPUT_PATH")
