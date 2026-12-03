"""Bound carried-state capacity after the last job of an entire same-owner wave."""

from exact_changeover_bound import _merged
from exact_profile_prefix_idle import maximum_prefix_idle
from exact_saturated_shared_capacity import RECIPE_PREP


def earliest_volume_finish(fixed, movable, volume, earliest=0):
    """Bound a serialized workload around necessary nonoverlapping occupancy."""
    if volume <= 0:
        return earliest
    if earliest:
        shifted = [(first-earliest,end-earliest) for first,end in fixed]
        windows = [(first-earliest,last-earliest,duration) for first,last,duration in movable]
        return earliest+earliest_volume_finish(shifted, windows, volume)
    certain = [*fixed, *((latest, earliest+duration) for earliest, latest, duration in movable)]
    stopped = _merged((max(0, first), end) for first, end in certain if end > max(0, first))
    clock = 0
    remaining = volume
    for first, end in stopped:
        open_time = first-clock
        if open_time >= remaining:
            break
        remaining -= open_time
        clock = end
    lower = clock+remaining
    fixed = _merged((max(0, first), end) for first,end in fixed if end > max(0, first))

    def occupied(span, stop):
        return max(0,min(stop,span[1])-max(0,span[0]))

    def minimum_busy(stop):
        reserved = sum(occupied(span,stop) for span in fixed)
        return reserved+sum(min(occupied((first,first+duration),stop),occupied((last,last+duration),stop))
                            for first,last,duration in movable)

    upper = volume+sum(end-first for first,end in fixed)+sum(length for _,_,length in movable)
    # A short prefix can be rejected even if an earlier value of this relaxed
    # availability was larger. Actual cumulative work cannot decrease.
    while upper-lower > 1:
        stop = (upper+lower)//2
        if stop-minimum_busy(stop) < volume:
            lower = stop
        else:
            upper = stop
    return lower


def late_wave_anchor(*, source_routes, jobs, domains, device_type, new_pair, carried_recipe,
                     possible_carriers, earliest, origin, fixed, movable, regions, quantum,
                     initial_card_mounts=None):
    """Test a forced ordered same-owner pair using every possible last wave job.

    All source jobs here are mandatory at full monthly delivery. ``domains``
    comes from the same replay as each region's charged processing. The caller
    must have proved one novel owner per recipe/type and an unbroken known
    carry for the retained initial state. Region records provide capacity slack
    and the already charged loss for this particular carried recipe/type.
    """
    if not regions:
        raise ValueError('A late-wave anchor requires a nonempty regional capacity comparison')
    first, second = new_pair
    work = {name: [] for name in (*new_pair, carried_recipe)}
    for key, operation in jobs.items():
        if operation.recipe in work and domains[key] <= device_type:
            work[operation.recipe].append(key)
    if not all(work.values()):
        return None
    if not any(left[0] == right[0] and left[1] < right[1] for left in work[first] for right in work[second]):
        return None
    common = set.intersection(*(domains[key] for key in work[first]+work[second]))
    if not common:
        return dict(reason='no-common-machine', orderedPair=list(new_pair), excluded=True)
    waves, second_jobs, carried_jobs = {}, set(work[second]), set(work[carried_recipe])
    for lot, _, _, route in source_routes:
        elapsed, previous = 0, []
        for index, (_, _, duration) in enumerate(route):
            key = lot, index
            if key in carried_jobs:
                for old, finish in previous:
                    waves.setdefault(old, (key, elapsed-finish))
            if key in second_jobs:
                previous.append((key, elapsed+duration))
            elapsed += duration
    if not waves:
        return None
    first_volume = sum(jobs[key].duration for key in work[first])
    wave_volume = sum(jobs[key].duration for key in waves)
    proofs = []
    for owner in sorted(common):
        hard, windows = fixed[owner], movable.get(owner, ())
        mounting = (initial_card_mounts or {}).get(owner, 0)
        first_finish = earliest_volume_finish(hard, windows, first_volume+RECIPE_PREP+mounting)
        released_work = {}
        for job in work[first]:
            clock = earliest[job][owner]-origin
            released_work[clock] = released_work.get(clock, 0)+jobs[job].duration
        backlog = 0
        for clock, duration in sorted(released_work.items(), reverse=True):
            backlog += duration
            first_finish = max(first_finish, earliest_volume_finish(hard, windows, backlog, clock))
        finish = max(earliest_volume_finish(hard, windows, first_volume+wave_volume+2*RECIPE_PREP+mounting),
                     earliest_volume_finish(hard, windows, wave_volume+RECIPE_PREP, first_finish))
        for last, (target, lag) in sorted(waves.items()):
            base_ready = finish+lag
            carriers = (possible_carriers & domains[target]) - {owner}
            for carrier in sorted(carriers):
                rows = []
                minimum = max(base_ready, earliest[target][carrier]-origin)
                for region, remaining, previous_charge in regions:
                    supply = [(minimum if key==target else clock[carrier]-origin, jobs[key].duration)
                              for key, clock in earliest.items()
                              if jobs[key].recipe == carried_recipe and carrier in clock and domains[key] <= region]
                    proof = maximum_prefix_idle(fixed[carrier], movable.get(carrier, ()), supply,
                                                minimum+jobs[target].duration)
                    increment = max(0, proof['idleLowerMs']//quantum*quantum-previous_charge)
                    rows.append(dict(region=sorted(region), remainingMs=remaining, alreadyChargedMs=previous_charge,
                                     additionalLossMs=increment, **proof))
                proofs.append(dict(assumedOwner=owner, lastWaveOperation=list(last), carriedOperation=list(target),
                                   carriedMachine=carrier, firstRecipeEndsAtMs=first_finish, commonOwnerWorkEndsAtMs=finish,
                                   carriedReadyLowerMs=minimum, earliestHeldCompletionMs=minimum+jobs[target].duration,
                                   regions=rows, excludes=any(row['additionalLossMs']>row['remainingMs'] for row in rows)))
    return dict(reason='late-wave-carried-capacity', orderedPair=list(new_pair), carriedRecipe=carried_recipe,
                firstRecipeWorkMs=first_volume, waveWorkMs=wave_volume, waveOperationCount=len(waves),
                ownerCandidates=sorted(common), branches=proofs,
                excluded=all(proof['excludes'] for proof in proofs),
                minimumPrefixLossMs=min((min(row['idleLowerMs'] for row in proof['regions']) for proof in proofs), default=None))
