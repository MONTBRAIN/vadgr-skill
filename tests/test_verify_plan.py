"""The plan's iteration tables and version register, and the tracker, compared between two trees."""

import unittest

from oracle.answers import PAGE, PAGES
from verify.documents import Unreadable, compare_plan, compare_progress
from verify.facts import Facts, Stored

REPOS = {"vadgr": "o/vadgr", "vadgr-mobile": "o/vadgr-mobile", "vadgr-docs": "o/vadgr-docs"}
PULLS = "pulls?state=closed&sort=created&direction=desc&"


def at(path, page):
    return f"{path}per_page={PAGE}&page={page}"


def ok(body):
    return {"status": 200, "body": body}


def release(version, **more):
    return {"tag_name": f"v{version}", "draft": False, "prerelease": False, **more}


def stored(releases=None, tags=None, pulls=None):
    """One page of each list of each repository, with the rows given for a repository by name."""
    releases, tags, pulls = releases or {}, tags or {}, pulls or {}
    out = {}
    for name, full in REPOS.items():
        for kind, given in (("releases?", releases), ("tags?", tags), (PULLS, pulls)):
            value = given.get(name, [])
            if isinstance(value, dict):         # whole pages given, keyed by path
                out.update(value)
            else:
                out[at(f"repos/{full}/{kind}", 1)] = ok(value)
    return out


VADGR = [release("0.4.8"), release("0.4.9"), release("0.4.10"), release("0.5.0", draft=True),
         release("0.4.11", prerelease=True), release("0.4.13")]
VADGR_TAGS = [{"name": f"v{v}"} for v in ("0.4.8", "0.4.9", "0.4.10", "0.5.0", "0.4.11", "0.4.12")]


def facts(**more):
    return Facts(Stored(stored(**{"releases": {"vadgr": VADGR}, "tags": {"vadgr": VADGR_TAGS}, **more})), REPOS)


PLAN = """# Plan

## Where each repo is now

| Status | `vadgr` | `vadgr-mobile` | `vadgr-cloud` |
|---|---|---|---|
| Released | `0.4.9` | - | n/a |
| Phase | 1 | 1 | - |
| Repository | Existing | Existing | Planned |

## Phase 0: First

### The iterations in this phase

| # | iteration | `vadgr` | how it ends |
|---|---|---|---|
| 1 | a | `0.4.8` | x |
| 2 | b | `0.4.9` | y |

```
| 9 | example | `9.9.9` | z |
```

Prose about the phase.

## Phase 1: Second

### The iterations in this phase

| # | iteration | `vadgr` | how it ends |
|---|---|---|---|
| 1 | c | `0.5.0` | v |
"""

HEADER = ["#", "iteration", "`vadgr`", "how it ends"]
ROW1 = ["1", "a", "`0.4.8`", "x"]
ROW2 = ["2", "b", "`0.4.9`", "y"]


def plan(head, f=None):
    return compare_plan("PLANS.md", PLAN, head, f or facts(), REPOS)


def changed(old, new):
    assert PLAN.count(old) == 1, old
    return PLAN.replace(old, new)


class PlanTests(unittest.TestCase):
    def test_an_unchanged_plan_loses_nothing(self):
        self.assertEqual(plan(PLAN), ([], []))

    def test_each_change_of_a_row_is_lost_at_its_first_position(self):
        r1, r2 = "| 1 | a | `0.4.8` | x |\n", "| 2 | b | `0.4.9` | y |\n"
        cases = {
            "added": (changed(r2, r2 + "| 3 | d | `0.5.1` | w |\n"), [5, HEADER, ["3", "d", "`0.5.1`", "w"]]),
            "removed": (changed(r1, ""), [3, ROW1, ROW2]),
            "split": (changed(r2, "| 2 | b | `0.4.9` | y1 |\n| 2b | b | - | y2 |\n"), [4, ROW2, ["2", "b", "`0.4.9`", "y1"]]),
            "merged": (changed(r1 + r2, "| 1 | a and b | `0.4.8`, `0.4.9` | x |\n"), [3, ROW1, ["1", "a and b", "`0.4.8`, `0.4.9`", "x"]]),
            "swapped": (changed(r1 + r2, r2 + r1), [3, ROW1, ROW2]),
            "a cell": (changed(r2, "| 2 | b | `0.4.9` | z |\n"), [4, ROW2, ["2", "b", "`0.4.9`", "z"]]),
            "the header": (changed("| # | iteration | `vadgr` | how it ends |\n|---|---|---|---|\n| 1 | a",
                                   "| # | iteration | `vadgr` | end |\n|---|---|---|---|\n| 1 | a"),
                           [1, HEADER, ["#", "iteration", "`vadgr`", "end"]]),
        }
        for name, (head, (position, before, after)) in cases.items():
            self.assertEqual(plan(head), ([["plan", 0, position, before, after]], []), name)

    def test_a_table_for_a_new_phase_is_lost(self):
        head = PLAN + "\n## Phase 2: Third\n\n### The iterations in this phase\n\n| # | x |\n|---|---|\n"
        self.assertEqual(plan(head), ([["plan", 2, 8, None, ["#", "x"]]], []))

    def test_only_the_first_difference_is_lost(self):
        head = changed("| 1 | a | `0.4.8` | x |", "| 1 | a | `0.4.8` | X |").replace("| c | `0.5.0` | v |", "| c | `0.5.0` | V |")
        self.assertEqual([x[:3] for x in plan(head)[0]], [["plan", 0, 3]])
        head = changed("| c | `0.5.0` | v |", "| c | `0.5.0` | V |")
        self.assertEqual(plan(head)[0], [["plan", 1, 7, ["1", "c", "`0.5.0`", "v"], ["1", "c", "`0.5.0`", "V"]]])

    def test_a_row_moved_to_another_phase_and_phases_reordered_are_lost(self):
        r2 = "| 2 | b | `0.4.9` | y |\n"
        moved = changed(r2, "") + "\n## Phase 0: First, continued\n\n### The iterations in this phase\n\n" + r2
        self.assertEqual(plan(moved)[0][0][:3], ["plan", 1, 4])
        zero = PLAN[PLAN.index("## Phase 0"):PLAN.index("## Phase 1")]
        one = PLAN[PLAN.index("## Phase 1"):]
        swapped = PLAN[:PLAN.index("## Phase 0")] + one + "\n" + zero
        self.assertEqual(plan(swapped)[0][0][:3], ["plan", 1, 1])

    def test_a_second_iterations_section_is_lost(self):
        head = changed("Prose about the phase.\n", "Prose about the phase.\n\n### The iterations in this phase\n\n| 3 | d | - | w |\n")
        self.assertEqual(plan(head)[0], [["plan", 0, 5, HEADER, ["3", "d", "-", "w"]]])

    def test_the_example_in_a_fence_and_prose_change_with_no_loss(self):
        head = changed("| 9 | example | `9.9.9` | z |", "| 8 | another | - | q |").replace("Prose about", "Other prose on")
        self.assertEqual(plan(head), ([], []))

    def test_a_deleted_plan_loses_every_phase_and_the_register(self):
        lost, refused = plan(None)
        self.assertEqual(lost, [["plan", 0, 1, HEADER, None], ["register", "table"]])
        self.assertEqual(refused, [])

    def test_a_new_plan_loses_nothing(self):
        self.assertEqual(compare_plan("PLANS.md", None, PLAN, facts(), REPOS), ([], []))

    def test_a_head_that_cannot_be_read_is_refused_and_compared_as_empty(self):
        lost, refused = plan(PLAN + "\n```\nnever closed\n")
        self.assertEqual(refused, [("PLANS.md", "a code fence does not close")])
        self.assertEqual(lost, [["plan", 0, 1, HEADER, None], ["register", "table"]])

    def test_a_base_that_cannot_be_read_raises(self):
        with self.assertRaises(Unreadable):
            compare_plan("PLANS.md", PLAN + "\n```\n", PLAN, facts(), REPOS)
        with self.assertRaises(Unreadable):
            compare_plan("PLANS.md", "# Plan\n", PLAN, facts(), REPOS)


class RegisterTests(unittest.TestCase):
    def released(self, cell, f=None, column="vadgr"):
        olds = {"vadgr": "| Released | `0.4.9` | - | n/a |", "vadgr-mobile": "| Released | `0.4.9` | - | n/a |",
                "vadgr-cloud": "| Released | `0.4.9` | - | n/a |"}
        new = {"vadgr": f"| Released | {cell} | - | n/a |", "vadgr-mobile": f"| Released | `0.4.9` | {cell} | n/a |",
               "vadgr-cloud": f"| Released | `0.4.9` | - | {cell} |"}[column]
        return plan(changed(olds[column], new), f)

    def test_released_set_to_the_newest_release_passes(self):
        self.assertEqual(self.released("`0.4.10`"), ([], []))

    def test_released_set_to_anything_else_is_refused(self):
        for cell in ("`0.4.8`", "`0.4.12`", "`0.5.0`", "`0.4.11`", "`0.4.13`", "`0.4.10`, `0.4.9`", "0.4.10", "-"):
            self.assertEqual(self.released(cell), ([], [("PLANS.md", f"the version register names {cell} for vadgr, "
                                                                   "and its newest release is 0.4.10")]), cell)

    def test_a_repository_with_no_release_needs_a_dash(self):
        self.assertEqual(self.released("`0.1.0`", column="vadgr-mobile"),
                         ([], [("PLANS.md", "the version register names `0.1.0` for vadgr-mobile, and its newest release is none")]))

    def test_a_column_that_names_no_repository_needs_a_dash(self):
        self.assertEqual(self.released("-", column="vadgr-cloud"), ([], []))
        self.assertEqual(self.released("`0.1.0`", column="vadgr-cloud"),
                         ([], [("PLANS.md", "the version register names `0.1.0` for vadgr-cloud, and its newest release is none")]))

    def test_a_cut_list_refuses_what_it_cannot_decide(self):
        full = {at("repos/o/vadgr/releases?", p): ok([release(f"0.{p}.{k}") for k in range(PAGE)]) for p in range(1, PAGES + 1)}
        cut = facts(releases={"vadgr": full})
        reason = "the version register names `0.4.10` for vadgr: beyond the 20 pages read"
        self.assertEqual(self.released("`0.4.10`", cut), ([], [("PLANS.md", reason)]))
        tags = {at("repos/o/vadgr/tags?", p): ok([{"name": f"x{p}.{k}"} for k in range(PAGE)]) for p in range(1, PAGES + 1)}
        self.assertEqual(self.released("`0.4.10`", facts(tags={"vadgr": tags})), ([], [("PLANS.md", reason)]))

    def test_released_unchanged_while_stale_is_nothing(self):
        self.assertEqual(plan(PLAN), ([], []))

    def test_every_other_change_of_the_register_is_lost(self):
        cases = {
            "Phase": changed("| Phase | 1 | 1 | - |", "| Phase | 2 | 1 | - |"),
            "Owner": changed("| Repository | Existing | Existing | Planned |",
                             "| Repository | Existing | Existing | Planned |\n| Owner | a | b | c |"),
            "header": changed("| Status | `vadgr` | `vadgr-mobile` | `vadgr-cloud` |",
                              "| Status | `vadgr` | `vadgr-mobile` | `cloud` |"),
            "Repository": changed("| Repository | Existing | Existing | Planned |\n", ""),
        }
        for name, head in cases.items():
            self.assertEqual(plan(head), ([["register", name]], []), name)

    def test_a_register_the_head_removes_is_lost(self):
        head = changed("| Status | `vadgr`", "| State | `vadgr`")
        self.assertEqual(plan(head), ([["register", "table"]], []))
        head = changed("## Where each repo is now", "## Where things are")
        self.assertEqual(plan(head), ([["register", "table"]], []))

    def test_the_register_is_the_first_status_table_of_its_section(self):
        head = changed("| Repository | Existing | Existing | Planned |\n",
                       "| Repository | Existing | Existing | Planned |\n\n| Status | x |\n|---|---|\n| Released | `9.9.9` |\n")
        self.assertEqual(plan(head), ([], []))
        other = "| Status | `vadgr` | `vadgr-mobile` | `vadgr-cloud` |\n|---|---|---|---|\n| Released | `0.4.9` | - | n/a |\n"
        moved = changed("| Status | `vadgr`", "| State | `vadgr`")
        for head in (moved.replace("# Plan\n", "# Plan\n\n" + other), moved + "\n## Notes\n\n" + other):
            self.assertEqual(plan(head), ([["register", "table"]], []))


class RegisterReadingTests(unittest.TestCase):
    def test_a_cell_beyond_the_header_is_lost(self):
        self.assertEqual(plan(changed("| Phase | 1 | 1 | - |", "| Phase | 1 | 1 | - | 9 |")), ([["register", "Phase"]], []))

    def test_a_heading_or_an_end_inside_a_fence_is_not_read(self):
        fenced = "```\n## Where each repo is now\n\n| Status | x |\n|---|---|\n| Released | `9.9.9` |\n```\n"
        self.assertEqual(plan(changed("# Plan\n", "# Plan\n\n" + fenced)), ([], []))
        self.assertEqual(plan(changed("## Where each repo is now\n", "## Where each repo is now\n\n```\n## not an end\n```\n")), ([], []))
        self.assertEqual(plan(changed("## Where each repo is now\n", "## Where each repo is now\n\n# Part\n")),
                         ([["register", "table"]], []))

    def test_two_released_rows_in_the_base_are_compared_as_rows(self):
        base = changed("| Released | `0.4.9` | - | n/a |", "| Released | `0.4.9` | - | n/a |\n| Released | `0.4.8` | - | n/a |")
        head = changed("| Released | `0.4.9` | - | n/a |", "| Released | `0.4.10` | - | n/a |")
        self.assertEqual(compare_plan("PLANS.md", base, head, facts(), REPOS), ([["register", "Released"]], []))

    def test_an_empty_row_added_to_the_register_is_lost(self):
        self.assertEqual(plan(changed("| Phase | 1 | 1 | - |", "| Phase | 1 | 1 | - |\n|")), ([["register", ""]], []))

    def test_two_released_rows_in_the_head_are_compared_as_rows(self):
        head = changed("| Released | `0.4.9` | - | n/a |", "| Released | `0.4.9` | - | n/a |\n| Released | `0.4.10` | - | n/a |")
        self.assertEqual(plan(head), ([["register", "Released"]], []))

    def test_a_wider_header_is_lost_and_its_new_column_read(self):
        head = changed("| Status | `vadgr` | `vadgr-mobile` | `vadgr-cloud` |", "| Status | `vadgr` | `vadgr-mobile` | `vadgr-cloud` | `x` |").replace("|---|---|---|---|", "|---|---|---|---|---|", 1)
        head = head.replace("| Released | `0.4.9` | - | n/a |", "| Released | `0.4.9` | - | n/a | `1.0.0` |")
        self.assertEqual(plan(head), ([["register", "header"]],
                                      [("PLANS.md", "the version register names `1.0.0` for x, and its newest release is none")]))


PROGRESS = """# Progress

| repo | released | what it made true |
|---|---|---|
| vadgr | `0.4.9` | x |

| # | iteration | `vadgr` | `vadgr-cloud` | state |
|---|---|---|---|---|
| 1 | a | `0.4.9` | - | done |

Shipped in https://github.com/o/vadgr/pull/5.
An old line names https://github.com/o/vadgr/pull/11.
"""


def progress(head, f=None):
    return compare_progress("PROGRESS.md", PROGRESS, head, f or facts(pulls={"vadgr": PULLED}), REPOS)


PULLED = [{"number": 12, "merged_at": "2026-01-02T00:00:00Z"}, {"number": 11, "merged_at": None},
          {"number": 5, "merged_at": "2026-01-01T00:00:00Z"}]


def added(line):
    """The tracker with one line added after the shipped row, which is line 6."""
    return PROGRESS.replace("| vadgr | `0.4.9` | x |\n", "| vadgr | `0.4.9` | x |\n" + line + "\n")


def iteration(line):
    """The tracker with one row added to the iteration table, as line 10."""
    return PROGRESS.replace("| 1 | a | `0.4.9` | - | done |\n", "| 1 | a | `0.4.9` | - | done |\n" + line + "\n")


class ProgressTests(unittest.TestCase):
    def test_a_removed_and_a_changed_line_are_nothing(self):
        self.assertEqual(progress(PROGRESS.replace("| vadgr | `0.4.9` | x |\n", "")), [])
        self.assertEqual(progress(PROGRESS.replace("Shipped in", "Released in")), [])
        self.assertEqual(progress(None), [])

    def test_a_new_shipped_row(self):
        self.assertEqual(progress(added("| vadgr | `0.4.10` | y |")), [])
        self.assertEqual(progress(added("| **vadgr** | **`0.4.10`** | y |")), [])
        self.assertEqual(progress(added("| vadgr | `0.5.0` | y |")), [("PROGRESS.md", "line 6: vadgr 0.5.0 is not released")])
        self.assertEqual(progress(added("| vadgr-cloud | `0.1.0` | y |")),
                         [("PROGRESS.md", "line 6: vadgr-cloud names no repository")])
        self.assertEqual(progress(added("| vadgr | `0.4.10`, `0.4.9` | y |")),
                         [("PROGRESS.md", "line 6: `0.4.10`, `0.4.9` is not exactly one version")])

    def test_a_new_iteration_row(self):
        self.assertEqual(progress(iteration("| 2 | b | `0.4.10` | `0.1.0` | **Done** |")), [])
        self.assertEqual(progress(iteration("| 2 | b | `0.4.10`, `0.5.0` | - | done, with notes |")),
                         [("PROGRESS.md", "line 10: vadgr 0.5.0 is not released")])
        self.assertEqual(progress(iteration("| 2 | b | `0.5.0` | - | in progress |")), [])
        self.assertEqual(progress(iteration("| 2 | b | `0.5.0` | - | **Done** |")),
                         [("PROGRESS.md", "line 10: vadgr 0.5.0 is not released")])

    def test_a_new_line_with_a_pull_request(self):
        url = "https://github.com/o/vadgr/pull/"
        self.assertEqual(progress(added(f"Merged in {url}12.")), [])
        self.assertEqual(progress(added(f"Closed in {url}11.")), [("PROGRESS.md", f"line 6: {url}11 is not merged")])
        self.assertEqual(progress(added(f"Open at {url}13.")), [("PROGRESS.md", f"line 6: {url}13 is not merged")])
        self.assertEqual(progress(added("See https://github.com/x/vadgr/pull/12.")),
                         [("PROGRESS.md", "line 6: https://github.com/x/vadgr/pull/12 is not a pull request of the repositories")])

    def test_a_history_of_25_pages(self):
        top = PAGES * PAGE + 1000
        pages = {at(f"repos/o/vadgr/{PULLS}", p): ok([{"number": top - (p - 1) * PAGE - k, "merged_at": "x"} for k in range(PAGE)])
                 for p in range(1, 26)}
        f = facts(pulls={"vadgr": pages})
        url = "https://github.com/o/vadgr/pull/"
        oldest = top - PAGES * PAGE + 1
        self.assertEqual(progress(added(f"{url}{oldest}"), f), [])
        self.assertEqual(progress(added(f"{url}{oldest - 1}"), f),
                         [("PROGRESS.md", f"line 6: {url}{oldest - 1}: beyond the 20 pages read")])
        self.assertEqual(progress(added(f"{url}{top + 1}"), f), [("PROGRESS.md", f"line 6: {url}{top + 1} is not merged")])

    def test_a_head_that_cannot_be_read_is_refused(self):
        self.assertEqual(progress(PROGRESS + "```\n"), [("PROGRESS.md", "a code fence does not close")])

    def test_an_unchanged_line_is_not_read(self):
        self.assertEqual(progress(PROGRESS), [])

    def test_the_headers_are_read_with_case_ignored_and_only_a_state_table_is_an_iteration_table(self):
        head = PROGRESS + "\n| Repo | Released |\n|---|---|\n| vadgr | `0.5.0` |\n"
        self.assertEqual(progress(head), [("PROGRESS.md", "line 16: vadgr 0.5.0 is not released")])
        head = PROGRESS + "\n| # | iteration | `vadgr` | how it ends |\n|---|---|---|---|\n| 2 | b | `0.5.0` | done |\n"
        self.assertEqual(progress(head), [])

    def test_a_changed_header_reads_its_old_rows_as_new(self):
        base = PROGRESS + "\n| repo | planned |\n|---|---|\n| vadgr | `0.5.0` |\n"
        head = base.replace("| repo | planned |", "| repo | released |")
        got = compare_progress("PROGRESS.md", base, head, facts(pulls={"vadgr": PULLED}), REPOS)
        self.assertEqual(got, [("PROGRESS.md", "line 16: vadgr 0.5.0 is not released")])

    def test_headers_in_bold_or_backquotes_are_read(self):
        head = PROGRESS + "\n| **Repo** | **Released** |\n|---|---|\n| `vadgr` | `0.5.0` |\n"
        self.assertEqual(progress(head), [("PROGRESS.md", "line 16: vadgr 0.5.0 is not released")])
        head = PROGRESS + "\n| # | iteration | **`vadgr`** | state |\n|---|---|---|---|\n| 2 | b | `0.5.0` | ** done** |\n"
        self.assertEqual(progress(head), [("PROGRESS.md", "line 16: vadgr 0.5.0 is not released")])

    def test_a_new_tracker_is_read_in_full(self):
        head = PROGRESS.replace("| vadgr | `0.4.9` | x |", "| vadgr | `0.5.0` | x |")
        got = compare_progress("PROGRESS.md", None, head, facts(pulls={"vadgr": PULLED}), REPOS)
        self.assertEqual(got, [("PROGRESS.md", "line 5: vadgr 0.5.0 is not released"),
                               ("PROGRESS.md", "line 12: https://github.com/o/vadgr/pull/11 is not merged")])

    def test_every_fault_of_a_line_is_refused(self):
        url = "https://github.com/o/vadgr/pull/"
        self.assertEqual(progress(added(f"See {url}11 and {url}13.")),
                         [("PROGRESS.md", f"line 6: {url}11 is not merged"), ("PROGRESS.md", f"line 6: {url}13 is not merged")])
        self.assertEqual(progress(added(f"| vadgr | `0.5.0` | {url}11 |")),
                         [("PROGRESS.md", "line 6: vadgr 0.5.0 is not released"), ("PROGRESS.md", f"line 6: {url}11 is not merged")])
        head = PROGRESS + "\n| # | iteration | `vadgr` | `vadgr-mobile` | state |\n|---|---|---|---|---|\n| 2 | b | `0.5.0` | `0.1.0` | done |\n"
        self.assertEqual(progress(head), [("PROGRESS.md", "line 16: vadgr 0.5.0 is not released"),
                                          ("PROGRESS.md", "line 16: vadgr-mobile 0.1.0 is not released")])

    def test_an_old_row_below_another_header_is_new(self):
        f = facts(pulls={"vadgr": PULLED})
        shipped = "| repo | released | what |\n|---|---|---|\n| vadgr | `0.4.9` | x |\n"
        planned = "| repo | planned | what |\n|---|---|---|\n| vadgr | `0.5.0` | y |\n"
        refusal = "vadgr 0.5.0 is not released"
        cases = {
            "a header copied from another table": (
                PROGRESS + "\n| repo | planned | what it made true |\n|---|---|---|\n| vadgr | `0.5.0` | y |\n",
                PROGRESS + "\n| repo | released | what it made true |\n|---|---|---|\n| vadgr | `0.5.0` | y |\n"),
            "two headers swapped": ("# T\n\n" + shipped + "\n" + planned,
                                    "# T\n\n" + shipped.replace("released", "planned") + "\n" + planned.replace("planned", "released")),
            "two tables joined": ("# T\n\n" + shipped + "\n" + planned,
                                  "# T\n\n" + shipped + "| vadgr | `0.5.0` | y |\n"),
            "a delimiter row added": ("# T\n\n| repo | released | what |\n| vadgr | `0.5.0` | y |\n",
                                      "# T\n\n| repo | released | what |\n|---|---|---|\n| vadgr | `0.5.0` | y |\n"),
            "a done row joined": ("# T\n\n| # | iteration | `vadgr` | state |\n|---|---|---|---|\n| 1 | a | `0.4.9` | done |\n\n"
                                  "| # | iteration | `vadgr` | plan |\n|---|---|---|---|\n| 2 | b | `0.5.0` | done |\n",
                                  "# T\n\n| # | iteration | `vadgr` | state |\n|---|---|---|---|\n| 1 | a | `0.4.9` | done |\n"
                                  "| 2 | b | `0.5.0` | done |\n"),
        }
        for name, (base, head) in cases.items():
            got = compare_progress("PROGRESS.md", base, head, f, REPOS)
            self.assertEqual([why.split(": ", 1)[1] for _, why in got], [refusal], name)

    def test_an_unchanged_failing_row_below_its_unchanged_header_is_not_read(self):
        base = PROGRESS + "\n| repo | released | what |\n|---|---|---|\n| vadgr | `0.5.0` | y |\n"
        self.assertEqual(compare_progress("PROGRESS.md", base, base + "\nMore prose.\n", facts(pulls={"vadgr": PULLED}), REPOS), [])

    def test_rows_below_a_header_that_is_no_longer_read_are_not_read(self):
        head = PROGRESS.replace("| repo | released | what it made true |", "| repo | released version | what it made true |")
        self.assertEqual(progress(head.replace("| vadgr | `0.4.9` | x |", "| vadgr | `0.5.0` | x |")), [])

    def test_a_base_tracker_that_cannot_be_read_raises(self):
        with self.assertRaises(Unreadable):
            compare_progress("PROGRESS.md", PROGRESS + "```\n", PROGRESS, facts(), REPOS)

    def test_a_cut_release_list_refuses_what_it_cannot_decide(self):
        full = {at("repos/o/vadgr/releases?", p): ok([release(f"0.{p}.{k}") for k in range(PAGE)]) for p in range(1, PAGES + 1)}
        f = facts(releases={"vadgr": full}, pulls={"vadgr": PULLED})
        self.assertEqual(progress(added("| vadgr | `9.9.9` | y |"), f),
                         [("PROGRESS.md", "line 6: vadgr 9.9.9: beyond the 20 pages read")])
        self.assertEqual(progress(iteration("| 2 | b | `9.9.9` | - | done |"), f),
                         [("PROGRESS.md", "line 10: vadgr 9.9.9: beyond the 20 pages read")])

    def test_a_url_inside_a_code_fence_is_read(self):
        self.assertEqual(progress(added("```\nhttps://github.com/o/vadgr/pull/11\n```")),
                         [("PROGRESS.md", "line 7: https://github.com/o/vadgr/pull/11 is not merged")])


if __name__ == "__main__":
    unittest.main()
