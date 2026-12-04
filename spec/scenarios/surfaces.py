"""Small generated worlds for observing all consumer reads together.

This is deliberately separate from the semantic grammar: B2a can grow that
grammar without changing the agreement rules or database probes here.
"""

from dataclasses import dataclass

from hypothesis import strategies as st

from spec.scenarios.data import Row, Subject
from spec.scenarios.review import FLAG, edge, world

ACTORS = (Subject("auth/user", "1"), Subject("auth/user", "2"))
ACTIONS = ("read", "read__label", "create")
CONTEXTS = (None, {"on": True}, {"on": False})


@dataclass(frozen=True)
class ReadWorld:
    scenario: object
    candidate: tuple
    ids: tuple = ("1", "2", "8", "999")

    def describe(self):
        return self.scenario.describe()


@st.composite
def read_worlds(draw):
    backed = draw(st.booleans())
    annotation = " // rebac:field=folder" if backed else ""
    text = (
        FLAG
        + """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user | auth/user with flag
    }
    definition spec/folder {
        relation viewer: auth/user | auth/user with flag
        permission read = viewer
    }
    definition spec/doc {
        relation viewer: auth/user | auth/user with flag | spec/group#member
        relation blocked: auth/user | auth/user with flag
        relation keeper: auth/user | auth/user with flag
        relation folder: spec/folderANNOTATION
        permission read = ((viewer + folder->read) - blocked)
        permission read__label = (keeper + folder->read)
        permission create = ((viewer + folder->read) - blocked)
    }
    """.replace("ANNOTATION", annotation)
    )
    facts = []

    def grants(resource, relation):
        for actor in ACTORS:
            state = draw(st.sampled_from(("absent", "plain", "missing", "true", "false")))
            if state != "absent":
                facts.append(
                    edge(
                        f"{resource}#{relation}@{actor.wire()}",
                        caveat="" if state == "plain" else "flag",
                        context=(("on", state == "true"),) if state in {"true", "false"} else (),
                    )
                )

    for id_ in ("1", "2"):
        grants(f"spec/folder:{id_}", "viewer")
    grants("spec/group:1", "member")
    for id_ in ("1", "2", "8"):
        for relation in ("viewer", "blocked", "keeper"):
            grants(f"spec/doc:{id_}", relation)
        if draw(st.booleans()):
            facts.append(edge(f"spec/doc:{id_}#viewer@spec/group:1#member"))

    # The virtual overlay is also persisted at a fresh id. Its own tuples are
    # uncaveated; arrows may encounter the existing folders' caveats.
    candidate = [edge("spec/doc:999#folder@spec/folder:1")]
    for relation in ("viewer", "blocked", "keeper"):
        for actor in draw(st.lists(st.sampled_from(ACTORS), unique=True, max_size=2)):
            candidate.append(edge(f"spec/doc:999#{relation}@{actor.wire()}"))
    if draw(st.booleans()):
        candidate.append(edge("spec/doc:999#viewer@spec/group:1#member"))
    facts.extend(fact for fact in candidate if fact.relation != "folder")
    folder_edges = [
        edge(f"spec/doc:{id_}#folder@spec/folder:{folder}")
        for id_, folder in (("1", "1"), ("2", "2"), ("999", "1"))
    ]
    if not backed:
        facts.extend(folder_edges)
    scenario = world(
        text,
        facts,
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            Row("spec/doc", "1", folder="1"),
            Row("spec/doc", "2", folder="2"),
            Row("spec/doc", "999", folder="1"),
        ],
        projected=folder_edges if backed else (),
    )
    return ReadWorld(scenario, tuple(candidate))
