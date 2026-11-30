"""Keep the native Clyde venv consistent with DUMB's image lxml hardening."""

from importlib import metadata


def repair_nyaapy_lxml(distribution=None):
    package = (
        distribution if distribution is not None else metadata.distribution("nyaapy")
    )
    if package.version != "0.7":
        return False
    candidates = [
        path
        for path in package.files or []
        if path.name == "METADATA" and str(path.parent).endswith(".dist-info")
    ]
    if len(candidates) != 1:
        raise ValueError("Cannot identify NyaaPy 0.7 dependency metadata.")
    path = package.locate_file(candidates[0])
    original = path.read_text(encoding="utf-8")
    old = "lxml (>=5.2.2,<6.0.0)"
    new = "lxml (>=5.2.2,<7.0.0)"
    if new in original:
        return False
    if old not in original:
        raise ValueError("NyaaPy 0.7 has an unrecognized lxml dependency contract.")
    path.write_text(original.replace(old, new), encoding="utf-8")
    return True


if __name__ == "__main__":
    repair_nyaapy_lxml()
