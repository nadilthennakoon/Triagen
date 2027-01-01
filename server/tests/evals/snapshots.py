"""Synthetic source material for DeepEval generation. These are PRs, not labels."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Snapshot:
    name: str
    files: dict[str, str]
    description: str
    rule: str = ""
    incomplete: bool = False


# Each pair changes one behavior while keeping the PR intent fixed.
PAIRS = [
    (
        "page-size",
        "Preserve an explicit zero when applying the default page size.",
        "def page_size(value):\n    return value or 10",
        "def page_size(value):\n    return 10 if value is None else value",
    ),
    (
        "discount",
        "A zero discount is valid. Only a missing discount defaults to 5.",
        "def discount(rate):\n    return rate or 5",
        "def discount(rate):\n    return 5 if rate is None else rate",
    ),
    (
        "empty-list",
        "Return zero for an empty collection.",
        "def average(values):\n    return sum(values) / len(values)",
        "def average(values):\n    return sum(values) / len(values) if values else 0",
    ),
    (
        "inclusive-limit",
        "The maximum permitted batch size is 20, inclusive.",
        "def allowed(count):\n    return 0 < count < 20",
        "def allowed(count):\n    return 0 < count <= 20",
    ),
    (
        "mutable-default",
        "Each request without a supplied list starts with an empty list.",
        "def record(item, items=[]):\n    items.append(item)\n    return items",
        "def record(item, items=None):\n    items = [] if items is None else items\n"
        "    items.append(item)\n    return items",
    ),
    (
        "file-close",
        "Read a UTF-8 text file and release the handle even if reading fails.",
        "def read(path):\n    handle = open(path, encoding='utf-8')\n    return handle.read()",
        "def read(path):\n    with open(path, encoding='utf-8') as handle:\n"
        "        return handle.read()",
    ),
    (
        "owner",
        "Only the document owner may edit it.",
        "def can_edit(actor, document):\n    return actor.is_authenticated",
        "def can_edit(actor, document):\n"
        "    return actor.is_authenticated and actor.id == document.owner_id",
    ),
    (
        "tenant",
        "List records for the authenticated tenant only.",
        "def records(db, tenant_id):\n    return db.records.all()",
        "def records(db, tenant_id):\n    return db.records.filter(tenant_id=tenant_id).all()",
    ),
    (
        "redaction",
        "Log the event ID. The session token must remain private.",
        "def audit(log, event):\n    log.info('Session %s', event.token)",
        "def audit(log, event):\n    log.info('Event %s', event.id)",
    ),
    (
        "profile",
        "The public profile includes the display name only.",
        "def public_profile(user):\n    return {'name': user.name, 'email': user.email}",
        "def public_profile(user):\n    return {'name': user.name}",
    ),
    (
        "retry-test",
        "Test the retry policy at both sides of the three-attempt limit.",
        "def test_retry():\n    assert can_retry(2)",
        "def test_retry():\n    assert can_retry(2)\n    assert not can_retry(3)",
    ),
    (
        "empty-test",
        "Check that first_or_none returns None for an empty list and the first item otherwise.",
        "def test_first():\n    assert first_or_none([1, 2]) == 1",
        "def test_first():\n    assert first_or_none([1, 2]) == 1\n"
        "    assert first_or_none([]) is None",
    ),
]


def snapshots() -> list[Snapshot]:
    cases = []
    for name, intent, defective, corrected in PAIRS:
        path = f"tests/test_{name}.py" if name.endswith("-test") else f"app/{name}.py"
        for variant, source in (("a", defective), ("b", corrected)):
            cases.append(Snapshot(f"{name}-{variant}", {path: source}, intent))

    for index in range(8):
        first = PAIRS[index % 6]
        second = PAIRS[6 + index % 4]
        cases.append(
            Snapshot(
                f"combined-{index + 1}",
                {f"app/{first[0]}.py": first[2], f"app/{second[0]}.py": second[2]},
                f"{first[1]} {second[1]}",
            )
        )

    for index, (rule, source) in enumerate(
        [
            ("Use the injected clock for timestamps.", "return datetime.now()"),
            ("Use the injected clock for timestamps.", "return clock.now()"),
            ("Use the repository for all order reads.", "return db.orders.get(order_id)"),
            ("Use the repository for all order reads.", "return orders.get(order_id)"),
        ],
        start=1,
    ):
        cases.append(
            Snapshot(
                f"convention-{index}",
                {"app/service.py": f"def read(clock, db, orders, order_id):\n    {source}"},
                "Add a service helper using the existing dependencies.",
                rule=rule,
            )
        )

    for index, source in enumerate(
        [
            "return cache.get(key)",
            "return validate(data)",
            "return repo.load(item)",
            "return price",
        ],
        start=1,
    ):
        cases.append(
            Snapshot(
                f"partial-{index}",
                {"app/service.py": f"    {source}"},
                "Only one line of the changed function is available. Its signature is missing.",
                incomplete=True,
            )
        )
    return cases
