"""Locate coherent step changes with independent discovery and confirmation rows.

The optional ``exclusion_intervals`` are inclusive slot ranges where the fan was
actually running (from a dispatch receipt).  Air temperature and relative
humidity readings inside those ranges are excluded from both discovery and
hold-out confirmation (and from scale estimation); the inbound cart weight
channel always keeps every reading, because weighing is unaffected by the fan.
"""
import numpy as np

from src.domain.numeric import matrix, number


SIGNALS = ("shed_air_c", "shed_rh_pct", "cart_inbound_kg")
# Channels disturbed by fan operation: air temperature and relative humidity.
FAN_MASKED_CHANNELS = ("shed_air_c", "shed_rh_pct")
FAN_MASK_CHANNEL_INDEX = tuple(SIGNALS.index(field) for field in FAN_MASKED_CHANNELS)
SCALE_FLOORS = np.array((0.35, 1.5, 2.0))
DETECTION_THRESHOLD = 3.4
CONFIRM_THRESHOLD = 2.7


def normalize_intervals(intervals):
    """Normalize inclusive slot ranges to sorted, merged ``{start_slot,stop_slot}``.

    Accepts mappings with ``start_slot/stop_slot`` (or ``start/stop``) and
    ``(start, stop)`` pairs.  Overlapping or touching ranges are merged.
    """
    raw = []
    for item in intervals or ():
        if isinstance(item, dict):
            lo = item.get("start_slot", item.get("start"))
            hi = item.get("stop_slot", item.get("stop"))
        else:
            lo, hi = item[0], item[1]
        if lo is None or hi is None:
            continue
        lo, hi = int(lo), int(hi)
        if lo < 1 or hi < 1 or lo > 99999 or hi > 99999 or lo > hi:
            raise ValueError(f"Fan interval slots must satisfy 1 <= start <= stop <= 99999, got ({lo}, {hi}).")
        raw.append((lo, hi))
    raw.sort()
    merged = []
    for lo, hi in raw:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return [{"start_slot": lo, "stop_slot": hi} for lo, hi in merged]


def fan_channel_validity(rows, intervals):
    """Boolean ``(n_rows, n_signals)`` mask; False marks fan-disturbed T/R rows."""
    valid = np.ones((len(rows), len(SIGNALS)), dtype=bool)
    masked_slots = fan_masked_slot_mask(rows, intervals)
    for channel in FAN_MASK_CHANNEL_INDEX:
        valid[masked_slots, channel] = False
    return valid


def fan_masked_slot_mask(rows, intervals):
    """Boolean array over rows marking slots covered by fan-on intervals."""
    masked_slots = np.zeros(len(rows), dtype=bool)
    if not intervals:
        return masked_slots
    slots = np.asarray([row["slot"] for row in rows], dtype=int)
    for interval in intervals:
        masked_slots |= (slots >= int(interval["start_slot"])) & (slots <= int(interval["stop_slot"]))
    return masked_slots


def _channel_contrast(left_block, right_block, left_row_mask, right_row_mask,
                      left_valid, right_valid):
    """Median level difference for one channel.

    Fan-masked rows are removed per channel.  When either half-window has no
    usable reading for that channel there is no evidence for it at this
    boundary, so the contrast contribution is exactly 0 (rather than treating
    an empty median as a zero-valued reading).
    """
    left_selected = left_row_mask & left_valid
    right_selected = right_row_mask & right_valid
    if not np.any(left_selected) or not np.any(right_selected):
        return 0.0
    return float(np.median(right_block[right_selected])) - float(np.median(left_block[left_selected]))


def contrasts(values, width, scout_mask, scales, valid=None):
    """Compute median-based cumulative level contrasts at possible boundaries."""
    if valid is None:
        valid = np.ones_like(values, dtype=bool)
    discovery = np.zeros_like(values)
    confirmation = np.zeros_like(values)
    for i in range(width, len(values) - width + 1):
        previous = slice(i - width, i)
        following = slice(i, i + width)
        left, right = values[previous], values[following]
        scout_left, scout_right = scout_mask[previous], scout_mask[following]
        holdout_left, holdout_right = ~scout_left, ~scout_right
        valid_left, valid_right = valid[previous], valid[following]
        for channel in range(values.shape[1]):
            discovery[i, channel] = _channel_contrast(
                left[:, channel], right[:, channel],
                scout_left, scout_right,
                valid_left[:, channel], valid_right[:, channel],
            )
            confirmation[i, channel] = _channel_contrast(
                left[:, channel], right[:, channel],
                holdout_left, holdout_right,
                valid_left[:, channel], valid_right[:, channel],
            )
    return discovery / scales, confirmation / scales


def estimate_scales(values, scout_mask, valid=None):
    """Robust per-channel MAD scale from consecutive scout-row differences."""
    scout_index = np.flatnonzero(scout_mask)
    scales = np.zeros(len(SIGNALS), dtype=float)
    for channel in range(len(SIGNALS)):
        if valid is None:
            steps = np.diff(values[scout_mask, channel])
        else:
            pair_ok = valid[scout_index[:-1], channel] & valid[scout_index[1:], channel]
            steps = (
                values[scout_index[1:], channel][pair_ok]
                - values[scout_index[:-1], channel][pair_ok]
            )
        if steps.size == 0:
            mad = 0.0
        else:
            mad = float(np.median(np.abs(steps - np.median(steps))))
        scales[channel] = max(1.4826 * mad, SCALE_FLOORS[channel])
    return scales


def peak_indices(scores, width):
    """Collapse nearby maxima by preferring the higher contrast first."""
    peaks = sorted(
        (int(i) for i in np.flatnonzero(scores >= DETECTION_THRESHOLD)),
        key=lambda i: (-scores[i], i),
    )
    accepted = []
    for i in peaks:
        if all(abs(previous - i) >= width for previous in accepted):
            accepted.append(i)
    return accepted


def shift_fields(rows, discovery, confirmation, index, radius):
    primary = int(np.argmax(np.abs(discovery[index])))
    confirmed = (
        np.linalg.norm(confirmation[index]) >= CONFIRM_THRESHOLD
        and abs(confirmation[index, primary]) >= 1.0
        and np.sign(discovery[index, primary]) == np.sign(confirmation[index, primary])
    )
    return {
        "boundary_slot": rows[index]["slot"],
        "window_start_slot": rows[index - radius]["slot"],
        "window_end_slot": rows[index + radius - 1]["slot"],
        "dominant_reading": SIGNALS[primary],
        "direction": int(np.sign(discovery[index, primary])),
        "confirmed": bool(confirmed),
        "confirmation_strength": number(np.linalg.norm(confirmation[index])),
    }


def evaluate(rows, params, exclusion_intervals=()):
    rows = sorted(rows, key=lambda row: row["slot"])
    slots = [row["slot"] for row in rows]
    if any(right != left + 1 for left, right in zip(slots, slots[1:])):
        raise ValueError("Shift slots must be integer readings at a fixed interval without gaps or duplicates.")
    width = params.window_slots
    if len(rows) < 3 * width:
        raise ValueError("Collect at least three change windows of regularly spaced observations.")
    intervals = normalize_intervals(exclusion_intervals)
    values = matrix(rows, SIGNALS)
    masked_slots = fan_masked_slot_mask(rows, intervals)
    valid = fan_channel_validity(rows, intervals)
    scout_mask = (np.arange(len(rows)) % 3) != 1
    scales = estimate_scales(values, scout_mask, valid if intervals else None)
    discovery, confirmation = contrasts(values, width, scout_mask, scales, valid)
    scores = np.linalg.norm(discovery, axis=1)

    shifts = {
        index: shift_fields(rows, discovery, confirmation, index, width)
        for index in peak_indices(scores, width)
    }
    confirmed_count = sum(event["confirmed"] for event in shifts.values())
    empty_fields = dict.fromkeys((
        "boundary_slot", "window_start_slot", "window_end_slot", "dominant_reading",
        "direction", "confirmation_strength"
    ))
    empty_fields["confirmed"] = False
    return {
        "metrics": {
            "holdout_confirmed_share": number(confirmed_count / len(shifts)) if shifts else 1.0,
            "candidate_boundary_count": len(shifts),
            "confirmed_boundary_count": confirmed_count,
        },
        "diagnostics": {
            "discovery_rows": int(scout_mask.sum()), "confirmation_rows": int((~scout_mask).sum()),
            "window_slots": width, "candidate_threshold": DETECTION_THRESHOLD, "confirmation_threshold": CONFIRM_THRESHOLD,
            "reading_scales": dict(zip(SIGNALS, map(number, scales))),
            "scoreable_slots": len(rows) - 2 * width + 1,
            "confirmed_boundaries": [shift for _, shift in sorted(shifts.items()) if shift["confirmed"]],
            **(
                {
                    "fan_masking": {
                        "masked_channels": list(FAN_MASKED_CHANNELS),
                        "excluded_intervals": intervals,
                        "masked_slot_count": int(masked_slots.sum()),
                        "weight_channel_retained": True,
                    }
                }
                if intervals else {}
            ),
        },
        "records": [
            {
                "id": row["id"], "slot": row["slot"], "change_score": number(scores[i]),
                "review": i in shifts, **shifts.get(i, empty_fields),
            }
            for i, row in enumerate(rows)
        ],
    }
