# The first line on a new machine

A new machine has an operating system and Claude Code, and nothing is signed in. Make the work
root, `C:\vadgr` on Windows and `~/vadgr` elsewhere, go into it, and run the line below there,
the same on every platform. Claude Code trusts the folder it starts in and the folders under it,
and the sessions that the supervisor starts later in `agent` under the work root have nobody to
accept a dialog: in a folder that was never trusted they are refused. So accept the trust dialog
when it appears. First put the host's GitHub token in the environment variable `GH_TOKEN` for
this one line without typing it into the command line, which the shell keeps in its history: in
PowerShell `$env:GH_TOKEN = [Net.NetworkCredential]::new('', (Read-Host -AsSecureString)).Password`,
in bash `read -rs GH_TOKEN; export GH_TOKEN`, then paste it. Write the name of your own documents repository in place of `OWNER/DOCS`. The
token has the scopes `repo`, `workflow` and `read:org`: without `read:org`, gh answers "error
validating token" and keeps no login.

```
claude --permission-mode bypassPermissions "Make sure git and gh are installed. Sign gh in with the token in GH_TOKEN, kept in gh's own file: pipe it to gh auth login --with-token --insecure-storage with GH_TOKEN emptied for that one command, run gh auth setup-git, and from then on run every command without GH_TOKEN. In this folder, the vadgr work root, clone MONTBRAIN/vadgr-skill into the folder skill, and OWNER/DOCS into the folder repos under its own name. Register the folder skill as a skill of this machine. Then run /vadgr setup with this folder as --home and the documents clone as --clone."
```

This starts an agent that asks for no permission and that holds a token with push access. Run
it only on a machine, or in an account, that is given to this work. When it ends, close the
window: the token is then kept only in gh's file, which a supervisor that a reboot starts reads
too. A process that setup started keeps the variable until the machine restarts.

Setup does the rest and prints each step with its state. A step that needs a person is blocked,
with the reason and what to do under it, and setup goes on with the next one. A refused step
stops setup until it is cleared. Run setup again once the person has acted.
