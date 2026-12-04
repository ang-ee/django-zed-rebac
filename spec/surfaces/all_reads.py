"""Public read observations and their documented agreement rules, on one world."""

from contextlib import nullcontext

import pytest
from django.db import connections
from django.db.models import F

from rebac import (
    CheckItem,
    ObjectRef,
    SubjectIdentity,
    SubjectRef,
    backend,
    check_new,
    permission_expression,
)
from rebac.field_visibility import redacted_fields
from spec.app.models import Doc
from spec.databases import route_to
from spec.scenarios.surfaces import ACTIONS, ACTORS, CONTEXTS
from spec.surfaces import library
from spec.surfaces.compare import capture, compare


def ref(actor):
    return SubjectRef.of(actor.type, actor.id, actor.relation)


def normalized(result):
    return result.result.value, tuple(sorted(result.conditional_on))


def lazy_projections(*, using="default"):
    def refuse_query(*args):
        raise AssertionError("Constructing a permission_expression issued a query")

    with connections[using].execute_wrapper(refuse_query):
        return {
            (actor, action): permission_expression(Doc, action, actor=ref(actor))
            for actor in ACTORS
            for action in ACTIONS
        }


def observe_all(read_world, oracle, *, using="default", projections=None, after_write=False):
    """Return every disagreement, with enough identity/context to reproduce it.

    Plain actor questions agree across RPCs here. Symbolic wildcard and qualified
    subjects retain their own comparison rules in test_semantics{,_review}. After
    a library write, kept read scopes may omit grants (CONS); point decisions
    still have to be exact. Fresh scopes call this with after_write=False.
    """
    differences = []
    ids = read_world.ids
    rows = {row.id: row for row in read_world.scenario.rows if row.type == "spec/doc"}
    projections = projections or lazy_projections(using=using)

    def observe(label, function, expected):
        value = capture(differences, label, function)
        compare(differences, label, value, expected)
        return value

    def members(label, function, expected):
        value = capture(differences, label, function)
        if after_write and isinstance(value, set):
            compare(
                differences,
                f"{label} must not widen after a library write",
                value <= expected,
                True,
            )
        else:
            compare(differences, label, value, expected)
        return value

    with route_to(using):
        local = backend()
        for actor in ACTORS:
            subject = ref(actor)
            query = Doc.objects.using(using).with_actor(subject)
            loaded = {str(row.pk): row for row in query.on_field_deny("allow")}
            for context in CONTEXTS:
                prefix = f"{using} @{actor.wire()} context={context}"
                expected = {}
                questions = [
                    (actor, action, "spec/doc", id_, context) for action in ACTIONS for id_ in ids
                ]
                # Include an out-of-order duplicate: bulk cardinality, position,
                # missing parameters and equal-permission reuse all matter.
                questions += [questions[1], questions[0]]
                remote_bulk = oracle.bulk(questions)
                observe(
                    f"{prefix} bulk",
                    lambda questions=questions: [
                        normalized(result)
                        for result in local.check_bulk_permissions(
                            CheckItem(ref(a), p, ObjectRef(t, i), c) for a, p, t, i, c in questions
                        )
                    ],
                    remote_bulk,
                )
                for action in ACTIONS:
                    definite = set()
                    for id_ in ids:
                        target = ObjectRef("spec/doc", id_)
                        remote = oracle.decision(actor, action, "spec/doc", id_, context)
                        expected[action, id_] = remote
                        if remote[0] == "HAS_PERMISSION":
                            definite.add(id_)
                        args = dict(
                            subject=subject, action=action, resource=target, context=context
                        )
                        label = f"{prefix} spec/doc:{id_}#{action}"
                        observe(
                            f"{label} check",
                            lambda args=args: normalized(local.check_access(**args)),
                            remote,
                        )
                        observe(
                            f"{label} evaluator",
                            lambda action=action, actor=actor, context=context, id_=id_: (
                                library.decision(actor, action, "spec/doc", id_, context)
                            ),
                            remote,
                        )
                        observe(
                            f"{label} has_access",
                            lambda args=args: local.has_access(**args),
                            remote[0] == "HAS_PERMISSION",
                        )
                        if id_ in loaded:
                            observe(
                                f"{label} instance",
                                lambda action=action, context=context, id_=id_, loaded=loaded: (
                                    normalized(loaded[id_].check_access(action, context=context))
                                ),
                                remote,
                            )
                    label = f"{prefix} {action}"
                    observe(
                        f"{label} SpiceDB lookup agrees with definite checks",
                        lambda action=action, actor=actor, context=context: oracle.resources(
                            actor, action, "spec/doc", context
                        ),
                        definite,
                    )
                    members(
                        f"{label} held",
                        lambda action=action, context=context, subject=subject: local.held(
                            subject=subject,
                            action=action,
                            resource_type="spec/doc",
                            ids=(*ids, ids[0]),
                            context=context,
                            using=using,
                        ),
                        definite,
                    )
                    accessible = capture(
                        differences,
                        f"{label} accessible",
                        lambda action=action, context=context, subject=subject: list(
                            local.accessible(
                                subject=subject,
                                action=action,
                                resource_type="spec/doc",
                                context=context,
                            )
                        ),
                    )
                    if isinstance(accessible, list):
                        observe(
                            f"{label} accessible unique",
                            lambda accessible=accessible: len(accessible),
                            len(set(accessible)),
                        )
                        members(
                            f"{label} accessible",
                            lambda accessible=accessible: set(accessible),
                            definite,
                        )
                    observe(
                        f"{label} model-level",
                        lambda action=action, context=context, subject=subject: (
                            local.check_access(
                                subject=subject,
                                action=action,
                                resource=ObjectRef("spec/doc", ""),
                                context=context,
                            ).allowed
                        ),
                        bool(definite),
                    )
                    if context is None:
                        expected_rows = definite & rows.keys()
                        members(
                            f"{label} queryset (no caveat context)",
                            lambda action=action, query=query: {
                                str(row.pk)
                                for row in query.with_action(action).on_field_deny("allow")
                            },
                            expected_rows,
                        )
                        members(
                            f"{label} permission_expression",
                            lambda action=action, actor=actor: {
                                str(pk)
                                for pk, allowed in Doc.objects.using(using)
                                .system_context(reason="spec projection owner")
                                .annotate(allowed=projections[actor, action])
                                .values_list("pk", "allowed")
                                if allowed
                            },
                            expected_rows,
                        )

                    overlay = {}
                    for fact in read_world.candidate:
                        overlay.setdefault(fact.relation, []).append(ref(fact.subject))
                    observe(
                        f"{label} check_new persisted candidate",
                        lambda action=action, context=context, overlay=overlay, subject=subject: (
                            normalized(
                                check_new(
                                    subject=subject,
                                    action=action,
                                    resource_type="spec/doc",
                                    relationships=overlay,
                                    context=context,
                                )
                            )
                        ),
                        expected[action, "999"],
                    )
                observe(
                    f"{prefix} bulk agrees with individual oracle checks",
                    lambda remote_bulk=remote_bulk: remote_bulk,
                    [expected[action, id_] for _, action, _, id_, _ in questions],
                )
                held = local.held_many(
                    subject=subject,
                    actions=(*ACTIONS, ACTIONS[0]),
                    resource_type="spec/doc",
                    ids=ids,
                    context=context,
                    using=using,
                )
                observe(f"{prefix} held_many keys", lambda held=held: set(held), set(ACTIONS))
                for action, values in held.items():
                    members(
                        f"{prefix} held_many {action}",
                        lambda values=values: values,
                        {id_ for id_ in ids if expected[action, id_][0] == "HAS_PERMISSION"},
                    )
                for id_, instance in loaded.items():
                    observe(
                        f"{prefix} denied_read_fields {id_}",
                        lambda context=context, instance=instance: instance.denied_read_fields(
                            context=context
                        ),
                        frozenset()
                        if expected["read__label", id_][0] == "HAS_PERMISSION"
                        else frozenset({"label"}),
                    )

            # Materialization has no request context, even after contextual checks.
            allowed_fields = {
                id_
                for id_ in ids
                if oracle.decision(actor, "read__label", "spec/doc", id_)[0] == "HAS_PERMISSION"
            }
            for mode in ("allow", "redact", "omit", "raise"):
                warning = (
                    pytest.warns(RuntimeWarning, match="rebac.W008")
                    if mode == "raise"
                    else nullcontext()
                )
                with warning:
                    delivered = list(query.on_field_deny(mode))
                for row in delivered:
                    id_ = str(row.pk)
                    denied = mode != "allow" and id_ not in allowed_fields
                    observe(
                        f"{using} @{actor.wire()} field {mode} {id_}",
                        lambda row=row: row.label,
                        None if denied else f"doc-{id_}",
                    )
                    observe(
                        f"{using} @{actor.wire()} redacted_fields {mode} {id_}",
                        lambda row=row: redacted_fields(row),
                        frozenset({"label"}) if denied else frozenset(),
                    )
            observe(
                f"{using} @{actor.wire()} readable column",
                lambda query=query: {
                    str(pk): value
                    for pk, value in query.annotate(
                        safe_folder=query.readable("label")
                    ).values_list("pk", "safe_folder")
                },
                {id_: f"doc-{id_}" if id_ in allowed_fields else None for id_ in loaded},
            )

        for context in CONTEXTS:
            for action in ACTIONS:
                for id_ in ids:
                    observe(
                        f"{using} subjects spec/doc:{id_}#{action} context={context}",
                        lambda action=action, context=context, id_=id_: library.subjects(
                            action, "spec/doc", id_, "auth/user", context
                        ),
                        oracle.subjects(action, "spec/doc", id_, "auth/user", context=context),
                    )
        # A native row-dependent subject operand; nullable ids are a lower bound.
        observe(
            f"{using} SubjectIdentity projection",
            lambda: {
                str(pk): allowed
                for pk, allowed in Doc.objects.using(using)
                .system_context(reason="spec correlated projection")
                .annotate(
                    allowed=permission_expression(
                        Doc, "read", actor=SubjectIdentity("auth/user", F("folder_id"))
                    )
                )
                .values_list("pk", "allowed")
            },
            {
                id_: row.folder is not None
                and oracle.decision(
                    type(ACTORS[0])("auth/user", row.folder), "read", "spec/doc", id_
                )[0]
                == "HAS_PERMISSION"
                for id_, row in rows.items()
            },
        )
    return differences
