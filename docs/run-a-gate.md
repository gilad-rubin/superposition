# Run a Gate

A Gate in its own process serves any number of Hosts over HTTP. It needs only
the core package, and keeps its records in one data directory.

```bash
python -m sp.gate init --data-dir /srv/gate --operator maya
python -m sp.gate serve --data-dir /srv/gate --host 127.0.0.1 --port 8787
```

`init` creates the records and the first actor, the operator, and prints the
operator's API key once. Only its hash is kept, so store the key yourself. To
use a key you made, put it in an environment variable and name that variable:
`--credential-env GATE_OPERATOR_KEY`. The key is then not printed.

## Connect a Host

```bash
export SP_GATE_URL=http://127.0.0.1:8787
export SP_API_KEY=YOUR_GATE_API_KEY
```

```python
import sp

with sp.connect() as world:  # reads SP_GATE_URL
    session = world.login()  # reads SP_API_KEY
    print(session.me.name)
```

The `sp` command reads the same two variables. `sp --help` lists its verbs.

## Sign in from a browser

```bash
python -m sp.gate login --data-dir /srv/gate --actor maya --base-url http://127.0.0.1:8787
```

This prints a link that signs one browser in as an existing actor. It works
once, within 15 minutes. The API key never enters the browser.

## Keep it safe

- `serve` speaks plain HTTP and listens on this machine only. To reach it from
  elsewhere, put it on a private network or behind a proxy that adds TLS, and
  give `login` that address as `--base-url`.
- The data directory is the whole record: the database, the content and the
  secret that signs browser sessions. Keep it on a disk that survives a
  restart. Back it up as one folder while the Gate is stopped.
- If no disk survives a restart, keep the [records in S3](https://github.com/gilad-rubin/superposition/blob/main/docs/s3-records.md).
