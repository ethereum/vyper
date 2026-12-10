# maybe rename this `main.py` or `venom.py`
# (can have an `__init__.py` which exposes the API).

from typing import Any, Dict, List

from vyper.compiler.settings import OptimizationLevel, VenomOptimizationFlags
from vyper.evm.assembler.instructions import AssemblyInstruction
from vyper.venom.analysis import IRGlobalAnalysesCache, ReadonlyMemoryArgsGlobalAnalysis
from vyper.venom.analysis.analysis import IRAnalysesCache
from vyper.venom.analysis.fcg import FCGGlobalAnalysis
from vyper.venom.check_venom import check_calling_convention, check_mem_ops, check_post_lowering
from vyper.venom.context import IRContext
from vyper.venom.function import IRFunction
from vyper.venom.optimization_levels.O1 import PASSES_O1
from vyper.venom.optimization_levels.O2 import PASSES_O2
from vyper.venom.optimization_levels.O3 import PASSES_O3
from vyper.venom.optimization_levels.Os import PASSES_Os
from vyper.venom.optimization_levels.pass_order import validate_pass_order
from vyper.venom.optimization_levels.types import PassConfig
from vyper.venom.passes import (
    CSE,
    SCCP,
    AffineFoldingPass,
    AlgebraicOptimizationPass,
    AssertEliminationPass,
    BranchOptimizationPass,
    DeadStoreElimination,
    DretDesugarPass,
    FunctionInlinerPass,
    InternalReturnCopyForwardingPass,
    LoadElimination,
    Mem2Var,
    ReadonlyInvokeArgCopyForwardingPass,
    RemoveUnusedVariablesPass,
    SimplifyCFGPass,
)
from vyper.venom.passes.base_pass import IRPass
from vyper.venom.venom_to_assembly import VenomCompiler

DEFAULT_OPT_LEVEL = OptimizationLevel.default()

# Pass configuration for each optimization level
OPTIMIZATION_PASSES: Dict[OptimizationLevel, List[PassConfig]] = {
    # NONE is a distinct level even though it currently shares O1's IR
    # pipeline. Its pass list is independent, and it alone disables the
    # final assembly optimizer.
    OptimizationLevel.NONE: PASSES_O1.copy(),
    OptimizationLevel.O1: PASSES_O1,
    OptimizationLevel.O2: PASSES_O2,
    OptimizationLevel.O3: PASSES_O3,
    OptimizationLevel.Os: PASSES_Os,
}

# Legacy aliases for backwards compatibility
OPTIMIZATION_PASSES[OptimizationLevel.GAS] = OPTIMIZATION_PASSES[OptimizationLevel.O2]  # gas -> O2
OPTIMIZATION_PASSES[OptimizationLevel.CODESIZE] = OPTIMIZATION_PASSES[
    OptimizationLevel.Os
]  # codesize -> Os


def generate_assembly_experimental(
    venom_ctx: IRContext, optimize: OptimizationLevel = DEFAULT_OPT_LEVEL
) -> list[AssemblyInstruction]:
    compiler = VenomCompiler(venom_ctx)
    return compiler.generate_evm_assembly(optimize == OptimizationLevel.NONE)


# Mapping of pass classes to their disable flag names
# Passes not in this map are considered essential and always run
PASS_FLAG_MAP = {
    AffineFoldingPass: "disable_algebraic_optimization",
    AlgebraicOptimizationPass: "disable_algebraic_optimization",
    SCCP: "disable_sccp",
    Mem2Var: "disable_mem2var",
    LoadElimination: "disable_load_elimination",
    RemoveUnusedVariablesPass: "disable_remove_unused_variables",
    DeadStoreElimination: "disable_dead_store_elimination",
    BranchOptimizationPass: "disable_branch_optimization",
    CSE: "disable_cse",
    SimplifyCFGPass: "disable_simplify_cfg",
    AssertEliminationPass: "disable_assert_elimination",
}


PassRunConfig = tuple[type[IRPass], dict[str, Any]]


def _run_passes(fn: IRFunction, pass_pipeline: list[PassRunConfig], ac: IRAnalysesCache) -> None:
    for pass_cls, kwargs in pass_pipeline:
        pass_instance = pass_cls(ac, fn)
        pass_instance.run_pass(**kwargs)


def _normalize_pass_config(pass_config: PassConfig) -> PassRunConfig:
    if isinstance(pass_config, tuple):
        pass_cls, kwargs = pass_config
        return pass_cls, kwargs
    return pass_config, {}


def _build_fn_pass_pipeline(flags: VenomOptimizationFlags) -> list[PassRunConfig]:
    passes = OPTIMIZATION_PASSES[flags.level]
    # The lowering-only pipelines contain no optional passes -- every pass is
    # required to produce legal assembly (e.g. venom_to_assembly requires
    # SimplifyCFGPass to have run) -- so the disable flags do not apply there.
    lowering_only = flags.level.uses_lowering_only_ir()
    pass_pipeline: list[PassRunConfig] = []
    for pass_config in passes:
        pass_cls, kwargs = _normalize_pass_config(pass_config)

        # Check if pass should be skipped based on user flags.
        if not lowering_only:
            flag_name = PASS_FLAG_MAP.get(pass_cls)
            if flag_name is not None and getattr(flags, flag_name):
                continue

        pass_pipeline.append((pass_cls, kwargs))

    validate_pass_order([pass_cls for pass_cls, _ in pass_pipeline], pipeline_name=str(flags.level))
    return pass_pipeline


def _run_global_passes(
    ctx: IRContext, flags: VenomOptimizationFlags, ir_analyses: dict[IRFunction, IRAnalysesCache]
) -> None:
    ctx.global_analyses_cache = IRGlobalAnalysesCache(ctx, ir_analyses)
    ctx.global_analyses_cache.force_analysis(ReadonlyMemoryArgsGlobalAnalysis)
    # Clean unreachable blocks before passes that require dominator analysis
    for fn in ctx.get_functions():
        SimplifyCFGPass(ir_analyses[fn], fn).run_pass()

    # The lowering-only IR pipelines skip global optimizations and run only
    # the desugaring that the backend requires.
    lowering_only = flags.level.uses_lowering_only_ir()

    if not lowering_only:
        # Intentionally run invoke-copy forwarding twice in the full pipeline:
        # 1) here (pre-inlining) to shrink obvious frontend-emitted staging copies
        # 2) again in O2/O3/Os per-function pipelines to catch shapes created later.
        # Keep this note in sync with optimization_levels/* where the second run is listed.
        for fn in ctx.get_functions():
            InternalReturnCopyForwardingPass(ir_analyses[fn], fn).run_pass()
            ReadonlyInvokeArgCopyForwardingPass(ir_analyses[fn], fn).run_pass()

    _run_pre_inline_dret_desugar(ctx, ir_analyses)
    # the desugar rewrites callee bodies, so the readonly facts must be
    # recomputed before the inliner reads them
    ctx.global_analyses_cache.invalidate_analysis(ReadonlyMemoryArgsGlobalAnalysis)

    if not lowering_only and not flags.disable_inlining:
        FunctionInlinerPass(ir_analyses, ctx, flags).run_pass()


def _run_pre_inline_dret_desugar(
    ctx: IRContext, ir_analyses: dict[IRFunction, IRAnalysesCache]
) -> None:
    # DretDesugarPass is purely local (it touches no params and no invokes),
    # so no call-graph order is required: a plain loop over functions.
    for fn in ctx.get_functions():
        DretDesugarPass(ir_analyses[fn], fn).run_pass()


def run_passes_on(ctx: IRContext, flags: VenomOptimizationFlags, disable_mem_checks=False) -> None:
    ir_analyses: dict[IRFunction, IRAnalysesCache] = {}
    # Pre-SSA frontend IR can contain loop-carried values which are repaired by
    # MakeSSA. Only validate invariants that must already hold before passes.
    # check_calling_convention runs first: it validates operand counts that
    # the memory inspection in check_mem_ops assumes (e.g. for `log`).
    check_calling_convention(ctx)
    if not disable_mem_checks:
        check_mem_ops(ctx)
    for fn in ctx.functions.values():
        ir_analyses[fn] = IRAnalysesCache(fn)

    _run_global_passes(ctx, flags, ir_analyses)

    ctx.global_analyses_cache = None
    ir_analyses = {}
    for fn in ctx.functions.values():
        ir_analyses[fn] = IRAnalysesCache(fn)

    assert ctx.entry_function is not None

    ctx.global_analyses_cache = IRGlobalAnalysesCache(ctx, ir_analyses)
    fcg = ctx.global_analyses_cache.force_analysis(FCGGlobalAnalysis)

    # Remove functions not reachable from entry.
    for fn in fcg.get_unreachable_functions():
        ctx.remove_function(fn)

    ctx.global_analyses_cache.force_analysis(ReadonlyMemoryArgsGlobalAnalysis)

    pass_pipeline = _build_fn_pass_pipeline(flags)
    _run_fn_passes(ctx, fcg, ctx.entry_function, pass_pipeline, ir_analyses)
    ctx.global_analyses_cache = None

    # validate the frozen FMP calling convention (not debug-gated: this is
    # the staleness defense for the convention registry)
    check_post_lowering(ctx)


def _run_fn_passes(
    ctx: IRContext,
    fcg: FCGGlobalAnalysis,
    fn: IRFunction,
    pass_pipeline: list[PassRunConfig],
    ir_analyses: dict[IRFunction, IRAnalysesCache],
):
    visited: set[IRFunction] = set()
    assert ctx.entry_function is not None
    _run_fn_passes_r(ctx, fcg, ctx.entry_function, pass_pipeline, ir_analyses, visited)


def _run_fn_passes_r(
    ctx: IRContext,
    fcg: FCGGlobalAnalysis,
    fn: IRFunction,
    pass_pipeline: list[PassRunConfig],
    ir_analyses: dict[IRFunction, IRAnalysesCache],
    visited: set,
):
    if fn in visited:
        return
    visited.add(fn)
    for next_fn in fcg.get_callees(fn):
        _run_fn_passes_r(ctx, fcg, next_fn, pass_pipeline, ir_analyses, visited)

    _run_passes(fn, pass_pipeline, ir_analyses[fn])
