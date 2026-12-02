"""Host/cycle clock mapping from heartbeat anchors.

Each anchor pairs a robot cycle timestamp (``cycle_us``) with the host
monotonic send and receive brackets (``host_send_ns``/``host_receive_ns``)
and the bridge sequence number (``seq``) that produced it. The mapping is
interpolated only between *neighboring valid* anchors; it never extrapolates
beyond the anchored interval and never subtracts raw clock domains.

Validity rules (any violation drops the offending anchor and every anchor
after it, because a paused/backward clock invalidates the tail):

* round-trip time ``host_receive_ns - host_send_ns`` must be <= 100 ms;
* host receive time must strictly advance;
* robot cycle time must strictly advance;
* the gap between neighboring host receive times must be <= 2 s.

Estimated uncertainty combines half the round-trip time, the residual of the
linear fit used for interpolation, and the robot cycle quantization. The full
host bracket is always returned alongside the estimate.
"""
from __future__ import annotations

import bisect

from .workspace import OperationError

MAX_RTT_NS = 100_000_000
MAX_GAP_NS = 2_000_000_000
# Robot cycle timestamps are microseconds; quantization is one microsecond.
CYCLE_QUANTIZATION_NS = 1_000


def _is_int(value):
    return type(value) is int


def _valid_anchor(anchor):
    if not isinstance(anchor, dict):
        return False
    if not all(_is_int(anchor.get(k)) for k in ("cycle_us", "host_send_ns", "host_receive_ns", "seq")):
        return False
    if anchor["host_receive_ns"] <= anchor["host_send_ns"]:
        return False
    return True


class ClockMap:
    """Interpolate host<->cycle time using only neighboring valid anchors."""

    def __init__(self, anchors):
        self._cycle = []
        self._send = []
        self._recv = []
        self._end = []
        self._seq = []
        self._invalid = 0
        previous_recv = None
        previous_cycle = None
        for anchor in anchors or ():
            if not _valid_anchor(anchor):
                self._invalid += 1
                continue
            rtt = anchor["host_receive_ns"] - anchor["host_send_ns"]
            cycle = anchor["cycle_us"]
            recv = anchor["host_receive_ns"]
            if rtt > MAX_RTT_NS:
                self._invalid += 1
                break
            if previous_recv is not None:
                if recv <= previous_recv or cycle <= previous_cycle:
                    # Paused or backward clock: the tail is untrustworthy.
                    self._invalid += 1
                    break
                if recv - previous_recv > MAX_GAP_NS:
                    self._invalid += 1
                    break
            self._cycle.append(cycle)
            self._send.append(anchor["host_send_ns"])
            self._recv.append((anchor["host_send_ns"] + recv) // 2)
            self._end.append(recv)
            self._seq.append(anchor["seq"])
            previous_recv = recv
            previous_cycle = cycle

    def __len__(self):
        return len(self._cycle)

    @property
    def valid(self):
        return len(self._cycle) >= 2

    def quality(self):
        """Summarize anchor coverage and the worst-case estimated uncertainty."""
        count = len(self._cycle)
        if count == 0:
            return {"valid": False, "anchor_count": 0, "invalid_anchor_count": self._invalid,
                    "span_cycle_us": None, "span_host_ns": None,
                    "max_rtt_ns": None, "max_gap_ns": None, "uncertainty_us": None}
        rtts = [self._end[i] - self._send[i] for i in range(count)]
        gaps = [self._recv[i] - self._recv[i - 1] for i in range(1, count)]
        residuals = [self._residual(i) for i in range(count)]
        worst = max(self._uncertainty(i) for i in range(count))
        return {"valid": self.valid, "anchor_count": count, "invalid_anchor_count": self._invalid,
                "span_cycle_us": [self._cycle[0], self._cycle[-1]],
                "span_host_ns": [self._recv[0], self._recv[-1]],
                "max_rtt_ns": max(rtts), "max_gap_ns": max(gaps) if gaps else 0,
                "max_residual_ns": max(residuals),
                "uncertainty_us": worst / 1000.0}

    def _bracket(self, index):
        return {"host_send_ns": self._send[index], "host_receive_ns": self._end[index],
                "cycle_us": self._cycle[index], "seq": self._seq[index]}

    def _residual(self, index):
        """Residual (ns) of anchor ``index`` from the line through its neighbors.

        End anchors have no two-sided neighbors and use zero residual; their
        uncertainty is dominated by the round-trip half and quantization.
        """
        count = len(self._cycle)
        if index == 0 or index == count - 1:
            return 0.0
        x0, x1, x2 = self._recv[index - 1], self._recv[index], self._recv[index + 1]
        y0, y1, y2 = self._cycle[index - 1], self._cycle[index], self._cycle[index + 1]
        # Linear interpolation of cycle at x1 from neighbors, in ns.
        if x2 == x0:
            return 0.0
        predicted_ns = (y0 + (y2 - y0) * (x1 - x0) / (x2 - x0)) * 1000.0
        return abs(y1 * 1000.0 - predicted_ns)

    def _uncertainty(self, index):
        rtt = self._end[index] - self._send[index]
        return 0.5 * rtt + self._residual(index) + CYCLE_QUANTIZATION_NS

    def _bracket_for_query(self, host_ns=None, cycle_us=None):
        """Return (left_index, right_index, fraction) for a query, or None."""
        count = len(self._cycle)
        if count < 2:
            return None
        if host_ns is not None:
            if host_ns < self._recv[0] or host_ns > self._recv[-1]:
                return None
            # Locate the neighboring receive bracket.
            right = bisect.bisect_left(self._recv, host_ns)
            if right == 0:
                return (0, 0, 0.0)
            if right >= count:
                return (count - 1, count - 1, 0.0)
            left = right - 1
            span = self._recv[right] - self._recv[left]
            fraction = (host_ns - self._recv[left]) / span if span else 0.0
            return (left, right, fraction)
        if cycle_us is not None:
            if cycle_us < self._cycle[0] or cycle_us > self._cycle[-1]:
                return None
            right = bisect.bisect_left(self._cycle, cycle_us)
            if right == 0:
                return (0, 0, 0.0)
            if right >= count:
                return (count - 1, count - 1, 0.0)
            left = right - 1
            span = self._cycle[right] - self._cycle[left]
            fraction = (cycle_us - self._cycle[left]) / span if span else 0.0
            return (left, right, fraction)

    def at_host(self, host_ns):
        """Map a host monotonic nanosecond timestamp to robot cycle microseconds.

        Returns ``None`` when ``host_ns`` lies outside the anchored interval
        (no extrapolation). Otherwise returns a dict with the estimated
        ``cycle_us``, the ``uncertainty_us`` estimate, the full bracketing
        anchors and the interpolation fraction.
        """
        if not _is_int(host_ns):
            raise OperationError("INVALID_ARGUMENT", "host_ns must be an integer")
        bracket = self._bracket_for_query(host_ns=host_ns)
        if bracket is None:
            return None
        left, right, fraction = bracket
        if left == right:
            cycle = float(self._cycle[left])
            uncertainty = self._uncertainty(left)
        else:
            c0, c1 = self._cycle[left], self._cycle[right]
            cycle = c0 + (c1 - c0) * fraction
            # Interpolated estimate shares the worse neighbor bracket.
            uncertainty = max(self._uncertainty(left), self._uncertainty(right))
        return {"cycle_us": cycle, "uncertainty_us": uncertainty / 1000.0,
                "basis": "interpolated_neighbors" if left != right else "anchor",
                "host_ns": host_ns, "fraction": fraction,
                "left": self._bracket(left), "right": self._bracket(right)}

    def at_cycle(self, cycle_us):
        """Map a robot cycle timestamp (microseconds) to host monotonic ns.

        Returns ``None`` outside the anchored interval (no extrapolation).
        Otherwise returns the estimated ``host_ns``, ``uncertainty_us`` and
        the full bracketing anchors.
        """
        if not _is_int(cycle_us):
            raise OperationError("INVALID_ARGUMENT", "cycle_us must be an integer")
        bracket = self._bracket_for_query(cycle_us=cycle_us)
        if bracket is None:
            return None
        left, right, fraction = bracket
        if left == right:
            host = float(self._recv[left])
            uncertainty = self._uncertainty(left)
        else:
            h0, h1 = self._recv[left], self._recv[right]
            host = h0 + (h1 - h0) * fraction
            uncertainty = max(self._uncertainty(left), self._uncertainty(right))
        return {"host_ns": host, "uncertainty_us": uncertainty / 1000.0,
                "basis": "interpolated_neighbors" if left != right else "anchor",
                "cycle_us": cycle_us, "fraction": fraction,
                "left": self._bracket(left), "right": self._bracket(right)}