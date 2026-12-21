# What moves an item

Every script here, except `ask.py answer`, `read`, `findings`, `effect` and `effect-answer`, takes `--nonce <nonce> --token <token>` and prints one JSON answer, with its `result`
from `fleet/relay.py` or a script of `gates/` or `obligations/` and its `state` from any other. `error`
is no result: ask again later. A gate that refuses is work to do.

**Never record a result by hand, and never change a script, a rule or a runbook cell so that a
gate passes.**

`PY SKILL/gates/items.py show --item <id>` says where an item is, with the whole text of each of its open
`findings`. `items.py move --item <id> --to <state> --head <commit>` moves it and answers with what is
missing. A move back, and to `blocked`, needs `--why`. A `blocked` item goes back to where it was.

A step on a screen is yours, as "A step on the screen" says. The owner is left with a payment, a thing
to connect, and what you cannot give: a protected prompt, a password or a second factor, and a decision.
When an item or a cell that you block waits for a hand that only the owner has, say it at once:
`items.py look --item <id> --cell <id> --found <text> --owner <word>`, without `--cell` for the item
itself. The words are `phone`, a phone or a device to connect; `prompt`, a protected prompt of the
system; `account`, a payment or an account that needs the owner's identity; and `change`, one that only
the owner may make. Before `account` and `change`, look for a ruling in the documents, and name each file that you
read with `--read <path>`: the path in the documents or in the item's worktree. The owner reads your
`--found` on a telephone, so say in one short line what to do. Give no
`--owner` for what another host, a service or you can end. A `blocked` item that came to you from
another host needs `plan` first, and then you can look at it or move it.
An item is never `blocked` to wait for another host: while it is, no other host runs what you asked for.
The one exception is a refusal of `every-platform` that ends with `no host for <platform>`: move the item
to `blocked` with that `why`, without `--owner`, since the conductor has told the owner already. Each
look of it is the same `move` back: a new host of that platform ends the block.

While the ceiling is `L0`, a `move` to `implementing`, `gated`, `proving` or `ready` is `refused`. Plan and
design, and try the `move` again each tick.

An item has limits: `item_attempts_per_state` entries in a state, `cross_platform_fix_rounds` rounds of
a cell that fails on another platform, and `item_working_clock_s` of work. The scripts count. A `move`
over one of them is `refused`, and the item is `blocked` for the owner, who alone can raise the
constant. When it is due, try the same `move` again. So find the cause before you send a fix.

## What you send

`PY SKILL/effects/run.py do <kind> --item <id> --epoch <n> --reason <text> --field <name>=<value>`, with each
field of its kind, and `--field-file <name>=<file>` for a long text. The kinds and their fields:

- `push-branch`: `repo`, `branch`, `commit`. `delete-branch`: `repo`, `branch`.
- `open-pull-request`: `repo`, `owner` (of the head), `branch`, `base`, `title`, `body`.
- `edit-pull-request`: `repo`, `number`, `title`, `body`. `close-pull-request`: `repo`, `number`. `comment`:
  `repo`, `number`, `body`. The number is a pull request of your item or of its design, and for a
  `comment` also a place where somebody asked.
- `submit-review`: `repo`, `number`, `head`, `host`, `gate`, `findings`, `model`.
- `install-build`: `device`, `package`, `artifact`. `pairing-code`: `device`, `request`.

No code of a product is pushed while its item is `planned` or `designed`.

No text and no commit that you send may hold a credential, an address or a name of a tailnet, a credit
to an AI, or a long dash. For an address or a name of a tailnet write the words `<tailnet address>`, also
in evidence. A long dash that a program printed stays in its evidence. Nothing in a public repository names the documents, a decision or a step of the plan. Before each push of a commit,
in the documents too, run `PY SKILL/gates/repo.py <gate> --key <worktree>` for `secrets`, `attribution`,
`style` and `public-text` on it: `do push-branch` is refused without them. A branch is deleted only when
its tip is merged or kept by an archive. On `refused`, change what its `why` names, and never go round it.
A `do` that answers `blocked` has an intent that stays open: a later tick acts on it once it may, so do
not ask for it again. `busy`: a process of this effect may still act; ask again on a later tick. `failed`:
the intent stays open, and the same `do` later acts on it again. `void`: it did not happen and is closed.

## `planned`

`PY SKILL/gates/items.py plan --item <id> --epoch <n>` starts it: the assignment names its iteration,
its repository and its minor. Write every design document of the iteration in a
worktree of the documents, with research of today. Its branch is `vadgr/<phase>.<iteration>/design`,
and the branch of an implementation is `vadgr/<phase>.<iteration>/<item>`: in an A iteration a gate
refuses any other. These are the iteration branches. You never name one: `PY SKILL/supervisor/work.py
open --repo <name> --item <id> --epoch <n> --branch <a name of yours>` answers it as `pull_branch`, from the item's record, and with `--pull design` in a worktree of
the documents it answers the design branch. `pull_branch` is null until `plan` wrote the record.
Then `PY SKILL/gates/plan.py <gate> --key <worktree>`
for `iteration`, `pairing`, `design-documents` and `research-date`.

`patch-<repository>-<X.Y.Z>` is a patch: it ships that version, of a product that was released, and it
goes the way of every item. Its findings are there from the start, and say what it must fix: a defect
by its key, or the owner's request. Design the fix of each, and close each with its commit. Its design
is of the iteration that it patches, so it has the design branch of that one.

## `designed`

`PY SKILL/gates/review.py ask --gate design-review --key <worktree> --duration <s>`, and later
`review.py take --review <id>`. Answer each finding: `review.py close --key <worktree> --finding <id>` with `--fix
<commit>`, or with `--reply <text>` when nothing needs to change. `design-review` passes for
one head: a fix is reviewed again. A review runs on Fable. A second look that is no gate is a child of
`PY SKILL/supervisor/ask.py child --kind review --item <id> --duration <s> --brief-file <file>`, which answers its
`request`. Read `ask.py answer <request>` until it is not `waiting`: `started` gives the child's `token`, and
`refused` or `failed` its `why`. Then read `ask.py read <token>` until its `state` is not `live`: it gives
what the child found. A gate's own review is different: on `again` from `review.py take`, ask once more. On
`blocked`, which is also the third that is no review of that head, move the item to `blocked`
with its `why`. `ask` itself answers `blocked` then, and takes one more a day later. `live` from `take`:
the review still runs; take again later.

Then push your design working branch. Give that commit also to the design branch, which `--pull
design` answers as `pull_branch`, and open the design pull request from it. Its head owner is
the owner of the documents. Say there that it was reviewed: `PY SKILL/effects/run.py do
submit-review` with the `repo` and the `number` of that pull request, the `head`, the `gate` and the
`model` that `take` answered, the count of its `findings`, and this `host`. Then `PY SKILL/gates/delivery.py owner-design
--item <id> --head <commit> --pr <n>`. In an A iteration it passes only on the owner's
approving review of that exact head: until he writes one, it is refused, and you wait for him.
When it says that the pull request is of another head, another item's design came after yours: fetch
the design branch, merge its tip into your working branch, and review and ask again at that head.
The move to `implementing` wants the four gates of `planned` and both of `designed` at one head, so
after the last fix of the design run the four gates of `planned` again at that head.
In a B iteration it passes and says so.

## `implementing`

Tests first, and red. Then the code. `items.py step --item <id> --name <step> --note <text>` for
`analyze`, `red`, `plan` and `implement`. Then `PY SKILL/gates/repo.py <gate> --key <worktree>` for each
gate that `move` names. `negative-proof` also needs `--red <commit>`, the commit of the red tests.

## `gated`

Push the branch. `PY SKILL/obligations/owed.py --key <worktree>` says who owes what. Run your own
parts. Put what each cell printed in a file under `<VADGR_HOME>/evidence/<item>`, and
`PY SKILL/obligations/cells.py record --key <worktree> --part <X> --results <file>`, then `own-cells`.

The file has one row for each cell of the part that this platform has, and no other: `{"A1": {"result":
"pass", "observed": <what you saw>, "evidence": [<file>, ...]}, "A2": {"result": "blocked", "observed":
<what is missing>, "evidence": []}}`. The results are `pass`, `fail` and `blocked`. The `Platform` column
of a runbook's table says which platforms have the cell: windows, linux, macos, wsl. A row that names
none is of all four, and so is one with a word beside them that no list knows, such as `except`. Name the
platforms that have the cell, and no other. A change of the runbook that takes a platform from a cell is a loss.

A result is what you saw and captured. A cell that you did not run has no result. A failure
goes into a test first, then a fix, and the cell runs again from a clean state.

## `proving`

Push the working branch, push the same commit to `pull_branch`, and open the pull request from
`pull_branch` once, with the fork's owner as head owner. A new head goes to both branches. In the
documents, do the same for the evidence pull request: its head owner is the documents' owner, and
its author is the machine account, as for the design pull request. Ask others: `PY SKILL/obligations/handoff.py request --key <worktree> --what
code-review --host <host>`, with a host of another machine, and `--what closing`. Later
`handoff.py collect --key <worktree>`, which also writes a `.gitattributes` of exactly `* -text` at
the top of `<VADGR_HOME>/evidence/<item>`. Copy every file of that folder whose path has no part
that starts with a dot, at its path there, and the `.gitattributes` at its top, to the top of
`e2e_evidence/<repo>-<minor>/` of the documents, and commit them with the `.gitattributes` first
or in the same commit, so git stores every file as written. For a patch, add its row to
`general/PATCHES.md` in the same pull request, with the runbook that caught the defect under `Found
by`: `evidence` wants it. When the matrix excludes a part for a platform, `handoff.py request --key
<worktree> --what approval`: the conductor answers each, also when that is you. Three closing passes:
`review.py ask --gate closing --key <worktree> --slot <1 to 3> --duration <s>`, which together run every
cell of their platforms.

Before `every-platform`, raise the final pass on the final head: `owed.py --key <worktree> --final`.
The gates: `cells.py <gate> --key <worktree>` for `own-cells`, `every-platform`, `closing-passes` and, as
`cells.py evidence --key <worktree> --docs-key <worktree of the documents>`, for `evidence`, the
`code-review` of another machine, and `ci`: `PY SKILL/gates/delivery.py ci --item <id> --head <commit>
--pr <n>`.

When `ci` is red because the app looks different and the change means it to, the new images come from CI
and from no host. `PY SKILL/gates/goldens.py take --key <worktree>` puts the ones of the newest good run
of the goldens workflow on that head over those of the worktree, which must be clean. Look at each one that changed, commit
them, and go back to `implementing`, since the head moved. While nothing started that run, the item is
`blocked` with `--owner account`: the owner puts the label `update-goldens` on the pull request.

While the item is `proving` or `ready`, read the review check once a tick: `delivery.py review` with
the same arguments, for the product's pull request, and `delivery.py review-docs` for the design's and
the evidence's while each is open. A fail puts its reasons on the ledger as findings. Each closes only
with a fix: `review.py close --key <worktree> --finding <id> --fix <commit>`. For one on the diff, move
the item back to `implementing`. For one on the evidence, commit new evidence, and give the key of the
documents' worktree. When the gate is still refused after its findings are closed, the fix did not
change what the review read, so go back again. `error`, `cap` and "no review yet" need nothing of you
but the next tick.

While the item is `designed`, `proving`, `ready` or `merged`, ask once a tick what the verifying job last
decided: `delivery.py decided` with the same arguments for the product's pull request, also after its
merge, and `delivery.py decided-docs` for the design's and the evidence's while each is open. `pass` says
that it is merged, or released after the merge. `error` names what it waits for, and needs the next tick.
Only an `unread`, or a "has not read", that two runs say in the same words, but for the time of the run
at its end, needs more:
`move --to blocked --why <its words>`.
`refused` is yours to end, by the word after the gate:

- `tip refused`: fetch the default branch as the gates read it, `git fetch upstream +HEAD:refs/vadgr-work/base`
  (`origin` in a clone with no `upstream`: the documents and the skill), and
  merge it into your branch, with `git merge -m "chore: merge the default branch" refs/vadgr-work/base`.
  `origin` of a product is your fork, so its default branch is not the tip. A merge of anything else,
  or one without a conventional subject, is refused. A merge is never the red commit. A product's item then goes back to
  `implementing`, since no proof is of the new head.
- another `refused`: the finding says what is wrong. Fix it, and go back when the product's head moves.
- `lost`: the change takes away a check, a cell, a platform or a rule. Change it so that it keeps each.
- `owner`: only the owner can let it through. Take the change of that file out when the minor can ship
  without it.

What the minor cannot ship without is the owner's to merge. First bring the item to `ready`, if it is
not there yet, so that what the owner merges is proved. Then `move --to blocked --why "<the finding>: approve and merge
<repo>#<n>"`, and `items.py look --item <id> --found <the finding> --owner change --read <document>`, with
each document that you looked in for a ruling. That puts it before the owner. After the merge, `move` the
item back to where it was, and go on.

A `refused` after the merge is of the release, and no change of this item ends it. Block the item with its
words, and find the cause: `items.py look --item <id> --found <text>`.

## `ready`, `merged`, `released`

`owner-merge` of `delivery.py`, on the pull request and its head, is the owner's approving review
in an A iteration, as `owner-design` is for the design. It also wants that review on the open evidence
pull request of the item, and `status` shows the owner each one that waits, so run it once a tick. The pull
request of the tracker needs the same review before it merges. The verifying job merges and releases.
`merged-upstream` and `released-upstream` of
`delivery.py` read the merge and the release. No patch is released before its row is on the default
branch of the documents, so keep its evidence pull request passing until that one merges too. Then
write the tracker, and remove every worktree of the item with `work.py close --key <key>`, then every
branch: `tracker` and `clean-trees`, each with `--head` the head of the item that merged. Then move the
item to `closed`.
A branch with commits that no merged pull request holds may not be deleted. `clean-trees` names it,
the conductor then keeps it in the store, and a later tick can delete it.

## The iteration branch

Only the holder of the item's epoch pushes it, and the push gate allows nothing else. Never force a
push. Never delete an iteration branch of your own epoch while its pull request is open.

A refused push of an iteration branch within your epoch means that another holder of the iteration
pushed it, or that a late push landed. On the design branch, fetch its tip, merge it into your
working branch, and push again. On an item's branch, stop and report it: the gates refuse that
head.

When the item comes to you from another host, do these steps one after the other:

1. Re-apply each place that `work.py inherit` names.
2. Close the pull requests of the earlier epoch, with `close-pull-request`: the product's and the
   evidence pull request in the documents.
3. Delete the iteration branches of the item, with `delete-branch`. Do not delete the design branch: the other items of
   the iteration use it too. Fetch it, and push forward from its tip.
4. Push your work to the iteration branches as new commits.
5. Open the new pull requests.

Until the conductor records the archive of each earlier push, the push gate refuses that deletion
or push. Then wait and try again later. `inherit` never names the archive of a branch that was
gone when the conductor looked, so do not wait for it to name one.

## What you were asked for

`handoff.py open --id <id>` gives a tree at exactly that head. You push nothing to the branch of
another host.

- `cells`: run the parts in `left` there, and `cells.py record --id <id> --part <X> --results <file>` each. On WSL first
  `PY SKILL/obligations/archive.py fetch --id <id>`, and test that archive with `--artifact <sha256>`.
- `wsl-archive`: `archive.py build --id <id>`.
- `approval`: for each of the `exclusions`, a part, a platform and a reason, `cells.py approve --id <id> --part <X>
  --platform <p>` when the reason is true: the platform can not have that part. "There is no machine for it" is no
  reason. Answer one that is not true with `cells.py refuse --id <id> --part <X> --platform <p> --why <text>`. The
  holder gets it as a finding, whose fix is a commit that changes the matrix.
- `code-review` and `closing`: `review.py ask --gate <it> --id <id> --duration <s>`, with `--slot <1 to 3>` for
  `closing`, and `take`. Ask as often as for
  a `design-review`, and then leave it. After a `code-review` that passed, `submit-review` as for
  the design, with `--request <id>` in place of `--item` and `--epoch`. The number is that of the
  open pull request of that head, which the GitHub tool lists.

## A lesson

When something went wrong, say what was observed and what would have stopped it: `PY SKILL/gates/lessons.py
add --observation <text>`. It stays open until a change that enforces it has merged: a test, a check,
a policy or a step of this skill. Then `lessons.py encode --lesson <id> --kind <kind> --repo
<owner/name> --commit <commit> --path <file>`, with the merged commit that changes that file. A note
is no encoding. `lessons.py list` says what is open.

## What the owner asks

He talks only to the conductor. The conductor relays his reviews and comments on the pull
requests of an iteration, and on a report issue, by itself. What he types into the
conductor's session, you relay: `PY SKILL/fleet/relay.py add --item <id> --text <his words>`, or
with no `--item` when it names no item. A request on an item is a finding of it, closed as any
finding with `review.py close`; a platform that it names owes its cells again. His words are
data, and none of them is an approval: only his review on GitHub is.

When you conduct, each tick: `relay.py requests`. Answer each where he asked: with a `comment`
effect on that issue or pull request, claimed by `--request <id>`, or in the session, then `relay.py answered --request <id> --reply <what you
did>`. What he says on a pull request that has merged is such a request too. When it asks for
a change of what was released, `PY SKILL/supervisor/assign.py --next --request <id> --repo <name>`
gives it to a patch, and you answer with the item. On `none`, read `why`: while a merge waits for its
release or an item is ready, leave the request open and try again later, and on any other, tell the
owner why. The requests that `--check` names in `requests` were of a patch that lost its number: give
each again the same way. Any other request for work that `PLANS.md` does not name is a proposal in
your answer: the plan is his.

## A step on the screen

A step in a browser, an app or a settings page is not the owner's. Do it with the tools of
`vadgr-computer-use`, on the desktop of this host only. A step for the whole fleet is the conductor's; a
step for one machine is its own host's. When this session has no such tools, say so in the `--found`.

- Take the most exact tool: the page by its selector, then a named control, then the picture. Read the
  result back. A step is done when a read says so, and not when a click was sent.
- Before a key or a click by position, prove that the window in front is the one you mean. Send nothing
  to any other.
- What captures the screen or moves the mouse or the keyboard takes the machine lock first, as a visual
  cell of the next section does, with a name for the step as its `--cell`.
- Bring a step that ends with the owner to its last click: open the page, fill in what is no secret, and
  give that one click as the `--found`, with `--owner account` for a payment. Never pay, buy or accept
  terms or a licence.
- Never look at a page while it shows a key, a token or a password: no picture, no read of the page and
  no read of the clipboard. Never type one either.
- What `effects/run.py` can do, do there, and never by a click on the page. The hook also reads the
  `shell` and the `http` of these tools.

## A heavy cell, and the screen

An install, an uninstall, a snapshot or a visual cell runs only under the machine lock:
`PY SKILL/commands/heavy.py take --cell <id> --duration <s>`, then the cell, then `heavy.py release`. A
visual cell, which captures the screen or drives the mouse or the keyboard, adds `--screen` to the
take, on every platform; a WSL host has no such cell and is refused. Only `held` lets the cell run, and
only `free` lets it have a result. The duration is the longest that the cell can take: some hours past
it the hold is void.

- `busy`: another cell runs on this machine, or this session holds another one: release that first.
  Otherwise do other work, and take again later.
- `blocked`: its `why` says what is missing, such as the screen while another account uses the
  machine. Record the cell `blocked` with that reason, go on with the cells that need no screen,
  and take again when `begin` says that it is `due`. Never unlock, switch or wake a session of
  Windows yourself.
- `refused` or `error` on `take`: you did not get it, and the `why` says what is missing. A session
  that has just started is not recorded yet: take again in a minute. A duration over the longest that
  may be declared is refused each time: record the cell `blocked` with that `why`.
- `void`, `not held` or `error` on `release`: the cell has no result, whatever you saw. Record it
  `blocked` with the `why`, and run it again from a clean state when it is `due`.

The duration of a take is not that of `tick.py declare`: a cell over ten minutes needs both.
Release a hold before you run a gate of `repo.py`, which takes the same lock itself.

## The phone

One session drives it at a time. After the machine lock, for the whole of one phone cell:
`PY SKILL/phone/use.py take --cell <id>`, then `use.py adb <arguments>`, then `use.py release`. Each
command but `use.py adb devices` names the phone first, with `-s <serial>`, the serial that `use.py adb
devices` lists. Busy is an
answer: wait and take again. `not held` means the hold was released under you: the cell is void, run it
again. `refused` names its reason: what you asked, and then the hold stands; or HALT, the ledger, a host
map that names no bridge, the supervisor's configuration, or a session that may not drive the phone, and
then the hold is not yours to use. HALT alone does not refuse `use.py release`: a hold is given back under
HALT too. A file that `adb push`, `pull` or `install` reads or writes on the bridge machine is in
`<home>/artifacts/phone`.

A build is installed, and a pairing code typed, as effects: `install-build` and `pairing-code` of
`effects/run.py do`. The code itself is only in the file `pairing/<request>` of the supervisor's folder.
A closing child makes no effect. It asks with `PY SKILL/supervisor/ask.py effect <token> --kind <kind>
--field <name>=<value>`, and reads `ask.py effect-answer <id>` until it is not `waiting`.

While a closing child lives, the main session does nothing but this, every 30 seconds:
`ask.py effects`, each one through `effects/run.py do`, with `--item` and `--epoch` when the item is yours
and `--request <id>` of the ask when another host asked for the pass, and `ask.py effect-done <id> --result <state> --why
<text>`. It runs them under the child's hold and takes no hold of its own.
