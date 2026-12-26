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

Each server answers from its own copy of the records, and `world.refresh()`
takes in what the others wrote. Call it on a schedule: a revoked key or a new
release reaches a server when that server refreshes.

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
