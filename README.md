<img width="1280" height="640" alt="GitHub repository" src="https://github.com/user-attachments/assets/293ac7d8-e3c1-41f3-a346-a209b8ad25c5" />

# Mesh Things

Mesh Things is a system for ingesting Meshtastic-based mesh telemetry from MQTT into a data processing and storage pipeline. It lets you:

- Register meshes and their devices, and decrypt and decode their packets
- Discover a mesh's gateways from its traffic, and the nodes under each automatically
- Bridge meshes from remote MQTT brokers (`sources`) and share readings with third parties over MQTT (`sinks`)
- Store readings in a timeseries database (InfluxDB) and in a Parquet archive on S3 or MinIO
- Process readings as they arrive:
  + Sensor calibration and derived channels
  + Data-quality checks and pattern detection
  + Alarms (thresholds, flat or missing readings, gaps) with notifications (email and more)
- REST API

## Technology stack

- Message store and pipeline: [Apache Kafka](https://kafka.apache.org/)
- Decode and stream processing: Python Kafka consumers
- MQTT broker: [EMQX](https://www.emqx.io/)
- Storage: InfluxDB, PostgreSQL, Redis, and S3 or MinIO
- APIs: Django (registry and readings)

## Getting started

The application runs with `docker compose`. Two tiers are selected with compose profiles:

- **lite**: MQTT ingestion, decrypting and decoding packets, device postprocessing, the flat value, range and absence alarms, storing readings in InfluxDB, managing meshes and devices, and reading the data back over the API. This should be small enough for a single board computer (SBC).
- **full**: everything in `lite`, plus the batch quality worker, exports, MQTT sinks and the Parquet archive that operators switch on per device. Add the `minio` profile to keep the archive on the bundled MinIO, or leave it out and point the archive at an external S3.

Optional profiles on top of either tier: `quality` (the batch quality worker on `lite`), `sinks` (MQTT sinks on `lite`), `monitor` (the server monitor) and `kafka-ui` (a topic browser).

```bash
cp env.example .env    # then edit .env, see below
docker compose --profile lite up -d                     # lite
docker compose --profile lite --profile quality up -d   # lite with the batch quality worker
docker compose --profile full --profile minio up -d     # full, with the archive on MinIO
```

`env.example` is set up for local development: its `COMPOSE_FILE` adds the dev overlay `docker-compose.dev.yml`, which publishes the admin UI ports and switches Django to its `dev` settings. In production, delete the `COMPOSE_FILE` line so the base file runs alone, and set `COMPOSE_PROFILES` instead of passing `--profile`. Both API secret keys must be set before the APIs start.

### Running a release

The commands above build the images on your machine. To run a [release](https://github.com/sensical-coop/mesh-things/releases) instead, check out its tag, so the compose files match the images:

```bash
git checkout v1.0.0
```

and set its images in `.env`:

```bash
API_IMAGE=ghcr.io/sensical-coop/mesh-things-api:1.0.0
PIPELINE_IMAGE=ghcr.io/sensical-coop/mesh-things-pipeline:1.0.0
QUALITY_WORKER_IMAGE=ghcr.io/sensical-coop/mesh-things-quality-worker:1.0.0
```

Then start it with `docker compose up -d --no-build`. To update, read the release's notes, back up the database with `scripts/backup.sh postgres`, and do the same with the new version. Migrations run when the API starts, and going back to an earlier version does not undo them.

The published images are for x86-64. On ARM, such as a Raspberry Pi, leave the three variables blank and build them with `docker compose up -d --build`.

## Work in progress

This repository is still a work in progress. Documentation is ongoing.
Feel free to open issues or PRs. Contact us at info@sensical.es for more information.

## Contributing

Pull requests welcome! Please, target `develop` branch. The `main` branch runs in production and only receives releases from `develop` and urgent fixes. 

Branches, commits, pull requests, deploy notes and releases are described in [CONTRIBUTING.md](CONTRIBUTING.md). First-time pull requests requires signing the [Contributor License Agreement](CLA.md).

## Licence

Mesh Things is licensed under the [GNU Affero General Public License v3.0](LICENSE). If you run a modified version as a service, you must offer its source code to the people who use it.

Mesh Things is also available under a commercial licence, for use that cannot meet the AGPL's terms. Contact us at info@sensical.es.
