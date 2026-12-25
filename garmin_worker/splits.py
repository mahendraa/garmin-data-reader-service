from . import fit_min


def fit_splits(fit_bytes):
    """Per-km split seconds from FIT record samples; the tail after the last full km is ignored."""
    msgs = fit_min.parse_fit(fit_bytes)
    samples = [(fit_min.FIT_EPOCH + m[fit_min.F_TIMESTAMP], m[5] / 100.0) for g, m in msgs
               if g == fit_min.MSG_RECORD and isinstance(m.get(fit_min.F_TIMESTAMP), int) and m.get(5) is not None]
    return [s for s in fit_min.km_splits(samples) if 0 < s < 10000]
