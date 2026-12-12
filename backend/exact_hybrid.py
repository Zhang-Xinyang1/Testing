"""Evolve dispatch policies, protect complete schedules and optimise them with CP-SAT."""

from dataclasses import dataclass
from math import isfinite
import multiprocessing as mp
from random import Random
from statistics import median
from time import monotonic

from diagnostics import inspect_run
from exact_campaign_hint import TRIALS, _prepare_campaign
from exact_hint import generate_production_hint
from genetic import Chromosome, _crossover, _directed_moves, _mutate, schedule_feedback
from optimizer import _month_end_policy, overall_objective
from scheduler import apply_cp_delivery_stages, input_fingerprint, make_json_safe, simulate
from server_core import PRODUCTION_OPTIONS


# First reproduce the production r2 order. Each profile resolves physical equipment
# and cards from the current input, including WIP, reservations and denied recipes.
SEEDS = ('directional-continuity', 'directional-homes-feed', 'directional-low-hold-close',
         'directional-homes-balanced', 'directional-homes-close-early', 'directional-homes-close',
         'open-campaign', 'capacity-feed')
PROFILES = {trial.name: trial for trial in TRIALS}


@dataclass
class _Parent:
    label: str
    policy: dict
    window: float
    schedule: dict
    rank: tuple

    def genes(self):
        p = self.policy
        biases = [tuple(sorted(p.get(k, {}).items())) for k in ('productBias', 'recipeBias', 'operationBias')]
        return Chromosome(p['workWeight'], p['tailWeight'], p['recipeAffinity'], p['stageWeight'],
                          self.window, p['holdHours'], *biases, p.get('matchTolerance'))


def _offspring(parents, windows, rng, generation):
    """Cross dispatch controls and lot-wise priorities. Never splice timed tasks."""
    first, second = parents[0], parents[-1]
    if generation in (0, 1):
        alternative = second.schedule if generation else None
        policy = _month_end_policy(first.schedule, first.policy, alternative) or dict(first.policy)
        policy['holdHours'] = 0
        return policy, first.window, ('month-end', 'cross-policy')[generation]
    feedback = schedule_feedback(first.schedule)
    chrom = first.genes()
    moves = list(_directed_moves(chrom, feedback))
    if generation == 3 and moves:
        targeted = next((move for move in moves if move[0].startswith('relieve-cp-queue:')), moves[0])
        child = targeted[1]
        kind = 'directed-mutation'
    else:
        available = feedback.weak_products, tuple(sorted(first.policy['recipeBias'])), feedback.delayed_ops
        child = _mutate(_crossover(chrom, second.genes(), rng), available, windows, rng)
        kind = 'crossover-mutation'
    # Retain the leading parent's compatible group assignments and month-end rules.
    return dict(first.policy, **child.policy()), child.window, kind


def _repair(data, options, policy, window):
    settings = dict(options, bakeWindowHours=window, _captureDecodedContext=True,
                    _reassignCpAfterDecode=False, _reassignCpBlocksAfterDecode=True, explainChanges=True)
    plan = simulate(data, settings, policy)
    context = plan.pop('_decodedContext')
    plan['optimization'] = dict(algorithm='campaign-ga', selectedPlanStage='campaign',
                                objective=settings['optimizationObjective'])
    plan['trials'] = []
    plan = apply_cp_delivery_stages(plan, context, settings)
    # Successful repairs render a new schedule, including a fresh changeover report.
    plan['changeovers']['inputSha256'] = input_fingerprint(data)
    return make_json_safe(plan)


def _bounded(function, args, seconds):
    # The production GA and graph repair have evaluation budgets, not deadlines.
    # A single disposable worker prevents either phase from consuming the CP reserve.
    deadline = monotonic() + seconds
    with mp.get_context('spawn').Pool(1) as pool:
        job = pool.apply_async(function, args)
        return job.get(timeout=max(0, deadline - monotonic()))


def _score(rank):
    wafers, monthly, whole, finish, occupied = rank
    return dict(completedWafers=wafers, monthlyChangeovers=-monthly, wholeChangeovers=-whole,
                lastLotEndMs=-finish, occupiedThroughMs=-occupied)


class _Search:
    def __init__(self, data, options, wall_seconds):
        self.start = monotonic()
        self.deadline = self.start + wall_seconds
        self.options = dict(PRODUCTION_OPTIONS, **(options or {}))
        self.options.update(algorithm='ga', optimizationObjective=PRODUCTION_OPTIONS['optimizationObjective'])
        self.campaign = _prepare_campaign(data, self.options)
        self.records = []
        self.parents = []
        self.decode_times = []
        self.best = self.best_rank = self.selected = None
        self.proof_scope = 'audited-candidates'
        self.stages = []
        self.proven = False

    def left(self):
        return self.deadline - monotonic()

    def consider(self, label, plan, *, cp=None, **details):
        row = dict(source=label, **details)
        self.records.append(row)
        if cp is not None:
            row.update(mode=cp['mode'], scope=cp['boundScope'], scopedOptimal=cp['optimal'],
                       statuses=[stage['status'] for stage in cp['stages']])
        if plan is None:
            row.update(accepted=False, reason='no-solution')
            return None
        if plan.get('changeovers', {}).get('inputSha256') != self.campaign.fingerprint:
            row.update(accepted=False, reason='input-mismatch')
            return None
        findings, wafers = inspect_run(dict(input=self.campaign.data, result=plan))
        hard = [item['code'] for item in findings if item['code'].startswith('R')]
        rank = overall_objective(plan)
        ok = not hard and not plan['metrics']['unscheduledLots'] and rank[0] == wafers
        row.update(accepted=ok, score=_score(rank), hardViolations=hard)
        if not ok:
            return None
        if self.best is None or rank > self.best_rank or (rank == self.best_rank and cp is not None):
            self.best, self.best_rank, self.selected = plan, rank, label
            self.stages = cp['stages'] if cp else []
            self.proven = bool(cp and cp['mode'] == 'full' and cp['optimal'])
            self.proof_scope = cp['boundScope'] if self.proven else 'audited-candidates'
        return rank

    def decode(self, label, policy, window, **details):
        start = monotonic()
        c = self.campaign
        plan = simulate(c.data, dict(c.settings, bakeWindowHours=window), policy)
        plan['changeovers']['inputSha256'] = c.fingerprint
        rank = self.consider(label, plan, bakeWindowHours=window, **details)
        self.decode_times.append(monotonic() - start)
        if rank is not None:
            self.parents.append(_Parent(label, policy, window, plan, rank))
            self.parents.sort(key=lambda item: item.rank, reverse=True)
            del self.parents[2:]
            return plan

    def refine(self, label, hint, seconds, mode='fixed-order'):
        if hint is None or seconds <= 0:
            return
        from exact_scheduler import solve_exact

        try:
            cp = solve_exact(self.campaign.data, self.options, hint=hint, workers=1,
                             wall_seconds=seconds, mode=mode, neighborhood_size=3,
                             neighborhood_fill_on_time=(mode == 'neighborhood'))
            self.consider(label, cp['schedule'], cp=cp)
        except ValueError as exc:
            # Some valid dispatches cannot be used as exact-model hints.
            self.records.append(dict(source=label, accepted=False, reason=str(exc)))

    def optional(self, label, function, args, seconds):
        try:
            plan = _bounded(function, args, seconds)
        except mp.TimeoutError:
            self.records.append(dict(source=label, accepted=False, reason='time-limit'))
            return None
        except (ValueError, RuntimeError, OSError) as exc:
            self.records.append(dict(source=label, accepted=False, reason=str(exc)))
            return None
        if self.consider(label, plan) is not None:
            return plan

    def run(self):
        c = self.campaign
        first = self.decode(SEEDS[0], *c.dispatch(PROFILES[SEEDS[0]]))
        decode = max(.025, self.decode_times[0])
        before = monotonic()
        self.refine('r2-cp', first, min(self.left(), max(12, 5 * decode)))
        reserve = max(.25, 1.5 * (monotonic() - before), 2 * decode)
        # Include the unchanged production GA when its expected cost fits comfortably.
        # Without a bottleneck chain it is particularly useful for reducing setups.
        ga_estimate = max(2, decode * (25 + self.options['evaluationBudget']))
        dispatch_reserve = (26 if c.direction else 8) * decode
        allowance = self.left() - reserve - dispatch_reserve
        if allowance > ga_estimate:
            allowance = min(allowance, max(8, ga_estimate * 1.35))
            ga = self.optional('production-ga', generate_production_hint, (c.data, self.options), allowance)
            if ga is not None and self.left() > reserve:
                self.refine('production-ga-cp', ga, min(self.left() - reserve, reserve * 2))

        rng = Random(self.options['seed'])
        for i in range(1, len(SEEDS) + 5):
            cost = max(.025, median(self.decode_times))
            # Keep enough time for a protected delivery pass and a final retiming.
            if self.left() <= reserve + cost * (6 if i >= 6 else 1.3):
                break
            if i < len(SEEDS):
                label = SEEDS[i]
                self.decode(label, *c.dispatch(PROFILES[label]))
            elif self.parents:
                policy, window, kind = _offspring(self.parents, tuple(c.waits.values()), rng, i - len(SEEDS))
                self.decode(f'{kind}-{i}', policy, window, parents=[item.label for item in self.parents])

        repair_cost = max(1, 2 * median(self.decode_times))
        for parent in self.parents:
            if self.left() <= reserve + repair_cost:
                break
            before = monotonic()
            self.optional('delivery-' + parent.label, _repair,
                          (c.data, self.options, parent.policy, parent.window),
                          self.left() - reserve)
            # Spend spare time on a second distinct elite only if a full pass still fits.
            if self.parents[0].rank == self.parents[-1].rank:
                break
            repair_cost = 1.25 * (monotonic() - before)
        if self.best is not None and self.selected not in ('r2-cp', 'production-ga-cp') and self.left() > .05:
            self.refine('elite-cp', self.best, self.left())
        if (self.best and len(self.best['lots']) <= 12 and len(self.best['cpTasks']) <= 16
                and self.left() > .5):
            self.refine('full-cp', self.best, min(5, self.left()), mode='full')
        elif (self.best and len(self.best['lots']) <= 60 and len(self.best['cpTasks']) <= 120
              and self.left() > max(2, reserve)):
            self.refine('neighborhood-cp', self.best, min(8, self.left()), mode='neighborhood')
        elapsed = monotonic() - self.start
        result = dict(schedule=None, mode='hybrid', stages=self.stages, rank=self.best_rank,
                      inputSha256=c.fingerprint, optimal=self.proven,
                      boundScope=self.proof_scope,
                      hybridSearch=dict(selected=self.selected, seed=self.options['seed'],
                                        decodes=len(self.decode_times), candidates=self.records),
                      timing=dict(wallSeconds=elapsed, wallBudget=self.deadline-self.start,
                                  incumbentSource=self.selected))
        if self.best is None:
            return dict(result, status='no-audited-solution')
        plan = make_json_safe(self.best)
        plan.setdefault('optimization', dict(algorithm='campaign-ga'))
        plan['optimization']['hybridSource'] = self.selected
        plan['runMs'] = round(elapsed * 1000)
        result.update(schedule=plan, score=_score(self.best_rank),
                      productionAudit=dict(completedWafers=self.best_rank[0], hardViolations=[]),
                      status='OPTIMAL' if self.proven else 'FEASIBLE')
        return result


def solve_hybrid(data, options=None, *, wall_seconds=180):
    """Solve one fresh production input under a shared wall-time budget."""
    if not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('求解时间须为正且有限')
    return _Search(data, options, wall_seconds).run()
