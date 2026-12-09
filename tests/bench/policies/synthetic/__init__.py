"""Generated cost policies, using the same skeleton and stand-ins as exported policies."""

from __future__ import annotations

from typing import Any

WIDTHS = (4, 8, 16, 24)


def column(name: str, kind: str = "int", *, pk: bool = False) -> dict[str, Any]:
    return dict(name=name, column=name, kind=kind, pk=pk, null=False, unique=False, max_length=None)


def foreign(name: str, target: str, *, null: bool = False) -> dict[str, Any]:
    return dict(
        name=name,
        column=f"{name}_id",
        kind="foreign_key",
        to=target,
        to_field="id",
        null=null,
        pk=False,
        unique=False,
        parent_link=False,
        db_constraint=True,
        related_name="+",
        related_query_name="+",
    )


def generate() -> tuple[dict[str, Any], str]:
    """Four generic widths, four recursively nested wrappers, same-shape-30 and a control.

    Each target has five arrows: three one-hop membership arms and two two-hop
    arms through a target's own Team. Only Group is shared by all targets. The
    group userset is recursive; the nested wrapper also follows a two-hop self
    path, so its generic child's scope occurs inside a recursive statement.
    """
    models: dict[str, Any] = {}
    definitions: dict[str, list[str]] = {}

    def model(name: str, resource: str, fields: list[dict[str, Any]]) -> None:
        models[f"cost.{name}"] = dict(
            auto_created=False,
            db_table=f"cost_{name.lower()}",
            default_action="read",
            fields=[column("id", pk=True), *fields],
            id_attr="pk",
            is_user=name == "User",
            managed=True,
            parents=[],
            resource_type=resource,
            subject_relation=None,
        )

    def definition(resource: str, lines: list[str]) -> None:
        definitions[resource] = sorted(lines, key=lambda line: (line.split()[0], line.split()[1]))

    model("User", "auth/user", [])
    model("Group", "auth/group", [])
    definition("auth/user", [])
    definition("auth/group", ["relation member: auth/user | auth/group#member"])
    for index in range(max(WIDTHS)):
        team, team_type = f"Team{index:02d}", f"cost/team_{index:02d}"
        model(team, team_type, [foreign("parent", "cost.Group")])
        definition(
            team_type,
            [
                *(f"relation member_{arm}: auth/user | auth/group#member" for arm in range(5)),
                "relation parent: auth/group // rebac:field=parent",
                "permission inherited_3 = (member_3 + parent->member)",
                "permission inherited_4 = (member_4 + parent->member)",
            ],
        )
        name, resource = f"Target{index:02d}", f"cost/target_{index:02d}"
        model(name, resource, [foreign(f"team_{arm}", f"cost.{team}") for arm in range(5)])
        definition(
            resource,
            [
                *(
                    f"relation team_{arm}: {team_type} // rebac:field=team_{arm}"
                    for arm in range(5)
                ),
                "permission read = ("
                + " + ".join(
                    f"team_{arm}->" + (f"member_{arm}" if arm < 3 else f"inherited_{arm}")
                    for arm in range(5)
                )
                + ")",
            ],
        )
    for width in WIDTHS:
        for index in range(width):
            models[f"cost.Target{index:02d}"]["fields"].append(
                dict(
                    name=f"generic_{width}_children",
                    kind="generic_relation",
                    to=f"cost.Generic{width}",
                    content_type_field="content_type",
                    object_id_field="object_id",
                    related_query_name=None,
                )
            )
        resource = f"cost/generic_{width}"
        model(
            f"Generic{width}",
            resource,
            [
                foreign("content_type", "contenttypes.ContentType", null=True),
                column("object_id"),
                dict(
                    name="parent", kind="generic_key", ct_field="content_type", fk_field="object_id"
                ),
            ],
        )
        definition(
            resource,
            [
                "relation viewer: auth/user | auth/group#member",
                *(
                    f"relation parent__t{i:02d}: cost/target_{i:02d} // rebac:field=parent"
                    for i in range(width)
                ),
                "permission read = (viewer + "
                + " + ".join(f"parent__t{i:02d}->read" for i in range(width))
                + ")",
            ],
        )
        nested = f"cost/nested_{width}"
        model(
            f"Nested{width}",
            nested,
            [
                foreign("child", f"cost.Generic{width}", null=True)
                | {
                    "related_name": f"nested_{width}_children",
                    "related_query_name": f"nested_{width}_children",
                },
                foreign("parent", f"cost.Nested{width}", null=True),
            ],
        )
        definition(
            nested,
            [
                f"relation child: {resource} // rebac:field=child",
                f"relation ancestor: {nested} // rebac:field=parent__parent",
                "permission read = (child->read + ancestor->read)",
            ],
        )
    for name, resource, count in (
        ("SameShape30", "cost/same_shape_30", 30),
        ("Control", "cost/control", 1),
    ):
        model(name, resource, [])
        relations = [f"role_{i:02d}" for i in range(count)] if count == 30 else ["viewer"]
        definition(
            resource,
            [
                *(f"relation {relation}: auth/user | auth/group#member" for relation in relations),
                "permission read = "
                + ("(" + " + ".join(relations) + ")" if count > 1 else "viewer"),
            ],
        )
    text = (
        "use typechecking\n\n"
        + "\n\n".join(
            "definition " + resource + " {\n" + "\n".join("    " + line for line in lines) + "\n}"
            for resource, lines in sorted(definitions.items())
        )
        + "\n"
    )
    return {
        "models": dict(sorted(models.items())),
        "source": "generated synthetic cost policies",
    }, text
