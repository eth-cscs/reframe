---
name: reframe-test
description: >
  Use when creating, modifying, or debugging ReFrame regression tests:
  writing new test classes (run-only, compile-only, full build+run),
  adding sanity and performance functions, parameterizing tests,
  composing tests with fixtures and dependencies, and diagnosing test
  failures from run output, reports, and stage directories. Use for any
  task that involves creating or fixing a ReFrame test file, regardless
  of the target system or scheduler.
---

# reframe-test — Writing and fixing ReFrame tests

This skill captures the essential knowledge for an AI agent (or a new
contributor) writing or fixing ReFrame regression tests. It is a
cheat-sheet of test anatomy, validation workflow, and debugging
techniques — not a general tutorial. All content is scheduler- and
site-agnostic.

---

## 1. Orientation

ReFrame is a Python framework for writing system-level regression tests
for HPC systems. A ReFrame test ("check") is a decorated Python class.
ReFrame drives the full lifecycle: it optionally builds the test's code,
submits it as a job to a scheduler, launches it with a parallel
launcher, and validates the output using *sanity* and *performance*
functions that the test itself defines.

Tests are matched to *systems*, *system partitions*, and *programming
environments* declared in a ReFrame configuration file. The same test
typically runs on many partition/environment combinations ("test
cases") in a single session. The pipeline each test case goes through
is:

```
init → setup → compile → run → sanity → performance → cleanup
```

Tests customize stages with *pipeline hooks* (`@run_before('compile')`,
`@run_after('run')`, etc.).

Two execution contexts matter: the *ReFrame context* (the host running
`reframe`) and the *partition context* (where jobs actually run).
Compile and run stages execute in the partition context (unless the
test sets `build_locally` or `local`); sanity, performance, and cleanup
execute in the ReFrame context.

### Where to look before writing from scratch

- `hpctestlib/` in a ReFrame checkout — reusable test library
  (`microbenchmarks`, `system`, `ml`, `python`, `sciapps`,
  `data_analytics`, `interactive`).
- `examples/tutorial/` in a ReFrame checkout — canonical examples
  (stream, mpi, containers, dependencies, spack, easybuild).
- Official docs: <https://reframe-hpc.readthedocs.io> (tutorial,
  howto, topics, config reference).

If a suitable test exists in one of these, extend or parameterize it
instead of writing a new one.

---

## 2. Test anatomy

```python
import reframe as rfm
import reframe.utility.sanity as sn
from reframe.core.builtins import sanity_function, performance_function


@rfm.simple_test
class stream_test(rfm.RunOnlyRegressionTest):
    valid_systems = ['*']
    valid_prog_environs = ['*']
    executable = 'stream.x'

    @sanity_function
    def validate(self):
        return sn.assert_found(r'Solution Validates', self.stdout)

    @performance_function('MB/s')
    def copy_bw(self):
        return sn.extractsingle(r'Copy:\s+(\S+)', self.stdout, 1, float)
```

- The `@simple_test` decorator registers the class with the framework.
- The `RunOnlyRegressionTest` base short-circuits the compile stage;
  `RegressionTest` runs the full build+run pipeline; a
  `CompileOnlyRegressionTest` compiles only.
  A run-only test does **not** need `sourcesdir` — nothing is copied
  to the stage directory for it; it simply runs `executable` from the
  stage directory.
- `valid_systems` / `valid_prog_environs` are constraints. Each element
  can be a name (`mycluster:compute`), a feature request (`+stream`),
  a feature exclusion (`-stream`), or a key/value match (`%key=val`).
  Elements are OR'ed; space-separated tokens inside one element are
  AND'ed.

### Frequently used test attributes

| Attribute | Meaning | Notes |
|-----------|---------|-------|
| `descr` | Human description | Optional |
| `tags` | List of tags | Select with `-t tag` |
| `maintainers` | List of maintainers | Free-form strings |
| `valid_systems` | System constraint | `['*']` = any system |
| `valid_prog_environs` | Environ constraint | `['*']` = any environ |
| `executable` | Command to run | Required for run-only |
| `executable_opts` | Args for `executable` | List of strings |
| `sourcesdir` | Resource directory | Defaults to `'src/'` next to the test file; its contents are copied to the stage dir |
| `build_system` | Build system object | `SingleSource` by default; also `Make`, `CMake`, `Autotools`, `Make`+easybuild, spack |
| `sourcepath` | Source file to compile | Relative to `sourcesdir` |
| `num_tasks` | Number of tasks | Replaced by `num_tasks_per_node` etc. if the backend supports it |
| `num_cpus_per_task` | CPUs per task | For hybrid jobs |
| `time_limit` | Walltime | A duration: `'1h30m'`-style string or seconds (`'10m'`, `3600`) |
| `exclusive_access` | Exclusive node access | Defaults to False |
| `keep_files` | Files kept in output dir | e.g. `['*.out']` |
| `reference` | Perf reference values | Multi-level dict, see below |
| `env_vars` | Environment variables | Dict; set at run time |
| `extra_resources` | Scheduler resources | See `resources` in config skill |
| `local` | Run in ReFrame context | Defaults to False |

### Build systems

When a test compiles code, `build_system` controls how. Common choices:
`SingleSource` (default, single source file), `Make`, `CMake`,
`Autotools`, `Spack`, `EasyBuild`. All expose `cc`, `cxx`, `ftn`,
`cppflags`, `cflags`, `cxxflags`, `fflags`, `ldflags`, and options
specific to the backend (e.g. `SingleSource.cppflags` are preprocessor
flags, **not** C++ flags). Build flags can be set declaratively (as
class variables, e.g. `cflags = ['-O3']`) or imperatively in a
`@run_before('compile')` hook via `self.build_system.cflags = [...]`.

---

## 3. Sanity and performance functions

- A `@sanity_function` returns a boolean or raises
  `reframe.core.exceptions.SanityError`. It must be defined or the
  test fails with "no sanity function" after the run stage.
- A `@performance_function(unit)` returns the extracted figure of
  merit. The `unit` argument is required and names the unit
  (e.g. `'MB/s'`, `'s'`).
- Both run from the test's stage directory. `self.stdout` and
  `self.stderr` refer to the job's standard output/error files
  (`rfm_job.out`, `rfm_job.err`), not the console.

### Deferrables — the critical concept

All `sn.*` utility functions (`sn.extractsingle`, `sn.assert_found`,
`sn.count`, ...) are *lazily evaluated*. They return a deferred
expression, not a value. Consequences:

- You can combine them in arbitrary Python expressions and get a new
  deferred expression back.
- They are evaluated when the framework evaluates the sanity or
  performance function, i.e. after the test has run.
- When in doubt, call `.evaluate()` on a deferred expression to get
  its value early.

A sanity function may simply return a deferred expression, which will
be evaluated to a boolean.

Common idioms:

- Match a specific string: `sn.assert_found(r'Solution Validates',
  self.stdout)`.
- Assert *any* output was produced (non-empty stdout):
  `sn.assert_found(r'\S+', self.stdout)`.
- `sn.defer(func)` promotes *your own* function to a deferrable — use
  it when you need custom logic to stay lazy (e.g. a multi-step
  extraction). `sn.evaluate(expr)` forces evaluation *now* and returns
  the concrete value — use it when you need a value early (inside
  `__init__` or early hooks), outside the sanity function.

### Reference values and thresholds

```python
reference = {
    'generic:default': {
        'copy_bw': (23_890, -0.10, 0.30, 'MB/s'),
    }
}
```

The key is `<system>:<partition>`; the value is a tuple
`(target_perf, lower_thres, upper_thres[, unit])`. Thresholds are
fractional deviations from the target. A test fails the performance
stage if a variable falls outside the thresholds. If no reference
exists for a variable, its value is logged but not validated.

The reference dictionary supports custom indices (see the howto
section on reference indices) for cases where the index is not
`<system>:<partition>`.

### Common sanity utilities

| Function | Purpose |
|----------|---------|
| `sn.assert_found(pattern, filename)` | Assert pattern appears |
| `sn.assert_not_found(pattern, filename)` | Assert pattern does not appear |
| `sn.extractsingle(pattern, filename, group, cast)` | Extract a single value |
| `sn.extract(pattern, filename, group, cast)` | Extract all matches |
| `sn.count(pattern, filename)` | Count occurrences |
| `sn.findall(pattern, filename)` | Return all regex matches in a file |
| `sn.extractsingle(pattern, filename, group, cast)` | Extract a single value |
| `sn.extractall(pattern, filename, group, cast)` | Extract all matching values |
| `sn.count(iterable)` | Count elements (e.g. of `findall` results) |
| `sn.defer(func)` | Turn any function into a deferrable |
| `sn.evaluate(expr)` | Force-evaluate a deferred expression |

---

## 4. Variables, parameters, fixtures

### Test variables

```python
num_threads = variable(int, value=0)
```

- Typed; assigning a wrong type raises `TypeError`.
- Unassigned variables are *undefined*; reading them is an error.
- Set from the command line with `-S var=value` or
  `-S testname.var=value` to scope to a single test.
- Default values are overridden by `-S`; see also `-P` to
  parameterize an existing variable (e.g.
  `-P num_threads=1,2,4,8`).

### Parameters

```python
num_threads = parameter([1, 2, 4, 8])
thread_placement = parameter(['close', 'spread'], fmt=lambda v: f'OMP_PROC_BIND={v}')
```

Each `parameter` defines a dimension in the parameterization space;
ReFrame generates a variant per point. Use parameter *packs* (a single
tuple-valued parameter, unpacked in a hook) to prune invalid
combinations efficiently; use `skip_if` in an `@run_after('init')` hook
to skip invalid combinations lazily.

### Fixtures

```python
stream_binary = fixture(stream_build, scope='environment')
```

- The first argument is a standard ReFrame test that will run before
  the current test. No `@simple_test` decoration is needed for a
  fixture-only test.
- `scope` is one of `session`, `partition`, `environment`, `test`.
- The returned handle gives access to the fixture's attributes after
  the *setup* stage; e.g. `self.stream_binary.stagedir`.
- Fixtures may themselves be parameterized; the parent test is then
  implicitly parameterized too.
- Variables of a fixture can be set through the handle:
  `-S stream_test.stream_binary.array_size=50000000`.

### Dependencies

Two mechanisms exist:

- *Fixtures* (recommended, shown above): `fixture(other_test, scope=...)`
  builds a test that runs before the current one and whose attributes
  are accessible through the returned handle.
- *`depends_on`* (older): declare a conceptual dependency on another
  test inside a `@run_after('init')` hook:

  ```python
  import reframe.utility.udeps as udeps

  @run_after('init')
  def setup_deps(self):
      self.depends_on('T0', how=udeps.fully)
  ```

  The `how` argument controls how test *cases* (not tests) are
  connected; `udeps` provides `by_case`, `by_part`, `by_env`,
  `fully`, and custom callables.

---

## 5. Pipeline hooks

```python
@run_before('compile')
def set_flags(self):
    self.build_system.cflags = ['-O3', '-fopenmp']

@run_after('run')
def check_output(self):
    ...
```

- Stages: `init`, `setup`, `compile`, `run`, `sanity`, `performance`,
  `cleanup`.
- Hooks can be attached before or after any stage.
- The `init` stage is where the test object is instantiated; no
  pre-init hooks exist. At `setup`, `current_partition` and
  `current_environ` are set and fixture results are available.
- List a test's hooks with `reframe ... --describe | jq .[].pipeline_hooks`.
- Disable a hook at run time with `--disable-hook=<name>`.

A common use is setting scheduler options (see the config skill for
the distinction between `access`, `sched_options`, and
`self.job.options`):

```python
@run_before('run')
def set_job_options(self):
    self.job.options = ['--exclusive']
```

---

## 6. Running and validating tests

The standard validation loop — always follow it in this order:

```bash
# 1. List the tests (validates the file loads, no config needed)
reframe -c test.py -l

# 2. Dry-run (generates job scripts, does not run or sanity-check)
reframe -c test.py --dry-run

# 3. Run (builtin generic system, local scheduler)
reframe -c test.py -r
```

Useful selection and control flags:

| Flag | Purpose |
|------|---------|
| `-c PATH` | Check search path (files or dirs; repeatable) |
| `-l` | List matched checks |
| `-r` | Run selected tests |
| `--dry-run` | Generate job scripts without running |
| `-n PATTERN` | Select tests by name (supports `%param` wildcards) |
| `-t TAG` | Filter by tag |
| `-S var=value` | Set a test variable |
| `-P var=v1,v2` | Parameterize a variable |
| `-E EXPR` | Filter with a Python-like expression on test variables |
| `--system <system>:<partition>` | Target a specific system partition |
| `-p ENV` | Filter by *programming environment* (NOT partition) |
| `-J opt` | Pass a scheduler option to the job (e.g. `-J--account=x`) |
| `-s DIR` / `--stage` | Stage directory prefix |
| `--prefix DIR` | Set stage+output+perflogs prefix |
| `--exec-policy=serial` | Serialize test execution (avoids noisy-neighbor effects for local benchmarks) |
| `--performance-report` | Print a performance summary table |
| `-v` / `-q` | Increase / decrease verbosity |
| `--skip-sanity-check` | Skip sanity stage (debug only) |
| `--skip-performance-check` | Skip performance stage (debug only) |
| `--keep-stage-files` | Do not delete stage dirs of successful tests |

**Stage and output directories.** Tests execute inside
`./stage/<system>/<partition>/<environ>/<test>` and successful
artifacts are archived under `./output/...` — both **relative to the
directory where you invoke `reframe`** (the cwd at invocation), not to
the test file or the ReFrame installation. Point them elsewhere with
`--prefix DIR` (sets both, plus perflogs) or `-s`/`-o` for each. A
failing test keeps its stage directory; the failure summary prints its
location. Inspect `rfm_job.sh` (the generated job script) and
`rfm_job.out`/`.err` there.

**Dry-run first.** Always validate with `--dry-run` before a real run.
Note: `--dry-run` still creates the stage directory and generates job
scripts; only the *run* and the *checking* are skipped. The `RUN` line
in the output is replaced by `DRY`.

---

## 7. Debugging failing tests

A failure is reported in a `FAILURE INFO` block like:

```
FAILURE INFO for stream_test (run: 1/1)
  * Failing phase: sanity
  * Reason: sanity error: pattern 'Slution Validates' not found in 'rfm_job.out'
  * Stage directory: /home/user/stage/generic/default/builtin/stream_test
  * Rerun with '-n /2e15a047 -p builtin --system generic:default -r'
```

Diagnosis workflow:

1. **Read the failure phase.** `compile`/`compile_complete` → build
   error; `run`/`run_complete` → runtime error or scheduler issue;
   `sanity` → pattern mismatch; `performance` → threshold violation.
2. **Inspect the stage directory** (printed in the block). Look at
   `rfm_job.sh` — is the command right? — and `rfm_job.out`/`.err` —
   what did the program actually print?
3. **Use the printed rerun command** to reproduce quickly.
4. **Increase verbosity** (`-v`, `-vv`) or read the log file
   (path printed at the end of the session output).

Common root causes:

- Sanity pattern does not match because the executable's output
  format differs from what the regex expects (fix the regex, or the
  `executable_opts`).
- Compiler not found: the environment does not provide the expected
  `cc` (see the config skill's environments section).
- `num_tasks` mismatch: the backend refuses to map the requested
  tasks (try `num_tasks_per_node`, or set `exclusive_access`).
- Scheduler options missing: access constraints (account, partition)
  not set — see "Scheduler options" in the config skill.

---

## 8. Pitfalls

1. **`-p` vs `--system`**: `-p` filters *programming environments*
   (e.g. `baseline`); `--system <sys>:<part>` is how you select a
   partition. Confusing them is the most common cause of "no checks
   matched".
2. **Scheduler options set too late**: options in
   `self.job.options` inside a `@run_before('run')` hook are fine —
   but options set *after* the job script has been generated (e.g. in
   a `@run_after('run')` hook) have no effect. The job script is
   generated during the *setup* stage.
3. **Deferrables are lazy**: arithmetic on `sn.*` results inside
   `__init__` or early hooks produces a deferred expression, not a
   value. Call `sn.evaluate(...)` (or `.evaluate()`) when you need
   the concrete value early.
4. **Sanity function omitted**: a run-only test without a
   `@sanity_function` fails after the run stage ("no sanity
   function"), even if the executable ran fine.
5. **Reference tuple order**: `(ref, lower_thres, upper_thres, unit)`
   — lower and upper are *fractional* deviations, not absolute
   values.
6. **`cppflags` vs `cxxflags`**: preprocessor flags vs C++ flags. A
   classic when porting Makefile flags into a build system.
7. **Scratch discipline**: use a shared, system-appropriate scratch
   for large files and persistent artifacts; never node-local `/tmp`.
   This is a generic HPC rule, not a ReFrame one, but agents must
   respect it when choosing stage/output prefixes.
8. **Version assumptions**: check `reframe -V` first. Features evolve
   between minor versions (e.g. fixtures, analytics); before relying
   on one, confirm it exists in the version actually running, and
   consult `docs/whats_new_40.rst` (and the online changelog) for what
   changed in the release you target.

---

## 9. Where to learn more

In a ReFrame checkout:

- `docs/tutorial.rst` — step-by-step test-writing walkthrough.
- `docs/howto.rst` — task-oriented recipes.
- `docs/topics/` — pipeline, dependencies, deferrables in depth.
- `docs/regression_test_api.rst` — full test API.
- `docs/deferrable_functions_reference.rst` — all `sn.*` functions.
- `examples/tutorial/` — runnable examples.
- `hpctestlib/` — reusable test library.

Online: <https://reframe-hpc.readthedocs.io> (stable and latest).
