import json
import re
import subprocess
import sys


class MissingInstanceRef(ValueError):
    pass


def git(root, *args):
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            "safe.directory=" + root,
            "-C",
            root,
            *args,
        ],
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise ValueError("Git history query failed: " + args[0])
    return result.stdout


def commit(root, revision):
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise ValueError("history requires a full commit SHA")
    if git(root, "cat-file", "-t", revision).strip() != b"commit":
        raise ValueError("history object is not a commit")
    return revision


def injection(root, instance):
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", instance):
        return commit(root, instance)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", instance):
        raise ValueError("invalid Smith instance reference")
    candidates = set()
    for namespace in ("refs/heads/", "refs/tags/", "refs/remotes/origin/"):
        lines = git(root, "for-each-ref", "--format=%(refname)", namespace + instance)
        if (namespace + instance) in lines.decode().splitlines():
            value = (
                git(
                    root,
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    namespace + instance + "^{commit}",
                )
                .decode()
                .strip()
            )
            candidates.add(commit(root, value))
    if not candidates:
        raise MissingInstanceRef("unknown Smith injection reference")
    if len(candidates) != 1:
        raise ValueError("ambiguous Smith injection reference")
    return candidates.pop()


def parent(root, revision):
    raw = git(root, "cat-file", "commit", revision)
    parents = [
        line[7:].decode()
        for line in raw.split(b"\n\n", 1)[0].splitlines()
        if line.startswith(b"parent ")
    ]
    if len(parents) != 1:
        raise ValueError("Smith injection must have exactly one direct parent")
    return commit(root, parents[0])


def patch_id(patch):
    result = subprocess.run(
        ["git", "patch-id", "--verbatim"],
        input=patch,
        capture_output=True,
        timeout=30,
    )
    rows = result.stdout.splitlines()
    if result.returncode or len(rows) != 1:
        raise ValueError("Smith metadata must contain one valid injection patch")
    identity = rows[0].split()[0].decode()
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", identity):
        raise ValueError("invalid Smith patch identity")
    return identity


def resolve(root, instance, include_patch=False):
    tip = injection(root, instance)
    defective = tip
    basis = "swesmith-instance-single-parent-v1"
    subject = git(root, "show", "-s", "--format=%s", tip).strip()
    if subject == b"Remove F2P Tests":
        defective = parent(root, tip)
        statuses = git(
            root,
            "diff-tree",
            "--no-commit-id",
            "--name-status",
            "-r",
            "--no-renames",
            "-z",
            defective,
            tip,
        ).split(b"\0")[:-1]
        if not statuses or any(status != b"D" for status in statuses[::2]):
            raise ValueError("Smith test-hiding commit must only delete files")
        if git(root, "show", "-s", "--format=%s", defective).strip() != b"Bug Patch":
            raise ValueError("Smith test-hiding commit must follow the injection")
        basis = "swesmith-test-hiding-parent-v1"
    correct = parent(root, defective)
    paths = (
        git(
            root,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--no-renames",
            "-z",
            correct,
            defective,
        )
        .decode("utf-8")
        .split("\0")[:-1]
    )
    if not paths:
        raise ValueError("Smith injection has no changed paths")
    for path in paths:
        if (
            path.startswith("/")
            or "\\" in path
            or any(p in ("", ".", "..", ".git") for p in path.split("/"))
        ):
            raise ValueError("invalid historical source path")
    identity = {
        "correct_revision": correct,
        "injection_revision": defective,
        "source_paths": sorted(paths),
        "direction": "correct_to_defective",
        "logical_inverse": {"before": defective, "after": correct},
        "basis": basis,
    }
    if include_patch:
        identity["injection_patch"] = git(
            root,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--binary",
            "--no-renames",
            correct,
            defective,
        ).decode("utf-8")
    return identity


def observe(root, revision, path, limit):
    entries = git(root, "--literal-pathspecs", "ls-tree", "-z", revision, "--", path)
    if not entries:
        return None
    records = entries.split(b"\0")[:-1]
    if len(records) != 1:
        raise ValueError("history path does not identify one file")
    header, name = records[0].split(b"\t", 1)
    mode, kind, oid = header.split()
    if (
        name.decode("utf-8") != path
        or mode not in (b"100644", b"100755")
        or kind != b"blob"
    ):
        raise ValueError("history only supports ordinary files")
    size = int(git(root, "cat-file", "-s", oid.decode()))
    if size > limit:
        raise ValueError("history file exceeds bounded text policy")
    data = git(root, "cat-file", "blob", oid.decode())
    if len(data) != size or b"\0" in data:
        raise ValueError("history file violates bounded text policy")
    return data.decode("utf-8")


def freeze(payload):
    root = payload["root"]
    resolved = resolve(root, payload["instance"])
    pair = payload["history"]
    checkout = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if checkout != injection(root, payload["instance"]):
        raise ValueError("checkout differs from the authorized Smith task")
    if (
        resolved["correct_revision"] != pair["from_revision"]
        or resolved["injection_revision"] != pair["to_revision"]
    ):
        raise ValueError(
            "authorized history does not match the injection and direct parent"
        )
    paths = pair["source_paths"]
    if (
        not paths
        or len(paths) != len(set(paths))
        or set(paths) != set(resolved["source_paths"])
    ):
        raise ValueError("authorized paths must match the injection change set")
    result = []
    for revision in (pair["from_revision"], pair["to_revision"]):
        for path in paths:
            content = observe(root, revision, path, payload["limit"])
            result.append(
                {
                    "schema_version": "2",
                    "revision": revision,
                    "path": path,
                    "presence": "absent" if content is None else "present",
                    "content": content,
                    "authorization_ref": pair["authorization_ref"],
                    "repo_id": payload["repo_id"],
                    **{k: v for k, v in resolved.items() if k != "source_paths"},
                }
            )
    return result


if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    if request["operation"] == "resolve":
        try:
            value = resolve(
                request["root"],
                request["instance"],
                request.get("include_patch", False),
            )
        except MissingInstanceRef:
            value = {"missing_ref": request["instance"]}
    else:
        value = freeze(request)
    print(json.dumps(value, ensure_ascii=False))
