"""Integer feasibility of the joint recipe cover below a monthly threshold."""
from hashlib import sha256
import json
from math import isfinite
from time import monotonic

from exact_joint_changeover_bound import _Cover, _MEMORY_LIMIT, _Row, _SCOPE


def _threshold_model(data, threshold, period_days):
    if type(threshold) is not int or threshold < 0:
        raise ValueError('Monthly changeover threshold must be a nonnegative integer')
    if type(period_days) is not int or period_days <= 0:
        raise ValueError('Checkpoint period must be a positive integer')
    cover = _Cover(data, period_days)
    profile = cover.stats()
    threshold_row = _Row(False, threshold - cover.offset,
                         tuple((index, 1) for index in range(len(cover.activations))))
    full_signature = (profile['modelSha256'], threshold_row.rhs, threshold_row.terms, 'integral')
    model_hash = sha256(json.dumps(full_signature).encode()).hexdigest()
    return cover, threshold_row, {
        **profile, 'coverModelSha256': profile['modelSha256'], 'modelSha256': model_hash,
        'rows': profile['rows'] + 1,
        'nonzeros': profile['nonzeros'] + len(threshold_row.terms),
        'estimatedModelBytes': profile['estimatedModelBytes'] + 512 + 320 * len(threshold_row.terms),
        'inputSha256': cover.input_sha256, 'scope': _SCOPE, 'periodDays': period_days,
        'requiredMonthlyWafers': cover.wafers, 'threshold': threshold,
        'fixedStateAndFreeAllowanceOffset': cover.offset,
    }


def _rows(cover, threshold_row):
    yield from cover.rows()
    yield threshold_row


def _native_model(cover, threshold_row, model_type):
    model = model_type()
    for upper in cover.upper:
        model.variables.add(domain=[0, upper])
    for row in _rows(cover, threshold_row):
        linear = model.constraints.add().linear
        for column, coefficient in row.terms:
            linear.vars.append(column)
            linear.coeffs.append(coefficient)
        linear.domain.extend((row.rhs if row.equality else -(2**63), row.rhs))
    return model


def _check_assignment(cover, threshold_row, values):
    if len(values) != len(cover.upper) or any(
        type(value) is not int or not 0 <= value <= upper
        for value, upper in zip(values, cover.upper)
    ):
        raise ValueError('Invalid integer cover assignment')
    for index, row in enumerate(_rows(cover, threshold_row)):
        activity = sum(coefficient * values[column] for column, coefficient in row.terms)
        if (activity != row.rhs if row.equality else activity > row.rhs):
            raise ValueError(f'Integer cover assignment violates row {index}')
    activations = sum(values[:len(cover.activations)])
    return {'validRelaxedAssignment': True, 'activatedNewMachineRecipes': activations,
            'relaxationChangeoverCost': activations + cover.offset}


def check_integer_changeover_assignment(data, certificate):
    """Rebuild and verify a feasible integer assignment using only Python."""
    cover, limit, info = _threshold_model(data, certificate['threshold'], certificate['periodDays'])
    if (certificate['modelSha256'] != info['modelSha256']
            or certificate['inputSha256'] != info['inputSha256']):
        raise ValueError('Integer assignment belongs to a different input, window set or threshold')
    return _check_assignment(cover, limit, certificate['values'])


def joint_integer_changeover_threshold(data, *, threshold, period_days=7, wall_seconds=15, memory_mib=512,
                                       linearization_level=1, progress=None):
    """Test whether the integer relaxation permits the requested threshold.

    No schedule solver is called. Each group count is integral, so the
    assignments count individual operations, with identical operations
    compressed. Every original full-delivery schedule at or below the
    threshold projects into this feasibility model. A feasible assignment
    in the relaxation leaves the production-wide bound unchanged.
    """
    if not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('Wall budget must be positive and finite')
    if type(memory_mib) is not int or not 1 <= memory_mib <= 512:
        raise ValueError('Integer threshold memory budget must be at most 512 MiB')
    if type(linearization_level) is not int or not 0 <= linearization_level <= 2:
        raise ValueError('Linearization level must be 0, 1, or 2')
    started = monotonic()
    cover, limit, info = _threshold_model(data, threshold, period_days)
    result = {
        **info, 'wallBudget': wall_seconds, 'solverMemoryLimitMiB': memory_mib,
        'monthlyChangeoversLowerBound': info['analyticCoverLowerBound'],
        'provedNoOriginalScheduleAtOrBelowThreshold': False,
    }

    def done(status):
        result.update(status=status, wallSeconds=monotonic() - started)
        return result

    if threshold < info['analyticCoverLowerBound']:
        result['provedNoOriginalScheduleAtOrBelowThreshold'] = True
        return done('ANALYTIC_INFEASIBLE')
    if info['estimatedModelBytes'] > min(_MEMORY_LIMIT, memory_mib * 2**20):
        return done('MODEL_SIZE_GUARD')
    if progress is not None:
        progress(dict(result, status='NATIVE_NOT_COMPLETED', nativePhase='building-model'))

    # Direct protobuf construction avoids loading pandas and numpy for linear rows.
    from ortools import __version__ as ortools_version
    from ortools.sat import cp_model_pb2, sat_parameters_pb2
    from ortools.sat.python import cp_model_helper

    model = _native_model(cover, limit, cp_model_pb2.CpModelProto)
    result['nativeModelSha256'] = sha256(model.SerializeToString(deterministic=True)).hexdigest()
    result['modelSeconds'] = monotonic() - started
    remaining = wall_seconds - result['modelSeconds']
    if remaining <= 0:
        return done('BUILD_BUDGET_EXHAUSTED')

    result['solverParameters'] = {
        'num_workers': 1, 'random_seed': 0, 'symmetry_level': 0,
        'linearization_level': linearization_level,
        'max_time_in_seconds': remaining, 'max_memory_in_mb': memory_mib,
    }
    result['solverVersion'] = ortools_version
    solver = cp_model_helper.SolveWrapper()
    solver.set_parameters(sat_parameters_pb2.SatParameters(**result['solverParameters']))
    if progress is not None:
        progress(dict(result, status='NATIVE_NOT_COMPLETED', nativePhase='before-search'))
    search_started = monotonic()
    response = solver.solve(model)
    result.update(searchSeconds=monotonic() - search_started, branches=response.num_branches,
                  solverWallSeconds=response.wall_time, solutionInfo=response.solution_info)
    if response.status == cp_model_pb2.INFEASIBLE:
        result['provedNoOriginalScheduleAtOrBelowThreshold'] = True
        result['monthlyChangeoversLowerBound'] = max(result['monthlyChangeoversLowerBound'], threshold + 1)
    elif response.status in (cp_model_pb2.OPTIMAL, cp_model_pb2.FEASIBLE):
        values = list(response.solution)
        check = _check_assignment(cover, limit, values)
        result['integerAssignment'] = {
            'inputSha256': info['inputSha256'], 'modelSha256': info['modelSha256'],
            'threshold': threshold, 'periodDays': period_days, 'values': values,
        }
        result['arithmeticReplay'] = check
    return done(cp_model_pb2.CpSolverStatus.Name(response.status))
