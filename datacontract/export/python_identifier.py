import keyword


def require_python_identifier(name: str, *, capitalize: bool = False) -> str:
    identifier = name.capitalize() if capitalize else name
    if not str.isidentifier(identifier) or keyword.iskeyword(identifier):
        raise ValueError(f"{name!r} cannot be represented as a valid Python identifier.")
    return identifier
