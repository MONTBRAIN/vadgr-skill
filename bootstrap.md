# The first line on a new machine

A new machine has an operating system and Claude Code, and nothing is signed in. Make the work
root, `C:\vadgr` on Windows and `~/vadgr` elsewhere, go into it, and run the line below there,
the same on every platform. Claude Code trusts the folder it starts in and the folders under it,
and the sessions that the supervisor starts later in `agent` under the work root have nobody to
accept a dialog: in a folder that was never trusted they are refused. So accept the trust dialog
when it appears. First put the host's GitHub token in the environment variable `GH_TOKEN`, and
write the name of your own documents repository in place of `OWNER/DOCS`.

```
claude --permission-mode bypassPermissions "Make sure git and gh are installed, and let gh use GH_TOKEN. In this folder, the vadgr work root, clone MONTBRAIN/vadgr-skill into the folder skill, and OWNER/DOCS into the folder repos under its own name. Register the folder skill as a skill of this machine. Then run /vadgr setup with this folder as --home and the documents clone as --clone."
```

This starts an agent that asks for no permission and that holds a token with push access. Run
it only on a machine, or in an account, that is given to this work.

Setup does the rest and prints each step with its state. A step that needs a person is blocked,
with the reason and what to do under it, and setup goes on with the next one. A refused step
stops setup until it is cleared. Run setup again once the person has acted.
