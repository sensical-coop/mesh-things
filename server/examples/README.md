# Repository tools

These are small tools to test a Mesh Things instance, or to try the parts of it that do not go through the Python package. For scripts that use the API, see the [package examples](../mesh_things/examples/README.md).

| File | Description |
|---|---|
| `api.http` | Requests for most of the API, ready to run from VS Code with the [REST Client](https://marketplace.visualstudio.com/items?itemName=humao.rest-client) extension. |
| `sink_consume.py` | Subscribes to an MQTT sink and prints each reading or alarm. |
| `sink_count.py` | Subscribes to an MQTT sink and counts the messages it delivers. |
| `source_publish_fake.py` | Publishes invented, encrypted environment readings to the broker of a source, as a Meshtastic gateway would. |
| `monitor_status.py` | Shows the results of the server monitor, or runs its checks. |

## Before you start

You will need Python 3.10 or newer for the scripts:

```bash
pip install -r requirements.txt
```

Each script explains its options with `--help`. Passwords and tokens are read from the environment, so that they do not stay in your shell history or in a file. Please do not commit any of them.

## Requests to the API

Open `api.http`, set `@registryUrl` and `@readingsUrl` to the address of your instance, and run the requests from top to bottom the first time, since many use the response of an earlier one. The requests create, change and delete data, so use them on a test instance.

On a local stack with the development settings, the two addresses are `http://localhost:8090` and `http://localhost:8091`.

## Sources and sinks

`registry_create_sink.py`, in the package examples, creates a sink and prints the credentials of its consumer. With them, you can read what the sink delivers:

```bash
export SINK_BROKER=mqtt.yourdomain.com:8884
export SINK_USERNAME=...
export SINK_PASSWORD=...
export SINK_TOPIC_FILTER=...

python3 sink_consume.py
python3 sink_count.py --duration 60
```

To test a source without a radio, publish invented readings to a test broker that the source reads. Never use a public broker for this, since the messages look like those of a real gateway:

```bash
python3 source_publish_fake.py --help
```

## Server monitor

The monitor has its own small API, separate from the registry and the readings. `MONITOR_URL` defaults to `http://localhost:8095`.

```bash
# The latest result of every check
python3 monitor_status.py

# Run every check now, or one of them. This needs the value of MONITOR__RUN_TOKEN
export MONITOR_RUN_TOKEN=...
python3 monitor_status.py --run
python3 monitor_status.py --run ingestion --timeout 60
```
