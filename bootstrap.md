# The first line on a new machine

A new machine has an operating system and Claude Code, and nothing is signed in. Put the
host's GitHub token in the environment variable `GH_TOKEN`, write the name of your own
documents repository in place of `OWNER/DOCS`, and run this one line. It is the same on
every platform. On Windows the work root is `C:\vadgr`, elsewhere it is `~/vadgr`.

```
claude --permission-mode bypassPermissions "Make sure git and gh are installed, and let gh use GH_TOKEN. Under the vadgr work root, C:\vadgr on Windows and ~/vadgr elsewhere, clone MONTBRAIN/vadgr-skill into the folder skill, and OWNER/DOCS into the folder repos under its own name. Register the folder skill as a skill of this machine. Then run /vadgr setup with the work root as --home and the documents clone as --clone."
```

This starts an agent that asks for no permission and that holds a token with push access. Run
it only on a machine, or in an account, that is given to this work.

Setup does the rest and prints each step with its state. A step that needs a person is blocked,
with the reason and what to do under it; setup goes on from there when it is run again.
