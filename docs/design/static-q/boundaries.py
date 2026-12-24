"""Hand-derived counterexamples and independent computations for the precision domain.

Only native_values uses the pinned solver. It builds its inputs from literals.
"""

from fractions import Fraction as F
from math import gcd
from typing import Any

EXPECTED: dict[str, dict[str, Any]] = {
    "selected_tunnel_endpoints": {
        "t1_one_tunnels": 16,
        "t1_one_count": F(77, 4),
        "t1_one_q": F(1, 64),
        "t1_one_roster": (0,),
        "t1_both_tunnels": 32,
        "t1_both_count": F(141, 4),
        "t1_both_q": F(1, 128),
        "t1_both_roster": (0,),
        "t2_one_tunnels": 16,
        "t2_one_count": F(77, 4),
        "t2_one_q": F(1, 64),
        "t2_one_roster": (0,),
        "t2_both_tunnels": 32,
        "t2_both_count": F(141, 4),
        "t2_both_q": F(1, 128),
        "t2_both_roster": (0,),
    },
    "binary64_precision": {"q_exponent": -1, "split_count": F(3)},
    "set_uses": {
        "simultaneous_q": F(1, 16),
        "requested_q": F(1, 32),
        "simultaneous_count": F(3),
        "requested_count": F(6),
    },
    "unbounded": {"q_exponent": 32, "limited_by": "unbounded", "target_met": True},
    "expanded_leaf": {
        "q_exponent": -3,
        "leaf_units": (2, 2, 1, 1, 1, 1),
        "fluid_each": F(1, 6),
    },
    "scaled_product": {
        "q_exponent": -31,
        "delivered_physical": F(2**28),
        "product_error": F(234881025, 2**53),
        "conversion_error": F(0),
        "binary64_band_covers": True,
    },
    "large_residual": {
        "q_exponent": -16,
        "last_units": 129360,
        "fluid_last_units": F(129860),
    },
    "later_offer": {
        "q_exponent": -5,
        "delivered_units": 0,
        "fluid_delivery": F(1, 128),
    },
    "finite_offer": {"q_exponent": -9, "delivered_units": 512, "uncapped_units": 51200},
    "later_count": {
        "q_exponent": -3,
        "prepared_tunnel_size": 8,
        "later_tunnel_size": 0,
    },
    "supplied_dags": {
        "q_exponent": -14,
        "delivered_physical": F(253, 128),
        "fluid_delivery": F(2),
    },
    "weighted_lossy": {"delivered_units": 24458019, "fluid_error": F(57361, 2038)},
    "lossy_sharing": {
        "delivered_units": (3, 0, 0),
        "fluid_each": (F(15, 7), F(3, 7), F(3, 7)),
    },
    "controller": {"weights_q1": (3, 1), "weights_qfine": (30721, 10240)},
    "msd_limit": {"alpha": F(1), "status": "limit", "fluid_threshold": F(10)},
    "validation_case": {
        "valid_units": 100,
        "refusal": "workflow[0] (name 'cap'): edge_weights: expected 2 entries",
    },
    "floor_input": {"q_exponent": -32, "delivered_units": 0, "relative_error": F(1)},
}


def rounded(x):
    return (F(x) + F(1, 2)).__floor__()


def rr(total, count):
    whole, rest = divmod(total, count)
    return tuple(whole + (i < rest) for i in range(count))


def compute(name, ref):
    if name == "selected_tunnel_endpoints":
        out = {}
        for model in ("t1", "t2"):
            for label, sources in (("one", ("S1",)), ("both", ("S1", "S2"))):
                tunnels = len(sources) * 16
                exponent, count, *_ = ref.rule(5, [(0, tunnels)], 1, 1, p=F(1, 2))
                prefix = f"{model}_{label}"
                out.update(
                    {
                        f"{prefix}_tunnels": tunnels,
                        f"{prefix}_count": count,
                        f"{prefix}_q": F(2) ** exponent,
                        # The sole link S1–T admits only S1 to the runtime roster.
                        f"{prefix}_roster": (0,),
                    }
                )
        return out
    if name == "binary64_precision":
        # 0.3 is below 3/10 in binary64: p*10/3 < 1, so q is 1/2.
        exponent, count, *_ = ref.rule(4, [(1, 0)], 10, 10, p=F(3, 10))
        return dict(q_exponent=exponent, split_count=count)
    if name == "set_uses":
        simultaneous = ref.rule(4, [], 1, 1, p=F(1, 4))
        requested = ref.rule(4, [(2, 0)], 1, 1, p=F(1, 4))
        return dict(
            simultaneous_q=F(2) ** simultaneous[0],
            requested_q=F(2) ** requested[0],
            simultaneous_count=simultaneous[1],
            requested_count=requested[1],
        )
    if name == "unbounded":
        e, _, limited, _, met = ref.rule(0, [], None, None)
        return dict(q_exponent=e, limited_by=limited, target_met=met)
    if name == "expanded_leaf":
        e = ref.rule(19, [(6, 0)], 1000, 1, p=F(1, 10))[0]
        return dict(
            q_exponent=e,
            leaf_units=rr(rounded(F(1) / F(2) ** e), 6),
            fluid_each=F(1, 6),
        )
    if name == "scaled_product":
        volume = 2**28 + 1
        alpha = 1 - F(1, 2**28) + F(1, 2**53)
        p = F(1, 2**57)
        e = ref.rule(4, [(1, 0)], volume, volume, p=p)[0]
        exact = alpha * volume
        product = F(float(alpha) * float(volume))
        physical = rounded(product / F(2) ** e) * F(2) ** e
        return dict(
            q_exponent=e,
            delivered_physical=physical,
            product_error=exact - product,
            conversion_error=abs(physical - product),
            binary64_band_covers=abs(physical - exact)
            <= ref.msd_band(p) * exact + F(2) ** e / 2,
        )
    if name == "large_residual":
        q = F(2) ** -16
        request = F(1051, 131072)
        return dict(
            q_exponent=ref.rule(8, [(1, 0)], 1, request)[0],
            last_units=rounded(10 / q) - 1000 * rounded(request / q),
            fluid_last_units=(10 - 1000 * request) / q,
        )
    if name in ("later_offer", "finite_offer"):
        declared = name == "finite_offer"
        e = ref.rule(4, [], 100, 1 if declared else 100)[0]
        q = F(2) ** e
        offered = F(1) if declared else F(1, 128)
        out = dict(
            q_exponent=e, delivered_units=min(rounded(offered / q), rounded(100 / q))
        )
        out.update(uncapped_units=rounded(100 / q)) if declared else out.update(
            fluid_delivery=offered
        )
        return out
    if name == "later_count":
        e = ref.rule(4, [(0, 1)], 1, 1, p=F(1, 2))[0]
        capacity = rounded(1 / F(2) ** e)
        return dict(
            q_exponent=e,
            prepared_tunnel_size=capacity,
            later_tunnel_size=capacity // 16,
        )
    if name == "supplied_dags":
        e = ref.rule(48, [], 1, 20)[0]
        q = F(2) ** e
        lo, hi = 0, rounded(20 / q) + 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            load = sum(sum(rr(x, 20)[:10]) for x in rr(mid, 100))
            if load <= rounded(1 / q):
                lo = mid
            else:
                hi = mid
        return dict(q_exponent=e, delivered_physical=lo * q, fluid_delivery=F(2))
    if name == "weighted_lossy":
        offer = 1000 * 24002 + 19 * 24001
        fluid = F(offer * 1000, 1019) + 19 * F(48001, 2)
        return dict(delivered_units=offer, fluid_error=offer - fluid)
    if name == "lossy_sharing":
        # Three capacity units, proportional sharing with highest averages: all go to the offer of five.
        offers = (5, 1, 1)
        seats = [0, 0, 0]
        for _ in range(3):
            best = max(range(3), key=lambda i: (F(offers[i], seats[i] + 1), -i))
            seats[best] += 1
        return dict(
            delivered_units=tuple(seats), fluid_each=tuple(F(3 * x, 7) for x in offers)
        )
    if name == "controller":
        out: dict[str, Any] = {}
        for key, q in (("weights_q1", F(1)), ("weights_qfine", F(1, 1024))):
            a, b = rounded(F(30.0007) / q), rounded(10 / q)
            common = gcd(a, b)
            out[key] = (a // common, b // common)
        return out
    if name == "msd_limit":
        return dict(alpha=F(1), status="limit", fluid_threshold=F(10))
    if name == "validation_case":
        return dict(
            valid_units=100,
            refusal="workflow[0] (name 'cap'): edge_weights: expected 2 entries",
        )
    if name == "floor_input":
        e = ref.rule(4, [(1, 0)], 1, 2**-40)[0]
        actual = rounded(F(2) ** -40 / F(2) ** e)
        return dict(
            q_exponent=e,
            delivered_units=actual,
            relative_error=abs(actual * F(2) ** e - F(2) ** -40) / F(2) ** -40,
        )
    raise KeyError(name)
