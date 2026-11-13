# local/ — never committed

Everything in this directory except this README is gitignored. See RULE 0 in `CLAUDE.md`:
anything that came from the real installation lives here and nowhere else.

Create `local/site.md` with whatever the work needs: which host runs the service, the network's
unit count and which units matter, the broker. Credentials go in `.env`, never here.

`local/secret_patterns` holds one extended regex per line that `make check` refuses in tracked
files: the network's address, the host's names, anything else that identifies the site.

Never copy the network document (keys) here or anywhere else; it stays in the state directory.
