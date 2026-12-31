# Preserve banded finite elements without truncating mass coupling

**Decision.** Use a banded solve for the current 1D P1 path, preserving `build_piecewise_linear_fem_matrices` and its dense return contract. Keep dense solves only for tiny meshes if measured overhead warrants it. Use general sparse methods after the estimator assembles higher-dimensional, periodic, or nonlocal operators.

## Confirmed path and consumer

In `policy-engine/src/polisyos/foundry/methods/catalog/causal/space_time_dscm.py:436`, local two-node P1 elements add only adjacent entries to dense `mass` and `stiffness` arrays. `_projected_laplacian` solves `Mz=-Ky` per time row. The explicit path repeats this solve. The implicit path solves `(M+dt*kappa*K)y_next=M y+dt*M*f`. The estimator runs baseline and policy paths, then consumes both surfaces for the region-time effect, impulse response, Green summary, and optional convergence diagnostics. Registered `SpaceTimeSPDEGComputation.pure_step` wraps these in Foundry output slots and a causal certificate, reached through generic `execute_program_graph` dispatch. The named test derives its expected integral from surfaces returned by this same simulator, so it is not an independent operator check.

The assembled `M`, `K`, and implicit `M + dt*kappa*K` are tridiagonal for this local 1D mesh, including nonuniform spacing. `M^{-1}` is dense. `(M + dt*kappa*K)^{-1}` is generically dense, but for uniform `h=1`, `dt*kappa=1/6` the 3-node left side is `diag(1/2,1,1/2)`. A banded solve preserves the original equations. Truncating `M^{-1}K` changes the model. Distant policy spillover is compatible with local assembled matrices.

`SpaceTimeDomain.boundary` lists Neumann, Dirichlet, and periodic choices, but the numerical functions receive grids and scalar coefficients rather than this domain or its `OperatorEdge`s. No boundary elimination or periodic endpoint wrap is assembled. The current weak form behaves as a natural zero-flux boundary unless some separate constraint is applied. Periodic identification would add endpoint corner entries. The declared boundary and operator-edge semantics remain `contract_only` on this path.

## External evidence and limits

I read SciPy 1.18.0 `solve_banded` and `_solve_banded`: `(1, 1)` dispatches to LAPACK `gtsv`. `TestSolveBanded.test_tridiag_real` reconstructs `A` from packed bands and asserts `A @ x == b`. This checks the linear-solve residual, not FEM semantics or speed. [Pinned SciPy raw source](https://raw.githubusercontent.com/scipy/scipy/v1.18.0/scipy/linalg/_basic.py) · [Pinned SciPy test file](https://raw.githubusercontent.com/scipy/scipy/v1.18.0/scipy/linalg/tests/test_basic.py)

SciPy 1.18.0 `spsolve` converts its input to CSC or CSR and uses UMFPACK when available, otherwise SuperLU. The API notes warn that sparse output construction costs more when a matrix right-hand side yields a dense solution. [Pinned `spsolve` source](https://raw.githubusercontent.com/scipy/scipy/v1.18.0/scipy/sparse/linalg/_dsolve/linsolve.py) · [SciPy API notes](https://docs.scipy.org/doc/scipy/reference/generated/scipy.sparse.linalg.spsolve.html)

In scikit-fem 12.0.2, `BilinearForm._assemble` builds COO row and column entries from element DOFs. `BilinearForm.assemble` calls `COOData._assemble_scipy_csr` and returns CSR. This general-mesh assembly example does not establish PolicyOS boundary semantics or a faster 1D solver. [Pinned scikit-fem 12.0.2 assembly source](https://raw.githubusercontent.com/kinnala/scikit-fem/12.0.2/skfem/assembly/form/bilinear_form.py)

At Result 2, Lindgren, Rue, and Lindström show that local basis support makes FEM matrices `C` and `G` sparse, while `C^{-1}` is dense; mass lumping restores a sparse precision through approximation. Their Gaussian-field/GMRF SPDE under stated boundary assumptions differs from this causal estimator. The distinction supports solving the consistent-mass equation without materializing its inverse. [Original 2011 paper, discussion of Result 2](https://rss.onlinelibrary.wiley.com/doi/full/10.1111/j.1467-9868.2011.00777.x)

## Exact discriminator and cost

For three equally spaced nodes with `h=1` and the current natural-boundary P1 assembly,

`M = (1/6)[[2,1,0],[1,4,1],[0,1,2]]`, `K = [[1,-1,0],[-1,2,-1],[0,-1,1]]`, and `M^{-1}K = (1/2)[[9,-12,3],[-6,12,-6],[3,-12,9]]`.

Thus `-M^{-1}K e_0 = (-9/2, 3, -3/2)`: a shock at the first node has a nonzero third-node component in the projected operator. A tridiagonal approximation of that product would erase `-3/2`. Solving the banded `M z = -K e_0` must retain it exactly.

**Cost inference.** Dense storage costs `O(n²)`, and each `np.linalg.solve` factors a dense matrix in `O(n³)`. The fit does this per time row, then baseline and policy each solve at every step. At `n=10,000`, each float64 dense matrix is 800 MB; `M`, `K`, and one left-hand side total 2.4 GB before copies. Fixed-width tridiagonal storage and solve work are `O(n)`. General sparse direct factors can incur fill as dimension and ordering change. SciPy is optional while method metadata is NumPy-only, so retain a compatible fallback. The 31-node fixture cannot establish crossover. No benchmark was run.

## Mixed input, falsifier, and pattern pass

`policy_field` is accepted as a matrix after shape checking. It carries no grid identity. A policy from an earlier 31-node mesh can pass against a current 31-node grid whose spacing changed, then be interpreted at different coordinates. Different shapes are rejected, but equal shapes do not establish aligned space or time semantics. Bind the field to its grid and time version before using a numerical speedup to support a policy claim.

An independent implicit dense oracle uses `x=(0,1,2)`, `dt=1`, zero initial field, and unit force `e0`. For `kappa=1/3` the solution is `(11/20,1/5,1/20)`; the zero-diffusion control `kappa=0` is `(1,0,0)`. Compare the banded implementation with both results and the final policy effect. A same-shape policy from a changed grid should be rejected or explicitly limited. The recommendation fails if the banded solve changes the oracle outputs or representative larger meshes show no useful time or memory gain.

**Pattern pass.** P10 applies because the existing oracle shares the production simulator. P13 keeps the optimization proportional to realistic mesh sizes. P08/P10 apply to same-shape stale grid inputs. The found gap is `contract_only` for declared boundary and operator-edge semantics. The target remains a candidate finite-grid result until causal identification, grid provenance, and a downstream reader are independently established. No tests or numerical experiments were run.
