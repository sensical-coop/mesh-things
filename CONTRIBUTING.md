# Contributing

Thank you for helping with Mesh Things. This guide covers how changes reach `develop` and then `main`: branches, commits, pull requests, and the deploy notes every pull request carries. Code style, comments and docstrings follow [AGENTS.md](AGENTS.md).

## Contributor License Agreement

Before your first pull request can be merged, you sign the [Contributor License Agreement](CLA.md). It lets Sensical distribute your contribution under the AGPL and under the commercial licence. The CLA check comments on your pull request with the sentence to reply with, and remembers your signature for later pull requests.

## Branches

Two long-lived branches carry the code to its two servers:

| Branch | Runs on | Receives |
|---|---|---|
| `develop` | Staging | Every pull request |
| `main` | Production | Releases from `develop`, and urgent fixes |

You never commit to either one directly. Each change has its own branch, created from `develop`, and its pull request targets `develop`. Once it is merged, it runs on staging, where you check it against real traffic before it goes any further.

To release, open a pull request from `develop` into `main`, and merge it with a merge commit once staging has run the changes without problems. Production then deploys from `main`. A release can carry several pull requests; their deploy comments together say what production needs.

A fix that cannot wait for the next release branches from `main` and targets `main`. Once it is merged, bring it into `develop` as well, so the fix reaches staging and is not undone by the next release. Create a branch from `develop`, merge `main` into it, and open a pull request into `develop`. If the fix changed the API schema, raise `__version__` on that branch above `develop`'s and regenerate the client schema first: the PR checks require a version higher than the base branch's whenever the schema differs. The raised version stays on `develop`, so `main` never carries a version only staging has run.

Name each branch after the kind of change, with a short slug:

| Prefix | Use |
|---|---|
| `feat/` | New behaviour |
| `fix/` | Bug fixes |
| `security/` | Dependency bumps for advisories |
| `build/` | Images, locks and CI |
| `docs/` | Documentation only |
| `chore/` | Anything else |

When a change builds on another pull request that is still open, base the new branch on that one and open the pull request against it. Merge stacked pull requests in order, with merge commits rather than squash, so the next one in the stack does not conflict with `develop`. Before opening a stacked pull request, check that its base has not been merged already. If it has, target `develop` instead. When the base is merged and its branch deleted, GitHub moves the next pull request onto `develop` by itself.

## Commits

Write each commit message as one line in the imperative, saying what the change does, for example `Leave the writer's bookkeeping fields out of readings`. Commits carry no `Co-Authored-By` trailers or links to tools that helped write them.

## Before opening a pull request

The PR checks workflow runs the API tests, the root tests, every image build, the compose files, the production settings, the client schema and the dependency locks. You can save a round trip by keeping these in step yourself:

- **API schema.** Any change to an endpoint, a parameter, a serializer field or a view docstring raises `__version__` in `server/mesh_things/src/mesh_things/__init__.py`. Then run `scripts/regen-client-schema.sh` and commit the snapshot and type stub it writes. When two branches raise the version at once, keep the higher one and regenerate.
- **Endpoints.** New or changed endpoints get an example in `server/mesh_things/examples/`, written with the mesh-things client. A test runs each example with `--help`, so it catches imports and arguments that no longer match the client, but not a request the API rejects. Run the example against a local stack before opening the pull request. Update the documentation as well, which lives in the docs app of [mesh-things-apps](https://github.com/sensical-coop/mesh-things-apps).
- **Migrations.** Model changes come with their migration. CI fails if the models and migrations disagree.
- **Python dependencies.** After changing any file the locks are compiled from, run `scripts/lock-deps.sh` and commit the lock files it writes. Those files, all under `server/`, are each service's `requirements.txt`, `requirements-test.txt`, `build-requirements.txt` and the dependencies in `mesh_things/pyproject.toml`. Every image installs from its lock, with hashes.
- **Images.** Keep the compose profiles able to rebuild every service that a change touches, so no image is left stale.

## Pull requests

Keep the description short. Say what changes and why, as a few bullet points if there are several parts, and link the issue it closes. If the pull request depends on another one, say so on the last line, for example `Depends on #75.` Descriptions carry no attribution footers.

CodeRabbit reviews pull requests into `develop` when they open. For a later review, comment `@coderabbitai review`. It includes one review an hour, so a request can wait for the next one. Address its notes, or reply on the thread when a note does not apply.

### Deploy comment

Production `.env` is not in the repository, and deploys are run by hand, so every pull request gets a comment with what the operator needs. Post it when you open the pull request, and update it if the pull request changes. Use the production invocation, `docker compose --profile full`, never the dev overlay.

````markdown
### .env

Variables to add, change or remove, or "Nothing to add, change or remove."

### Commands

One sentence on which images change and why, then the exact commands:

```
git pull
docker compose --profile full build <services>
docker compose --profile full up -d --no-deps <services>
```

Check:

```
<commands that show the change works, with the expected output as a comment>
```

### Rollback

Only when rolling back needs more than checking out the previous commit.

### PyPI

Only when the mesh-things version changes: tag `mesh-things-v<version>` once this is deployed.
````

For stacked pull requests, open the comment by naming the pull request it builds on, and list only what this one adds. The last pull request in a stack can add a combined section for deploying the whole stack at once.

## Versions

The API, the pipeline and the quality worker share one version, in `VERSION`, which follows [Semantic Versioning](https://semver.org). Every release raises it. Do it in a pull request into `develop`, before you open the one into `main`, whose checks fail if that version is already released. The mesh-things package has a version of its own (see [Releasing mesh-things](#releasing-mesh-things)), and so do the web and the docs.

| Raise | When | From 1.4.2 |
| --- | --- | --- |
| Major | Whoever runs or calls the API has to change something: an endpoint or a feature goes away, or a variable changes | 2.0.0 |
| Minor | There is something new, and what was there still works | 1.5.0 |
| Patch | Only fixes | 1.4.3 |

After a release is deployed to production, each image gets four tags: `1.4.2`, which never changes, and `1.4`, `1` and `latest`, which move to the newest release. The commit gets the git tag `v1.4.2` and a GitHub release that lists its pull requests. `develop` is what staging runs.

## Deploying

### Production

A release is a merge of `develop` into `main`. It runs the Deploy production workflow, which tests the commit, builds the `api`, `pipeline` and `quality-worker` images, scans them and publishes them. It then waits for an approval, in the workflow run on the Actions tab.

Before you approve it, go through the deploy comments of every pull request in the release: add their `.env` variables on the server, and run the commands that have to come first.

Once it is approved, the deploy script on the server backs up the database, moves the checkout to the commit, runs its images, and checks `/health`. If the check fails, it goes back to the last release that passed. If it passes, the workflow gives the images their version and creates the release on GitHub (see [Versions](#versions)). Migrations are not undone, so a change that needs a migration reversed is fixed forward, or restored from that backup.

The first run on a server has no earlier release to go back to. Use it for the commit the server already runs.

### Staging

Staging deploys itself, without an approval or a backup. Every push to `develop` runs the Deploy staging workflow, which publishes the `api` and `pipeline` images, the ones staging's lite profile runs, and starts the deploy in [infra](https://github.com/sensical-coop/infra). infra moves the server's checkout to the commit of those images, writes its `.env`, runs them and checks `/health`. The run fails if the deploy does.

Staging does not go back by itself. To go back, set the `version` of `mesh-things-api` in infra to an earlier commit of `develop`; new merges do not deploy until it is `develop` again. Nothing is published to PyPI from `develop`.

A deploy comment still lists what staging needs beyond that, such as a new `.env` variable: set it in infra before merging. A change made on the server is lost.

### By hand

To deploy a branch again, run its workflow by hand from the Actions tab. On production, a commit whose compose files have no image settings, or one that GitHub cannot build, is built on the server. Blank image settings build there again:

```sh
cd ~/meshtastic-things
./scripts/backup.sh postgres
flock ~/.deploy-production-api.lock sh -c 'git checkout <commit> && sed -i "s|^API_IMAGE=.*|API_IMAGE=|; s|^PIPELINE_IMAGE=.*|PIPELINE_IMAGE=|; s|^QUALITY_WORKER_IMAGE=.*|QUALITY_WORKER_IMAGE=|" .env && docker compose up -d --build'
```

- **API.** `registry_api` applies migrations and seeds the catalog when it starts, so there are no separate `manage.py` steps unless the deploy comment lists one.
- **Monitor.** The monitor runs on its own machine. There, run `git pull`, then `docker compose -f compose/monitor.yml -f compose/monitor.caddy.yml --env-file monitor.env --profile monitor up -d --build`.

## Releasing mesh-things

The mesh-things package is published to PyPI from this repository. Once a deploy that changes the schema is live, tag the commit the server runs, not the newest commit on `main`. Something merged after the deploy would otherwise be published without having been deployed. On the server, `git rev-parse HEAD` prints that commit. Tag it and push the tag:

```sh
git fetch origin
git tag mesh-things-v<version> <deployed-sha>
git push origin mesh-things-v<version>
```

The release workflow checks that the tag matches `__version__`, builds the package, tests the wheel outside the checkout and publishes it through PyPI Trusted Publishing. The newest release always matches the production API, and [mesh-things-apps](https://github.com/sensical-coop/mesh-things-apps) syncs its contract from that tag.
