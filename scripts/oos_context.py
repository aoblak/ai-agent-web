#!/usr/bin/env python3
"""OOS Context Protocol 0.1.0: local-only agent-contract and integrity checks."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile
from datetime import datetime

VERSION = "0.1.0"
INDEX = "docs/INDEX.json"
ORDER = ["docs/INDEX.md", "docs/GOVERNANCE.md", "docs/GLOSSARY.md",
         "docs/PROJECT_STATE.md", "docs/MASTER_JOURNAL.md"]
REQUIRED = ["AGENTS.md"] + ORDER + ["scripts/oos_context.py"]
PRIORITY = ["SOURCE OF TRUTH", "JOURNAL", "PROJECT STATE",
            "GLOBAL KNOWLEDGE", "INDEX/LINKS"]
STATUSES = {"PROPOSED", "VERIFIED", "NEEDS-REVIEW", "UNKNOWN", "SUPERSEDED"}
VISIBILITIES = {"PUBLIC", "PRIVATE", "UNKNOWN"}
FIELDS = ["Summary", "Sources", "Integrity", "Independent", "Adverse", "Rollback", "Next"]
HANDOFF_STEPS = [("READY", "coordinator"), ("ASSIGNED", "coordinator"),
                 ("ACCEPTED", "owner"), ("IN_PROGRESS", "owner"),
                 ("RESULT_RETURNED", "owner"), ("VERIFIED", "reviewer"),
                 ("VERIFIED", "coordinator"), ("HANDED_OFF", "next_owner")]
CONTEXT_FILE_LIMIT = 4_000_000
CONTEXT_INDEX_LIMIT = 2_000_000
HANDOFF_ARTIFACT_LIMIT = 64 * 1024 * 1024
HANDOFF_BINDINGS = ["task_id", "attempt_id", "owner", "reviewer", "coordinator",
                    "next_owner", "source_commit"]
EVENT = re.compile(r'<!-- oos:event (\{[^\n]+\}) -->\n(.*?)<!-- /oos:event -->', re.S)
ID = re.compile(r"[A-Z][A-Z0-9._-]{2,79}\Z")


class ContextError(Exception):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContextError("Duplicate JSON key: " + key)
        result[key] = value
    return result


def decode_json(data):
    try:
        return json.loads(data, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError) as exc:
        raise ContextError("Invalid JSON: " + str(exc)) from exc


def local_file(root, relative):
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ContextError("Invalid repository-relative path")
    p = PurePosixPath(relative)
    if p.is_absolute() or any(part in {"..", "."} for part in p.parts):
        raise ContextError("Path escapes or ambiguously addresses repository: " + relative)
    target = root
    for part in p.parts:
        target = target / part
        if target.is_symlink():
            raise ContextError("Context paths cannot be symlinks: " + relative)
    if not target.is_file():
        raise ContextError("Missing context file: " + relative)
    return target


def read_limited(file, limit, label):
    """Enforce allocation limits during the read, including concurrent growth."""
    with file.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ContextError(label)
    return data


def load_manifest(root):
    data = read_limited(local_file(root, INDEX), CONTEXT_INDEX_LIMIT,
                        "Context index exceeds 2 MB")
    manifest = decode_json(data)
    if not isinstance(manifest, dict):
        raise ContextError("Index must be a JSON object")
    return manifest, data


def timestamp(value, name, nullable=False):
    if value is None and nullable:
        return
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timezone missing")
    except (AttributeError, TypeError, ValueError) as exc:
        raise ContextError("Invalid timezone-aware timestamp: " + name) from exc


def parse_events(text):
    events = []
    ids = set()
    matches = list(EVENT.finditer(text))
    if text.count("<!-- oos:event ") != len(matches) or text.count("<!-- /oos:event -->") != len(matches):
        raise ContextError("Malformed or unterminated journal event")
    for match in matches:
        meta = decode_json(match.group(1))
        body = match.group(2)
        if not isinstance(meta, dict):
            raise ContextError("Journal event metadata must be an object")
        event_id = meta.get("id")
        if not isinstance(event_id, str) or not ID.fullmatch(event_id) or event_id in ids:
            raise ContextError("Invalid or duplicate journal event ID: " + str(event_id))
        ids.add(event_id)
        timestamp(meta.get("recorded_at"), event_id + ".recorded_at")
        if "occurred_at" not in meta:
            raise ContextError("Missing occurred_at (use null if unknown): " + event_id)
        timestamp(meta["occurred_at"], event_id + ".occurred_at", nullable=True)
        if not isinstance(meta.get("actor"), str) or not meta["actor"].strip():
            raise ContextError("Missing journal actor: " + event_id)
        topics = meta.get("topics")
        if not isinstance(topics, list) or not topics or not all(isinstance(t, str) and t.strip() for t in topics):
            raise ContextError("Missing journal topics: " + event_id)
        if meta.get("status") not in STATUSES or meta.get("visibility") not in VISIBILITIES:
            raise ContextError("Invalid status or visibility: " + event_id)
        heading = re.search(r"^## (.+)$", body, re.M)
        if not heading or not heading.group(1).startswith(event_id + " — "):
            raise ContextError("Event heading must start with its ID: " + event_id)
        for field in FIELDS:
            line = re.search(r"^" + field + r":\s*(\S[^\n]*)$", body, re.M)
            if not line:
                raise ContextError("Missing event field " + field + ": " + event_id)
            if meta["status"] == "VERIFIED" and field in {"Integrity", "Independent", "Adverse"}:
                if not line.group(1).startswith("PASS — ") or len(line.group(1)[7:].strip()) < 12:
                    raise ContextError("VERIFIED requires PASS with evidence for " + field + ": " + event_id)
        locator = {"id": event_id, "title": heading.group(1), "topics": topics,
                   "recorded_at": meta["recorded_at"], "status": meta["status"],
                   "visibility": meta["visibility"], "path": "docs/MASTER_JOURNAL.md",
                   "sha256": sha(match.group(0).encode("utf-8"))}
        events.append((locator, match.group(0)))
    return events


def required_text(value, field):
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or value.upper() == "UNKNOWN" or "[" in value or "]" in value):
        raise ContextError("Missing or unresolved handoff field: " + field)
    return value


def read_handoff_artifact(file):
    """Bound allocation even if an artifact grows after stat or a prior pass."""
    if file.stat().st_size > HANDOFF_ARTIFACT_LIMIT:
        raise ContextError("Artifact exceeds 64 MiB gate limit")
    return read_limited(file, HANDOFF_ARTIFACT_LIMIT,
                        "Artifact exceeds 64 MiB gate limit")


def handoff_gate(root, policy):
    """Read-only gate over the existing journal; policy comes from a trusted caller.

    This validates recorded attestations, not provider identities or signatures.
    A dispatcher must authenticate writers and serialize dispatch against its ledger.
    """
    for field in HANDOFF_BINDINGS + ["journal_sha256"]:
        required_text(policy.get(field), field)
    if not re.fullmatch(r"[0-9a-f]{40}", policy["source_commit"]):
        raise ContextError("Handoff source must be an exact Git commit SHA")
    if not re.fullmatch(r"[0-9a-f]{64}", policy["journal_sha256"]):
        raise ContextError("Handoff journal must have an expected SHA-256")
    if policy["owner"] == policy["reviewer"]:
        raise ContextError("Independent reviewer must differ from result owner")
    root = Path(root).resolve()
    manifest, _ = load_manifest(root)
    errors, _, snapshots, _ = inspect(root, manifest)
    if errors:
        raise ContextError("Context invalid: " + "; ".join(errors))
    journal = snapshots["docs/MASTER_JOURNAL.md"]
    if sha(journal) != policy["journal_sha256"]:
        raise ContextError("Stale handoff journal revision")
    selected, attempts = [], []
    message_attempts = {}
    for match in EVENT.finditer(journal.decode("utf-8")):
        meta = decode_json(match.group(1))
        if "handoff" not in meta:
            continue  # Legacy prose entries cannot authorize a handoff.
        h = meta["handoff"]
        if not isinstance(h, dict):
            raise ContextError("Invalid structured handoff record")
        # A shared journal may contain other tasks using newer schemas. Their
        # identifiable records do not participate in this task's gate.
        if h.get("task_id") != policy["task_id"]:
            if h.get("task_id"):
                continue
            raise ContextError("Missing handoff task identifier")
        if h.get("schema") != "oos-handoff/1":
            raise ContextError("Invalid structured handoff record")
        attempt = required_text(h.get("attempt_id"), "attempt_id")
        if "message_id" in h:
            message = required_text(h["message_id"], "message_id")
            previous_attempt = message_attempts.setdefault(message, attempt)
            if previous_attempt != attempt:
                raise ContextError("Handoff message replayed across attempts")
        if not attempts or attempts[-1] != attempt:
            if attempt in attempts:
                raise ContextError("Interleaved or reopened handoff attempt")
            attempts.append(attempt)
        if attempt == policy["attempt_id"]:
            selected.append((meta, h))
    if not attempts or attempts[-1] != policy["attempt_id"]:
        raise ContextError("Missing or superseded handoff attempt")
    if len(selected) != len(HANDOFF_STEPS):
        raise ContextError("Incomplete, duplicate or invalidated handoff sequence")
    previous_time, criteria, artifacts = None, None, {}
    messages, file_snapshots = set(), {}
    for i, ((meta, h), (state, role)) in enumerate(zip(selected, HANDOFF_STEPS)):
        if h.get("state") != state or h.get("role") != role:
            raise ContextError("Invalid handoff transition at " + meta["id"])
        if any(h.get(field) != policy[field] for field in HANDOFF_BINDINGS):
            raise ContextError("Handoff owner, task, attempt or source mismatch")
        if meta["actor"] != policy[role] or meta["status"] != "VERIFIED":
            raise ContextError("Unverified event or unexpected handoff actor")
        timestamp(meta["occurred_at"], meta["id"] + ".occurred_at")
        event_time = datetime.fromisoformat(meta["occurred_at"].replace("Z", "+00:00"))
        recorded_time = datetime.fromisoformat(meta["recorded_at"].replace("Z", "+00:00"))
        if recorded_time < event_time or (previous_time and event_time < previous_time):
            raise ContextError("Handoff event timestamps are out of order")
        previous_time = event_time
        current_criteria = h.get("criteria")
        if not isinstance(current_criteria, list) or not current_criteria:
            raise ContextError("Handoff requires acceptance criteria")
        for item in current_criteria:
            required_text(item, "criteria")
        if len(set(current_criteria)) != len(current_criteria):
            raise ContextError("Duplicate acceptance criterion")
        if criteria is None:
            criteria = current_criteria
        elif criteria != current_criteria:
            raise ContextError("Acceptance criteria changed within an attempt")
        if i in {1, 2, 4, 5, 6, 7}:
            message = required_text(h.get("message_id"), "message_id")
            if message in messages:
                raise ContextError("Duplicate handoff delivery/receipt")
            messages.add(message)
        if i == 2 and h.get("in_reply_to") != selected[1][0]["id"]:
            raise ContextError("Acceptance does not reference this assignment")
        if i == 4:
            result = h.get("artifacts")
            if not isinstance(result, list) or not result:
                raise ContextError("Returned result requires actual artifacts")
            for artifact in result:
                if not isinstance(artifact, dict):
                    raise ContextError("Invalid returned artifact")
                artifact_id = required_text(artifact.get("id"), "artifact.id")
                path = required_text(artifact.get("path"), "artifact.path")
                digest = artifact.get("sha256")
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ContextError("Invalid artifact SHA-256")
                if artifact_id in artifacts or path in file_snapshots:
                    raise ContextError("Duplicate returned artifact")
                if PurePosixPath(path).as_posix() != path:
                    raise ContextError("Artifact path must be canonical and relative")
                file = local_file(root, path)
                data = read_handoff_artifact(file)
                if sha(data) != digest:
                    raise ContextError("Returned artifact hash mismatch: " + path)
                artifacts[artifact_id] = artifact
                file_snapshots[path] = data
        if i == 5:
            if h.get("result_event_id") != selected[4][0]["id"]:
                raise ContextError("Review does not reference this result")
            checks = h.get("checks")
            if not isinstance(checks, list) or len(checks) != len(criteria):
                raise ContextError("Review must cover every acceptance criterion")
            checked = set()
            for check in checks:
                if not isinstance(check, dict):
                    raise ContextError("Invalid review check")
                criterion = check.get("criterion")
                if not isinstance(criterion, str) or criterion not in criteria or criterion in checked:
                    raise ContextError("Invalid or duplicate reviewed criterion")
                evidence = check.get("evidence")
                if (check.get("ok") is not True or not isinstance(evidence, list) or not evidence
                        or not all(isinstance(e, str) and e in artifacts for e in evidence)):
                    raise ContextError("Review failed or lacks returned evidence")
                checked.add(criterion)
        if i == 6 and h.get("review_event_id") != selected[5][0]["id"]:
            raise ContextError("Coordinator did not confirm this review")
        if i == 7 and h.get("confirmation_event_id") != selected[6][0]["id"]:
            raise ContextError("Next owner did not acknowledge this confirmation")
    # Fail if a cooperative writer changed evidence while it was being checked.
    if read_limited(local_file(root, "docs/MASTER_JOURNAL.md"), CONTEXT_FILE_LIMIT,
                    "Context file exceeds 4 MB: docs/MASTER_JOURNAL.md") != journal:
        raise ContextError("Handoff journal changed during verification")
    for path, data in file_snapshots.items():
        if read_handoff_artifact(local_file(root, path)) != data:
            raise ContextError("Handoff artifact changed during verification")
    return {"status": "HANDOFF_VERIFIED", "scope": "recorded-attestations-and-local-bytes",
            **{field: policy[field] for field in HANDOFF_BINDINGS + ["journal_sha256"]},
            "confirmation_event_id": selected[6][0]["id"],
            "receipt_event_id": selected[7][0]["id"],
            "artifacts": list(artifacts.values())}


def guarded_continue(root, policy, continuation):
    """Invoke a trusted caller's continuation only after successful verification.

    No command/callback is loaded from journal content. This is not an exactly-once
    dispatcher: the caller owns its transaction/lock and authenticated transport.
    """
    return continuation(handoff_gate(root, policy))


def check_links(root, relative, text):
    errors = []
    for link in re.findall(r"\]\(([^)]+)\)", text):
        target = link.split("#", 1)[0].strip().strip("<>")
        if not target or re.match(r"https?://", target):
            continue
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            errors.append("Unsupported context link scheme in " + relative)
            continue
        candidate = Path(os.path.normpath(str(Path(relative).parent / target)))
        try:
            local_file(root, candidate.as_posix())
        except ContextError as exc:
            errors.append(str(exc) + " (linked from " + relative + ")")
    return errors


def inspect(root, manifest, compare_hashes=True):
    errors, warnings = [], []
    snapshots = {}
    if manifest.get("protocol") != "OOS Context Protocol" or manifest.get("version") != VERSION:
        errors.append("Unsupported protocol/version")
    if manifest.get("agent_contract_order") != ORDER:
        errors.append("Agent-contract order differs from protocol")
    if manifest.get("source_priority") != PRIORITY:
        errors.append("Evidence priority differs from protocol")
    project = manifest.get("project")
    if not isinstance(project, dict):
        errors.append("Missing project identity")
        project = {}
    if not project.get("id") or not project.get("name"):
        errors.append("Project ID and name are required; use UNKNOWN when unverified")
    if project.get("visibility") not in VISIBILITIES:
        errors.append("Invalid project visibility")
    if project.get("lifecycle") not in {"IDEA", "VALIDATED", "BUILDING", "TESTED", "PRODUCTION", "UNKNOWN"}:
        errors.append("Invalid project lifecycle")
    if project.get("review_status") not in STATUSES:
        errors.append("Invalid project review status")
    docs = manifest.get("documents")
    if not isinstance(docs, list):
        return ["documents must be a list"] + errors, warnings, snapshots, []
    paths = []
    for document in docs:
        if not isinstance(document, dict):
            errors.append("Invalid document record")
            continue
        path = document.get("path")
        if not isinstance(path, str):
            errors.append("Document path must be a string")
            continue
        if path in paths or path == INDEX:
            errors.append("Duplicate or self-referential document: " + path)
        paths.append(path)
        visibility = document.get("visibility")
        if visibility not in VISIBILITIES:
            errors.append("Invalid document visibility: " + path)
        if project.get("visibility") == "PUBLIC" and visibility != "PUBLIC":
            errors.append("Public context contains non-public document: " + path)
        try:
            data = read_limited(local_file(root, path), CONTEXT_FILE_LIMIT,
                                "Context file exceeds 4 MB: " + path)
            snapshots[path] = data
            if compare_hashes and document.get("sha256") != sha(data):
                errors.append("Stale SHA-256: " + path)
            if path.endswith(".md"):
                errors.extend(check_links(root, path, data.decode("utf-8")))
        except (ContextError, OSError, UnicodeError) as exc:
            errors.append(str(exc))
    for path in REQUIRED:
        if path not in paths:
            errors.append("Required document is not indexed: " + path)
    glossary = manifest.get("glossary", {})
    if not isinstance(glossary, dict):
        errors.append("Invalid glossary")
        glossary = {}
    for term in ["MJ", "PJ", "XJ", "UM", "FMU", "GS", "SOT", "NEEDS-REVIEW", "UNKNOWN"]:
        record = glossary.get(term)
        if not isinstance(record, dict) or record.get("status") not in STATUSES:
            errors.append("Missing or invalid glossary term: " + term)
        elif record["status"] == "VERIFIED" and (not record.get("meaning") or not record.get("source")):
            errors.append("Verified abbreviation lacks meaning/source: " + term)
        elif record["status"] in {"UNKNOWN", "NEEDS-REVIEW"}:
            warnings.append("Unresolved abbreviation: " + term)
    sources = manifest.get("sources")
    if not isinstance(sources, list):
        errors.append("Source registry must be a list")
        sources = []
    for source in sources:
        if not isinstance(source, dict) or source.get("status") not in STATUSES or source.get("visibility") not in VISIBILITIES:
            errors.append("Invalid source record")
            continue
        if project.get("visibility") == "PUBLIC" and source["visibility"] != "PUBLIC":
            errors.append("Public index discloses a non-public source locator")
        if source["status"] in {"UNKNOWN", "NEEDS-REVIEW"}:
            warnings.append("Unresolved source: " + str(source.get("id")))
        if source["status"] != "UNKNOWN" and (not source.get("locator") or not source.get("revision")):
            errors.append("Known source needs locator and revision: " + str(source.get("id")))
    try:
        events = parse_events(snapshots.get("docs/MASTER_JOURNAL.md", b"").decode("utf-8"))
        if project.get("visibility") == "PUBLIC" and any(e[0]["visibility"] != "PUBLIC" for e in events):
            errors.append("Public context contains a non-public journal entry")
        if compare_hashes and manifest.get("journal_entries") != [e[0] for e in events]:
            errors.append("Journal entry index is stale")
    except (ContextError, UnicodeError) as exc:
        errors.append(str(exc))
        events = []
    return errors, warnings, snapshots, events


def run(args):
    root = Path(args.root).resolve()
    if args.command == "handoff-gate":
        policy = {field: getattr(args, field) for field in HANDOFF_BINDINGS + ["journal_sha256"]}
        print(json.dumps(handoff_gate(root, policy), indent=2))
        return 0
    manifest, index_before = load_manifest(root)
    errors, warnings, snapshots, events = inspect(root, manifest, compare_hashes=args.command != "reindex")
    if errors:
        print(json.dumps({"status": "INVALID", "errors": errors, "warnings": warnings}, indent=2))
        return 1
    if args.command == "reindex":
        for doc in manifest["documents"]:
            doc["sha256"] = sha(snapshots[doc["path"]])
        manifest["journal_entries"] = [entry[0] for entry in events]
        output = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if not args.write:
            print(output.decode("utf-8"), end="")
            return 0
        index_path = local_file(root, INDEX)
        lock_path = index_path.with_name(".oos-index.lock")
        try:
            lock = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise ContextError("Index update already in progress; inspect stale lock before recovery") from exc
        temporary = None
        try:
            os.close(lock)
            if read_limited(index_path, CONTEXT_INDEX_LIMIT,
                            "Context index exceeds 2 MB") != index_before:
                raise ContextError("Index changed during reindex; retry from current state")
            for path, data in snapshots.items():
                if read_handoff_artifact(local_file(root, path)) != data:
                    raise ContextError("Source changed during reindex: " + path)
            with tempfile.NamedTemporaryFile(dir=index_path.parent, prefix=".oos-index-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(output)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, index_path.stat().st_mode & 0o777)
            os.replace(temporary, index_path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
            lock_path.unlink()
        print(json.dumps({"status": "REINDEXED", "index": INDEX, "journal_entries": len(events)}))
        return 0
    if args.command == "validate":
        print(json.dumps({"status": "VALID", "scope": "structural-integrity-only", "documents": len(snapshots),
                          "journal_entries": len(events), "warnings": warnings}, indent=2))
        return 0
    topic = args.topic.casefold().strip()
    if not topic:
        raise ContextError("load requires a non-empty topic")
    matches = [entry for entry in events if topic in (entry[0]["title"] + " " + " ".join(entry[0]["topics"])).casefold()]
    matches = sorted(matches, key=lambda e: datetime.fromisoformat(e[0]["recorded_at"].replace("Z", "+00:00")), reverse=True)
    selected = matches[:args.max_entries]
    payload = {"status": "CONTEXT_READY", "project": manifest["project"], "source_priority": PRIORITY,
               "warnings": warnings, "sources": manifest["sources"], "glossary": manifest["glossary"],
               "agent_contract_documents": [{"path": p, "content": snapshots[p].decode("utf-8")} for p in ORDER[:-1]],
               "journal_matches": [{"locator": e[0], "content": e[1]} for e in selected],
               "matching_entries": len(matches), "truncated": len(matches) > len(selected)}
    if not selected:
        payload["context_gap"] = "UNKNOWN: no local matching event; inspect source locators before inferring history"
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate")
    boot = commands.add_parser("load")
    boot.add_argument("--topic", required=True)
    boot.add_argument("--max-entries", type=int, choices=range(1, 21), default=5)
    reindex = commands.add_parser("reindex")
    reindex.add_argument("--write", action="store_true")
    gate = commands.add_parser("handoff-gate", help="Fail closed unless the exact handoff has verified evidence and receipt")
    for field in HANDOFF_BINDINGS + ["journal_sha256"]:
        gate.add_argument("--" + field.replace("_", "-"), required=True)
    args = parser.parse_args()
    try:
        return run(args)
    except (ContextError, OSError, KeyError, TypeError, UnicodeError) as exc:
        print(json.dumps({"status": "INVALID", "errors": [str(exc)]}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
