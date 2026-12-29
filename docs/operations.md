# Follow the work as it runs

Slurm's own tools show which jobs are waiting, which devices admit work, and
what completed allocations consumed. Use them together with the application's
saved artifacts to follow a calculation from submission to its result. These are
local scheduler observations, not remote QPU utilization or billable time.

Inspect `scontrol show licenses` for `DisableHRES` and `DisableLayer`, and
`scontrol -d show node qan1` for the HRES layers that contain a QAN. The
controller logs each change in a device's admission with a fixed reason, for
example `hres_qdmi: amazon.braket.sv1 admission closed: unavailable`:

| Reason                                           | Meaning                                                                       |
| ------------------------------------------------ | ----------------------------------------------------------------------------- |
| `idle`, `busy`                                   | Admission open                                                                |
| `offline`, `maintenance`, `calibration`, `error` | The device reports this status                                                |
| `unregistered`                                   | Disabled in the catalogue or not installed                                    |
| `unavailable`                                    | Opening the device or reading its status failed, often credentials or network |
| `timeout`                                        | The check exceeded 10 seconds                                                 |
| `failed`                                         | The check produced no recognizable reason                                     |

Provider messages never reach the log, because they may contain credentials;
reproduce a failure with the device's own tooling. Check the controller's
credential mounts independently of the application environment. Use
`sacct -X -P` to distinguish completed, failed, cancelled, and pending
allocations.

QC-AFQMC requests `--no-requeue` for measurement jobs, including simulations. A
node can fail after a provider accepts a submission but before the job logs its
identifier. Even on sites using expedited requeues,
`expedited_requeue_node_fail_only` still allows a restart after node failure.

For remote timeouts, retain the provider's task identifier before retrying
anything; QC-AFQMC writes accepted QDMI job IDs to its measurement job log. A
successful scheduler allocation is not proof that quantum execution or classical
postprocessing succeeded.

## HRES integration and upgrades

SchedMD classifies [HRES](https://slurm.schedmd.com/hres.html) as a beta feature
in Slurm 26.11. Check the release notes for changes to `resources.yaml` and the
Lua callbacks before upgrading. The callback checks local devices every 30
seconds and remote devices every three minutes. Slurm's `maintenance_timeout`
logs slow callbacks. The callback enforces a separate 10-second probe timeout
and closes admission on failure. Slurm handles allocation and accounting.

Upgrade the Slurm clients and daemons together to pick up the credential and job
launch fixes. Before adding accounting associations, check that account, user,
and partition names contain neither quotes nor backslashes. Slurm 26.11.2
rejects these names even when the account already exists.

The reference cluster runs standalone. If your site belongs to a federation,
review
[SchedMD's upgrade notes](https://github.com/SchedMD/slurm/blob/slurm-26-11-2-1/RELEASE_NOTES.md#upgrading)
before deploying Slurm 26.11.2. Federation is deprecated, and a federated
`slurmctld` exits at startup unless `FederationParameters=fed_enable` is set.

Treat every Slurm/Core/provider update as an integration change. Re-run
discovery, capacity exhaustion, independent-device admission, unavailable-device
recovery, cancellation, failure reporting, and accounting checks before adopting
it. A successful callback cannot prove remote reservation or cancellation.
Record remote IDs durably in application artifacts and reconcile unresolved
submissions with the provider before allowing a retry. Terminating an allocation
is not a remote cancellation acknowledgement.

## Site deployment and recovery

The Compose controller, database, login node, and workers correspond to the
site's `slurmctld`, MariaDB/`slurmdbd`, submission host, and `slurmd` nodes.
Keep the pinned compiler, driver, adapters, provider libraries, and
configuration consistent across submission and execution hosts. Replace Compose
service names, UID/GID mappings, resource memberships, and credential mounts
with site-owned values. Keep cloud credentials outside images and job artifacts.
Reference local bindings and single-user authentication are not a production
perimeter.

Before upgrades, drain quantum resources and wait for or reconcile outstanding
remote jobs. Back up the accounting database with its supported consistent
backup procedure, controller state, configuration, component pins, and
application artifacts. The Compose database upgrades MariaDB system tables on
startup when its accounting volume comes from an older release. Restore to an
isolated cluster and verify accounting continuity and resource discovery before
reopening admission. Keep the matching old images and configuration for
rollback; never roll back a changed database schema without a compatible
database restore. A backup that has not passed restoration testing is not
release evidence.

### Retiring Compose workers

The `node` containers register as
[dynamic nodes](https://slurm.schedmd.com/dynamic_nodes.html#delete) using their
container hostnames. Recreating them gives them new names. The controller
remembers the old names across upgrades, so a retired worker can still appear in
the `compute` partition.

Before replacing the workers, compare the running containers with Slurm's node
list and record the names you plan to retire.

```bash
docker inspect --format '{{.Config.Hostname}}' \
  $(docker compose -f deploy/slurm/compose.yml ps -q node)
docker compose -f deploy/slurm/compose.yml exec controller sinfo -N -p compute
```

Drain the workers and wait for jobs and reservations to finish. Stop the workers
with `docker compose -f deploy/slurm/compose.yml stop node`, keeping the
controller running. On the controller, run `scontrol delete NodeName=<name>` for
each confirmed retired worker. A `NOT_RESPONDING` flag can also mean a temporary
outage. Verify the replacement workers with `sinfo` before submitting new jobs.
