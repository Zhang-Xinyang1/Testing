"""Solve a standard XMC scheduling input JSON without frozen experiment files."""

import argparse
import gzip
import json
import math
from pathlib import Path
import sys
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from diagnostics import inspect_run
from exact_hint import generate_production_hint
from exact_neighborhood import parse_neighborhood_selection
from exact_scheduler import MODES, OBJECTIVES, solve_exact
from input_rules import resolve_wip
from optimizer import POLICIES
from platforms import normalize_platforms
from scheduler import input_fingerprint, make_json_safe, simulate


def _open(path, mode):
    reader = gzip.open if path.suffix == '.gz' else open
    return reader(path, mode, encoding='utf-8-sig' if mode == 'rt' else 'utf-8')


def _read(path):
    with _open(path, 'rt') as stream:
        return json.load(stream)


def _generate_hint(data, options):
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    policy = POLICIES[0]
    bake_wait = options.get('bakeWindowHours')
    if isinstance(bake_wait, list):
        bake_wait = bake_wait[0] if bake_wait else None
    hint = simulate(data, dict(options, bakeWindowHours=bake_wait), policy)
    hint['changeovers']['inputSha256'] = input_fingerprint(data)
    return make_json_safe(hint)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='standard scheduling input JSON or JSON.gz')
    parser.add_argument('--out', type=Path, required=True, help='result JSON or JSON.gz (new file)')
    parser.add_argument('--options', type=Path, help='optional scheduling options JSON')
    parser.add_argument('--mode', choices=MODES, default='full')
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--wall-seconds', type=float, required=True)
    parser.add_argument('--time-quantum-us', type=int,
                        help='refine the time grid by a common divisor, 1 enables whole microseconds')
    parser.add_argument('--all-monthly', action='store_true',
                        help='seek a feasible plan completing every scoreable Lot before month end')
    parser.add_argument('--monthly-changeover-cap', type=int,
                        help='challenge an inclusive monthly changeover budget in the complete all-monthly model')
    parser.add_argument('--monthly-type-region', action='append', default=[],
                        help='use a necessary two-region CP type cover, with each region a comma-separated TYPE list')
    parser.add_argument('--monthly-type-card-capacity', action='store_true',
                        help='exclude saturated profiles by actual typed card coverage and original capacity')
    parser.add_argument('--monthly-type-prefix-idle', nargs=2, metavar=('TYPE', 'RECIPE'),
                        help='strengthen saturated profile coverage for a carried recipe')
    parser.add_argument('--monthly-type-grid-prefix', action='store_true',
                        help='use the certified strict last monthly tick in joint-profile capacity')
    parser.add_argument('--monthly-type-calendar-propagation', action='store_true',
                        help='use replayed calendar- and workload-pruned machine domains for saturated profiles')
    parser.add_argument('--monthly-type-owner-separation', nargs=4, metavar=('TYPE', 'FIRST', 'SECOND', 'CARRIED'),
                        help='replay a source-backed distinct-owner condition on saturated profiles')
    parser.add_argument('--monthly-type-owner-chain', nargs=6, metavar=('TYPE', 'FIRST', 'SECOND', 'THIRD', 'FOURTH', 'CARRIED'),
                        help='replay the ordered two-pair physical ownership condition')
    parser.add_argument('--monthly-type-propagate-owner-mounts', action='store_true',
                        help='reuse replayed mandatory mounts in full-domain capacity propagation')
    parser.add_argument('--profile-owner-hints', type=Path,
                        help='optional suggested CP machine owners for a verified saturated profile')
    parser.add_argument('--proof-partition', type=Path, help='JSON complementary decision path for a proof leaf')
    parser.add_argument('--record-model-digest', action='store_true',
                        help='hash the actual CP-SAT proto before each objective solve')
    parser.add_argument('--progress-jsonl', type=Path, help='write one JSON event per model or solve milestone')
    parser.add_argument('--capacity-cuts', choices=('none', 'processing', 'setup'), default='none',
                        help='redundant CP capacity constraints for full monthly completion')
    parser.add_argument('--cp-encoding', choices=('explicit', 'lazy', 'sorted'), default='explicit',
                        help='choose explicit links, lazy predecessor refinement or full-model physical sorting')
    parser.add_argument('--cp-refinements', type=Path, help='read and update a CP predecessor refinement snapshot')
    parser.add_argument('--lazy-link-seconds', type=float,
                        help='seek a full witness by favoring active linked CP predecessors within each round')
    parser.add_argument('--lazy-physical-arcs', action='store_true',
                        help='also materialize conditional CP arcs from the observed machine order')
    parser.add_argument('--bake-encoding', choices=('explicit', 'pooled', 'sorted'), default='explicit')
    parser.add_argument('--compact-cards', action='store_true',
                        help='reduce equivalent CP card models for a full primary or strict monthly-changeover solve')
    parser.add_argument('--lot-symmetry', action='store_true',
                        help='order the first resource start for same-release interchangeable Lots in a full root')
    parser.add_argument('--release-order-symmetry', action='store_true',
                        help='order the first CP start across release groups of interchangeable Lots')
    parser.add_argument('--solver-presolve', choices=('auto', 'on', 'off', 'light'), default='auto')
    parser.add_argument('--cp-order-template', type=Path,
                        help='optional JSON rows of lotKey, opIndex and proposed machine, card or order marker')
    parser.add_argument('--reorder-cp-machine', action='append', default=[],
                        help='free the order on one named CP machine, keeping all machine and card assignments')
    parser.add_argument('--resource-order-template', type=Path,
                        help='optional donor schedule for CP order, BAKE batches and chamber order')
    parser.add_argument('--fixed-template-operations', type=Path,
                        help='JSON Lot and operation keys whose times stay fixed to the verified target hint')
    parser.add_argument('--neighborhood-size', type=int, default=6)
    parser.add_argument('--neighborhood-offset', type=int, default=0)
    parser.add_argument('--neighborhood-window-hours', type=int)
    parser.add_argument('--neighborhood-flexible-calendar', action='store_true')
    parser.add_argument('--neighborhood-selection', type=Path,
                        help='select CP/BAKE operations, CP destination machines and movable appointments with JSON')
    parser.add_argument('--neighborhood-fill-on-time', action='store_true',
                        help='fill a neighborhood with near-cutoff on-time Lots when necessary')
    parser.add_argument('--group-neighborhood', choices=('wait', 'deadline', 'spread'))
    parser.add_argument('--group-chain', nargs=3, metavar=('BOTTLENECK', 'BRIDGE', 'RELIEF'))
    parser.add_argument('--group-size', type=int, default=24)
    parser.add_argument('--group-window-hours', type=int, default=24)
    parser.add_argument('--group-retime-receivers', action='store_true')
    parser.add_argument('--group-minimum-moves', type=int, default=0)
    parser.add_argument('--campaign-decodes', type=int, default=6)
    parser.add_argument('--campaign-profile', help='optional recipe campaign profile')
    parser.add_argument('--strict-improve', choices=OBJECTIVES,
                        help='test a strict improvement at one ranking tier, holding earlier tiers equal')
    parser.add_argument('--primary-only', action='store_true',
                        help='solve only completed wafers and immediately render the complete plan')
    parser.add_argument('--strict-reference', type=Path,
                        help='verified target-defining schedule separate from the optional solver hint')
    parser.add_argument('--require-monthly-lot', action='append', default=[],
                        help='require this source Lot row key to finish before the month boundary')
    startup = parser.add_mutually_exclusive_group()
    startup.add_argument('--hint', type=Path, help='production schedule or a previous exact result')
    startup.add_argument('--generate-hint', action='store_true', help='run one production decode')
    startup.add_argument('--generate-ga-hint', action='store_true',
                         help='run the production scheduler with the supplied GA settings')
    startup.add_argument('--generate-campaign-hint', action='store_true',
                         help='generate a new recipe campaign dispatch from the raw input')
    args = parser.parse_args()
    if not math.isfinite(args.wall_seconds) or args.wall_seconds <= 0 or args.workers < 1:
        parser.error('wall-seconds and workers must be positive')
    has_hint = args.hint or args.generate_hint or args.generate_ga_hint or args.generate_campaign_hint
    if (args.mode in ('fixed-order', 'fixed-order-calendar', 'fixed-assignments', 'neighborhood') and not has_hint
            or args.strict_improve and not (has_hint or args.strict_reference)):
        parser.error('the selected restriction mode requires an incumbent source')
    if args.strict_reference and not args.strict_improve:
        parser.error('--strict-reference requires --strict-improve')
    if args.resource_order_template and (args.cp_order_template or args.group_neighborhood or not (
            args.mode == 'fixed-order-calendar' or (args.mode == 'neighborhood' and args.neighborhood_flexible_calendar))):
        parser.error('--resource-order-template requires fixed-order-calendar or a flexible dateline neighborhood')
    if args.fixed_template_operations and not args.resource_order_template:
        parser.error('--fixed-template-operations requires --resource-order-template')
    if args.out.exists():
        parser.error('--out already exists')
    if args.progress_jsonl and args.progress_jsonl.exists():
        parser.error('--progress-jsonl already exists')
    if args.progress_jsonl:
        args.progress_jsonl.parent.mkdir(parents=True, exist_ok=True)
    if args.cp_refinements and args.cp_encoding != 'lazy':
        parser.error('--cp-refinements requires --cp-encoding lazy')
    group = None
    if args.group_neighborhood:
        bottleneck, bridge, relief = args.group_chain or ('CP-A', 'CP-C', 'CP-B')
        group = dict(strategy=args.group_neighborhood, size=args.group_size,
                     window_hours=args.group_window_hours, bottleneck=bottleneck,
                     bridge=bridge, relief=relief, include_receivers=args.group_retime_receivers,
                     minimum_moves=args.group_minimum_moves)

    started = monotonic()
    payload = _read(args.input)
    data = payload.get('input', payload)
    options = _read(args.options) if args.options else payload.get('options', {})
    loaded = monotonic()
    strict_reference = None
    if args.strict_reference:
        reference_payload = _read(args.strict_reference)
        strict_reference = reference_payload.get('schedule', reference_payload)
        if not isinstance(strict_reference, dict):
            parser.error('the strict reference file contains no solution')
    hint = None
    source = 'none'
    if args.hint:
        provided = _read(args.hint)
        hint = provided.get('schedule', provided)
        if hint is None:
            parser.error('the provided hint file contains no solution')
        source = 'file'
    elif args.generate_hint:
        hint = _generate_hint(data, options)
        source = 'one-production-decode'
    elif args.generate_ga_hint:
        hint = generate_production_hint(data, options)
        source = 'fresh-production-scheduler'
    elif args.generate_campaign_hint:
        from exact_campaign_hint import generate_campaign_hint

        bottleneck, bridge, relief = args.group_chain or (None, None, None)
        hint = generate_campaign_hint(data, options, max_decodes=args.campaign_decodes,
                                      wall_seconds=args.wall_seconds * 0.65,
                                      profile=args.campaign_profile, bottleneck=bottleneck,
                                      bridge=bridge, relief=relief)
        source = 'fresh-recipe-campaign'
    prepared = monotonic()
    template = None
    if args.cp_order_template:
        template = {}
        for received in _read(args.cp_order_template):
            row = dict(received)
            key = row.pop('lotKey'), row.pop('opIndex')
            if key in template:
                parser.error('duplicate operation in the CP order template')
            template[key] = row
    resource_template = None
    if args.resource_order_template:
        template_payload = _read(args.resource_order_template)
        resource_template = template_payload.get('schedule', template_payload)
        if not isinstance(resource_template, dict):
            parser.error('the resource order template file contains no solution')
    partition = _read(args.proof_partition) if args.proof_partition else []
    neighborhood_selection = _read(args.neighborhood_selection) if args.neighborhood_selection else None
    fixed_template = (parse_neighborhood_selection({'cp': _read(args.fixed_template_operations)})['cp']
                      if args.fixed_template_operations else ())
    refinements = ([tuple(pair) for pair in _read(args.cp_refinements)['arcs']]
                   if args.cp_refinements and args.cp_refinements.is_file() else [])
    prepared = monotonic()
    remaining = args.wall_seconds - (prepared - started)

    def progress(event):
        with args.progress_jsonl.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(event, elapsedSeconds=monotonic() - started)) + '\n')

    def save_refinements(arcs):
        args.cp_refinements.parent.mkdir(parents=True, exist_ok=True)
        staged = args.cp_refinements.with_name(args.cp_refinements.name + '.tmp')
        writer = gzip.open if args.cp_refinements.suffix == '.gz' else open
        with writer(staged, 'wt', encoding='utf-8') as stream:
            json.dump({'arcs': list(dict.fromkeys([*refinements, *arcs]))}, stream)
        staged.replace(args.cp_refinements)

    if remaining > 0:
        response = solve_exact(data, options, wall_seconds=remaining, workers=args.workers,
                               hint=hint, mode=args.mode, neighborhood_size=args.neighborhood_size,
                               neighborhood_offset=args.neighborhood_offset,
                               neighborhood_window_hours=args.neighborhood_window_hours,
                               strict_improve=args.strict_improve,
                               required_monthly_lots=args.require_monthly_lot,
                               time_quantum_us=args.time_quantum_us, group_neighborhood=group,
                               neighborhood_flexible_calendar=args.neighborhood_flexible_calendar,
                               all_monthly=args.all_monthly,
                               neighborhood_fill_on_time=args.neighborhood_fill_on_time,
                               cp_order_template=template, partition=partition,
                               capacity_cut_mode=args.capacity_cuts, record_model_digest=args.record_model_digest,
                               cp_encoding=args.cp_encoding, progress=progress if args.progress_jsonl else None,
                               cp_refinements=refinements,
                               save_refinements=save_refinements if args.cp_refinements else None,
                               solver_presolve={'auto': None, 'on': True, 'off': False, 'light': 'light'}[
                                   args.solver_presolve],
                               bake_encoding=args.bake_encoding, compact_cards=args.compact_cards,
                               strict_reference=strict_reference, lazy_link_seconds=args.lazy_link_seconds,
                               resource_order_template=resource_template, neighborhood_selection=neighborhood_selection,
                               primary_only=args.primary_only, lot_symmetry=args.lot_symmetry,
                               release_order_symmetry=args.release_order_symmetry,
                               lazy_physical_arcs=args.lazy_physical_arcs, fixed_template_operations=fixed_template,
                               monthly_changeover_cap=args.monthly_changeover_cap,
                               monthly_type_regions=[item.split(',') for item in args.monthly_type_region],
                               monthly_type_card_capacity=args.monthly_type_card_capacity,
                               monthly_type_prefix_idle=args.monthly_type_prefix_idle,
                               monthly_type_grid_prefix=args.monthly_type_grid_prefix,
                               monthly_type_calendar_propagation=args.monthly_type_calendar_propagation,
                               monthly_type_owner_separation=args.monthly_type_owner_separation,
                               monthly_type_owner_chain=args.monthly_type_owner_chain,
                               monthly_type_propagate_owner_mounts=args.monthly_type_propagate_owner_mounts,
                               profile_owner_hints=_read(args.profile_owner_hints) if args.profile_owner_hints else None,
                               cp_reorder_machines=args.reorder_cp_machine)
    else:
        response = dict(schedule=None, stages=[], rank=None, mode=args.mode, optimal=False,
                        status='budget-exhausted-before-model')
    schedule = response['schedule']
    if schedule is not None:
        findings, wafers = inspect_run(dict(input=data, result=schedule))
        response['productionAudit'] = dict(
            completedWafers=wafers, hardViolations=[row for row in findings if row['code'].startswith('R')])
        completed, monthly, whole, last, occupied = response['rank']
        response['score'] = dict(completedWafers=completed, monthlyChangeovers=-monthly,
                                 wholeChangeovers=-whole, lastLotEndMs=-last, occupiedThroughMs=-occupied)
    response['timing'] = dict(inputSeconds=loaded-started, incumbentSeconds=prepared-loaded,
                              wallSeconds=monotonic()-started, wallBudget=args.wall_seconds,
                              incumbentSource=source)
    if args.generate_ga_hint:
        optimization = hint['optimization']
        response['productionIncumbent'] = {
            key: optimization.get(key) for key in ('algorithm', 'seed', 'evaluationBudget', 'totalDecodes')
        }
    elif args.generate_campaign_hint:
        response['campaignIncumbent'] = hint.get('campaignHint')
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with _open(args.out, 'wt') as stream:
        json.dump(response, stream, ensure_ascii=False, indent=None if args.out.suffix == '.gz' else 2,
                  allow_nan=False)
        stream.write('\n')
    if schedule is None:
        return 2
    return int(bool(response['productionAudit']['hardViolations']))


if __name__ == '__main__':
    sys.exit(main())
