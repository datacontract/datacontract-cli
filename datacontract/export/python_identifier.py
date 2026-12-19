import keyword


def python_identifier(name: str) -> str:
    identifier = "".join(c if ("_" + c).isidentifier() else "_" for c in name)
    if not name[:1].isidentifier():
        identifier = "field_" + identifier
    if keyword.iskeyword(identifier):
        identifier += "_"
    return identifier


def unique_identifier(identifier: str, taken: set[str]) -> str:
    """The identifier, with a number when a name before it became the same one: order-id and order_id."""
    unique, n = identifier, 2
    while unique in taken:
        unique, n = f"{identifier}_{n}", n + 1
    taken.add(unique)
    return unique
