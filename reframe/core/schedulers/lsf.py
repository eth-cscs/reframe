# Copyright 2016-2024 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
#
# SPDX-License-Identifier: BSD-3-Clause

#
# LSF backend
#
# - Initial version submitted by Ryan Goodner, UNM (based on PBS backend)
# - Extended and fixed by Jonathan Frawley and Mark Turner
#

import functools
import re
import time

import reframe.utility.osext as osext
from reframe.core.backends import register_scheduler
from reframe.core.exceptions import JobSchedulerError
from reframe.core.schedulers.pbs import PbsJobScheduler
from reframe.core.schedulers.request import JobRequest

_run_strict = functools.partial(osext.run_command, check=True)


class LsfRequest(JobRequest):
    prefix = '#BSUB'

    def directives(self):
        options = [f'-J {self.name}', f'-o {self.stdout}', f'-e {self.stderr}']
        if self.num_tasks is not None:
            if self.num_tasks_per_node is not None:
                options.append(f'-nnodes {self.num_tasks // self.num_tasks_per_node}')
            else:
                options.append(f'-n {self.num_tasks}')

        if self.num_cpus_per_task is not None:
            options.append(f'-R "affinity[core({self.num_cpus_per_task})]"')

        if self.time_limit is not None:
            options.append(f'-W {int(self.time_limit // 60)}')

        # LSF prefixes access entries even when they start with '#'.
        lines = [f'{self.prefix} {opt}' for opt in (*options, *self.script_access)]
        lines.extend(self._as_directive(opt) for opt in self.options + self.cli_options)
        if self.exclusive_access:
            lines.append(self._as_directive('-x'))

        return lines


@register_scheduler('lsf')
class LsfJobScheduler(PbsJobScheduler):
    request_cls = LsfRequest

    def submit(self, job):
        with open(job.script_filename, 'r') as fp:
            cmd = ['bsub', *job._request.submit_args()]
            completed = _run_strict(cmd, stdin=fp)

        jobid_match = re.search(r'^Job <(?P<jobid>\S+)> is submitted',
                                completed.stdout)
        if not jobid_match:
            raise JobSchedulerError('could not retrieve the job id '
                                    'of the submitted job')
        job._jobid = jobid_match.group('jobid')
        job._submit_time = time.time()

    def poll(self, *jobs):
        if jobs:
            # filter out non-jobs
            jobs = [job for job in jobs if job is not None]

        if not jobs:
            return

        completed = _run_strict(
            'bjobs -o "jobid: user:10 stat: queue:" -noheader '
            f'{" ".join(job.jobid for job in jobs)}'
        )
        job_status = {}
        job_status_lines = completed.stdout.split('\n')

        for line in job_status_lines:
            job_regex = (r'(?P<jobid>\d+)\s+'
                         r'(?P<user>\S+)\s+'
                         r'(?P<status>\S+)\s+'
                         r'(?P<queue>\S+)')
            job_match = re.search(job_regex, line)
            if job_match:
                job_status[job_match['jobid']] = job_match['status']

        for job in jobs:
            if job.jobid not in job_status:
                # job id not found
                self.log(f'Job {job.jobid} not known to scheduler, '
                         f'assuming job completed')
                job._state = 'COMPLETED'
                job._completed = True
            elif job_status[job.jobid] in ('DONE', 'EXIT'):
                # job done
                job._state = 'COMPLETED'
                job._completed = True
            elif job_status[job.jobid] == 'RUN':
                # job running
                job._state = 'RUNNING'
            elif job_status[job.jobid] == 'PEND':
                # job pending
                job._state = 'PENDING'
            elif job_status[job.jobid] in ['PSUSP', 'SSUSP', 'USUSP']:
                # job suspended
                job._state = 'SUSPENDED'
            else:
                # job status unknown
                self.log(f'Job {job_status[job.jobid]} not known, '
                         f'assuming job completed')
                job._state = 'COMPLETED'
                job._completed = True

    def finished(self, job):
        return job.state == 'COMPLETED'
