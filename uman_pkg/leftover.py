# SPDX-License-Identifier: GPL-2.0+
# Copyright 2026 Canonical Ltd
# Written by Simon Glass <simon.glass@canonical.com>

"""Find local work which never reached the CI remote's master branch

After a batch of merge requests is merged, a local branch can still hold
commits which were made after its MR merged, or were never pushed at all.
Checking subjects alone gives many false alarms, since commits land under
a different title, get squashed or are reworked by a later commit. This
module checks the code instead: a commit counts as landed if its patch is
in master, if it reverse-applies to master, or if nearly all of the lines
it adds are present in master.

This is read-only: it does not fetch, push or change any branch.
"""

from collections import namedtuple
import difflib
from datetime import datetime, timedelta, timezone
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request

# pylint: disable=import-error
from u_boot_pylib import command
from u_boot_pylib import tout

from uman_pkg import control

# Subjects of commits which are never meant to land as they are
NOISE = [
    r'^configs: Resync with savedefconfig',
    r'\bWIP\b',
    r'^(fixup|squash|amend)! ',
    r'^(tmp|temp|hack|wip)\b',
    r'^TEST ONLY',
    r'\bDO NOT (MERGE|SUBMIT|APPLY)\b',
]

# Fraction of a commit's lines which must be in master for it to count as
# landed
LANDED_RATIO = .9

# Fraction which is enough when master has a commit with the same subject,
# since the code was likely reworked during review
REWORKED_RATIO = .5

# How alike two subjects must be for a commit to count as reworked, and to
# be mentioned as a possible match
SAME_SUBJECT = .85
LIKE_SUBJECT = .7

# Suffixes which mark a copy of a branch, e.g. 'mz33-backup-0928'
COPY_SUFFIX = r'-(backup|old|orig|pre|base|rebase|test|v\d+)(-.*)?$'

# Lines which are too common to say anything about whether code landed
MIN_LINE_LEN = 6

# A branch's commit: hash, commit time, subject and patch ID
Commit = namedtuple('Commit', 'sha when subject pid')

# A branch's state: name, tip time, merge base and commits not in master
Branch = namedtuple('Branch', 'name when base commits')


def git(*args, **kwargs):
    """Run a git command and return its output

    Args:
        args (list of str): Arguments to git
        kwargs (dict): Extra arguments for command.run_pipe()

    Returns:
        str: Output, or None if the command failed
    """
    result = command.run_pipe([['git'] + list(args)], capture=True,
                              capture_stderr=True, raise_on_error=False,
                              **kwargs)
    if result.return_code:
        return None
    return result.stdout


def is_noise(subject):
    """Check whether a commit is one that is not meant to land

    Args:
        subject (str): Commit subject

    Returns:
        bool: True to ignore the commit
    """
    return any(re.search(pat, subject, re.IGNORECASE) for pat in NOISE)


def get_branches(days, older, names):
    """Get the local branches to look at

    Args:
        days (int): Only include branches committed to in this many days
        older (int): Leave out branches committed to in this many days
        names (list of str): Branches to look at, or None for all

    Returns:
        list of tuple: (name, time) for each branch, newest first
    """
    out = git('for-each-ref', '--sort=-committerdate',
              '--format=%(refname) %(committerdate:unix)', 'refs/heads')
    now = time.time()
    branches = []
    for line in (out or '').splitlines():
        ref, when = line.rsplit(' ', 1)
        name = ref.removeprefix('refs/heads/')
        when = int(when)
        if names:
            if name in names:
                branches.append((name, when))
        elif older * 86400 <= now - when <= days * 86400:
            branches.append((name, when))
    return branches


def get_patch_ids(*rev_args):
    """Get the patch ID of each commit in a range

    Args:
        rev_args (list of str): Arguments to select the commits

    Returns:
        dict: Patch ID for each commit hash
    """
    result = command.run_pipe(
        [['git', 'log', '-p', '--no-merges', '--format=commit %H'] +
         list(rev_args), ['git', 'patch-id', '--stable']],
        capture=True, raise_on_error=False)
    pids = {}
    for line in (result.stdout or '').splitlines():
        pid, sha = line.split()
        pids[sha] = pid
    return pids


def get_commits(base, tip):
    """Get the commits on a branch

    Args:
        base (str): Merge base of the branch with master
        tip (str): Branch name

    Returns:
        list of Commit: Commits, oldest first
    """
    rng = f'{base}..{tip}'
    pids = get_patch_ids(rng)
    out = git('log', '--reverse', '--no-merges', '--format=%H %ct %s', rng)
    commits = []
    for line in (out or '').splitlines():
        sha, when, subject = (line.split(' ', 2) + [''])[:3]
        commits.append(Commit(sha, int(when), subject, pids.get(sha)))
    return commits


def read_branch(name, when, target, max_commits):
    """Read a branch's commits which are not already in master

    Args:
        name (str): Branch name
        when (int): Time of the branch's last commit
        target (str): Master branch, e.g. 'ci/master'
        max_commits (int): Most commits a branch based on master can have

    Returns:
        Branch: Branch info, with commits None if the branch is not based
            on master
    """
    ref = f'refs/heads/{name}'
    base = git('merge-base', ref, target)
    if not base:
        return Branch(name, when, None, None)
    base = base.strip()
    count = int(git('rev-list', '--count', f'{base}..{ref}') or 0)
    if count > max_commits:
        return Branch(name, when, base, None)
    commits = get_commits(base, ref) if count else []
    return Branch(name, when, base, commits)


class Master:
    """Information about the master branch, used to see if code landed

    Properties:
        target (str): Master branch, e.g. 'ci/master'
        pids (set of str): Patch IDs of recent master commits
        subjects (dict): Hash of the newest recent commit with each subject
        subject_of (dict): Subject of each commit in subjects
        index (str): Filename of an index holding master's tree
        files (dict): Lines of each file in master, stripped of whitespace
    """
    def __init__(self, target, since):
        self.target = target
        self.pids = set(get_patch_ids(target, f'--since={since}').values())
        self.subjects = {}
        out = git('log', '--no-merges', '--format=%H %s', f'--since={since}',
                  target)
        for line in reversed((out or '').splitlines()):
            sha, subject = (line.split(' ', 1) + [''])[:2]
            self.subjects[subject] = sha
        self.subject_of = {sha: subject
                           for subject, sha in self.subjects.items()}
        fd, self.index = tempfile.mkstemp(prefix='uman-leftover.')
        os.close(fd)
        git('read-tree', target, env=self.env())
        self.files = {}

    def env(self):
        """Get the environment which selects master's index

        Returns:
            dict: Environment variables
        """
        return dict(os.environ, GIT_INDEX_FILE=self.index)

    def close(self):
        """Remove the temporary index"""
        os.remove(self.index)

    def get_lines(self, path):
        """Get the lines of a file in master, stripped of whitespace

        Args:
            path (str): Path to the file

        Returns:
            set of str: Lines, or None if master does not have the file
        """
        if path not in self.files:
            data = git('show', f'{self.target}:{path}')
            self.files[path] = (None if data is None else
                                {line.strip() for line in data.splitlines()})
        return self.files[path]

    def reverse_applies(self, sha):
        """Check whether master already has a commit's changes

        Args:
            sha (str): Commit hash

        Returns:
            bool: True if the commit's patch reverse-applies to master
        """
        result = command.run_pipe(
            [['git', 'show', '--format=', '--binary', sha],
             ['git', 'apply', '--cached', '--check', '-R']],
            capture=True, capture_stderr=True, raise_on_error=False,
            env=self.env())
        return not result.return_code

    def line_ratio(self, sha):
        """Work out how much of a commit's code is present in master

        Looks at the lines the commit adds, or at the lines it removes if it
        adds nothing. Short lines such as braces are ignored.

        Args:
            sha (str): Commit hash

        Returns:
            float: Fraction of the lines which are as the commit leaves
                them, or None if the commit has no lines worth checking
        """
        diff = git('show', '--format=', sha) or ''
        added = []
        removed = []
        path = None
        for line in diff.splitlines():
            if line.startswith('+++ '):
                path = line[6:] if line.startswith('+++ b/') else None
            elif line.startswith('--- ') or not path:
                continue
            elif line.startswith('+'):
                added.append((path, line[1:].strip()))
            elif line.startswith('-'):
                removed.append((path, line[1:].strip()))
        added = [item for item in added if len(item[1]) >= MIN_LINE_LEN]
        removed = [item for item in removed if len(item[1]) >= MIN_LINE_LEN]
        if added:
            found = sum(1 for path, text in added
                        if text in (self.get_lines(path) or ()))
            return found / len(added)
        if removed:
            gone = sum(1 for path, text in removed
                       if text not in (self.get_lines(path) or ()))
            return gone / len(removed)
        return None

    def check(self, commit):
        """Check whether a commit's code is in master

        Args:
            commit (Commit): Commit to check

        Returns:
            tuple:
                bool: True if the code is in master
                str: Reason or note
        """
        if commit.pid in self.pids:
            return True, 'patch is in master'
        if self.reverse_applies(commit.sha):
            return True, 'reverse-applies to master'
        ratio = self.line_ratio(commit.sha)
        if ratio is not None and ratio >= LANDED_RATIO:
            return True, f'{ratio:.0%} of its lines are in master'
        notes = []
        like, match = self.find_subject(commit.subject)
        if like >= SAME_SUBJECT and ratio and ratio >= REWORKED_RATIO:
            return True, (f'reworked as {match[:11]}; {ratio:.0%} of its '
                          'lines are in master')
        if like == 1:
            notes.append(f'subject in master as {match[:11]}, code differs')
        elif like >= LIKE_SUBJECT:
            notes.append(f'like {match[:11]} '
                         f"'{self.subject_of[match]}'")
        if ratio:
            notes.append(f'{ratio:.0%} of its lines are in master')
        return False, '; '.join(notes)

    def find_subject(self, subject):
        """Find the master commit whose subject is most like a subject

        Args:
            subject (str): Subject to look for

        Returns:
            tuple:
                float: How alike the subjects are, from 0 to 1
                str: Hash of the master commit, or None if none is alike
        """
        if subject in self.subjects:
            return 1, self.subjects[subject]
        matcher = difflib.SequenceMatcher(None, '', subject)
        best = 0, None
        for other, sha in self.subjects.items():
            matcher.set_seq1(other)
            if (matcher.real_quick_ratio() > best[0] and
                    matcher.quick_ratio() > best[0]):
                best = max(best, (matcher.ratio(), sha))
        return best


def get_mrs(remote, since):
    """Get the merge requests updated since a time, without a token

    Args:
        remote (str): Name of the git remote holding the project
        since (datetime): Only include MRs updated since this time

    Returns:
        dict: For each source branch, the newest MR, as a dict from GitLab
    """
    url = git('remote', 'get-url', remote)
    if not url:
        tout.warning(f"No remote '{remote}': not checking merge requests")
        return {}
    url = url.strip()
    match = (re.match(r'^[^@/]+@([^:]+):(.+?)(\.git)?$', url) or
             re.match(r'^\w+://(?:[^@/]*@)?([^/:]+)(?::\d+)?/(.+?)(\.git)?$',
                      url))
    if not match:
        tout.warning(f"Cannot parse the URL of remote '{remote}'")
        return {}
    host, proj = match.group(1), match.group(2)
    base = (f'https://{host}/api/v4/projects/'
            f"{urllib.parse.quote(proj, safe='')}/merge_requests")
    after = since.strftime('%Y-%m-%dT%H:%M:%SZ')
    mrs = {}
    page = 1
    while page:
        query = urllib.parse.urlencode({
            'state': 'all', 'per_page': 100, 'page': page,
            'updated_after': after, 'order_by': 'updated_at', 'sort': 'asc'})
        try:
            with urllib.request.urlopen(f'{base}?{query}',
                                        timeout=30) as resp:
                data = json.load(resp)
                page = int(resp.headers.get('X-Next-Page') or 0)
        except (OSError, ValueError) as exc:
            tout.warning(f'Cannot read merge requests from {host}: {exc}')
            return mrs
        for mr in data:
            mrs[mr['source_branch']] = mr
    return mrs


def describe_mr(mr):
    """Describe a merge request in a few words

    Args:
        mr (dict): Merge request from GitLab, or None

    Returns:
        str: Description, or '' if there is no MR
    """
    if not mr:
        return ''
    if mr['state'] == 'merged':
        return f"!{mr['iid']} merged {mr['merged_at'][:10]}"
    return f"!{mr['iid']} {mr['state']}"


def in_mr(mr, commits, remote, target):
    """Find which of a branch's commits are in its merge request

    Uses the MR's head if it is present locally, otherwise the remote's copy
    of the branch, if any

    Args:
        mr (dict): Merge request from GitLab
        commits (list of Commit): Commits to check
        remote (str): Name of the git remote holding the MR
        target (str): Master branch, e.g. 'ci/master'

    Returns:
        set of str: Hashes of the commits which are in the MR
    """
    head = mr['sha']
    if git('cat-file', '-e', f'{head}^{{commit}}') is None:
        head = f"{remote}/{mr['source_branch']}"
        if git('rev-parse', '--verify', '-q', head) is None:
            tout.info(f"!{mr['iid']}: head {mr['sha'][:11]} is not fetched")
            return set()
    pids = set(get_patch_ids(head, f'^{target}').values())
    return {c.sha for c in commits if c.pid in pids}


def is_variant(name, other):
    """Check whether a branch is a variant of another, judging by the names

    For example 'dtsa-v3', 'dtsa-pre' and 'gem-dtsa' are variants of 'dtsa',
    and 'mz33-old' is a variant of 'mz33-backup-0928'

    Args:
        name (str): Branch name
        other (str): Name of the other branch

    Returns:
        bool: True if one branch's name extends the other's
    """
    short, long = sorted([name, other], key=len)
    if long.startswith(f'{short}-') or long.endswith(f'-{short}'):
        return True
    stem = re.sub(COPY_SUFFIX, '', name)
    return stem != name and stem == re.sub(COPY_SUFFIX, '', other)


def find_variant(br, branches):
    """Find a newer branch which supersedes a branch

    Args:
        br (Branch): Branch to check
        branches (list of Branch): All branches

    Returns:
        str: Name of the newer branch, or None if there is none
    """
    for other in branches:
        if other.when > br.when and is_variant(br.name, other.name):
            return other.name
    return None


def check_branch(br, master, mr, pending, newer):
    """Find the commits in a branch whose code did not reach master

    Args:
        br (Branch): Branch to check
        master (Master): Master branch
        mr (dict): Merge request for the branch, or None
        pending (set of str): Hashes of commits in an MR which is open, or
            which merged after master was fetched
        newer (dict): Newest branch holding each commit subject, among the
            branches newer than this one

    Returns:
        list of tuple: (Commit, note) for each commit which did not land
    """
    todo = []
    for commit in br.commits:
        if is_noise(commit.subject):
            landed, note = True, 'ignored'
        elif commit.sha in pending:
            landed, note = True, f"in !{mr['iid']}, not yet in master"
        elif commit.subject in newer:
            landed, note = True, f'also in newer {newer[commit.subject]}'
        else:
            landed, note = master.check(commit)
        if landed:
            tout.info(f'{br.name}: {commit.sha[:11]} {commit.subject}: '
                      f'{note}')
        else:
            todo.append((commit, note))
    return todo


def find_leftovers(branches, master, mrs, report, remote):
    """Find the commits whose code did not reach master

    Args:
        branches (list of Branch): Branches to look at, newest first
        master (Master): Master branch
        mrs (dict): Merge request for each source branch
        report (set of str): Names of branches to report on; others are
            only used to see whether a newer branch carries a commit
        remote (str): Name of the git remote holding the MRs

    Returns:
        tuple:
            list of tuple: (Branch, list of (Commit, note)), for each branch
                with commits to report
            list of tuple: (name, newer name) for each branch left out
                since a newer variant of it supersedes it
    """
    newer = {}
    found = []
    variants = []
    tip_time = int(git('log', '-1', '--format=%ct', master.target))
    for br in branches:
        if br.name in report and br.commits:
            variant = find_variant(br, branches)
            if variant:
                tout.info(f'{br.name}: superseded by {variant}')
                variants.append((br.name, variant))
            else:
                mr = mrs.get(br.name)
                pending = set()
                if mr and (mr['state'] == 'opened' or (
                        mr['state'] == 'merged' and
                        mr_time(mr['merged_at']) > tip_time)):
                    pending = in_mr(mr, br.commits, remote, master.target)
                todo = check_branch(br, master, mr, pending, newer)
                if todo:
                    found.append((br, todo))
        for commit in br.commits or []:
            newer.setdefault(commit.subject, br.name)
    return found, variants


def mr_time(stamp):
    """Convert a GitLab timestamp to a Unix time

    Args:
        stamp (str): Timestamp, e.g. '2026-12-12T00:40:18.357Z'

    Returns:
        int: Seconds since the epoch
    """
    return int(datetime.fromisoformat(stamp.replace('Z', '+00:00'))
               .timestamp())


def show_leftovers(found, mrs):
    """Show the commits which did not reach master

    Args:
        found (list of tuple): Result from find_leftovers()
        mrs (dict): Merge request for each source branch
    """
    for br, todo in found:
        mr = describe_mr(mrs.get(br.name))
        date = datetime.fromtimestamp(br.when).strftime('%Y-%m-%d')
        print(f"{br.name}  {date}{f'  ({mr})' if mr else ''}")
        for commit, note in todo:
            date = datetime.fromtimestamp(commit.when).strftime('%Y-%m-%d')
            print(f'   {date} {commit.sha[:11]} {commit.subject}')
            if note:
                print(f'      {note}')
        print()


def read_branches(args, target):
    """Read the branches to check, along with any newer ones

    Branches newer than the window can carry commits from older ones, so
    they are read too

    Args:
        args (argparse.Namespace): Arguments from cmdline
        target (str): Master branch, e.g. 'ci/master'

    Returns:
        tuple:
            list of Branch: Branches based on master, newest first
            set of str: Names of the branches to report on
    """
    report = get_branches(args.days, args.older, args.branch)
    scan = report if args.branch else get_branches(args.days, 0, None)
    branches = []
    skipped = []
    for name, when in scan:
        br = read_branch(name, when, target, args.max_commits)
        if br.commits is None:
            skipped.append(name)
        else:
            branches.append(br)
    if skipped:
        tout.info(f"Not based on {target}: {' '.join(skipped)}")
    return branches, {name for name, _ in report}


def warn_late(mrs, target, remote):
    """Warn about MRs which merged after master was last fetched

    Args:
        mrs (dict): Merge request for each source branch
        target (str): Master branch, e.g. 'ci/master'
        remote (str): Name of the remote holding master
    """
    tip_time = int(git('log', '-1', '--format=%ct', target))
    late = sorted(mr['iid'] for mr in mrs.values()
                  if mr['merged_at'] and mr_time(mr['merged_at']) > tip_time)
    if late:
        tout.notice(f'{len(late)} MR(s) merged after {target} was fetched, '
                    f'e.g. !{late[-1]}: fetch {remote} for a full check')


def show_summary(found, variants, checked, skipped, target):
    """Show how many commits are missing and which branches were skipped

    Args:
        found (list of tuple): Result from find_leftovers()
        variants (list of tuple): Branches superseded by a newer variant
        checked (int): Number of branches checked
        skipped (int): Number of branches not based on master
        target (str): Master branch, e.g. 'ci/master'
    """
    total = sum(len(todo) for _, todo in found)
    print(f'{total} commit(s) in {len(found)} branch(es) missing from '
          f'{target}; checked {checked} branch(es)')
    if variants:
        print(f'Skipped {len(variants)} branch(es) superseded by a newer '
              'variant (-v to list)')
    if skipped:
        print(f'Skipped {skipped} branch(es) not based on {target}')


def run(args):
    """Find local work which never reached the CI remote's master

    Args:
        args (argparse.Namespace): Arguments from cmdline

    Returns:
        int: 0 on success, 1 on error
    """
    remote = control.get_ci_remote(args)
    target = f'{remote}/{args.target}'
    if git('rev-parse', '--verify', '-q', target) is None:
        tout.error(f'Cannot find {target}')
        return 1
    tip = git('log', '-1', '--format=%h %cd', '--date=short', target).strip()
    tout.notice(f'Checking against {target} ({tip})')

    branches, names = read_branches(args, target)
    bases = [br.base for br in branches if br.name in names and br.commits]
    if not bases:
        print(f'No local work missing from {target}')
        return 0
    oldest = min(int(git('log', '-1', '--format=%ct', base))
                 for base in bases)
    since = datetime.fromtimestamp(oldest, timezone.utc) - timedelta(days=1)
    mrs = {} if args.no_mr else get_mrs(remote, since)
    warn_late(mrs, target, remote)

    master = Master(target, since.strftime('%Y-%m-%d'))
    try:
        found, variants = find_leftovers(branches, master, mrs, names, remote)
    finally:
        master.close()
    show_leftovers(found, mrs)
    checked = sum(1 for br in branches if br.name in names)
    show_summary(found, variants, checked, len(names) - checked, target)
    return 0
