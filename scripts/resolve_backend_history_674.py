#!/usr/bin/env python3
"""Resolve only the reviewed history route conflict; never deploy or upload."""
import ast
import copy
import hashlib
import sys
from pathlib import Path

def require(condition, message):
    if not condition:
        raise SystemExit("STOP: " + message)

def dump(node):
    return ast.dump(node, include_attributes=False)

def route(tree):
    matches = [node for node in tree.body
               if isinstance(node, ast.FunctionDef) and node.name == "get_plan"]
    require(len(matches) == 1, "expected exactly one get_plan")
    return matches[0]

def history_block(fn):
    matches = [(node, i, child) for node in ast.walk(fn)
               if isinstance(getattr(node, "body", None), list)
               for i, child in enumerate(node.body)
               if isinstance(child, ast.If) and isinstance(child.test, ast.Name)
               and child.test.id == "history"]
    require(len(matches) == 1, "expected one history branch")
    return matches[0]

def read(path):
    return path.read_bytes().decode("utf-8")

def main():
    require(len(sys.argv) == 3, "usage: resolve_backend_history_674.py REPORT OUTPUT")
    report = Path(sys.argv[1]).resolve(strict=True)
    out = Path(sys.argv[2]).resolve()
    require(not out.exists(), "output already exists")
    source = read(report / "candidate/planning_api.py")
    lines = source.splitlines(keepends=True)
    markers = [(i, s.rstrip("\r\n")) for i, s in enumerate(lines)
               if s.startswith(("<<<<<<<", "=======", ">>>>>>>"))]
    require(len(markers) == 3, "unexpected merge marker count")
    (a, start), (b, middle), (c, end) = markers
    require((start, middle, end) == ("<<<<<<< VPS", "=======", ">>>>>>> HISTORY_FEATURE"),
            "unexpected merge labels")
    left, right = lines[a+1:b], lines[b+1:c]
    require([x.strip() for x in left] ==
            ["completion: bool = False,", "archive: bool = False):"],
            "VPS conflict changed")
    require([x.strip() for x in right] ==
            ["history: bool = False,",
             "history_limit: Annotated[int, Query(ge=1, le=100)] = 50,",
             "after_event_id: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0):"],
            "history conflict changed")
    require(left[-1].endswith("):\n"), "unexpected signature line ending")
    merged = "".join(lines[:a] + [left[0], left[-1][:-3] + ",\n"] + right + lines[c+1:])
    merged_tree = ast.parse(merged)
    vps_tree = ast.parse(read(report / "vps/planning_api.py"))
    feature_tree = ast.parse(read(report / "feature/planning_api.py"))
    fn = route(merged_tree)
    expected_names = ["completion", "archive", "history", "history_limit", "after_event_id"]
    require([x.arg for x in fn.args.args[-5:]] == expected_names, "merged signature mismatch")
    feature_fn = route(feature_tree)
    require([x.arg for x in feature_fn.args.args[-3:]] == expected_names[-3:], "feature signature mismatch")
    require([dump(x) for x in fn.args.args[-3:]] ==
            [dump(x) for x in feature_fn.args.args[-3:]], "history annotations changed")
    require([dump(x) for x in fn.args.defaults[-3:]] ==
            [dump(x) for x in feature_fn.args.defaults[-3:]], "history defaults changed")
    require(dump(history_block(fn)[2]) == dump(history_block(feature_fn)[2]), "history logic changed")
    # Prove the merged AST equals the VPS AST when the three opt-in
    # arguments and their single history branch are removed.
    stripped = copy.deepcopy(merged_tree)
    old_fn = route(stripped)
    del old_fn.args.args[-3:]
    del old_fn.args.defaults[-3:]
    parent, index, _ = history_block(old_fn)
    del parent.body[index]
    require(dump(stripped) == dump(vps_tree), "unexpected changes outside history feature")
    require(any(isinstance(n, ast.Constant) and
                n.value == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                for n in ast.walk(fn)), "VPS read isolation missing")
    tests = (report / "candidate/test_planning_api.py").read_bytes()
    require(tests == (report / "vps/test_planning_api.py").read_bytes(),
            "VPS regression tests changed unexpectedly")
    ast.parse(tests)
    out.mkdir(mode=0o700, parents=False)
    for name, data in [("planning_api.py", merged.encode("utf-8")),
                       ("test_planning_api.py", tests)]:
        path = out / name
        with path.open("xb") as handle:
            handle.write(data)
        path.chmod(0o600)
        print(f"SHA256 {name}: {hashlib.sha256(data).hexdigest()}")
    print("01 EXPECTED CONFLICT RESOLVED: OK")
    print("02 ORIGINAL VPS CODE AST PRESERVED: OK")
    print("03 GITHUB HISTORY LOGIC AND ARGUMENTS PRESERVED: OK")
    print("04 REPEATABLE READ AND READ ONLY PRESERVED: OK")
    print("05 VPS REGRESSION TEST SOURCE PRESERVED: OK")
    print("CANDIDATE NOT APPROVED FOR DEPLOYMENT")

if __name__ == "__main__":
    main()
