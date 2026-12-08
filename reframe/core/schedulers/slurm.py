# Copyright 2016-2024 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
#
# SPDX-License-Identifier: BSD-3-Clause

import functools
import glob
import itertools
import os
import re
import shlex
import time
from argparse import ArgumentParser
from contextlib import suppress
from dataclasses import dataclass

import reframe.core.logging as logging
import reframe.core.runtime as rt
import reframe.core.schedulers as sched
import reframe.utility.osext as osext
from reframe.core.backends import register_scheduler
from reframe.core.exceptions import (SpawnedProcessError,
                                     JobBlockedError,
                                     JobSchedulerError,
                                     SkipTestError)
from reframe.core.schedulers.request import JobRequest
from reframe.utility import nodelist_abbrev, seconds_to_hms


def slurm_state_completed(state):
    completion_states = {
        'BOOT_FAIL',
        'CANCELLED',
        'COMPLETED',
        'DEADLINE',
        'FAILED',
        'NODE_FAIL',
        'OUT_OF_MEMORY',
        'TIMEOUT',
    }
    if state:
        return all(s in completion_states for s in state.split(','))

    return False


def slurm_state_pending(state):
    pending_states = {
        'COMPLETING',
        'CONFIGURING',
        'PENDING',
        'PREEMPTED',
        'RESV_DEL_HOLD',
        'REQUEUE_FED',
        'REQUEUE_HOLD',
        'REQUEUED',
        'RESIZING',
        'REVOKED',
        'SIGNALING',
        'SPECIAL_EXIT',
        'STAGE_OUT',
        'STOPPED',
        'SUSPENDED',
    }
    if state:
        return any(s in pending_states for s in state.split(','))

    return False


_run_strict = functools.partial(osext.run_command, check=True)


@dataclass(frozen=True, kw_only=True)
class SlurmRequest(JobRequest):
    name: str
    stdout: str
    stderr: str
    num_tasks: int | None
    num_tasks_per_node: int | None
    num_tasks_per_core: int | None
    num_tasks_per_socket: int | None
    num_cpus_per_task: int | None
    time_limit: float | None
    exclusive_access: bool
    use_smt: bool | None
    pin_nodes: tuple[str, ...]
    sched_access_in_submit: bool
    use_nodes_option: bool

    @property
    def prefix(self) -> str:
        return '#SBATCH'

    def _is_directive(self, option: str) -> bool:
        return re.match(r'#\w+', option) is not None

    @classmethod
    def from_job(
        cls, job: sched.Job, *, sched_access_in_submit: bool,
        use_nodes_option: bool
    ) -> 'SlurmRequest':
        return cls(
            sched_access=tuple(job.sched_access),
            options=tuple(job.options),
            cli_options=tuple(job.cli_options),
            name=job.name,
            stdout=job.stdout,
            stderr=job.stderr,
            num_tasks=job.num_tasks,
            num_tasks_per_node=job.num_tasks_per_node,
            num_tasks_per_core=job.num_tasks_per_core,
            num_tasks_per_socket=job.num_tasks_per_socket,
            num_cpus_per_task=job.num_cpus_per_task,
            time_limit=job.time_limit,
            exclusive_access=job.exclusive_access,
            use_smt=job.use_smt,
            pin_nodes=tuple(job.pin_nodes),
            sched_access_in_submit=sched_access_in_submit,
            use_nodes_option=use_nodes_option,
        )

    @functools.cached_property
    def is_array(self) -> bool:
        parser = ArgumentParser()
        parser.add_argument('-a', '--array')
        parsed, _ = parser.parse_known_args(self.options + self.cli_options)
        return bool(parsed.array)

    @functools.cached_property
    def _resolved_options(self):
        """Return effective access, job and CLI options in emission order."""
        parser = ArgumentParser(add_help=False, allow_abbrev=False)
        parser.add_argument('-C', '--constraint')

        def normalize_constraint(option):
            # argparse accepts '--constraint=mc', but not '--constraint mc'
            # when the latter is passed as one entry.
            return re.sub(r'^--constraint[ \t]+(?=\S)', '--constraint=', option)

        def extract_constraint(options):
            parsed, other_options = parser.parse_known_args(
                map(normalize_constraint, options)
            )
            return parsed.constraint, tuple(other_options)

        original = self.sched_access, self.options, self.cli_options
        access_constraint, other_access = extract_constraint(self.sched_access)
        if not access_constraint:
            return original

        job_constraint, other_job = extract_constraint(self.options)
        cli_constraint, other_cli = extract_constraint(self.cli_options)
        if job_constraint:
            # TODO: Should we merge all three? Currently job wins over CLI.
            merged = f'({access_constraint.strip()})&({job_constraint.strip()})'
        elif cli_constraint:
            merged = f'({access_constraint.strip()})&({cli_constraint.strip()})'
        else:
            return original

        access_options = (f'--constraint={merged}', *other_access)
        return access_options, other_job, other_cli

    def node_filter_options(self):
        """Return node selection filters and argv for the partition probe."""
        args = [token for source in self._resolved_options
                for option in source for token in shlex.split(option)]
        parser = ArgumentParser()
        parser.add_argument('--reservation')
        parser.add_argument('-p', '--partition')
        parser.add_argument('-w', '--nodelist')
        parser.add_argument('-C', '--constraint')
        parser.add_argument('-x', '--exclude')
        filters, _ = parser.parse_known_args(args)
        return filters, args

    def _time_option(self):
        h, m, s = seconds_to_hms(self.time_limit)
        return f'--time={int(h)}:{int(m)}:{int(s)}'

    def _hint_option(self):
        return '--hint=multithread' if self.use_smt else '--hint=nomultithread'

    def _task_fields(self):
        return (
            ('--ntasks={}', self.num_tasks),
            ('--ntasks-per-node={}', self.num_tasks_per_node),
            ('--ntasks-per-core={}', self.num_tasks_per_core),
            ('--ntasks-per-socket={}', self.num_tasks_per_socket),
            ('--cpus-per-task={}', self.num_cpus_per_task),
        )

    def srun_args(self) -> list[str]:
        args = []
        if self.name:
            args.append(f'--job-name={self.name}')

        if self.time_limit:
            args.append(self._time_option())

        args.extend(fmt.format(value) for fmt, value in self._task_fields()
                    if value)
        if self.exclusive_access:
            args.append('--exclusive')

        if self.use_smt is not None:
            args.append(self._hint_option())

        # TODO: Should srunalloc honor partition access when srun requests
        # the allocation itself (e.g. with the local scheduler)?
        args.extend(opt for opt in self.options + self.cli_options
                    if not opt.startswith('#'))
        return args

    def directives(self) -> list[str]:
        suffix = '_%a' if self.is_array else ''
        fields = (
            ('--job-name="{}"', self.name),
            *self._task_fields(),
            ('--output={}' + suffix, self.stdout),
            ('--error={}' + suffix, self.stderr),
        )
        directives = [
            f'{self.prefix} {template.format(value)}'
            for template, value in fields
            if value is not None
        ]
        if self.time_limit is not None:
            directives.append(self._as_directive(self._time_option()))

        if self.exclusive_access:
            directives.append(f'{self.prefix} --exclusive')

        if self.use_nodes_option and self.num_tasks is not None:
            num_nodes = self.num_tasks // (self.num_tasks_per_node or 1)
            directives.append(f'{self.prefix} --nodes={num_nodes}')

        if self.pin_nodes:
            nodes = nodelist_abbrev(self.pin_nodes)
            directives.append(f'{self.prefix} --nodelist={nodes}')

        access_options, job_options, cli_options = self._resolved_options
        if not self.sched_access_in_submit:
            directives.extend(f'{self.prefix} {opt}' for opt in access_options)

        if self.use_smt is not None:
            directives.append(self._as_directive(self._hint_option()))

        for option in job_options + cli_options:
            directives.append(self._as_directive(option))

        return directives

    def submit_args(self) -> list[str]:
        if not self.sched_access_in_submit:
            return []

        access_options, _, _ = self._resolved_options
        return shlex.split(' '.join(access_options))


class _SlurmJob(sched.Job):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._is_array = False
        self._is_cancelling = False

        # The compacted nodelist as reported by Slurm. This must be updated in
        # every poll as Slurm may be slow in reporting the exact nodelist
        self._nodespec = None

    @property
    def nodelist(self):
        # Generate the nodelist only after the job is finished
        if slurm_state_completed(self.state):
            completed = osext.run_command(
                f'scontrol show hostname {self._nodespec}', log=False
            )
            self._nodelist = completed.stdout.splitlines()

        return self._nodelist

    @property
    def is_array(self):
        return self._is_array

    @property
    def is_cancelling(self):
        return self._is_cancelling


@register_scheduler('slurm')
class SlurmJobScheduler(sched.JobScheduler):
    # This matches the format for both normal and heterogeneous jobs,
    # as well as job arrays.
    # For heterogeneous jobs, the job_id has the following format:
    # <het_job_id>+<het_job_offset>
    # (https://slurm.schedmd.com/heterogeneous_jobs.html)
    # For job arrays the job_id has one of the following formats:
    #   * <job_id>_<array_task_id>
    #   * <job_id>_[<array_expression>], e.g., 123_[1-7:2%2]
    # (https://slurm.schedmd.com/job_array.html)
    _jobid_patt = r'\d+(?:\+\d+|_\d+|_\[[^\]]+\])?'

    def __init__(self):
        self._prefix = '#SBATCH'

        # Reasons to cancel a pending job: if the job is expected to remain
        # pending for a much longer time then usual (mostly if a sysadmin
        # intervention is required)
        self._cancel_reasons = self.get_option('slurm_job_cancel_reasons')
        if self.get_option('ignore_reqnodenotavail'):
            with suppress(ValueError):
                self._cancel_reasons.remove('ReqNodeNotAvail')

        self._update_state_count = 0
        self._submit_timeout = self.get_option('job_submit_timeout')
        self._use_nodes_opt = self.get_option('use_nodes_option')
        self._resubmit_on_errors = self.get_option('resubmit_on_errors')
        self._max_sacct_failures = self.get_option('max_sacct_failures')
        self._pending_job_reason_poll_freq = self.get_option(
            'slurm_pending_job_reason_poll_freq'
        )
        self._num_sacct_failures = 0
        self._sched_access_in_submit = self.get_option(
            'sched_access_in_submit'
        )
        self._multi_clusters = self.get_option('slurm_multi_cluster_mode')
        self._available_states = {
            'ALLOCATED',
            'COMPLETING',
            'IDLE',
            'PLANNED',
            'RESERVED'
        }
        self._envvar_whitelist = set(self.get_option('slurm_envvar_whitelist'))

        # Define the base sacct and squeue commands to account for Slurm's
        # multiple cluster mode if enabled
        self._sacct  = 'sacct'
        self._squeue = 'squeue'
        if self._multi_clusters:
            clusters = ','.join(self._multi_clusters)
            self._sacct  += f' -M {clusters}'
            self._squeue += f' -M {clusters}'

    def make_job(self, *args, **kwargs):
        if self._multi_clusters:
            # Inject the `-M` option in case of multiple clusters
            sched_access = kwargs.get('sched_access') or []
            sched_access += [f'-M {",".join(self._multi_clusters)}']
            kwargs['sched_access'] = sched_access

        return _SlurmJob(*args, **kwargs)

    def _make_request(self, job):
        return SlurmRequest.from_job(
            job,
            sched_access_in_submit=self._sched_access_in_submit,
            use_nodes_option=self._use_nodes_opt,
        )

    def emit_preamble(self, job):
        job._request = self._make_request(job)
        job._is_array = job._request.is_array
        if job.is_array:
            self.log('Slurm job is a job array')

        return job._request.directives()

    def sbatch(self, args):
        '''Run sbatch using a clean environment

        We unset all `SBATCH_*` environment variables before submitting;
        submission should be controlled entirely by ReFrame through the
        partition's `access` options, the test's `job.options` and the
        command-line `-J` option
        '''

        with rt.temp_environment():
            for var in [name for name in os.environ.keys()
                        if name.startswith('SBATCH_') and
                        name not in self._envvar_whitelist]:
                self.log(f'unsetting environment variable {var}',
                         logging.DEBUG)
                del os.environ[var]

            return _run_strict(['sbatch', *args], timeout=self._submit_timeout)

    def submit(self, job):
        sbatch_args = [*job._request.submit_args(), job.script_filename]
        intervals = itertools.cycle([1, 2, 3])
        while True:
            try:
                completed = self.sbatch(sbatch_args)
                break
            except SpawnedProcessError as e:
                error_match = re.search(
                    rf'({"|".join(self._resubmit_on_errors)})', e.stderr
                )
                if not self._resubmit_on_errors or not error_match:
                    raise

                t = next(intervals)
                self.log(
                    f'encountered a job submission error: '
                    f'{error_match.group(1)}: will resubmit after {t}s'
                )
                time.sleep(t)

        jobid_match = re.search(r'Submitted batch job (?P<jobid>\d+)',
                                completed.stdout)
        if not jobid_match:
            raise JobSchedulerError(
                'could not retrieve the job id of the submitted job'
            )

        job._jobid = jobid_match.group('jobid')
        job._submit_time = time.time()

    def allnodes(self):
        try:
            completed = _run_strict('scontrol -a show -o nodes')
        except SpawnedProcessError as e:
            raise JobSchedulerError(
                'could not retrieve node information') from e

        node_descriptions = completed.stdout.splitlines()
        return _create_nodes(node_descriptions)

    def _get_default_partition(self):
        completed = _run_strict('scontrol -a show -o partitions')
        partition_match = re.search(r'PartitionName=(?P<partition>\S+)\s+'
                                    r'.*Default=YES.*', completed.stdout)
        if partition_match:
            return partition_match.group('partition')

        return None

    def _get_actual_partition(self, options):
        try:
            completed = _run_strict(
                ' '.join(['srun'] + options + ['--test-only', 'true'])
            )
            partition_match = re.search(r'partition (?P<partition>\S+)\s+',
                                        completed.stderr)
            if partition_match:
                return partition_match.group('partition')

        except SpawnedProcessError:
            self.log('could not retrieve actual partition')

        return None

    def _merge_files(self, job):
        with osext.change_dir(job.workdir):
            out_glob = glob.glob(job.stdout + '_*')
            err_glob = glob.glob(job.stderr + '_*')
            self.log(f'merging job array output files: {", ".join(out_glob)}')
            osext.concat_files(job.stdout, *out_glob, overwrite=True)

            self.log(f'merging job array error files: {", ".join(err_glob)}')
            osext.concat_files(job.stderr, *err_glob, overwrite=True)

    def filternodes(self, job, nodes):
        # The final task count is not known until after node selection.
        filters, options = self._make_request(job).node_filter_options()
        self.log(f'Filtering by Slurm options: {" ".join(options)}')
        reservation = filters.reservation
        partitions = filters.partition
        nodelist = filters.nodelist
        constraints = filters.constraint
        exclude_nodes = filters.exclude
        if reservation:
            reservation = reservation.strip()
            nodes &= self._get_reservation_nodes(reservation)
        else:
            nodes = {node for node in nodes if not node.in_state('RESERVED')}

        self.log(f'Filtering nodes by reservation={reservation}: '
                 f'available nodes now: {len(nodes)}')

        if partitions:
            partitions = set(partitions.strip().split(','))
        else:
            # Use a default partition if one is configured. Otherwise,
            # fallback to the partition Slurm chooses for this set of options.
            default_partition = (
                self._get_default_partition() or
                self._get_actual_partition(options)
            )
            partitions = {default_partition} if default_partition else set()
            self.log(
                f'No partition specified; using {default_partition!r}'
            )

        nodes = {n for n in nodes if n.partitions >= partitions}
        self.log(f'Filtering nodes by partition(s) {partitions}: '
                 f'available nodes now: {len(nodes)}')
        if constraints:
            nodes = {n for n in nodes if n.satisfies(constraints)}
            self.log(f'Filtering nodes by constraint(s) {constraints}: '
                     f'available nodes now: {len(nodes)}')

        if nodelist:
            nodelist = nodelist.strip()
            nodes &= self._get_nodes_by_name(nodelist)
            self.log(f'Filtering nodes by nodelist: {nodelist}: '
                     f'available nodes now: {len(nodes)}')

        if exclude_nodes:
            exclude_nodes = exclude_nodes.strip()
            nodes -= self._get_nodes_by_name(exclude_nodes)
            self.log(f'Excluding node(s): {exclude_nodes}: '
                     f'available nodes now: {len(nodes)}')

        return nodes

    def _get_reservation_nodes(self, resv):
        completed = _run_strict(f'scontrol -a show -o reservations {resv}')
        self.log(f'reservation info:\n{completed.stdout}')

        node_match = re.search(r'Nodes=(\S+)', completed.stdout)
        if node_match:
            reservation_nodes = node_match[1]
        else:
            raise JobSchedulerError('could not extract the node names for '
                                    f'reservation {resv!r}')

        flags_match = re.search(r'Flags=(\S+)', completed.stdout)
        if flags_match:
            if 'MAINT' in flags_match.group(1).split(','):
                self._available_states.add('MAINTENANCE')

        completed = _run_strict(
            f'scontrol -a show -o nodes {reservation_nodes}'
        )
        node_descriptions = completed.stdout.splitlines()
        return _create_nodes(node_descriptions)

    def _get_nodes_by_name(self, nodespec):
        completed = osext.run_command('scontrol -a show -o nodes %s' %
                                      nodespec)
        node_descriptions = completed.stdout.splitlines()
        return _create_nodes(node_descriptions)

    def _update_timestamp(self, job, timestamp_attr,
                          jobarr_timestamps_secs, reduce_fn):
        '''Update a job local timestamp from a job array

        :arg job: The job to update the timestamp for.
        :arg timestamp_attr: The job timestamp attribute.
        :arg jobarr_timestamps_secs: The job array timestamp values in
            formatted as `%s`
        :arg reduce_fn: A callable taking the list of converted timestamp
            values in seconds and returning a single float value
        '''
        if getattr(job, timestamp_attr) is not None:
            return

        # Convert timestamps to floats
        ct = []
        for ts in jobarr_timestamps_secs:
            with suppress(ValueError):
                ct.append(float(ts))

        if ct:
            setattr(job, timestamp_attr, reduce_fn(ct))

    def poll(self, *jobs):
        '''Update the status of the jobs.'''

        if jobs:
            # Filter out non-jobs
            jobs = [job for job in jobs if job is not None]

        if not jobs:
            return

        with rt.temp_environment(env_vars={'SLURM_TIME_FORMAT': '%s'}):
            t_start = time.strftime(
                '%F', time.localtime(min(job.submit_time for job in jobs))
            )
            try:
                completed = _run_strict(
                    f'{self._sacct} --noheader -X -S {t_start} -P '
                    f'-j {",".join(job.jobid for job in jobs)} '
                    f'-o jobid,state,exitcode,start,end,nodelist'
                )
                # Reset the retry counter if the command succeeds
                self._num_sacct_failures = 0
            except SpawnedProcessError as e:
                self._num_sacct_failures += 1
                if self._num_sacct_failures <= self._max_sacct_failures:
                    self.log(
                        f'sacct failed ({self._num_sacct_failures}/'
                        f'{self._max_sacct_failures}): {e.stderr}',
                        level=logging.WARNING
                    )
                    return
                else:
                    raise e

        self._update_state_count += 1

        # We need the match objects, so we have to use finditer()
        state_match = list(re.finditer(
            fr'^(?P<jobid>{self._jobid_patt})\|(?P<state>\S+)([^\|]*)\|'
            fr'(?P<exitcode>\d+)\:(?P<signal>\d+)\|(?P<start>\S+)\|'
            fr'(?P<end>\S+)\|(?P<nodespec>.*)', completed.stdout, re.MULTILINE)
        )
        if not state_match:
            self.log(
                f'Job state not matched (stdout follows)\n{completed.stdout}'
            )
            return

        job_info = {}
        for s in state_match:
            # Take into account both job arrays and heterogeneous jobs
            jobid = re.split(r'_|\+', s.group('jobid'))[0]
            job_info.setdefault(jobid, []).append(s)

        # Update job information
        for job in jobs:
            try:
                jobarr_info = job_info[job.jobid]
            except KeyError:
                continue

            # Join the states with ',' in case of job arrays|heterogeneous jobs
            job._state = ','.join(m.group('state') for m in jobarr_info)

            if slurm_state_completed(job.state):
                # If the job has hit its DEADLINE, skip the test
                if job.state == 'DEADLINE':
                    job._exception = SkipTestError(
                        f'the associated job {job.jobid} has expired'
                    )

                # Since Slurm exitcodes are positive take the maximum one
                job._exitcode = max(
                    int(m.group('exitcode')) for m in jobarr_info
                )

            # Use ',' to join nodes to be consistent with Slurm syntax
            job._nodespec = ','.join(m.group('nodespec') for m in jobarr_info)
            self._update_timestamp(
                job, '_completion_time',
                [m.group('end') for m in jobarr_info], max
            )
            self._update_timestamp(
                job, '_start_time', [m.group('start') for m in jobarr_info], min
            )

        # Cancel jobs that blocked or pending for too long
        if not self._update_state_count % self._pending_job_reason_poll_freq:
            self._cancel_if_blocked(jobs)

        self._cancel_if_pending_too_long(jobs)

    def _cancel_if_pending_too_long(self, jobs):
        cancel_joblist = []
        for job in jobs:
            if not job.max_pending_time or not slurm_state_pending(job.state):
                continue

            t_pending = time.time() - job.submit_time
            if t_pending >= job.max_pending_time:
                self.log('maximum pending time for job exceeded; cancelling it')
                cancel_joblist.append(job)

        if cancel_joblist:
            self.cancel_many(cancel_joblist)

    def _cancel_if_blocked(self, jobs, reasons=None):
        pending_jobs = {
            job.jobid: job for job in jobs
            if not job.is_cancelling and slurm_state_pending(job.state)
        }
        if not pending_jobs or not self._cancel_reasons:
            # If no jobs are pending or no reasons to cancel a job, return
            return

        pending_reasons = {}
        if reasons:
            for jobid, reason in reasons.items():
                try:
                    pending_reasons[pending_jobs[jobid]] = reason
                except KeyError:
                    # Job listed in reasons is not pending
                    continue
        else:
            job_ids = ",".join(pending_jobs.keys())
            completed = osext.run_command(
                f'{self._squeue} -h -j {job_ids} -o "%i|%r"'
            )
            for line in completed.stdout.splitlines():
                jobid, reason = line.split('|', maxsplit=1)

                # Normalize job array (`_`) and heterogeneous job (`+`)
                # ids to their base job id
                jobid = re.split(r'_|\+', jobid)[0]

                # pending_reasons is a list to accommodate for job arrays
                pending_job = pending_jobs[jobid]
                pending_reasons.setdefault(pending_job, [])
                pending_reasons[pending_job].append(reason)

        cancel_joblist = {}
        for job, reasons in pending_reasons.items():
            for reason_descr in reasons:
                # The reason description may have two parts as follows:
                # "ReqNodeNotAvail, UnavailableNodes:nid00[408,411-415]"
                reason = reason_descr.split(',', maxsplit=1)[0].strip()
                if reason in self._cancel_reasons:
                    cancel_joblist[job] = reason_descr
                    break

        if not cancel_joblist:
            return

        # Cancel all jobs at once
        self.cancel_many(cancel_joblist.keys())

        # Set the job exception
        for job, reason_descr in cancel_joblist.items():
            job._exception = JobBlockedError(
                f'job cancelled because it was blocked '
                f'due to reason: {reason_descr}', job.jobid
            )

    def wait(self, job):
        # Quickly return in case we have finished already
        if self.finished(job):
            if job.is_array:
                self._merge_files(job)

            return

        intervals = itertools.cycle([1, 2, 3])
        while not self.finished(job):
            self.poll(job)
            time.sleep(next(intervals))

        if job.is_array:
            self._merge_files(job)

    def cancel(self, job):
        self.cancel_many([job])

    def cancel_many(self, jobs):
        if not jobs:
            self.log('no jobs to cancel')
            return

        _run_strict(f'scancel {" ".join(job.jobid for job in jobs)}',
                    timeout=self._submit_timeout)
        for job in jobs:
            job._is_cancelling = True

    def finished(self, job):
        return slurm_state_completed(job.state)

    def is_node_avail(self, node):
        return node.states <= self._available_states

    def is_node_down(self, node):
        return not self.is_node_avail(node)


@register_scheduler('squeue')
class SqueueJobScheduler(SlurmJobScheduler):
    '''A Slurm job that uses squeue to query its state.'''

    SQUEUE_DELAY = 2

    def poll(self, *jobs):
        if jobs:
            # Filter out non-jobs
            jobs = [job for job in jobs if job is not None]

        if not jobs:
            return

        m = max(job.submit_time for job in jobs)
        time_from_last_submit = time.time() - m
        rem_wait = self.SQUEUE_DELAY - time_from_last_submit
        if rem_wait > 0:
            time.sleep(rem_wait)

        # We don't run the command with check=True, because if the job has
        # finished already, squeue might return an error about an invalid
        # job id.
        with rt.temp_environment(env_vars={'SLURM_TIME_FORMAT': '%s'}):
            completed = osext.run_command(
                f'{self._squeue} -h -j {",".join(job.jobid for job in jobs)} '
                f'-o "%%i|%%S|%%T|%%N|%%r"'
            )

        # We need the match objects, so we have to use finditer()
        state_match = list(re.finditer(
            fr'^(?P<jobid>{self._jobid_patt})\|(?P<start>\S+)\|'
            fr'(?P<state>\S+)\|(?P<nodespec>\S*)\|(?P<reason>.+)',
            completed.stdout, re.MULTILINE)
        )
        jobinfo = {}
        for s in state_match:
            jobid = s.group('jobid').split('_')[0]
            jobinfo.setdefault(jobid, []).append(s)

        for job in jobs:
            if job is None:
                continue

            try:
                job_match = jobinfo[job.jobid]
            except KeyError:
                job._state = 'CANCELLED' if job.is_cancelling else 'COMPLETED'
                continue

            # Join the states with ',' in case of job arrays
            job._state = ','.join(s.group('state') for s in job_match)

            # Use ',' to join nodes to be consistent with Slurm syntax
            job._nodespec = ','.join(m.group('nodespec') for m in job_match)

            # Update job start times
            self._update_timestamp(job, '_start_time',
                                   [m.group('start') for m in job_match], min)

        pending_reasons = {}
        for jobid, states in jobinfo.items():
            pending_reasons[jobid] = [s.group('reason') for s in states]

        self._cancel_if_blocked(jobs, pending_reasons)
        self._cancel_if_pending_too_long(jobs)


def _create_nodes(descriptions):
    nodes = set()
    for descr in descriptions:
        with suppress(JobSchedulerError):
            nodes.add(_SlurmNode(descr))

    return nodes


class _SlurmNode(sched.Node):
    '''Class representing a Slurm node.'''

    def __init__(self, node_descr):
        self._name = self._extract_attribute('NodeName', node_descr)
        if not self._name:
            raise JobSchedulerError(
                'could not extract NodeName from node description'
            )

        self._partitions = self._extract_attribute(
            'Partitions', node_descr, sep=',') or set()
        self._active_features = self._extract_attribute(
            'ActiveFeatures', node_descr, sep=',') or set()
        self._states = self._extract_attribute(
            'State', node_descr, sep='+') or set()
        self._descr = node_descr

    def __eq__(self, other):
        if not isinstance(other, type(self)):
            return NotImplemented

        return self._name == other._name

    def __hash__(self):
        return hash(self.name)

    def __repr__(self):
        return f'_SlurmNode({self.name!r})'

    def in_state(self, state):
        return all([self._states >= set(state.upper().split('+')),
                    self._partitions, self._active_features, self._states])

    def in_statex(self, state):
        return self._states == set(state.upper().split('+'))

    def satisfies(self, slurm_constraint):
        # Convert the Slurm constraint to a Python expression and evaluate it,
        # but restrict our syntax to accept only AND or OR constraints and
        # their combinations; since Slurm features are not valid Python
        # identifiers, we replace them with booleans before evaluating.

        if not re.match(r'^[\-\w.\(\)\|\&]+$', slurm_constraint):
            return False

        expr = re.sub(
            r'[\-\w.]+',
            lambda m: str(m.group(0) in self.active_features),
            slurm_constraint
        ).replace('|', ' or ').replace('&', ' and ')

        try:
            return eval(expr)
        except BaseException:
            return False

    @property
    def active_features(self):
        return self._active_features

    @property
    def name(self):
        return self._name

    @property
    def partitions(self):
        return self._partitions

    @property
    def states(self):
        return self._states

    @property
    def descr(self):
        return self._descr

    def _extract_attribute(self, attr_name, node_descr, sep=None):
        attr_match = re.search(r'%s=(\S+)' % attr_name, node_descr)
        if attr_match:
            attr = attr_match.group(1)
            return set(attr_match.group(1).split(sep)) if sep else attr

        return None

    def __str__(self):
        return self._name
