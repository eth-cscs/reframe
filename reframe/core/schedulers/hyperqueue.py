# Copyright 2016-2026 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
# SPDX-FileCopyrightText: Copyright Hewlett Packard Enterprise Development LP
#
# SPDX-License-Identifier: BSD-3-Clause

#
# HyperQueue scheduler backend
#
# Jobs are submitted as HyperQueue jobs. HyperQueue's automatic allocation
# requests the Slurm allocations for its workers. Jobs with the same
# allocation request share a server, and so its allocations.
#

import atexit
import dataclasses
import functools
import itertools
import json
import math
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import semver

import reframe.utility.osext as osext
from reframe.core.backends import register_scheduler
from reframe.core.exceptions import (ConfigError, JobError,
                                     JobSchedulerError, SpawnedProcessError)
from reframe.core.launchers.mpi import slurm_version
from reframe.core.logging import getlogger
from reframe.core.schedulers import Job, JobScheduler
from reframe.core.schedulers.slurm import SlurmRequest

if shutil.which('hq'):
    error = None
else:
    error = 'hq binary not found in PATH'

_SERVER_WAIT_TIMEOUT_S = 30
_SERVER_STOP_TIMEOUT_S = 10

# Time that a worker needs to start in a new allocation; a job needs at
# least this much less than the allocation time limit
_WORKER_START_MARGIN_S = 60


@dataclass(frozen=True, kw_only=True)
class _HQSlurmAllocRequest(SlurmRequest):
    '''The Slurm request of the HQ allocations that run a job

    Jobs with equal requests share a server, and so its allocations.
    '''

    manager = 'slurm'

    # `hq alloc add --max-workers-per-alloc`; HQ requests this many nodes
    max_workers_per_alloc: int = 1

    @classmethod
    def from_job(cls, job):
        if job.pin_nodes:
            raise JobSchedulerError(
                'pinning jobs to nodes is not supported by the hyperqueue '
                'backend'
            )

        request = super().from_job(job, sched_access_in_submit=False,
                                   use_nodes_option=False)
        if request.is_array:
            raise JobSchedulerError(
                'job arrays are not supported by the hyperqueue backend'
            )

        return dataclasses.replace(
            request,
            # Set by HQ, or passed to `hq submit`
            name=None, stdout=None, stderr=None, workdir=None,
            time_limit=None,
            # Task layout goes to `hqsrun` only
            num_tasks=None, num_tasks_per_node=None, num_cpus_per_task=None,
            num_tasks_per_core=None, num_tasks_per_socket=None, use_smt=None,
            # HQ gives each job whole workers
            exclusive_access=True,
            max_workers_per_alloc=math.ceil(
                (job.num_tasks or 1) / (job.num_tasks_per_node or 1)
            ),
        )

    def manager_args(self):
        '''The `sbatch` arguments for `hq alloc add slurm ... --`'''

        prefix = f'{self.prefix} '
        args = []
        for directive in self.directives():
            if not directive.startswith(prefix):
                raise JobSchedulerError(
                    f'directive {directive!r} is not supported by the '
                    f'hyperqueue backend; only {self.prefix!r} options are'
                )

            args.append(directive.removeprefix(prefix))

        return args


@dataclass(frozen=True)
class _HQAllocOptions:
    '''The `hq_alloc_*` options of a partition'''

    time_limit: int
    backlog: int
    max_worker_count: int | None
    idle_timeout: int | None
    worker_launch_cmd: str

    @classmethod
    def from_scheduler(cls, sched):
        time_limit = sched.get_option('hq_alloc_time_limit')
        if time_limit is None:
            raise ConfigError(
                f'{sched._config_prefix}/hq_alloc_time_limit must be set for '
                f'the hyperqueue backend'
            )

        return cls(
            time_limit=time_limit,
            backlog=sched.get_option('hq_alloc_backlog'),
            max_worker_count=sched.get_option('hq_alloc_max_worker_count'),
            idle_timeout=sched.get_option('hq_alloc_idle_timeout'),
            worker_launch_cmd=(sched.get_option('hq_alloc_worker_launch_cmd')
                               or cls._default_worker_launch_cmd()),
        )

    @staticmethod
    def _default_worker_launch_cmd():
        # Slurm >= 23.11 starts the workers as an external launcher step,
        # which holds no resources; older versions get an overlapping step
        # without CPU or memory binding
        version = slurm_version()
        if version is not None and version >= semver.VersionInfo(23, 11, 0):
            return 'srun --external-launcher --ntasks-per-node=1'

        return ('srun --overlap --ntasks-per-node=1 '
                '--cpu-bind=none --mem-bind=none')

    def alloc_add_args(self, request):
        '''The `hq alloc add` arguments for the allocations of `request`'''

        args = [
            request.manager,
            f'--time-limit={self.time_limit}s',
            f'--backlog={self.backlog}',
            f'--max-workers-per-alloc={request.max_workers_per_alloc}',
            f'--worker-launch-cmd={self.worker_launch_cmd}',
        ]
        if self.max_worker_count is not None:
            args.append(f'--max-worker-count={self.max_worker_count}')

        if self.idle_timeout is not None:
            args.append(f'--idle-timeout={self.idle_timeout}s')

        return [*args, '--', *request.manager_args()]

    def check(self, job):
        '''Fail `job` if it cannot fit in an allocation'''

        # A job only starts on a worker with enough time left, and a worker
        # starts a little after its allocation
        max_time_limit = self.time_limit - _WORKER_START_MARGIN_S
        if job.time_limit and job.time_limit > max_time_limit:
            raise JobError(
                f'time limit of the job ({int(job.time_limit)}s) must be at '
                f'least {_WORKER_START_MARGIN_S}s shorter than '
                f'hq_alloc_time_limit ({self.time_limit}s), to leave time '
                f'for the worker to start'
            )


class _HQServer:
    '''An `hq server` process with a single allocation queue

    The server directory is removed when the server stops, unless anything
    in HQ failed, so that its logs are kept.
    '''

    def __init__(self, prefix, alloc_args, host=None):
        prefix.mkdir(parents=True, exist_ok=True)
        self.server_dir = Path(tempfile.mkdtemp(prefix='server-', dir=prefix))

        # Set when any `hq` command fails, so that `stop()` keeps the logs
        self._failed = False

        # Why the server failed to start, or `None`
        self.start_error = None

        with (self.server_dir / 'server.log').open('w') as log:
            start_cmd = ['hq', '--server-dir', str(self.server_dir), 'server',
                         'start']
            if host is not None:
                # The address under which the workers connect
                start_cmd.append(f'--host={host}')

            # A new session, so that Ctrl-C does not kill the server before
            # `stop()` can run at exit
            self._proc = osext.run_command_async(
                start_cmd, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True
            )

        atexit.register(self.stop)
        try:
            self._run('server', 'wait', '--timeout',
                      f'{_SERVER_WAIT_TIMEOUT_S}s')
            self._run('alloc', 'add', *alloc_args)
        except SpawnedProcessError as err:
            self.start_error = JobSchedulerError(
                f'failed to start the HyperQueue server in '
                f'{self.server_dir}:\n{err}'
            )

    @property
    def alive(self):
        return self._proc.poll() is None

    def submit(self, args, script):
        '''Submit `script` as an HQ job; return its id'''

        return str(self._run('submit', *args, script,
                             json_output=True)['id'])

    def job_info(self, jobids):
        '''The `hq job info` of `jobids`, by job id'''

        infos = self._run('job', 'info', ','.join(jobids), json_output=True)
        return {str(info['info']['id']): info for info in infos}

    def cancel(self, jobid):
        self._run('job', 'cancel', jobid)

    def stop(self):
        '''Stop the server; remove its directory unless anything failed'''

        if self.alive:
            try:
                # Stopping the workers first lets their allocations end
                # normally; `server stop` alone kills the workers and
                # cancels their allocations, which then show as failed in
                # Slurm
                self._run('worker', 'stop', 'all',
                          timeout=_SERVER_STOP_TIMEOUT_S)
                self._run('server', 'stop', timeout=_SERVER_STOP_TIMEOUT_S)
                self._proc.wait(timeout=_SERVER_STOP_TIMEOUT_S)
            except (SpawnedProcessError, subprocess.TimeoutExpired):
                self._failed = True
                self._proc.kill()
                self._proc.wait()
        else:
            self._failed = True

        if self._failed:
            getlogger().warning(f'HyperQueue server failed; keeping its '
                                f'logs in {self.server_dir}')
        else:
            osext.rmtree(self.server_dir, ignore_errors=True)

    def _run(self, *args, json_output=False, timeout=None):
        '''Run `hq <args>` against this server'''

        cmd = ['hq', '--server-dir', str(self.server_dir)]
        if json_output:
            cmd += ['--output-mode', 'json']

        try:
            completed = osext.run_command([*cmd, *args], check=True,
                                          timeout=timeout)
        except SpawnedProcessError:
            self._failed = True
            raise

        if json_output:
            return json.loads(completed.stdout)

        return completed.stdout


class _HyperQueueJob(Job):
    # HQ task states that end a job, upper-cased; CANCELLED and TIMEOUT are
    # set by `_update_state()`
    _COMPLETED_STATES = ('FINISHED', 'FAILED', 'CANCELLED', 'ABORTED',
                         'TIMEOUT')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Server this job was submitted to; set by the scheduler
        self._hq_server = None

    def _hq_submit_args(self, num_nodes):
        '''The `hq submit` arguments of this job'''

        workdir = Path(self.workdir).resolve()
        args = [
            f'--name={self.name}',
            f'--cwd={workdir}',
            f'--stdout={workdir / self.stdout}',
            f'--stderr={workdir / self.stderr}',
            # Whole workers, see `_HQSlurmAllocRequest`
            f'--nodes={num_nodes}',
            # HQ would otherwise rerun the job on another worker if its
            # worker is lost
            '--crash-limit=never-restart',
        ]
        if self.time_limit:
            time_limit = int(self.time_limit)
            args += [
                f'--time-limit={time_limit}s',
                # Only start in an allocation with enough time left
                f'--time-request={time_limit}s',
            ]

        return args

    def _update_state(self, task):
        '''Set the state and exit code from this job's HQ task'''

        state = task['state'].upper()
        if state == 'CANCELED':
            # Same spelling as the Slurm and Flux backends
            state = 'CANCELLED'
        elif state == 'FINISHED':
            self._exitcode = 0
        elif state == 'FAILED':
            error = task.get('error', '')
            if error == 'Time limit reached':
                # HQ has no timeout state; report it like Slurm
                state = 'TIMEOUT'

            # Only HQ's default error message has the exit code; a task may
            # replace it, so fall back to a non-zero code
            match = re.match(r'Program terminated with exit code (-?\d+)\.',
                             error)
            self._exitcode = int(match.group(1)) if match else -1

        self._state = state


@register_scheduler('hyperqueue', error=error)
class HyperQueueJobScheduler(JobScheduler):
    # Replaced by the tests with a fake server
    _server_type = _HQServer

    def __init__(self):
        self._servers = {}
        self._server_prefix = Path(
            osext.expandvars(self.get_option('hq_server_prefix'))
        )
        self._server_host = self.get_option('hq_server_host')

    @functools.cached_property
    def _alloc_options(self):
        return _HQAllocOptions.from_scheduler(self)

    def _server(self, request):
        '''The server for `request`, started on first use

        A server that failed to start is not retried.
        '''

        if request not in self._servers:
            self._servers[request] = self._server_type(
                self._server_prefix,
                self._alloc_options.alloc_add_args(request),
                host=self._server_host
            )

        server = self._servers[request]
        if server.start_error:
            raise server.start_error

        return server

    def make_job(self, *args, **kwargs):
        return _HyperQueueJob(*args, **kwargs)

    def emit_preamble(self, job):
        # The options go to the allocations, see `_HQSlurmAllocRequest`
        return []

    def allnodes(self):
        raise NotImplementedError(
            'the hyperqueue backend does not support node listing'
        )

    def filternodes(self, job, nodes):
        raise NotImplementedError(
            'the hyperqueue backend does not support node filtering'
        )

    def submit(self, job):
        self._alloc_options.check(job)
        request = _HQSlurmAllocRequest.from_job(job)
        server = self._server(request)
        script = Path(job.workdir).resolve() / job.script_filename
        job._jobid = server.submit(
            job._hq_submit_args(request.max_workers_per_alloc), str(script)
        )
        job._hq_server = server
        job._submit_time = time.time()

    def wait(self, job):
        # Poll instead of `hq job wait`, so that `poll()` can enforce
        # `max_pending_time`
        intervals = itertools.cycle([1, 2, 3])
        while not self.finished(job):
            self.poll(job)
            time.sleep(next(intervals))

    def cancel(self, job):
        # A dead server's jobs are already gone
        if self.finished(job) or not job._hq_server.alive:
            return

        job._hq_server.cancel(job.jobid)

    def finished(self, job):
        return job.state in job._COMPLETED_STATES

    def poll(self, *jobs):
        # A finished job's state is final, and its server may be gone
        jobs = [job for job in jobs
                if job is not None and not self.finished(job)]

        # One `hq job info` per server
        jobs_by_server = {}
        for job in jobs:
            jobs_by_server.setdefault(job._hq_server, []).append(job)

        for server, server_jobs in jobs_by_server.items():
            if not server.alive:
                for job in server_jobs:
                    job._state = 'FAILED'
                    job._exception = JobError(
                        f'HyperQueue server died; see its logs in '
                        f'{server.server_dir}', job.jobid
                    )

                continue

            infos = server.job_info([job.jobid for job in server_jobs])
            for job in server_jobs:
                # ReFrame submits a single task per job
                job._update_state(infos[job.jobid]['tasks'][0])

        # A job also waits while HQ requests an allocation for it
        for job in jobs:
            if (job.state == 'WAITING' and job.max_pending_time and
                    time.time() - job.submit_time >= job.max_pending_time):
                self.cancel(job)
                job._exception = JobError('maximum pending time exceeded',
                                          job.jobid)
