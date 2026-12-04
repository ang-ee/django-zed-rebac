"""Measure construct witnesses with the external oracle, not a copied evaluator."""

from hypothesis import event, target

from spec.scenarios.data import Expression


def measure(scenario, oracle):
    live = {}
    for probe in scenario.probes:
        answers = [
            oracle.check(actor, permission, type_, id_) == expected
            for type_, id_, permission, actor, expected in probe.cells
        ]
        live[probe.construct] = bool(answers) and all(answers)
    return live


def label(scenario, live):
    for construct, active in sorted(live.items()):
        event(f"live:{construct}={active}")
    size = sum(
        expression.size()
        for definition in scenario.definitions
        for _, expression in definition.permissions
        if isinstance(expression, Expression)
    )
    target(size, label="expression nodes")
    target(sum(live.values()), label="live constructs")
