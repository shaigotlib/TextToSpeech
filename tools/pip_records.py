"""Which pip packages did THIS app add? Helpers for install.ps1 (and the record fix-ups).

    python tools/pip_records.py parse-installed < pip-output.txt
        names from pip's "Successfully installed a-1.0 b_c-2.0" lines (normalized: lower, "_" -> "-")
    python tools/pip_records.py legacy <root>
        names listed in our older backups' <root>\\ReadAloudTTS-backup-*\\pip_packages_added.txt that
        are still installed and that nothing else needs (every package that requires one of them is
        itself in that list): safe to record as "added by this app".

Recording only what our own pip commands installed (instead of a before/after diff of the whole
Python environment) keeps packages installed by anything else at the same time - another program,
a test run - out of the uninstall list.
"""

import glob
import os
import re
import sys
from typing import Dict, Iterable, List, Set

SUCCESS = re.compile(r"^\s*Successfully installed (.+)$")
NAME_VERSION = re.compile(r"^(.+?)-(\d[^-]*)$")


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def parse_installed(pip_output: str) -> List[str]:
    out: List[str] = []
    for line in pip_output.splitlines():
        m = SUCCESS.match(line)
        if not m:
            continue
        for token in m.group(1).split():
            nv = NAME_VERSION.match(token)
            name = norm(nv.group(1) if nv else token)
            if name and name not in out:
                out.append(name)
    return out


def installed_requirements() -> Dict[str, Set[str]]:
    """name -> set of installed packages that require it."""
    from importlib import metadata

    required_by: Dict[str, Set[str]] = {}
    for dist in metadata.distributions():
        owner = norm(dist.metadata["Name"] or "")
        for req in dist.requires or []:
            if "extra ==" in req:
                continue
            dep = norm(re.split(r"[\s;<>=!~\[(]", req, 1)[0])
            required_by.setdefault(dep, set()).add(owner)
    return required_by


def installed_names() -> Set[str]:
    from importlib import metadata

    return {norm(d.metadata["Name"] or "") for d in metadata.distributions()}


def safe_to_record(candidates: Iterable[str], installed: Set[str], required_by: Dict[str, Set[str]]) -> List[str]:
    """Candidates still installed whose dependents are all candidates themselves."""
    cand = {norm(c) for c in candidates if c.strip()}
    return sorted(c for c in cand if c in installed and required_by.get(c, set()) <= cand)


def legacy_records(root: str) -> List[str]:
    names: List[str] = []
    for path in sorted(glob.glob(os.path.join(root, "ReadAloudTTS-backup-*", "pip_packages_added.txt"))):
        try:
            with open(path, encoding="utf-8-sig") as f:
                names += [l.strip() for l in f if l.strip() and not l.startswith("#")]
        except OSError:
            continue
    return names


def main(argv: List[str]) -> int:
    if len(argv) >= 2 and argv[1] == "parse-installed":
        print("\n".join(parse_installed(sys.stdin.read())))
        return 0
    if len(argv) >= 3 and argv[1] == "legacy":
        print("\n".join(safe_to_record(legacy_records(argv[2]), installed_names(), installed_requirements())))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
