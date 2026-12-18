import keyword


def python_identifier(name: str) -> str:
    identifier = "".join(c if ("_" + c).isidentifier() else "_" for c in name)
    if not name[:1].isidentifier():
        identifier = "field_" + identifier
    if keyword.iskeyword(identifier):
        identifier += "_"
    return identifier
