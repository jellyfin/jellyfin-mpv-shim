#!/usr/bin/env python3
"""Merge Weblate's translations and the current template, as one pull request.

    python3 tools/weblate_sync.py --dry-run   # build the branch, print the diff stat, stop
    python3 tools/weblate_sync.py             # ...and push it and open the PR

This is the "explicitly asked" exception to the never-`--merge` rule in
STARTHERE.md (owner, 2026-12-19): it runs `./regen_pot.sh --merge`, which
rewrites every locale, so **its PR has to be merged within the hour** or it is
stale before it lands (docs/i18n.md section 4).

From a clean tree: fetch `weblate` and `origin`, branch off ``--base``, merge
`weblate/master`, regenerate the template and merge it into every locale
against `weblate/master`, mark what would raise fuzzy (`po_lint.py --fuzzy`),
and commit. A merge conflict stops it with the branch left for a person.
Needs `git`, `msgmerge`/`xgettext` (for `regen_pot.sh`) and, without
`--dry-run`, `gh`.
"""

import argparse
import datetime
import glob
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCALES = "jellyfin_mpv_shim/messages/*/LC_MESSAGES/base.po"


def run(*cmd, env=None, check=True, capture=False):
    print("+ " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=ROOT, check=check, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          env=dict(os.environ, **(env or {})))


def out(*cmd):
    return run(*cmd, capture=True).stdout.strip()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="stop before pushing; print the diff stat")
    ap.add_argument("--base", default="origin/master",
                    help="what the branch starts from (default origin/master)")
    ap.add_argument("--branch", default="i18n/weblate-sync-"
                    + datetime.date.today().strftime("%Y%m%d"))
    args = ap.parse_args(argv)

    if out("git", "status", "--porcelain", "--untracked-files=no"):
        sys.exit("The tree has uncommitted changes; commit or stash them "
                 "first.")
    run("git", "fetch", "weblate")
    run("git", "fetch", "origin")
    run("git", "switch", "-c", args.branch, args.base)
    merged = run("git", "merge", "--no-edit", "weblate/master", check=False)
    if merged.returncode:
        sys.exit("Merging weblate/master conflicted. The branch %s is left "
                 "mid-merge for a person to resolve." % args.branch)
    run("./regen_pot.sh", "--merge", env={"MASTER_REF": "weblate/master"})
    run(sys.executable, "tools/po_lint.py", "--fuzzy",
        *sorted(glob.glob(LOCALES, root_dir=ROOT)))
    run("git", "add", "jellyfin_mpv_shim/messages")
    if run("git", "diff", "--cached", "--quiet", check=False).returncode:
        run("git", "commit", "-m",
            "Translations: merge Weblate and the current template\n\n"
            "tools/weblate_sync.py: regen_pot.sh --merge against "
            "weblate/master,\nthen po_lint.py --fuzzy. Merge within the hour "
            "(docs/i18n.md section 4).")
    run("git", "--no-pager", "diff", "--stat", args.base + "...HEAD")
    if args.dry_run:
        print("\nDry run: %s is built and not pushed." % args.branch)
        return 0
    run("git", "push", "-u", "origin", args.branch)
    run("gh", "pr", "create", "--base", "master", "--head", args.branch,
        "--title", "Translations: merge Weblate and the current template",
        "--body", "Made by `tools/weblate_sync.py`. It rewrites every "
        "locale, so please merge within the hour (docs/i18n.md section 4).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
