# Copyright 2016-2024 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
#
# SPDX-License-Identifier: BSD-3-Clause

import semver
import re

import reframe.utility.osext as osext
from reframe.core.backends import register_launcher
from reframe.core.launchers import JobLauncher
from reframe.core.logging import getlogger
from reframe.core.schedulers.slurm import SlurmRequest


@register_launcher('srun')
class SrunLauncher(JobLauncher):
    def __init__(self):
        self.options = []
        self.use_cpus_per_task = True
        try:
            out = osext.run_command('srun --version')
            match = re.search(r'slurm(-wlm)? (\d+)\.(\d+)\.(\d+)', out.stdout)
            if match:
                # We cannot pass to semver strings like 22.05.1 directly
                # because it is not a valid version string for semver. We
                # need to remove all the leading zeros.
                slurm_version = (
                    semver.VersionInfo(
                        match.group(2), match.group(3), match.group(4)
                    )
                )
                if slurm_version < semver.VersionInfo(22, 5, 0):
                    self.use_cpus_per_task = False
            else:
                getlogger().debug(
                    'could not get version of Slurm, --cpus-per-task will be '
                    'set according to the num_cpus_per_task attribute'
                )
        except Exception:
            getlogger().debug(
                'could not get version of Slurm, --cpus-per-task will be set '
                'according to the num_cpus_per_task attribute'
            )

    def command(self, job):
        ret = ['srun']
        if self.use_cpus_per_task and job.num_cpus_per_task:
            ret.append(f'--cpus-per-task={job.num_cpus_per_task}')

        if self.env_vars:
            env_vars = ','.join(f'{k}={v}' for k, v in self.env_vars.items())
            ret.append(f'--export={env_vars}')

        return ret


@register_launcher('ibrun')
class IbrunLauncher(JobLauncher):
    '''TACC's custom parallel job launcher.'''

    def command(self, job):
        return ['ibrun']


@register_launcher('upcrun')
class UpcrunLauncher(JobLauncher):
    '''Launcher for UPC applications.'''

    def command(self, job):
        cmd = ['upcrun']
        if job.num_tasks_per_node:
            num_nodes = job.num_tasks // job.num_tasks_per_node
            cmd += ['-N', str(num_nodes)]

        cmd += ['-n', str(job.num_tasks)]
        return cmd


@register_launcher('upcxx-run')
class UpcxxrunLauncher(JobLauncher):
    '''Launcher for UPC++ applications.'''

    def command(self, job):
        cmd = ['upcxx-run']
        if job.num_tasks_per_node:
            num_nodes = job.num_tasks // job.num_tasks_per_node
            cmd += ['-N', str(num_nodes)]

        cmd += ['-n', str(job.num_tasks)]
        return cmd


@register_launcher('alps')
class AlpsLauncher(JobLauncher):
    def command(self, job):
        cmd = ['aprun', '-n', str(job.num_tasks)]
        if job.num_tasks_per_node:
            cmd += ['-N', str(job.num_tasks_per_node)]

        if job.num_cpus_per_task:
            cmd += ['-d', str(job.num_cpus_per_task)]

        if job.use_smt:
            cmd += ['-j', '0']

        return cmd


@register_launcher('mpirun')
class MpirunLauncher(JobLauncher):
    def command(self, job):
        return ['mpirun', '-np', str(job.num_tasks)]


@register_launcher('mpirun-openmpi')
class MpirunOpenMPILauncher(JobLauncher):
    def command(self, job):
        cmd = ['mpirun', '-np', str(job.num_tasks)]
        for name, value in self.env_vars.items():
            cmd += ['-x', f'{name}={value}']
        return cmd


@register_launcher('mpirun-intelmpi')
class MpirunIntelMPILauncher(JobLauncher):
    def command(self, job):
        cmd = ['mpirun', '-np', str(job.num_tasks)]
        for name, value in self.env_vars.items():
            cmd += ['-genv', name, value]
        return cmd


@register_launcher('mpiexec')
class MpiexecLauncher(JobLauncher):
    def command(self, job):
        return ['mpiexec', '-n', str(job.num_tasks)]


@register_launcher('srunalloc')
class SrunAllocationLauncher(JobLauncher):
    def command(self, job):
        request = SlurmRequest.from_job(
            job, sched_access_in_submit=False, use_nodes_option=False
        )
        return ['srun', *request.srun_args()]


@register_launcher('lrun')
class LrunLauncher(JobLauncher):
    '''LLNL's custom parallel job launcher'''

    def command(self, job):
        num_tasks_per_node = job.num_tasks_per_node or 1
        num_nodes = job.num_tasks // num_tasks_per_node
        return ['lrun', '-N', str(num_nodes),
                '-T', str(num_tasks_per_node)]


@register_launcher('lrun-gpu')
class LrungpuLauncher(LrunLauncher):
    '''LLNL's custom parallel job launcher w/ CUDA aware Spectum MPI'''

    def command(self, job):
        return super().command(job) + ['-M "-gpu"']
