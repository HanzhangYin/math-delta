"""A small trusted computation. Model output is always data, never a program."""
from fractions import Fraction


def recurrence(query):
    """Find the shortest identified homogeneous recurrence on a prefix; test its suffix."""
    if not isinstance(query, dict) or query.get('op') != 'recurrence':
        return {'error': 'Unknown operation. Use recurrence.'}
    terms, hold = query.get('terms'), query.get('holdout')
    if (not isinstance(terms, list) or not 4 <= len(terms) <= 48
            or any(type(x) is not int or abs(x) > 10**18 for x in terms)
            or type(hold) is not int or not 1 <= hold <= len(terms) - 3):
        return {'error': 'Use 4..48 integers of magnitude at most 10^18. Reserve 1..n-3 terms.'}
    n = len(terms) - hold
    for d in range(1, min(n // 2, 8) + 1):
        rows = [[Fraction(terms[t-i-1]) for i in range(d)] + [Fraction(terms[t])]
                for t in range(d, n)]
        for i in range(d):
            pivot = next((j for j in range(i, len(rows)) if rows[j][i]), None)
            if pivot is None:
                break
            rows[i], rows[pivot] = rows[pivot], rows[i]
            rows[i] = [v / rows[i][i] for v in rows[i]]
            for j, row in enumerate(rows):
                if j != i and row[i]:
                    rows[j] = [x-row[i]*y for x, y in zip(row, rows[i])]
        else:
            if any(row[-1] for row in rows[d:]):
                continue
            coeff = [row[-1] for row in rows[:d]]
            failures = [t for t in range(n, len(terms))
                        if sum(c * terms[t-i-1] for i, c in enumerate(coeff)) != terms[t]]
            return {'coefficients_most_recent_first': list(map(str, coeff)), 'prefix_length': n,
                    'tested_suffix_length': hold, 'failed_indices_zero_based': failures,
                    'scope': 'Exact fit on supplied data only. Input terms and any general law are unverified.'}
    return {'scope': 'No unique consistent recurrence of order 1..min(8, floor(prefix_length/2)).'}
