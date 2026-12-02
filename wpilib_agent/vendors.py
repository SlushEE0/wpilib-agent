"""Offline vendor identity and version-aware research planning.

The registry supplies discovery leads, not compatibility claims. Maven archive
URLs are candidates computed from declared coordinates, never evidence that a
URL identifies a publisher or that a file exists.
"""

import re
from urllib.parse import quote, urlsplit


_REGISTRY_SOURCE = "https://github.com/wpilibsuite/vendor-json-repo/blob/main/2026_metadata.json"
_WPILIB_GUIDANCE = "https://docs.wpilib.org/en/stable/docs/software/vscode-overview/3rd-party-libraries.html"
_REGISTRY = (
    {"names": ("REVLib", "REV"), "uuids": ("3f48eb8c-50fe-43a6-9cb7-44c86353c4cb",),
     "sources": (("https://docs.revrobotics.com/software-resources.md", "Vendor documentation; locate REVLib version history and API reference", "https://docs.revrobotics.com/software-resources.md"),)},
    {"names": ("CTRE-Phoenix (v6)", "Phoenix6", "Phoenix 6", "CTRE-Phoenix6"),
     "uuids": ("e995de00-2c64-4df5-8831-c1441420ff19",),
     "sources": (("https://v6.docs.ctr-electronics.com/en/stable/", "Phoenix 6 documentation discovery", "https://docs.ctr-electronics.com/"),
                 ("https://api.ctr-electronics.com/phoenix6/stable/java/", "Current Java API; verify installed version before use", "https://v6.docs.ctr-electronics.com/en/stable/"))},
    {"names": ("CTRE-Phoenix (v5)", "Phoenix5", "Phoenix 5"),
     "uuids": ("ab676553-b602-441f-a38d-f1296eff6537",),
     "sources": (("https://docs.ctre-phoenix.com/en/stable/", "Phoenix 5 documentation discovery (not Phoenix 6)", "https://v6.docs.ctr-electronics.com/en/stable/"),)},
    {"names": ("PathplannerLib", "PathPlanner"), "uuids": ("1b42324f-17c6-4875-8e77-1c312bc8c786",),
     "sources": (("https://pathplanner.dev/pathplannerlib.html", "PathPlanner robot library documentation discovery", _REGISTRY_SOURCE),)},
    {"names": ("ChoreoLib", "Choreo"), "uuids": (),
     "sources": (("https://choreo.autos/choreolib/getting-started/", "ChoreoLib installation and documentation discovery", "https://choreo.autos/choreolib/getting-started/"),)},
    {"names": ("PhotonLib", "PhotonVision"), "uuids": (),
     "sources": (("https://docs.photonvision.org/en/latest/docs/programming/photonlib/adding-vendordep.html", "PhotonLib documentation and release discovery", "https://docs.photonvision.org/en/latest/docs/programming/photonlib/adding-vendordep.html"),
                 ("https://github.com/PhotonVision/photonvision", "Official source and version-tag discovery", "https://docs.photonvision.org/en/latest/docs/programming/photonlib/adding-vendordep.html"))},
    {"names": ("AdvantageKit",), "uuids": (),
     "sources": (("https://docs.advantagekit.org/getting-started/installation/", "AdvantageKit installation and documentation discovery", "https://docs.advantagekit.org/getting-started/installation/"),
                 ("https://github.com/Mechanical-Advantage/AdvantageKit", "Official source and release discovery", "https://docs.advantagekit.org/getting-started/installation/"))},
    {"names": ("Studica", "NavX"), "uuids": ("cb311d09-36e9-4143-a032-55bb2b94443b",),
     "sources": (("https://github.com/Studica-Robotics/NavX/", "Official NavX source and release discovery", _REGISTRY_SOURCE),)},
    {"names": ("StudicaLib",), "uuids": ("963ef341-8abd-4981-a969-c8ae3f592e82",),
     "sources": (("https://github.com/Studica-Robotics/NavX/", "Studica device library discovery; verify product and version", _REGISTRY_SOURCE),)},
    {"names": ("ReduxLib",), "uuids": ("151ecca8-670b-4026-8160-cdd2679ef2bd",),
     "sources": (("https://docs.reduxrobotics.com/reduxlib", "ReduxLib documentation discovery", _REGISTRY_SOURCE),)},
    {"names": ("DogLog",), "uuids": ("65592ce1-2251-4a31-8e4b-2df20dacebe4",),
     "sources": (("https://doglog.dev/", "DogLog documentation discovery", _REGISTRY_SOURCE),)},
)


def _https_root(value):
    if not isinstance(value, str) or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    try:
        parts = urlsplit(value)
        return (parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password
                and not parts.query and not parts.fragment and "\\" not in value
                and all(segment not in {".", ".."} and "%" not in segment for segment in parts.path.split("/")))
    except ValueError:
        return False


def _coordinate(dependency):
    if not isinstance(dependency, dict):
        return None
    group, artifact, version = (dependency.get(key) for key in ("groupId", "artifactId", "version"))
    if not all(isinstance(value, str) and value.strip() for value in (group, artifact, version)):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)*", group):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*", artifact) or ".." in artifact:
        return None
    # Gradle selectors, ranges, substitutions and snapshots do not identify one
    # immutable artifact. Never replace them with a guessed current version.
    if (not re.fullmatch(r"v?\d[A-Za-z0-9_.\-]*", version) or ".." in version
            or "snapshot" in version.casefold()):
        return None
    return group, artifact, version


def artifact_candidates(vendor):
    """Return stable source/Javadoc JAR candidates for exact declared coordinates.

    These records deliberately say neither 'downloaded' nor 'compatible'. The
    manifest's overall version is never substituted for an artifact's version,
    and no Maven root is inferred from a URL or registry label.
    """
    artifacts, seen = [], set()
    dependencies = vendor.get("javaDependencies", [])
    roots = vendor.get("mavenUrls", [])
    if not isinstance(dependencies, list) or not isinstance(roots, list):
        return artifacts
    if vendor.get("status") in {"malformed", "unreadable"}:
        return artifacts
    for dependency in dependencies:
        parsed = _coordinate(dependency)
        if parsed is None:
            continue
        group, artifact, version = parsed
        coordinate = ":".join(parsed)
        for root in roots:
            if not _https_root(root):
                continue
            for classifier in ("sources", "javadoc"):
                relative = "/".join((group.replace(".", "/"), artifact, version,
                                     artifact + "-" + version + "-" + classifier + ".jar"))
                canonical_url = root.rstrip("/") + "/" + quote(relative, safe="/-._")
                urls = [canonical_url]
                parts = urlsplit(canonical_url)
                if (parts.hostname == "frcmaven.wpi.edu" and parts.path.startswith("/artifactory/")
                        and not parts.path.startswith("/artifactory/api/")):
                    urls.append(parts._replace(path=parts.path.replace("/artifactory/", "/artifactory/api/download/", 1)).geturl())
                for url in urls:
                    if url in seen:
                        continue
                    seen.add(url)
                    artifacts.append({"url": url, "library": vendor.get("name") or group + ":" + artifact,
                                      "version": version, "classifier": classifier, "coordinate": coordinate,
                                      "groupId": group, "artifactId": artifact, "maven_root": root,
                                      "endpoint": "canonical" if url == canonical_url else "jfrog_api_download",
                                      "status": "candidate", "exists": "unknown", "compatibility": "unknown",
                                      "authority": "project_supplied",
                                      "provenance": {"path": vendor.get("path"), "sha256": vendor.get("sha256"),
                                                     "basis": "valid manifest javaDependencies coordinate and declared mavenUrls"}})
    return artifacts


def _official_sources(vendor):
    names = {str(vendor.get("name") or "").casefold()}
    uuid = str(vendor.get("uuid") or "").casefold()
    sources = []
    for entry in _REGISTRY:
        if names.intersection(name.casefold() for name in entry["names"]) or uuid in entry["uuids"]:
            for url, purpose, source in entry["sources"]:
                sources.append({"url": url, "purpose": purpose, "compatibility": "unknown",
                                "provenance_url": source, "status": "discovery",
                                "authority": "registry_discovery", "trust": "discovery"})
    return sources


def _manifest_identity(vendor):
    return {"path": vendor.get("path"), "name": vendor.get("name"),
            "version": vendor.get("version"), "uuid": vendor.get("uuid"),
            "frcYear": vendor.get("frcYear"), "status": vendor.get("status")}


def research_vendor(profile, name):
    """Produce actionable offline research, including for unrecognized vendors."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Vendor name or UUID must be nonempty")
    query = name.strip().casefold()
    vendors = profile.get("vendors", [])
    matches = [vendor for vendor in vendors if isinstance(vendor, dict)
               and any(isinstance(vendor.get(field), str) and vendor[field].casefold() == query
                       for field in ("name", "uuid"))]
    # Friendly known aliases are accepted only when they identify an actually
    # declared vendor. They never fabricate an installed dependency.
    if not matches:
        for entry in _REGISTRY:
            if query in {alias.casefold() for alias in entry["names"]}:
                matches.extend(vendor for vendor in vendors if isinstance(vendor, dict)
                               and (str(vendor.get("name") or "").casefold() in {alias.casefold() for alias in entry["names"]}
                                    or str(vendor.get("uuid") or "").casefold() in entry["uuids"]))
    report = {"query": name, "status": "found" if len(matches) == 1 else "ambiguous" if matches else "not_found",
              "dependency": matches[0] if len(matches) == 1 else None, "matches": matches,
              "artifacts": [], "official_sources": [], "actions": [],
              "uncertainties": ["A vendordep manifest declares dependency identity, not installation, resolution, or behavioral semantics.",
                                "Maven source/Javadoc URLs are unverified candidates; publication and successful fetch must be established.",
                                "Current/latest/stable documentation compatibility with the installed version is unknown until researched.",
                                "Manifest Maven roots and jsonUrl are project-supplied discovery leads, not authenticated vendor authority.",
                                "No network access, dependency installation, or Gradle execution was performed."]}
    general = {"url": "https://github.com/wpilibsuite/vendor-json-repo", "purpose": "Official WPILib vendor manifest and publisher discovery",
               "compatibility": "unknown", "provenance_url": _WPILIB_GUIDANCE, "status": "discovery",
               "authority": "registry_discovery", "trust": "discovery"}
    report["official_sources"].append(general)
    if not matches:
        report["uncertainties"].append("No matching declared name or UUID; no version or coordinates inferred from filenames or the registry.")
        report["actions"].extend([
            {"kind": "identify_manifest", "description": "Inspect vendordeps issues and available declared names/UUIDs; provide a valid manifest for this vendor.",
             "available": [{"name": vendor.get("name"), "uuid": vendor.get("uuid"), "path": vendor.get("path")} for vendor in vendors if isinstance(vendor, dict)]},
            {"kind": "discover_publisher", "url": general["url"], "description": "Find publisher-owned documentation and releases; do not equate registry current releases with an installed version."}])
        return report
    if len(matches) > 1:
        report["uncertainties"].append("Multiple manifests match; select a unique UUID or resolve conflicting manifests before fetching artifacts.")
    seen_sources = {general["url"]}
    for vendor in matches:
        for source in _official_sources(vendor):
            if source["url"] not in seen_sources:
                report["official_sources"].append(source)
                seen_sources.add(source["url"])
        # Ambiguous reports retain identities but do not mix incompatible archive
        # choices for the caller's fetch command.
        if len(matches) == 1:
            report["artifacts"] = artifact_candidates(vendor)
        identity = _manifest_identity(vendor)
        report["actions"].append({"kind": "verify_identity", "dependency": identity,
                                  "description": "Confirm publisher identity, frcYear and artifact versions; manifest version may differ from each Java artifact version."})
        if vendor.get("status") in {"malformed", "unreadable"}:
            report["uncertainties"].append("Manifest has inspection issues: " + str(vendor.get("path")))
        url = vendor.get("jsonUrl")
        if url:
            report["actions"].append({"kind": "discover_manifest", "url": url, "trust": "project-declared",
                                      "authority": "project_supplied", "compatibility": "unknown",
                                      "description": "Inspect publisher provenance and release history; do not overwrite the installed identity with current JSON."})
        roots = vendor.get("mavenUrls", [])
        if not isinstance(roots, list):
            roots = []
        for root in roots:
            report["actions"].append({"kind": "discover_maven", "url": root, "trust": "project-declared",
                                      "authority": "project_supplied",
                                      "usable_https_root": _https_root(root), "compatibility": "unknown",
                                      "description": "Inspect repository metadata/POM for the declared artifact version, publisher, SCM, licenses and available classifiers."})
        dependencies = vendor.get("javaDependencies", [])
        if not isinstance(dependencies, list):
            dependencies = []
        for dependency in dependencies:
            if _coordinate(dependency) is None:
                report["uncertainties"].append("Java dependency lacks an exact supported coordinate; no artifact URL guessed: " + str(dependency))
        if not _official_sources(vendor):
            report["actions"].append({"kind": "discover_publisher", "url": general["url"], "dependency": identity,
                                      "description": "Unfamiliar vendor: trace manifest jsonUrl, Maven POM/SCM and official registry to publisher-owned docs/source; corroborate ownership before trusting behavior."})
        report["actions"].append({"kind": "verify_behavior", "dependency": identity,
                                  "description": "Retrieve exact-version sources and Javadoc if published, then consult version-matched official docs, implementation and tests; preserve provenance and state unresolved compatibility."})
    if report["artifacts"]:
        report["actions"].append({"kind": "fetch_artifacts", "description": "Try the reported source/Javadoc candidates; ingest only successfully fetched archives with the coordinate version. Report missing classifiers explicitly.",
                                  "authority": "publisher_coordinate", "requires_explicit_cli": True})
    elif len(matches) == 1:
        report["uncertainties"].append("No eligible exact artifact candidates; missing/unsupported coordinates or HTTPS Maven roots. Do not substitute a latest release.")
        report["actions"].append({"kind": "resolve_coordinates", "description": "Obtain explicit Java coordinates and HTTPS Maven roots from the publisher or resolved dependency evidence without executing untrusted project code."})
    return report