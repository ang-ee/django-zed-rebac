"""Bounded sizes: small has 800 generic rows per width, medium has 40,000."""

from tests.bench.policies.synthetic import WIDTHS

ROWS = {
    "cost.User": 1,
    "cost.Group": 0.2,
    **{f"cost.Team{i:02d}": 2 for i in range(max(WIDTHS))},
    "cost.Control": 20,
    "cost.SameShape30": 20,
    **{f"cost.Target{i:02d}": 10 for i in range(max(WIDTHS))},
    **{f"cost.Generic{n}": 20 for n in WIDTHS},
    **{f"cost.Nested{n}": 10 for n in WIDTHS},
}
MAIN_TYPES = (
    *(f"cost/team_{i:02d}" for i in range(max(WIDTHS))),
    "cost/control",
    "cost/same_shape_30",
    *(f"cost/generic_{n}" for n in WIDTHS),
)
DEFAULT_OPTIONAL = 100
SCENARIOS = {}
COST_PARENTS = {
    **{
        f"cost.Generic{n}": (
            "cost.Target00",
            f"generic_{n}_children",
            "object_id",
            "content_type_id",
        )
        for n in WIDTHS
    },
    **{
        f"cost.Nested{n}": (f"cost.Generic{n}", f"nested_{n}_children", "child_id", None)
        for n in WIDTHS
    },
}
