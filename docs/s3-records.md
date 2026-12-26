# Keep records in S3

With the `s3` extra, a world's records live in a bucket instead of a folder. A
write returns only once the bucket holds it, so a server whose disk is wiped on
restart loses nothing.

```python
import sp

records = sp.S3Records("s3://my-bucket/gate")

operator = sp.init_gate(records, operator="maya")  # once per world
with sp.open(records) as world:
    session = world.login(operator.credential)
```

`init_gate` hands over the operator's credential once and cannot show it again.
To choose the key yourself, put it in an environment variable and pass that
variable's name as `credential_env`.

`S3Records("s3://...")` uses boto3's default client and your usual AWS
credentials. For another endpoint or other keys, pass your own client:

```python
records = sp.S3Records(bucket="my-bucket", prefix="gate", client=my_boto3_client)
```

The store must honor `If-None-Match: *` when it creates an object. That is what
stops two servers from writing the same entry. With a store that ignores the
header, a write can be lost.

## Several servers on one bucket

Each server answers from its own copy of the records. An authenticated request
first brings that copy up to date if it was last read from S3 more than
`max_staleness` seconds ago, so a key or a grant revoked on one server stops
working on the others within that bound. The default is 1 second; `0` reads S3
before every request:

```python
records = sp.S3Records("s3://my-bucket/gate", max_staleness=0)
```

If S3 can't be read once the bound has passed, authenticated requests fail with
HTTP 500 rather than trust an old key. Two waits can come before that error:

- **S3 itself.** A request waits as long as your S3 client does, and boto3 allows
  60 seconds per attempt by default. Pass a client with shorter timeouts.
- **The local copy.** A refresh waits up to 30 seconds for store operations
  already running on that server, then gives up.

`world.refresh()` takes in the others' writes at once, without waiting for a
request. A reading opened with `sp.read` serves no requests, so it sees new
releases only when you call its `refresh()`.

When another server writes at the same moment, a write can be refused with
`sp.StoreMoved`. Nothing was written, so refresh and write again:

```python
try:
    handle.publish(content=edited, reason="Save")
except sp.StoreMoved:
    world.refresh()
    handle.publish(content=edited, reason="Save")
```

## Storage

The bucket holds a numbered log of every write and, now and then, a snapshot of
the whole database. Nothing is deleted from it, so it grows with use.
