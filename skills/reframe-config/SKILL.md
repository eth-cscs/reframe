---
name: reframe-config
description: >
  Use when creating or modifying a ReFrame configuration (settings
  file) for a system or cluster: defining systems, partitions,
  scheduler and launcher backends, programming environments and
  modules, scheduler options and resources, logging, and general
  options. Use for bringing ReFrame up on a new system and for
  onboarding new users (key parameters, reasonable defaults, and the
  knobs users can set).
---

# reframe-config — Creating ReFrame configurations

This skill captures the essential knowledge for an AI agent (or a new
user) creating or extending a ReFrame configuration. It is a
cheat-sheet of the configuration schema, a progressive set of knobs
with defaults, and a validated bring-up workflow — not a general
tutorial.

---

## 1. Orientation

A ReFrame configuration describes the systems that a ReFrame session
can run on. Its hierarchy is:

```
systems[]                     # one entry per system (cluster)
└── partitions[]              # one entry per partition (node group)
    ├── scheduler             # how jobs are submitted (slurm, ...)
    ├── launcher              # how parallel programs are launched (srun, ...)
    └── environs              # programming environments valid here
environments[]                # environment definitions, resolved per partition
```

Additional top-level sections: `logging`, `modes`, `general`,
`storage`/`analytics`. The final configuration is validated against
the schema in `reframe/schemas/config.json` (in a ReFrame checkout).

**Important**: multiple configuration files can be loaded
simultaneously and ReFrame always loads the builtin configuration
first. The builtin configuration provides a `generic` system (single
`default` partition, `local` scheduler+launcher) and a `builtin`
environment. This means tests can run with no user configuration at
all.

**The schema is closed**: unknown keys in any section are rejected
with `Additional properties are not allowed (...)`. If you get this
error, the key you added is not valid *at that level* of the
hierarchy — the error message does **not** tell you which section
(system / partition / environment) is offended, so re-read the
option's scope in the reference and check where you placed it.

### Where to look for reference material

- `docs/config_reference.rst` in a ReFrame checkout — the complete,
  authoritative schema.
- `examples/tutorial/config/` in a ReFrame checkout — runnable
  examples (`baseline.py`, `cluster.py`, `cluster_mpi.py`,
  `cluster_resources.py`, `cluster_perflogs.py`, `multifile/`).
- Official docs: <https://reframe-hpc.readthedocs.io> →
  "Configuration Reference".

---

## 2. How ReFrame finds its configuration

In decreasing order of precedence:

1. `-C <file>` command-line option (repeatable; files can be Python,
   JSON — deprecated — or YAML).
2. `RFM_CONFIG_FILE` environment variable.
3. Autodetection: if no `--system` is passed, ReFrame detects the
   hostname (default `py::socket.gethostname`) and matches it against
   the `hostnames` patterns of each system, **in order**; the first
   matching system becomes the current one. **If no pattern
   matches, ReFrame raises a ConfigError** ("could not find a
   configuration entry for the current system") — there is no
   fallback to the builtin `generic` system. Select the system
   explicitly with `--system <name>` in that case (also useful when
   the config targets a different machine than the one you run on).

The Python configuration is a file defining a `site_configuration`
variable holding a dict:

```python
site_configuration = {
    'systems': [...],
    'environments': [...],
    'logging': [...],
}
```

A YAML alternative exists (Jinja2-templated); Python is preferred
because it is fully programmable. Note that in YAML configuration
files, `py::`-prefixed autodetect strings cannot refer to
user-defined functions.

**Validate the file** before anything else:

```bash
reframe -C config.py -l    # lists checks; errors out if the schema is violated
```

---

## 3. Minimal viable configuration

Model your first file on `examples/tutorial/config/baseline.py`:

```python
site_configuration = {
    'systems': [
        {
            'name': 'mysystem',
            'descr': 'Example system',
            'hostnames': ['myhost'],
            'partitions': [
                {
                    'name': 'default',
                    'descr': 'Example partition',
                    'scheduler': 'local',
                    'launcher': 'local',
                    'environs': ['builtin']
                }
            ]
        }
    ]
}
```

This runs tests directly on the current host (no scheduler). It is
the right starting point for a laptop, a container, or the login
nodes of a cluster. Validation:

```bash
reframe -C config.py -l       # lists matched checks; no schema errors
reframe -C config.py --dry-run -c <some test>
```

Then iterate with the knobs below.

---

## 4. The knobs, in bring-up order

Each subsection lists what you can set, its default, and when to
change it. Defaults are from the schema; "—" means the parameter is
optional with no meaningful default.

### 4.1 System-level options

| Parameter | Default | When to set |
|-----------|---------|-------------|
| `name` | — (required) | Any valid system name; alphanumeric, `_`, `.`, `+`, `-`; must not start with `.`, `+`, `-` |
| `descr` | `""` | Human description |
| `hostnames` | — (required) | Regex patterns (Python syntax) matched against the detected hostname; first match wins |
| `prefix` | `"."` | Base directory for stage/output/perflogs; change for scratch-space discipline |
| `stagedir` | `${RFM_PREFIX}/stage` | Override stage location |
| `outputdir` | `${RFM_PREFIX}/output` | Override output location |
| `resourcesdir` | `"."` | Where external test resources live; referenced by tests via `current_system.resourcesdir` |
| `env_vars` | `[]` | Env vars set for the ReFrame process, e.g. `[['FOO', 'bar']]` |
| `modules` | `[]` | Modules loaded for every run (modify the ReFrame environment) |
| `max_local_jobs` | `8` | Max concurrent jobs in the *ReFrame* execution context |
| `modules_system` | `"nomod"` | One of `nomod`, `envmod`, `lmod`, `spack`, `tmod4` (deprecated) |
| `sched_options` | `{}` | Options for the *local* scheduler of the ReFrame context |

`env_vars` and `modules` set here apply to the *whole system*; the
same keys exist on partitions and environments with narrower scope.

**Modules only load under a real modules system.** With the default
`modules_system: "nomod"`, module entries are *not* loaded — the
`NoMod` backend only emits a warning ("module X will not be
loaded"). Set `modules_system` to `envmod`, `lmod` or `spack` on
systems that actually have a modules system.

### 4.2 Partition options

| Parameter | Default | When to set |
|-----------|---------|-------------|
| `name` | — (required) | Partition name; same syntax rules as system names |
| `descr` | `""` | Human description |
| `scheduler` | — (required) | Job scheduler backend (see §4.3) |
| `launcher` | — (required) | Parallel launcher backend (see §4.4) |
| `environs` | `[]` | Environment names valid here; resolved from `environments[]` |
| `access` | `[]` | Scheduler options passed to the generated job script to gain access to the partition (account, partition, constraints, QoS) |
| `max_jobs` | `8` | Max concurrent tests on this partition (async policy) |
| `time_limit` | `null` | Walltime for jobs on this partition |
| `prepare_cmds` | `[]` | Shell commands emitted before environment loading |
| `resources` | `[]` | Custom scheduler resources (see §4.5) |
| `features` / `extras` | `[]` / `{}` | User-defined partition attributes; matched by `valid_systems` `+feat` / `%key=val` |
| `container_platforms` | `[]` | Container runtime config for containerized tests |
| `processor` | `{}` | Explicit processor info; otherwise auto-detected |
| `devices` | `[]` | Device info objects |
| `modules` / `env_vars` | `[]` | Modules/env vars set before every test on this partition |

**`access` is the key parameter on real systems.** Typical entries:
`['-A myaccount', '-p mypartition', '--qos=normal']` for Slurm.
Constraints in `access` are AND'ed with per-test job options.

### 4.3 Scheduler backends

| Backend | Notes |
|---------|-------|
| `local` | No scheduler; jobs run directly on the host |
| `slurm` | **Requires job accounting (`sacct`) enabled** |
| `squeue` | Slurm without job accounting; uses `squeue` for state |
| `pbs` / `pbspro` / `torque` / `sge` / `oar` / `lsf` / `flux` / `hyperqueue` | Other schedulers |
| `ssh` | Run on a remote host over SSH (see `sched_options.ssh_hosts`) |

### 4.4 Launcher backends

`local`, `srun`, `srunalloc`, `mpirun`, `mpiexec`, `mpirun-intelmpi`,
`mpirun-openmpi`, `ssh`, `clush`, `pdsh`, `alps`, `upcrun`,
`upcxx-run`, `ibrun`, `lrun`, `lrun-gpu`, `hqsrun`. Custom launchers
can be registered in the configuration (see "custom launchers" in the
howto docs).

**Match scheduler and launcher sensibly**: `srun` under the `local`
scheduler only makes sense for *job-step* semantics (that is what
`srunalloc` is for); on a Slurm partition use `scheduler: slurm` +
`launcher: srun`.

### 4.5 Custom scheduler resources

Scheduler-agnostic resources that tests request via
`extra_resources`:

```python
'resources': [
    {
        'name': 'memory',
        'options': ['--mem={size}']
    },
    {
        'name': 'gpu',
        'options': ['--gres=gpu:{num_gpus_per_node}']
    }
]
```

Options may start with `#PREFIX` (e.g. `#DW`) to replace the
scheduler's standard job-script prefix. Tests request resources as
`self.extra_resources = {'gpu': {'num_gpus_per_node': '8'}}`.

### 4.6 Scheduler options (`sched_options`)

Per-partition scheduler behavior, e.g. for Slurm:

| Option | Default | Purpose |
|--------|---------|---------|
| `job_submit_timeout` | `60` | Timeout (s) for job submission |
| `max_sacct_failures` | `3` | Consecutive `sacct` failures tolerated (slurm only) |
| `ignore_reqnodenotavail` | `False` | Do not cancel jobs pending with `ReqNodeNotAvail` |
| `resubmit_on_errors` | `[]` | Retry submission on these scheduler errors |
| `use_nodes_option` | `False` | Always emit `--nodes` in job preamble |
| `unqualified_hostnames` | `False` | Use unqualified hostnames (local/ssh) |
| `sched_access_in_submit` | `False` | Pass `access` options in the submission command |
| `slurm_envvar_whitelist` | `[]` | `SBATCH_*` vars not to unset |

**Important for Slurm**: the Slurm backends unset all `SBATCH_*`
environment variables before submitting a job, to prevent them from
bypassing the configuration. Whitelist exceptions via
`slurm_envvar_whitelist`.

### 4.7 Environments

| Parameter | Default | When to set |
|-----------|---------|-------------|
| `name` | — (required) | Environment name |
| `modules` | `[]` | Modules loaded when the environment is loaded |
| `env_vars` | `[]` | Env vars, e.g. `[['OMP_NUM_THREADS', '4']]` |
| `cc` / `cxx` / `ftn` / `nvcc` | `"cc"` / `"CC"` / `"ftn"` / `"nvcc"` | Compiler commands |
| `cppflags` / `cflags` / `cxxflags` / `fflags` / `ldflags` | `[]` | Default flags for tests using this environment |
| `features` / `extras` | `[]` / `{}` | Matched by `valid_prog_environs` `+feat` / `%key=val` |
| `target_systems` | `["*"]` | Scope this definition to specific systems/partitions |
| `prepare_cmds` | `[]` | Shell commands emitted before environment loading |

Environment definitions are resolved *hierarchically*: the most
specific definition for the current partition wins (see
`target_systems`). Multiple definitions of the same name for
different `target_systems` are common (e.g. a base definition plus a
partition-specific one).

### 4.8 Logging

Two handler families: `handlers` (framework output) and
`handlers_perflog` (performance data). Handler types: `file`,
`filelog`, `stream`, `syslog`, `graylog`, `httpjson`. The default
perflog handler writes CSV under `<prefix>/perflogs/<system>/<partition>/`.

Log levels (decreasing severity): `critical`, `error`, `warning`,
`info`, `verbose`, `debug`, `debug2`, `undefined`. Format strings use
`%(check_<attr>)s` placeholders (e.g. `%(check_name)s`,
`%(check_perfvalues)s`) plus Python logging placeholders.

### 4.9 General options

Frequently useful entries in the `general` section:

| Parameter | Default | When to set |
|-----------|---------|-------------|
| `check_search_path` | `["${RFM_INSTALL_PREFIX}/checks/"]` | Where tests are found |
| `keep_stage_files` | `False` | Keep stage dirs of successful tests |
| `resolve_module_conflicts` | `True` | Set `False` to emit `module load` without resolving conflicts (modules not present on the submit host) |
| `report_file` | `${HOME}/.reframe/reports/run-report-{sessionid}.json` | Where the run report is stored |
| `report_junit` | `null` | JUnit XML output path |
| `remote_detect` | `False` | Auto-detect processor info of remote partitions |
| `purge_environment` | `False` | Purge loaded modules before tests |
| `use_login_shell` | `False` | Emit `-l` in job script shebangs |
| `timestamp_dirs` | `""` | Append timestamp to directory prefixes |
| `table_format` | `"pretty"` | `pretty` / `plain` / `csv` |
| `save_log_files` | `False` | Copy log files to the output dir |
| `module_mappings` | `[]` | Module mappings |
| `unload_modules` / `user_modules` | `[]` | Modules to unload / load before tests |

For analytics (results database, DuckDB): `analytics.database`
(default `duckdb://${HOME}/.reframe/reports/results.duckdb`),
`analytics.enable`, `analytics.query_search_path`.

---

## 5. Bring-up workflow for a new system

1. **Gather facts**: scheduler and version; whether job accounting is
   enabled (Slurm); parallel launcher; modules system; compilers;
   node topology (only if you need explicit `processor` info).
2. **Write the minimal config** (§3) and validate: `reframe -C config.py -l`.
3. **Add a real partition**: set `scheduler` + `launcher` + `access`
   options. Dry-run a builtin test:
   `reframe -C config.py --dry-run -c <test>`.
4. **Add environments**: modules or compiler commands per
   environment; test with a compile-and-run test.
5. **Add resources and scheduler options** (§4.5–§4.6) as tests
   demand them.
6. **Enable perflogs** (§4.8) and, if desired, the analytics
   database.
7. **Run a smoke test**: a hello-world or hpctestlib microbenchmark,
   e.g. `reframe -C config.py -c <smoke test> -r`.

The order matters: each step validates the previous one.

---

## 6. Pitfalls

1. **Hostname match order**: systems are matched in the order they
   appear; the first whose `hostnames` pattern matches wins. Put the
   most specific patterns first.
2. **`slurm` vs `squeue`**: the `slurm` backend requires job
   accounting; use `squeue` if `sacct` is unavailable.
3. **`SBATCH_*` variables are unset** by the Slurm backends before
   submission; whitelist exceptions via `slurm_envvar_whitelist`.
4. **`max_local_jobs` vs `max_jobs`**: they bound concurrency in
   different execution contexts (ReFrame context vs partition
   context). The ReFrame context ignores `max_jobs` even for local
   partitions.
5. **Modules not present on the submit host**: set
   `general.resolve_module_conflicts` to `False` so that ReFrame
   emits `module load` commands without trying to load the modules
   locally.
6. **Scheduler/launcher mismatch**: e.g. `local` scheduler with the
   `srun` launcher only allocates via `srunalloc`; think about which
   component owns the allocation.
7. **YAML `py::` strings** cannot refer to user-defined functions;
   use a Python configuration file if you need custom callables
   (e.g. `httpjson.json_formatter`).
8. **Environment resolution is hierarchical**: an environment
   definition with `target_systems: ['sys:part']` overrides the
   generic one for that partition only.

---

## 7. Where to learn more

In a ReFrame checkout:

- `docs/config_reference.rst` — complete schema.
- `examples/tutorial/config/` — runnable, progressive examples.
- `docs/howto.rst` — task-oriented configuration recipes.

Online: <https://reframe-hpc.readthedocs.io> → "Configuration
Reference".
