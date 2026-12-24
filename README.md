# model-canary-platform

Replacing a machine learning model is risky: a new model can crash, be slow, or be quietly worse, and the true answers that would show it arrive late. This platform gives a new model ("canary") to a few users first, compares it with the current model ("stable") on the same requests, and then promotes it or rolls it back without a person.

**What is real and what is simulated.** The customers and outcomes are real: 30,000 credit card clients, of whom some missed their next payment. User ids and traffic are simulated, and each true outcome is sent back after 1 second instead of a month. Nothing here was ever deployed to a cloud.

## Status

**What I ran:**

- Lint, type check, tests (also on PostgreSQL), a dependency security check, and a scan for secrets.
- The whole release loop on a one-node Kubernetes test cluster in GitHub Actions, with a control run that must fail.
- Helm lint, Terraform validate, and policy scans of both.

**What I did not run:**

- The AWS setup was checked but never applied. Nothing runs in any cloud.
- No automatic scaling, no several nodes, no managed database.
- No slow canary on the cluster. That case is only in unit tests.

**What still needs real data or real keys:**

- Real traffic and real outcomes, which arrive weeks late. Both are simulated here.
- An AWS account and a database before any real deployment.

## Measured result

Three releases on a Kubernetes test cluster ([kind](https://kind.sigs.k8s.io/), one node) inside GitHub Actions, at 40 requests per second. Source: [CI run 51465226180](https://github.com/asherfarooq9-gif/model-canary-platform/actions/runs/51465226180), step "Good canary promoted, bad and crashing canaries rolled back", saved in [reports/kind.json](reports/kind.json).

| Release | What the platform did | Seconds | Labelled requests used | Failed user requests |
|---|---|---|---|---|
| v2, a better model | promoted | 35.7 | 1353 | 0 of 1668 |
| v3, a worse model | rolled back: `quality_worse` | 43.9 | 1662 | 0 of 1997 |
| v2, killed while serving users | rolled back: `errors` | 13.2 | not needed | 0 of 769 |

- **"0 failed" does not mean "no harm".** From the start until 3 seconds after its rollback, the bad model answered 185 of 1877 user requests, with decisions that are worse on average. The second run was less lucky: the canary looked fine at first, moved up to 50%, and answered 1312 of 3693 before it was stopped. This release starts at 10% without the shadow stage, on purpose, so that the bad model really reaches users. The proof also asks for 100 requests and labels per stage instead of the default 200, to save time.
- 51 users got the stable answer because the killed canary could not give one. They could wait up to 1 second longer: in that release the 95th percentile was 1004.5 ms, against 12.6 ms in the first one.
- The same proof passes again without a reset: [reports/kind-second-run.json](reports/kind-second-run.json).
- **Control.** With the quality limit opened wide and the fallback switched off, the bad model is promoted and 46 user requests fail: [reports/kind-control.json](reports/kind-control.json). The failed requests come from the killed canary without its fallback, not from the bad model: a worse model still answers, only badly. So the proof can fail, and it is these two protections that make it pass.

What this proves: the whole loop works on Kubernetes with these three models. What it does not prove: behaviour with real users, with labels that are weeks late, on several machines, or under heavy load. Each scenario ran once per report, so the seconds vary from run to run.

### Why the bad model is a good test

| Model | Cost per decision | Accuracy |
|---|---|---|
| v1, stable | 0.149 | 0.6019 |
| v2, better | 0.1229 | 0.7379 |
| v3, v1 with the usual 0.5 cutoff | 0.1817 | 0.8041 |

A missed payment costs 1 and a false alarm costs 0.25. v3 has the *highest accuracy* and is still the worst choice, because it misses the expensive cases. The numbers come from 15,000 customers that no model was trained on: `uv run python scripts/train.py`, saved in [reports/offline.json](reports/offline.json). They compare the models with each other. They do not show that these are good credit models, and the cost ratio is my assumption.

### Looking all the time without fooling yourself

The controller checks the evidence every second. An ordinary significance test allows one look only. This table shows how often a model that is *just* too bad was promoted, in 2000 simulated releases:

| Rule | Bad model promoted |
|---|---|
| This project, checked every 50 labels | 1.35% |
| Ordinary 5% test, checked every 50 labels | 35.55% |
| Ordinary 5% test, one look at the end | 5.30% |

The first row runs the shipped `decide()` function with its default settings and all stages. Promotion is a **one-sided** test at 5%: it limits how often a model that is too bad gets promoted. It does not limit how often a good model is refused.

The price is patience. An equally good model is promoted in 88.50% of releases and needs 4850 labels (median). A model as much better as v2 needs 2600, mostly because each stage must collect its own users.

A canary can also be good but unreliable. If it gives no answer 2% of the time, it was promoted in 0.00% of the simulated releases; at 1%, exactly on the limit, in 1.00%; at 0.1%, in 100.00%. Those three numbers are measured without the short error window, to show what the check over the whole release does alone.

Command: `uv run python scripts/simulate.py`, saved in [reports/simulation.json](reports/simulation.json). The simulation assumes that customers and failures are independent of each other.

## How it works

```mermaid
flowchart LR
  user([User app]) -->|predict| gateway[Gateway, 2 or more copies]
  gateway -->|every request| stable[Stable model]
  gateway -->|the same request, during a release| canary[Canary model]
  gateway -->|both answers, outcomes| db[(PostgreSQL)]
  controller[Controller] -->|reads counts, writes decisions and a heartbeat| db
  db -->|who gets the canary| gateway
  outcomes([Outcome system]) -->|the true outcome, own key| gateway
  operator([Operator]) -->|start a release, force a version| controller
```

1. **Shadow.** The canary answers every request, but users only see the stable answer.
2. **10%, then 50% of users** get the canary. A user stays on the same side ([routing.py](src/canary/routing.py)).
3. **Before each step up**, the stage needs 200 requests *and* 200 known outcomes of its own, the canary may not look worse so far, and at most 5% of the comparisons may be missing. Late outcomes therefore pause the release instead of exposing more users.
4. **Every second** the controller chooses: wait, go up a stage, promote, or roll back ([policy.py](src/canary/policy.py)).

| Rollback reason | Rule (defaults) |
|---|---|
| `errors` | more than 5 extra failures compared with stable, last 200 requests |
| `latency` | more than 100 extra answers slower than 250 ms, last 1000 requests |
| `quality_worse` | strong evidence that the canary costs over 0.01 more per decision |
| `unreliable` | strong evidence over the whole release that the canary fails over 1% more often than stable |
| `inconclusive`, `timed_out` | no proof after 10,000 labels or 30 minutes |

Promotion needs the last stage *and* strong evidence for two things: the canary costs at most 0.01 more per decision, and it fails at most 1% more often. That means "not noticeably worse", not "better".

## Quick start

Needs [uv](https://docs.astral.sh/uv/). No Docker, no cloud account.

```bash
uv sync
uv run pytest                                            # tests, no network needed
uv run python scripts/proof.py --stack local             # the proof as local processes, about 3 minutes
uv run python scripts/proof.py --stack local --control   # protections off
```

Your results go to `out/`. The committed files in `reports/` are only replaced when you ask for it with `--out`.

On Kubernetes, with Docker, kind, kubectl and helm installed:

```bash
docker build -t model-canary-platform:local .
export USER_API_KEY=$(openssl rand -hex 16) FEEDBACK_API_KEY=$(openssl rand -hex 16) ADMIN_API_KEY=$(openssl rand -hex 16)
bash deploy/kind/up.sh
uv run python scripts/proof.py --stack kind

# The control: switch the fallback off, then the claims must fail
helm upgrade canary deploy/helm -n canary -f deploy/kind/values.yaml --set image.tag=local \
  --set gateway.canaryFallback=false --wait
uv run python scripts/proof.py --stack kind --control
```

## How it fails and recovers

| Failure | What happens | Checked in |
|---|---|---|
| Canary crashes or hangs | the user gets the stable answer, then rollback | kind proof (crash), `test_gateway.py` (hang) |
| Canary hangs while in shadow | the user does not wait for it | `test_gateway.py` |
| Over 200 comparisons are still waiting | new shadow calls are skipped, users are served; above 5% missing, the release cannot move up or be promoted | `test_gateway.py` |
| Stable fails once | asked once more, then 503 | `test_gateway.py` |
| Controller or database stops | after 15 s without a heartbeat, gateways drop the canary | `test_gateway.py` |
| Database is down | predictions continue; comparisons wait in memory (at most 10,000), labels and operator calls get 503 | `test_gateway.py` |
| Two controllers decide at once | the second one changes nothing | `test_store.py` |
| A model file was changed | its checksum is wrong and it is never loaded | `test_model_server.py` |
| An operator disagrees | `PUT /v1/stable` ends the release and sends everyone to one version | `test_store.py` |

A gateway that starts while the database is down stays "not ready" and gets no traffic.

## Design decisions

| Decision | Rejected | Why |
|---|---|---|
| Ask both models for every request | separate user groups | equal answers cancel out, so far fewer labels are needed; it doubles the model work during a release |
| Evidence that allows constant looking ([stats.py](src/canary/stats.py)) | ordinary test, checked repeatedly | see the simulation above |
| Evidence computed from counts in the database | keeping a running score in the controller | the controller can restart at any time and lose nothing |
| Own small controller | Argo Rollouts, Flagger | they compare metrics such as error rates well, but matching late labels to pairs of answers would still be custom code, and they need rights in the cluster. This controller has none |
| All versions keep running | starting pods at rollback time | going back is one database row |
| PostgreSQL for everything | a message queue | one system less to run; enough for this load |
| Sex, education, marriage and age are not used | using every column | a lending decision should not depend on them |

## Deployment and security

- **Helm chart** ([deploy/helm](deploy/helm)): start, health and readiness checks, automatic scaling, disruption budgets, resource limits, containers without root and with a read-only disk. In the test cluster, Kubernetes enforces its strictest built-in pod profile.
- **Network rules** block everything that is not needed. [check-network.sh](deploy/kind/check-network.sh) shows in CI that blocked connections really fail.
- **API**: separate keys for predictions, for true outcomes and for operators, compared in constant time. A prediction client cannot label its own requests; strict input checks; bodies up to 64 KB. The user id is hashed for routing and never stored.
- **Database users**: the gateway may read who gets the canary and add evidence. It cannot change a release. The controller may change a release but cannot add outcomes. Neither owns the tables; a short job with a third user creates them ([migrate.py](src/canary/migrate.py)). CI tries the forbidden actions with the real users, in `test_migrate.py` and on the cluster ([check-database.sh](deploy/kind/check-database.sh)).
- **Terraform for AWS** ([deploy/terraform](deploy/terraform)): network, Kubernetes, image storage, and a login for GitHub Actions without stored keys that can only push images. **It was never applied.** CI only runs format, validate, tflint and a policy scan, so it may still fail on a real account. The Kubernetes API is private by default: to reach it, list your address in `api_allowed_cidrs`, or connect through a VPN or a machine inside the network, which this code does not create. The push role is prepared, but no workflow uses it yet.
- **CI**: lint, strict types, tests with at least 85% coverage, PostgreSQL tests, known-vulnerability and secret scans, reproduction of the two reports, and the cluster proof.

## Limits

- **Not tested:** automatic scaling (the test cluster has no CPU metrics), several nodes, a managed database, and a slow canary on the cluster (only in unit tests).
- **The evidence can be wrong** if labels arrive earlier for one outcome than the other, if the same customer returns often, or if the canary changes during a release. The first two are common in real lending.
- **Latency false alarms.** The simulated rate is 0 for latency and 3% per 5000 requests for errors, but it assumes independent failures. Real slowness comes in bursts. In [an earlier CI run](https://github.com/asherfarooq9-gif/model-canary-platform/actions/runs/51454004250) an overloaded cluster made the platform roll back healthy models. The rule now looks at 1000 requests instead of 200, and the proof sends traffic the cluster can carry. Overload can still cause a false rollback.
- **Defaults fit the demo.** A release ends after 30 minutes, and time during which the controller or the database is down counts too, so a long outage ends it as `timed_out`. With outcomes that arrive after a month, `max_duration_s` must be set to months when the release starts, and a release really takes that long.
- **A stolen gateway can still lie.** It cannot promote anything directly, but it records the comparisons, so it could invent evidence.
- **Lost evidence can itself get lost** if a gateway crashes, or stops while the database is down. Only the losses it could report are counted.
- **Random split.** The data has no date for each customer, so training and test customers were split at random and not by time.
- **Missing for real production:** alert rules and dashboards (the metrics exist), rate limiting (one client can flood the API), deletion of old comparisons and labels, and changes to existing tables. The Terraform code creates **no database**, although the chart expects one outside the test cluster. The database pod in the chart is for tests only.

## Data

"Default of Credit Card Clients" by I-Cheng Yeh, [UCI Machine Learning Repository](https://doi.org/10.24432/C55S3H), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), downloaded from [OpenML 42477](https://www.openml.org/d/42477). `data/holdout.csv.gz` holds half of the rows without id, sex, education, marriage and age.

Common questions with short answers: [docs/INTERVIEW.md](docs/INTERVIEW.md). Code license: [MIT](LICENSE).
