#!/usr/bin/env python3
"""Check the OLDEST version of everything a user of a library has to install.

A lockfile scan looks at what we happen to build with. A user may get any
version from the declared minimum up, so this scan asks OSV about the minimum.
It reads only requirements that reach a user; test and build tooling of the
repository itself is left to the usual dependency alerts.

Exit status: 0 nothing to fix, 1 a minimum has a known advisory or a requirement
could not be read.

Accepted advisories go in .github/floor-scan-ignore, one per line:
    <package>@<minimum> <advisory or CVE id>  # why
"""
import json
import re
import sys
import tomllib
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = re.compile(r"\d+(?:\.\d+)*(?:[-.]?(?:rc|alpha|beta|dev|pre)[.\d]*)?")


class Unreadable(Exception):
    pass


def minimum(spec, ecosystem):
    """The lowest version a requirement allows, or None if it sets no minimum."""
    spec = spec.strip()
    if spec in ("", "*", "any"):
        return None
    if "||" in spec:
        found = [minimum(part, ecosystem) for part in spec.split("||")]
        if any(v is None for v in found):
            return None
        return min(found, key=lambda v: [int(n) for n in re.findall(r"\d+", v)])
    for clause in re.split(r",|\s+(?=[<>=^~!])", spec):
        clause = clause.strip()
        if not clause or clause.startswith(("<", "!=")):
            continue
        match = VERSION.search(clause)
        if not match:
            raise Unreadable(f"cannot read a version from {clause!r}")
        version = match.group(0)
        # OSV compares semver ecosystems on three components.
        if ecosystem in ("crates.io", "npm", "Pub", "Go"):
            while version.count(".") < 2 and "-" not in version:
                version += ".0"
        return version
    return None


def cargo(root):
    data = tomllib.loads((root / "Cargo.toml").read_text())
    tables = [data.get("dependencies", {}), data.get("build-dependencies", {})]
    for target in data.get("target", {}).values():
        tables += [target.get("dependencies", {}), target.get("build-dependencies", {})]
    for table in tables:
        for name, value in table.items():
            if isinstance(value, str):
                yield "crates.io", name, value
            elif "version" in value:
                yield "crates.io", value.get("package", name), value["version"]
            elif "git" in value:
                raise Unreadable(f"git dependency {name} has no version to check")


def python(root):
    data = tomllib.loads((root / "pyproject.toml").read_text())
    project = data.get("project", {})
    lines = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        lines += extra
    lines += data.get("build-system", {}).get("requires", [])
    for line in lines:
        match = re.match(r"\s*([A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*([^;]*)", line)
        yield "PyPI", match.group(1), match.group(2)


def npm(root):
    data = json.loads((root / "package.json").read_text())
    for key in ("dependencies", "peerDependencies", "optionalDependencies"):
        for name, spec in data.get(key, {}).items():
            yield "npm", name, spec


def maven(root):
    tree = ET.parse(root / "pom.xml").getroot()
    ns = {"m": tree.tag[1:].split("}")[0]} if tree.tag.startswith("{") else {"m": ""}
    props = {p.tag.split("}")[-1]: (p.text or "") for p in tree.findall("m:properties/*", ns)}
    for dep in tree.findall("m:dependencies/m:dependency", ns):
        if dep.findtext("m:scope", "compile", ns) == "test":
            continue
        name = f"{dep.findtext('m:groupId', '', ns)}:{dep.findtext('m:artifactId', '', ns)}"
        version = dep.findtext("m:version", "", ns)
        version = re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), version)
        yield "Maven", name, version


def nuget(root):
    for project in sorted((root / "src").rglob("*.csproj")):
        for ref in ET.parse(project).getroot().iter("PackageReference"):
            yield "NuGet", ref.get("Include"), ref.get("Version", "").strip("[]()")


def block(text, key):
    """The `name: constraint` lines of one top-level mapping in a pubspec."""
    inside = False
    for line in text.splitlines():
        if re.match(rf"{key}:\s*(#.*)?$", line):
            inside = True
        elif inside and line and not line[0].isspace() and not line.startswith("#"):
            return
        elif inside:
            match = re.match(r"  ([a-z0-9_]+):\s*([^#]*)", line)
            if match:
                yield match.group(1), match.group(2).strip().strip("\"'")


def pub(root):
    for name, spec in block((root / "pubspec.yaml").read_text(), "dependencies"):
        if not spec:
            raise Unreadable(f"dependency {name} is not a hosted version constraint")
        yield "Pub", name, spec


def gomod(root):
    text = (root / "go.mod").read_text()
    for name, version in re.findall(r"^(?:require\s+|\t)([\w./-]+\.[\w./-]+)\s+v(\S+)", text, re.M):
        yield "Go", name, version


def kotlin(root):
    text = (root / "build.gradle.kts").read_text()
    match = re.search(r'kotlin\("(?:multiplatform|jvm)"\)\s+version\s+"([^"]+)"', text)
    if match:
        # The compiler version is also the standard library every user resolves.
        yield "Maven", "org.jetbrains.kotlin:kotlin-stdlib", match.group(1)
    for group, artifact, version in re.findall(r'\bapi\("([^:"]+):([^:"]+):([^"]+)"\)', text):
        yield "Maven", f"{group}:{artifact}", version


def unsupported(root):
    zon = root / "build.zig.zon"
    if zon.exists() and re.search(r"\.dependencies\s*=\s*\.\{\s*\.", zon.read_text()):
        raise Unreadable("build.zig.zon declares dependencies; this scan cannot check them")
    conan = root / "conanfile.py"
    if conan.exists() and re.search(r"self\.requires\(|^\s+requires\s*=", conan.read_text(), re.M):
        raise Unreadable("conanfile.py declares requirements; this scan cannot check them")
    return iter(())


READERS = [
    ("Cargo.toml", cargo), ("pyproject.toml", python), ("package.json", npm), ("pom.xml", maven),
    ("src", nuget), ("pubspec.yaml", pub), ("go.mod", gomod), ("build.gradle.kts", kotlin),
    (".", unsupported),
]


def osv(ecosystem, name, version):
    body = json.dumps({"package": {"ecosystem": ecosystem, "name": name}, "version": version})
    request = urllib.request.Request(
        "https://api.osv.dev/v1/query", data=body.encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response).get("vulns", [])


def accepted(root):
    path = root / ".github" / "floor-scan-ignore"
    if not path.exists():
        return set()
    lines = (line.split("#")[0].split() for line in path.read_text().splitlines())
    return {(words[0], words[1]) for words in lines if len(words) == 2}


def main(root):
    ignore = accepted(root)
    requirements, problems = [], []
    for marker, reader in READERS:
        if not (root / marker).exists():
            continue
        try:
            requirements += list(reader(root))
        except Unreadable as error:
            problems.append(str(error))

    checked = set()
    for ecosystem, name, spec in requirements:
        try:
            version = minimum(spec, ecosystem)
        except Unreadable as error:
            problems.append(f"{name}: {error}")
            continue
        if version is None:
            print(f"::warning::{name} declares no minimum version, so there is none to check")
            continue
        if (ecosystem, name, version) in checked:
            continue
        checked.add((ecosystem, name, version))

        found, seen = [], set()
        for vuln in osv(ecosystem, name, version):
            ids = {vuln["id"], *vuln.get("aliases", [])}
            if ids & seen or any((f"{name}@{version}", i) in ignore for i in ids):
                seen |= ids
                continue
            seen |= ids
            found.append(f"{vuln['id']}  {vuln.get('summary', '')}")
        print(f"{ecosystem} {name} >= {version}: {len(found) or 'no'} open advisories")
        for line in found:
            print(f"    {line}")
        if found:
            problems.append(f"{name} {version} has {len(found)} known advisories; raise the minimum")

    if not requirements:
        print("No third-party package that a user has to install.")
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else ".")))
