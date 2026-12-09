# Copyright 2016-2024 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
#
# SPDX-License-Identifier: BSD-3-Clause

import os
import pytest
import re
import signal
import socket
import time
from unittest.mock import Mock, create_autospec

import reframe.core.runtime as rt
import reframe.core.schedulers.hyperqueue as hq
import reframe.utility.osext as osext
import unittests.utility as test_util
from reframe.core.backends import (getlauncher, getscheduler)
from reframe.core.environments import Environment
from reframe.core.exceptions import (
    ConfigError, JobError, JobNotStartedError, JobSchedulerError, SkipTestError
)
from reframe.core.schedulers import Job
from reframe.core.schedulers.slurm import _SlurmNode
from reframe.utility import nodelist_expand


@pytest.fixture
def launcher():
    return getlauncher('local')


@pytest.fixture(params=['flux', 'hyperqueue', 'local', 'lsf', 'oar', 'pbs',
                        'sge', 'slurm', 'ssh', 'squeue', 'torque'])
def scheduler(request):
    try:
        return getscheduler(request.param)
    except ConfigError as e:
        pytest.skip(str(e))


@pytest.fixture
def slurm_only(scheduler):
    if scheduler.registered_name not in ('slurm', 'squeue'):
        pytest.skip('test is relevant only for Slurm backends')

    return scheduler


@pytest.fixture
def local_only(scheduler):
    if scheduler.registered_name != 'local':
        pytest.skip('test is relevant only for the local scheduler')


@pytest.fixture
def exec_ctx(make_exec_ctx, scheduler):
    if test_util.USER_CONFIG_FILE and scheduler.registered_name != 'local':
        make_exec_ctx(test_util.USER_CONFIG_FILE, test_util.USER_SYSTEM)
    else:
        make_exec_ctx(test_util.TEST_CONFIG_FILE, 'generic')

    if scheduler.registered_name == 'squeue':
        # slurm backend fulfills the functionality of the squeue backend, so
        # if squeue is not configured, use slurm instead
        partition = (test_util.partition_by_scheduler('squeue') or
                     test_util.partition_by_scheduler('slurm'))
    else:
        partition = test_util.partition_by_scheduler(scheduler.registered_name)

    if partition is None:
        pytest.skip(
            f"scheduler '{scheduler.registered_name}' not configured"
        )

    return partition


@pytest.fixture
def make_job(scheduler, launcher, tmp_path):
    def _make_job(sched_opts=None, config_opts=None, **jobargs):
        sched_type = scheduler

        class PatchedScheduler(sched_type):
            def get_option(self, name):
                try:
                    return config_opts[name]
                except KeyError:
                    return super().get_option(name)

        if config_opts:
            sched_type = PatchedScheduler

        if sched_opts:
            sched = sched_type(**sched_opts)
        elif sched_type.registered_name == 'ssh':
            sched = sched_type(hosts=['localhost'])
        else:
            sched = sched_type()

        return Job.create(
            sched, launcher(),
            name='testjob',
            workdir=tmp_path,
            script_filename=str(tmp_path / 'job.sh'),
            stdout=str(tmp_path / 'job.out'),
            stderr=str(tmp_path / 'job.err'),
            **jobargs
        )

    return _make_job


@pytest.fixture
def minimal_job(make_job):
    return make_job()


@pytest.fixture
def no_tasks_job(make_job):
    ret = make_job()
    ret.num_tasks = None
    return ret


@pytest.fixture
def fake_job(make_job):
    ret = make_job(sched_options=['--account=spam'])
    ret.time_limit = '5m'
    ret.num_tasks = 16
    ret.num_tasks_per_node = 2
    ret.num_tasks_per_core = 1
    ret.num_tasks_per_socket = 1
    ret.num_cpus_per_task = 18
    ret.use_smt = True
    ret.exclusive_access = True
    ret.options += ['--gres=gpu:4',
                    '#DW jobdw capacity=100GB',
                    '#DW stage_in source=/foo']
    return ret


def prepare_job(job, command='hostname',
                pre_run=None, post_run=None,
                prepare_cmds=None, strict_flex=True):
    environs = [Environment(name='foo', modules=['testmod_foo'])]
    pre_run = pre_run or ['echo prerun']
    post_run = post_run or ['echo postrun']
    prepare_cmds = prepare_cmds or ['echo prepare']
    with rt.module_use(test_util.TEST_MODULES):
        job.prepare(
            [
                *pre_run,
                job.launcher.run_command(job) + ' ' + command,
                post_run
            ],
            environs,
            prepare_cmds,
            strict_flex,
        )


def submit_job(job):
    with rt.module_use(test_util.TEST_MODULES):
        job.submit()


def assert_job_script_sanity(job):
    '''Assert the sanity of the produced script file.'''
    with open(job.script_filename) as fp:
        matches = re.findall(r'echo prepare|echo prerun|echo postrun|hostname',
                             fp.read())
        assert ['echo prepare', 'echo prerun', 'hostname',
                'echo postrun'] == matches


def _expected_lsf_directives(job):
    return set([
        '#BSUB -J testjob',
        f'#BSUB -o {job.stdout}',
        f'#BSUB -e {job.stderr}',
        f'#BSUB -nnodes {job.num_tasks // job.num_tasks_per_node}',
        f'#BSUB -W {int(job.time_limit // 60)}',
        f'#BSUB -R "affinity[core({job.num_cpus_per_task})]"',
        '#BSUB -x',
        '#BSUB --account=spam',
        '#BSUB --gres=gpu:4',
        '#DW jobdw capacity=100GB',
        '#DW stage_in source=/foo',
    ])


def _expected_lsf_directives_minimal(job):
    return set([
        '#BSUB -J testjob',
        f'#BSUB -o {job.stdout}',
        f'#BSUB -e {job.stderr}',
        f'#BSUB -n {job.num_tasks}'
    ])


def _expected_lsf_directives_no_tasks(job):
    return set([
        '#BSUB -J testjob',
        f'#BSUB -o {job.stdout}',
        f'#BSUB -e {job.stderr}'
    ])


def _expected_flux_directives(job):
    return set()


def _expected_flux_directives_minimal(job):
    return set()


def _expected_flux_directives_no_tasks(job):
    return set()


def _expected_sge_directives(job):
    return set([
        '#$ -N "testjob"',
        '#$ -l h_rt=0:5:0',
        f'#$ -o {job.stdout}',
        f'#$ -e {job.stderr}',
        f'#$ -wd {job.workdir}',
        '#$ --gres=gpu:4',
        '#$ --account=spam',
        '#DW jobdw capacity=100GB',
        '#DW stage_in source=/foo'
    ])


def _expected_sge_directives_minimal(job):
    return set([
        '#$ -N "testjob"',
        f'#$ -o {job.stdout}',
        f'#$ -e {job.stderr}',
        f'#$ -wd {job.workdir}'
    ])


_expected_sge_directives_no_tasks = _expected_sge_directives_minimal


def _expected_slurm_directives(job):
    return set([
        '#SBATCH --job-name="testjob"',
        '#SBATCH --time=0:5:0',
        '#SBATCH --output=%s' % job.stdout,
        '#SBATCH --error=%s' % job.stderr,
        '#SBATCH --ntasks=%s' % job.num_tasks,
        '#SBATCH --ntasks-per-node=%s' % job.num_tasks_per_node,
        '#SBATCH --ntasks-per-core=%s' % job.num_tasks_per_core,
        '#SBATCH --ntasks-per-socket=%s' % job.num_tasks_per_socket,
        '#SBATCH --cpus-per-task=%s' % job.num_cpus_per_task,
        '#SBATCH --hint=multithread',
        '#SBATCH --exclusive',
        # Custom options and directives
        '#SBATCH --account=spam',
        '#SBATCH --gres=gpu:4',
        '#DW jobdw capacity=100GB',
        '#DW stage_in source=/foo'
    ])


def _expected_slurm_directives_minimal(job):
    return set([
        '#SBATCH --job-name="testjob"',
        '#SBATCH --output=%s' % job.stdout,
        '#SBATCH --error=%s' % job.stderr,
        '#SBATCH --ntasks=%s' % job.num_tasks
    ])


def _expected_slurm_directives_no_tasks(job):
    return set([
        '#SBATCH --job-name="testjob"',
        '#SBATCH --output=%s' % job.stdout,
        '#SBATCH --error=%s' % job.stderr,
    ])


_expected_squeue_directives = _expected_slurm_directives
_expected_squeue_directives_minimal = _expected_slurm_directives_minimal
_expected_squeue_directives_no_tasks = _expected_slurm_directives_no_tasks


def _expected_pbs_directives(job):
    num_nodes = job.num_tasks // job.num_tasks_per_node
    num_cpus_per_node = job.num_cpus_per_task * job.num_tasks_per_node
    return set([
        '#PBS -N testjob',
        '#PBS -l walltime=0:5:0',
        f'#PBS -o {job.stdout}',
        f'#PBS -e {job.stderr}',
        f'#PBS -l select={num_nodes}:mpiprocs={job.num_tasks_per_node}:ncpus={num_cpus_per_node}:mem=100GB:cpu_type=haswell',    # noqa: E501
        '#PBS --account=spam',
        '#PBS --gres=gpu:4',
        '#DW jobdw capacity=100GB',
        '#DW stage_in source=/foo'
    ])


def _expected_pbs_directives_minimal(job):
    return set([
        '#PBS -N testjob',
        f'#PBS -o {job.stdout}',
        f'#PBS -e {job.stderr}',
        '#PBS -l select=1:mpiprocs=1:ncpus=1'
    ])


def _expected_pbs_directives_no_tasks(job):
    return set([
        '#PBS -N testjob',
        f'#PBS -o {job.stdout}',
        f'#PBS -e {job.stderr}'
    ])


def _expected_torque_directives(job):
    num_nodes = job.num_tasks // job.num_tasks_per_node
    num_cpus_per_node = job.num_cpus_per_task * job.num_tasks_per_node
    return set([
        '#PBS -N testjob',
        '#PBS -l walltime=0:5:0',
        f'#PBS -o {job.stdout}',
        f'#PBS -e {job.stderr}',
        f'#PBS -l nodes={num_nodes}:ppn={num_cpus_per_node}:haswell',
        '#PBS -l mem=100GB',
        '#PBS --account=spam',
        '#PBS --gres=gpu:4',
        '#DW jobdw capacity=100GB',
        '#DW stage_in source=/foo'
    ])


def _expected_torque_directives_minimal(job):
    return set([
        '#PBS -N testjob',
        f'#PBS -o {job.stdout}',
        f'#PBS -e {job.stderr}',
        '#PBS -l nodes=1:ppn=1'
    ])


_expected_torque_directives_no_tasks = _expected_pbs_directives_no_tasks


def _expected_oar_directives(job):
    num_nodes = job.num_tasks // job.num_tasks_per_node
    num_tasks_per_node = job.num_tasks_per_node
    return set([
        '#OAR -n "testjob"',
        f'#OAR -O {job.stdout}',
        f'#OAR -E {job.stderr}',
        f'#OAR -l /host={num_nodes}/core={num_tasks_per_node},walltime=0:5:0',
        '#OAR --account=spam',
        '#OAR --gres=gpu:4',
        '#DW jobdw capacity=100GB',
        '#DW stage_in source=/foo'
    ])


def _expected_oar_directives_minimal(job):
    return set([
        '#OAR -n "testjob"',
        f'#OAR -O {job.stdout}',
        f'#OAR -E {job.stderr}',
        '#OAR -l /host=1/core=1'
    ])


_expected_oar_directives_no_tasks = _expected_oar_directives_minimal


def _expected_local_directives(job):
    return set()


def _expected_local_directives_minimal(job):
    return set()


def _expected_local_directives_no_tasks(job):
    return set()


def _expected_ssh_directives(job):
    return set()


def _expected_ssh_directives_minimal(job):
    return set()


def _expected_ssh_directives_no_tasks(job):
    return set()


def _expected_hyperqueue_directives(job):
    # The options go to the HyperQueue allocations
    return set()


_expected_hyperqueue_directives_minimal = _expected_hyperqueue_directives
_expected_hyperqueue_directives_no_tasks = _expected_hyperqueue_directives


def test_prepare(fake_job):
    sched_name = fake_job.scheduler.registered_name
    if sched_name == 'pbs':
        fake_job.options += ['mem=100GB', 'cpu_type=haswell']
    elif sched_name == 'torque':
        fake_job.options += ['-l mem=100GB', 'haswell']

    prepare_job(fake_job)
    with open(fake_job.script_filename) as fp:
        found_directives = set(re.findall(r'^\#\S+ .*', fp.read(),
                                          re.MULTILINE))

    expected_directives = globals()[f'_expected_{sched_name}_directives']
    assert_job_script_sanity(fake_job)
    assert expected_directives(fake_job) == found_directives


def test_prepare_minimal(minimal_job):
    prepare_job(minimal_job)
    with open(minimal_job.script_filename) as fp:
        found_directives = set(re.findall(r'^\#\S+ .*', fp.read(),
                                          re.MULTILINE))

    sched_name = minimal_job.scheduler.registered_name
    expected_directives = globals()[
        f'_expected_{sched_name}_directives_minimal'
    ]
    assert_job_script_sanity(minimal_job)
    assert expected_directives(minimal_job) == found_directives


def test_prepare_no_tasks(no_tasks_job):
    prepare_job(no_tasks_job)
    with open(no_tasks_job.script_filename) as fp:
        found_directives = set(re.findall(r'^\#\S+ .*', fp.read(),
                                          re.MULTILINE))

    sched_name = no_tasks_job.scheduler.registered_name
    expected_directives = globals()[
        f'_expected_{sched_name}_directives_no_tasks'
    ]
    assert_job_script_sanity(no_tasks_job)
    assert expected_directives(no_tasks_job) == found_directives


def test_prepare_no_exclusive(make_job, slurm_only):
    job = make_job()
    job.exclusive_access = False
    prepare_job(job)
    with open(job.script_filename) as fp:
        assert re.search(r'--exclusive', fp.read()) is None


def test_prepare_no_smt(fake_job, slurm_only):
    fake_job.use_smt = None
    prepare_job(fake_job)
    with open(fake_job.script_filename) as fp:
        assert re.search(r'--hint', fp.read()) is None


def test_prepare_with_smt(fake_job, slurm_only):
    fake_job.use_smt = True
    prepare_job(fake_job)
    with open(fake_job.script_filename) as fp:
        assert re.search(r'--hint=multithread', fp.read()) is not None


def test_prepare_without_smt(fake_job, slurm_only):
    fake_job.use_smt = False
    prepare_job(fake_job)
    with open(fake_job.script_filename) as fp:
        assert re.search(r'--hint=nomultithread', fp.read()) is not None


def test_prepare_with_constraints(fake_job, slurm_only):
    fake_job.options = ['--constraint=foo']
    prepare_job(fake_job)
    with open(fake_job.script_filename) as fp:
        assert re.search(r'#SBATCH --constraint=foo', fp.read()) is not None


def test_prepare_nodes_option(make_exec_ctx, make_job, slurm_only):
    make_exec_ctx(test_util.TEST_CONFIG_FILE, 'testsys')
    job = make_job(sched_opts={'part_name': 'gpu'})
    job.num_tasks = 16
    job.num_tasks_per_node = 2
    prepare_job(job)
    with open(job.script_filename) as fp:
        assert re.search(r'--nodes=8', fp.read()) is not None


def test_prepare_nodes_option_minimal(make_exec_ctx, make_job, slurm_only):
    make_exec_ctx(test_util.TEST_CONFIG_FILE, 'testsys')
    job = make_job(sched_opts={'part_name': 'gpu'})
    job.num_tasks = 16
    prepare_job(job)
    with open(job.script_filename) as fp:
        assert re.search(r'--nodes=16', fp.read()) is not None


def test_prepare_multi_cluster(make_job, slurm_only):
    job = make_job(config_opts={
        'slurm_multi_cluster_mode': ['cluster1', 'cluster2']
    })
    prepare_job(job)
    with open(job.script_filename) as fp:
        assert re.search(r'-M cluster1,cluster2', fp.read()) is not None


def test_submit(make_job, exec_ctx):
    minimal_job = make_job(sched_access=exec_ctx.access)
    prepare_job(minimal_job)
    assert minimal_job.nodelist == []
    submit_job(minimal_job)
    assert minimal_job.jobid != []
    minimal_job.wait()

    # Additional scheduler-specific checks
    sched_name = minimal_job.scheduler.registered_name

    if sched_name == 'local':
        assert [socket.gethostname()] == minimal_job.nodelist
        assert minimal_job.exitcode == 0
        assert minimal_job.state == 'SUCCESS'
    elif sched_name in ('slurm', 'pbs', 'torque'):
        num_tasks_per_node = minimal_job.num_tasks_per_node or 1
        num_nodes = minimal_job.num_tasks // num_tasks_per_node
        assert num_nodes == len(minimal_job.nodelist)

        # Handle the case where the exitcode was not reported by the scheduler
        assert minimal_job.exitcode is None or 0 == minimal_job.exitcode

    with open(minimal_job.stderr) as stderr:
        assert not stderr.read().strip()


def test_submit_timelimit(minimal_job, local_only):
    minimal_job.time_limit = '2s'
    prepare_job(minimal_job, 'sleep 10')
    t_job = time.time()
    submit_job(minimal_job)
    assert minimal_job.jobid is not None
    with pytest.raises(JobError):
        minimal_job.wait()

    t_job = time.time() - t_job
    assert t_job >= 2
    assert t_job < 3
    assert minimal_job.state == 'TIMEOUT'


def test_submit_unqualified_hostnames(make_exec_ctx, make_job, local_only):
    make_exec_ctx(
        system='testsys',
        options={
            'systems/partitions/sched_options/unqualified_hostnames': True
        }
    )
    hostname = socket.gethostname().split('.')[0]
    minimal_job = make_job(sched_opts={'part_name': 'login'})
    minimal_job.prepare('true')
    minimal_job.submit()
    minimal_job.wait()
    assert minimal_job.nodelist == [hostname]


@pytest.mark.parametrize('job_options, cli_options, expected_array', [
    (['--array=0-1'], [], True),
    ([], ['-a 0-1'], True),
    ([], [], False),
])
def test_prepare_job_array(make_job, slurm_only, job_options, cli_options,
                           expected_array):
    job = make_job(sched_options=cli_options)
    job.options = job_options
    prepare_job(job)

    assert job.is_array is expected_array
    suffix = '_%a' if expected_array else ''
    with open(job.script_filename) as fp:
        lines = fp.read().splitlines()

    assert f'#SBATCH --output={job.stdout}{suffix}' in lines
    assert f'#SBATCH --error={job.stderr}{suffix}' in lines


def test_submit_job_array(make_job, slurm_only, exec_ctx):
    job = make_job(sched_access=exec_ctx.access)
    job.options = ['--array=0-1']
    prepare_job(job, command='echo "Task id: ${SLURM_ARRAY_TASK_ID}"')
    submit_job(job)
    job.wait()
    if job.scheduler.registered_name == 'slurm':
        assert job.exitcode == 0
    with open(job.stdout) as fp:
        output = fp.read()
        assert all([re.search('Task id: 0', output),
                    re.search('Task id: 1', output)])


def test_cancel(make_job, exec_ctx):
    minimal_job = make_job(sched_access=exec_ctx.access)
    prepare_job(minimal_job, 'sleep 5')
    t_job = time.time()
    submit_job(minimal_job)
    minimal_job.cancel()

    minimal_job.wait()
    t_job = time.time() - t_job
    assert minimal_job.finished()
    assert t_job < 5

    # Additional scheduler-specific checks
    sched_name = minimal_job.scheduler.registered_name
    if sched_name in ('slurm', 'squeue', 'flux'):
        assert minimal_job.state == 'CANCELLED'
    elif sched_name == 'local':
        assert minimal_job.state == 'FAILURE'
        assert minimal_job.signal == signal.SIGTERM


def test_cancel_before_submit(minimal_job):
    prepare_job(minimal_job, 'sleep 3')
    with pytest.raises(JobNotStartedError):
        minimal_job.cancel()


def test_wait_before_submit(minimal_job):
    prepare_job(minimal_job, 'sleep 3')
    with pytest.raises(JobNotStartedError):
        minimal_job.wait()


def test_finished(make_job, exec_ctx):
    minimal_job = make_job(sched_access=exec_ctx.access)
    prepare_job(minimal_job, 'sleep 2')
    submit_job(minimal_job)
    assert not minimal_job.finished()
    minimal_job.wait()


def test_finished_before_submit(minimal_job):
    prepare_job(minimal_job, 'sleep 3')
    with pytest.raises(JobNotStartedError):
        minimal_job.finished()


def test_finished_raises_error(make_job, exec_ctx):
    minimal_job = make_job(sched_access=exec_ctx.access)
    prepare_job(minimal_job, 'echo hello')
    submit_job(minimal_job)
    minimal_job.wait()

    # Emulate an error during polling and verify that it is raised correctly
    # when finished() is called
    minimal_job._exception = JobError('fake error')
    with pytest.raises(JobError, match='fake error'):
        minimal_job.finished()


def test_no_empty_lines_in_preamble(minimal_job):
    for line in minimal_job.scheduler.emit_preamble(minimal_job):
        assert line != ''


@pytest.mark.parametrize('option', ['-C c2&c3', '--constraint=c2&c3',
                                    '--constraint c2&c3'])
def test_combined_access_constraint(make_job, slurm_only, option):
    job = make_job(sched_access=['--constraint=c1', '-A acct', '-p part'])
    job.options = [option]
    prepare_job(job)
    with open(job.script_filename) as fp:
        script_content = fp.read()

    assert re.search('-A acct', script_content)
    assert re.search('-p part', script_content)
    assert re.search(r'(?m)--constraint=\(c1\)&\(c2&c3\)$', script_content)
    assert re.search(r'(?m)--constraint=(c1|c2&c3)$', script_content) is None


def test_combined_access_multiple_constraints(make_job, slurm_only):
    job = make_job(sched_access=['--constraint=c1', '-A acct', '-p part'])
    job.options = ['--constraint=c2', '-C c3']
    prepare_job(job)
    with open(job.script_filename) as fp:
        script_content = fp.read()

    assert re.search('-A acct', script_content)
    assert re.search('-p part', script_content)
    assert re.search(r'(?m)--constraint=\(c1\)&\(c3\)$', script_content)
    assert re.search(r'(?m)--constraint=(c1|c2|c3)$', script_content) is None


def test_combined_access_verbatim_constraint(make_job, slurm_only):
    job = make_job(sched_access=['--constraint=c1', '-A acct', '-p part'])
    job.options = ['#SBATCH --constraint=c2', '#SBATCH -C c3']
    prepare_job(job)
    with open(job.script_filename) as fp:
        script_content = fp.read()

    assert re.search('-A acct', script_content)
    assert re.search('-p part', script_content)
    assert re.search(r'(?m)--constraint=c1$', script_content)
    assert re.search(r'(?m)^#SBATCH --constraint=c2$', script_content)
    assert re.search(r'(?m)^#SBATCH -C c3$', script_content)


def test_prepare_pinned_nodes(make_job, slurm_only):
    job = make_job()
    job.pin_nodes = ['nid001', 'nid002']
    prepare_job(job)
    assert '#SBATCH --nodelist=nid[001-002]' in job.script_contents.splitlines()


@pytest.mark.parametrize('backend, submit_output', [
    ('pbs', '123'), ('pbspro', '123'), ('torque', '123'),
    ('oar', 'OAR_JOB_ID=123'), ('lsf', 'Job <123> is submitted'),
    ('sge', 'Your job 123'),
])
def test_batch_submit_access_args(backend, submit_output, tmp_path, monkeypatch):
    scheduler = getscheduler(backend)()
    scheduler._sched_access_in_submit = True
    script = str(tmp_path / 'job script.sh')
    job = Job.create(scheduler, getlauncher('local')(), name='test',
                     workdir=str(tmp_path), script_filename=script,
                     sched_access=['-A acct'])
    prepare_job(job)
    assert '-A acct' not in job.script_contents

    run = Mock()
    run.return_value.stdout = submit_output
    module = 'pbs' if backend in ('pbspro', 'torque') else backend
    monkeypatch.setattr(f'reframe.core.schedulers.{module}._run_strict', run)
    job.submit()

    access = ['-A', 'acct']
    if backend == 'oar':
        expected = ['oarsub', *access, '-S', script]
    elif backend == 'lsf':
        expected = ['bsub', *access]
    else:
        if backend == 'sge':
            access = []  # SGE ignores partition access.

        expected = ['qsub', *access, '-o', job.stdout, '-e', job.stderr, script]

    assert run.call_args.args == (expected,)


def test_sched_access_in_submit(make_job, monkeypatch):
    job = make_job(sched_access=['--constraint=c1', '-A acct'])
    job.options = ['--constraint=c2', '--xyz']
    job.scheduler._sched_access_in_submit = True

    if job.scheduler.registered_name in ('flux', 'hyperqueue', 'local',
                                         'ssh'):
        pytest.skip('not relevant for this scheduler backend')

    prepare_job(job)
    with open(job.script_filename) as fp:
        script_content = fp.read()

    print(script_content)
    assert '--xyz' in script_content
    assert '-A acct' not in script_content
    if job.scheduler.registered_name in ('slurm', 'squeue'):
        # Constraints are combined in `sched_access` for Slurm backends
        assert '--constraint' not in script_content
        sbatch = Mock()
        sbatch.return_value.stdout = 'Submitted batch job 123'
        monkeypatch.setattr(job.scheduler, 'sbatch', sbatch)
        job.submit()
        sbatch.assert_called_once_with([
            '--constraint=(c1)&(c2)', '-A', 'acct', job.script_filename
        ])
    else:
        assert '--constraint=c1' not in script_content


def test_guess_num_tasks(minimal_job, scheduler):
    minimal_job.num_tasks = 0
    if scheduler.registered_name == 'local':
        # We want to trigger bug #1087 (Github), that's why we set allocation
        # policy to idle.
        minimal_job.num_tasks = 0
        minimal_job._sched_flex_alloc_nodes = 'idle'
        prepare_job(minimal_job)
        submit_job(minimal_job)
        minimal_job.wait()
        assert minimal_job.num_tasks == 1
    elif scheduler.registered_name in ('slurm', 'squeue'):
        minimal_job.num_tasks = 0
        minimal_job._sched_flex_alloc_nodes = 'all'

        # Monkey patch `allnodes()` to simulate extraction of
        # slurm nodes through the use of `scontrol show`
        minimal_job.scheduler.allnodes = lambda: set()

        # monkey patch `_get_default_partition()` to simulate extraction
        # of the default partition through the use of `scontrol show`
        minimal_job.scheduler._get_default_partition = lambda: 'pdef'
        assert minimal_job.guess_num_tasks() == 0
    elif scheduler.registered_name == 'ssh':
        minimal_job.num_tasks = 0
        minimal_job._sched_flex_alloc_nodes = 'all'
        assert minimal_job.guess_num_tasks() == 1
    else:
        with pytest.raises(NotImplementedError):
            minimal_job.guess_num_tasks()


@pytest.fixture
def drain_nodes(scheduler):
    if scheduler.registered_name in {'squeue', 'slurm', 'pbs', 'torque',
                                     'hyperqueue'}:
        osext.run_command(
            'sudo scontrol update nodename=nid[00-02] state=drain reason="unit tests"',  # noqa: E501
            check=True
        )
        yield
        osext.run_command(
            'sudo scontrol update nodename=nid[00-02] state=resume', check=True
        )
    else:
        yield


def test_submit_max_pending_time(make_job, exec_ctx, scheduler, drain_nodes):
    if scheduler.registered_name in {'local', 'lsf', 'oar', 'sge'}:
        pytest.skip(f"max_pending_time not supported by the "
                    f"'{scheduler.registered_name}' scheduler")

    minimal_job = make_job(sched_access=exec_ctx.access)
    minimal_job.max_pending_time = 0.1
    if scheduler.registered_name == 'flux':
        # For Flux scheduler we monkypatch the job's state to always be PENDING
        def state(self):
            return 'PENDING'

        type(minimal_job).state = property(state)

    prepare_job(minimal_job, 'sleep 30')
    submit_job(minimal_job)
    with pytest.raises(JobError,
                       match='maximum pending time exceeded'):
        minimal_job.wait()


def assert_process_died(pid):
    try:
        os.kill(pid, 0)
        if os.getpid() == 1:
            # We are running in a container; so pid is likely a zombie; reap it
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                pytest.fail(f'process {pid} is still alive')
        else:
            pytest.fail(f'process {pid} is still alive')

    except (ProcessLookupError, PermissionError):
        pass


def _read_pid(job, attempts=3):
    # Try reading the pid of spawned sleep, until a valid value is retrieved
    for _ in range(attempts):
        try:
            with open(job.stdout) as fp:
                return int(fp.read())
        except ValueError:
            time.sleep(1)

    pytest.fail(f'failed to retrieve the spawned sleep process pid after '
                f'{attempts} attempts')


def test_cancel_with_grace(minimal_job, scheduler, local_only):
    # This test emulates a spawned process that ignores the SIGTERM signal
    # and also spawns another process:
    #
    #   reframe --- local job script --- sleep 5
    #                  (TERM IGN)
    #
    # We expect the job not to be cancelled immediately, since it ignores the
    # gracious signal we are sending it. However, we expect it to be killed
    # immediately after the grace period of 2 seconds expires. There is a
    # little tweak though. Since we do not know if the shell will be killed
    # first or the `sleep 5` process, we add an additional `sleep 1` at the
    # end to stall the script and make sure that it also get the `TERM`
    # signal. Otherwise,if the `sleep 5` is killed first, the script will
    # continue and may be fast enough to not get the signal as well.
    #
    # We also check that the additional spawned process is also killed.
    minimal_job.time_limit = '1m'
    minimal_job.scheduler.CANCEL_GRACE_PERIOD = 2
    prepare_job(minimal_job,
                command='sleep 5 &',
                pre_run=['trap -- "" TERM'],
                post_run=['echo $!', 'wait', 'sleep 1'],
                prepare_cmds=[''])
    submit_job(minimal_job)

    # Stall a bit here to let the the spawned process start and install its
    # signal handler for SIGTERM
    time.sleep(.2)

    sleep_pid = _read_pid(minimal_job)
    t_grace = time.time()
    minimal_job.cancel()
    minimal_job.wait()
    t_grace = time.time() - t_grace

    assert t_grace >= 2 and t_grace < 5
    assert minimal_job.state == 'FAILURE'
    assert minimal_job.signal == signal.SIGKILL

    # Verify that the spawned sleep is killed, too, but back off a bit in
    # order to allow the init process to reap it.
    #
    # NOTE: If this unit test is run inside a container, make sure that the
    # PID 1 process is able to reap zombie processes; if not, make sure that
    # the container is launched with the proper options, e.g., `docker --init`.
    time.sleep(0.2)
    assert_process_died(sleep_pid)


def test_cancel_term_ignore(minimal_job, scheduler, local_only):
    # This test emulates a descendant process of the spawned job that
    # ignores the SIGTERM signal:
    #
    #   reframe --- local job script --- sleep_deeply.sh --- sleep
    #                                      (TERM IGN)
    #
    #  Since the "local job script" does not ignore SIGTERM, it will be
    #  terminated immediately after we cancel the job. However, the deeply
    #  spawned sleep will ignore it. We need to make sure that this is also
    #  killed.
    minimal_job.time_limit = '1m'
    prepare_job(minimal_job,
                command=os.path.join(test_util.TEST_RESOURCES_CHECKS,
                                     'src', 'sleep_deeply.sh'),
                pre_run=[''],
                post_run=[''],
                prepare_cmds=[''])
    submit_job(minimal_job)

    # Stall a bit here to let the the spawned process start and install its
    # signal handler for SIGTERM
    time.sleep(1)

    sleep_pid = _read_pid(minimal_job)
    t_grace = time.time()
    minimal_job.cancel()
    minimal_job.wait()
    t_grace = time.time() - t_grace

    assert minimal_job.state == 'FAILURE'
    assert minimal_job.signal == signal.SIGTERM
    assert_process_died(sleep_pid)


# Flexible node allocation tests


@pytest.fixture
def slurm_nodes(tmp_path):
    '''Dummy Slurm node descriptions'''

    nodemap = {
        'nid0001': (
            'NodeName=nid0001 Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f1,f2 ActiveFeatures=f1,f2 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0001 '
            'NodeHostName=nid0001 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=MAINTENANCE '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p1,p2,pdef '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
            'failed [reframe_user@01 Jan 2018]'
        ),
        'nid0002': (
            'NodeName=nid0002 Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f2,f3 ActiveFeatures=f2,f3 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0002 '
            'NodeHostName=nid0002 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=MAINTENANCE+DRAIN '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p2,p3,pdef '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
            'failed [reframe_user@01 Jan 2018]'
        ),
        'invalid_node1': 'Node invalid_node1 not found',
        'nid0003': (
            'NodeName=nid0003 Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f1,f3 ActiveFeatures=f1,f3 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0003'
            'NodeHostName=nid0003 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=IDLE '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p1,p3,pdef '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
            'failed [reframe_user@01 Jan 2018]'
        ),
        'nid0004': (
            'NodeName=nid0004 Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f1,f4 ActiveFeatures=f1,f4 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0004'
            'NodeHostName=nid0004 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=IDLE '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p1,p3,pdef '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
        ),
        'nid0005': (
            'NodeName=nid0005 Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f5 ActiveFeatures=f5 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0005'
            'NodeHostName=nid0005 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=ALLOCATED '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p1,p3 '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
            'failed [reframe_user@01 Jan 2018]'
        ),
        'nid0006': (
            'NodeName=nid0006 Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f6 ActiveFeatures=f6 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0006'
            'NodeHostName=nid0006 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=MAINTENANCE '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p4 '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
            'failed [reframe_user@01 Jan 2018]'
        ),
        'invalid_node2': 'Node invalid_node2 not found'
    }

    def _dump_nodes(nodelist):
        if nodelist is None:
            nodelist = list(nodemap.keys())
        else:
            nodelist = nodelist_expand(nodelist)

        nodes_file = tmp_path / 'nodes.txt'
        with open(nodes_file, 'w') as fp:
            for node in nodelist:
                fp.write(f'{nodemap[node]}\n')

        return nodes_file

    return _dump_nodes


@pytest.fixture
def slurm_reservation(tmp_path):
    resv_file = tmp_path / 'resv.txt'
    with open(resv_file, 'w') as fp:
        fp.write('ReservationName=dummy StartTime=2018-01-01T00:00:00 '
                 'EndTime=2019-01-01T00:00:00 Duration=365-00:00:00 '
                 'Nodes=nid[0001-0002,0006] NodeCnt=3 CoreCnt=72 '
                 'Features=(null) PartitionName=(null) '
                 'Flags=MAINT,IGNORE_JOBS,SPEC_NODES TRES=cpu=72 '
                 'Users=(null) Groups=(null) Accounts=admin Licenses=(null) '
                 'State=ACTIVE BurstBuffer=(null) MaxStartDelay=(null)\n')

    return resv_file


@pytest.fixture
def slurm_partitions(tmp_path):
    def _gen_partition(name, nodelist, default=False):
        nodes = nodelist_expand(nodelist)
        ans = 'YES' if default else 'NO'
        return (f'PartitionName={name} AllowGroups=ALL AllowAccounts=ALL '
                f'AllowQos=ALL AllocNodes=ALL Default={ans} QoS=partition '
                'DefaultTime=02:00:00 DisableRootJobs=NO ExclusiveUser=NO '
                'ExclusiveTopo=NO GraceTime=0 Hidden=NO MaxNodes=8 '
                'MaxTime=1-00:00:00 MinNodes=0 LLN=NO '
                'MaxCPUsPerNode=UNLIMITED MaxCPUsPerSocket=UNLIMITED '
                f'NodeSets=nid-nodeset Nodes={nodelist} PriorityJobFactor=1 '
                'PriorityTier=1 RootOnly=NO ReqResv=NO '
                'OverSubscribe=EXCLUSIVE OverTimeLimit=NONE PreemptMode=OFF '
                f'State=UP TotalCPUs={24*len(nodes)} TotalNodes={len(nodes)} '
                'SelectTypeParameters=NONE JobDefaults=(null) '
                'DefMemPerNode=UNLIMITED MaxMemPerNode=UNLIMITED '
                f'TRES=cpu={24*len(nodes)},mem={32220*len(nodes)}M,'
                f'node={len(nodes)},billing={len(nodes)} '
                'TRESBillingWeights=Node=1\n')

    part_file = tmp_path / 'partitions.txt'
    with open(part_file, 'w') as fp:
        fp.write(_gen_partition('p1', 'nid[0001,0003-0004,0005]'))
        fp.write(_gen_partition('p2', 'nid[0001-0002]'))
        fp.write(_gen_partition('p3', 'nid[0002-0005]'))
        fp.write(_gen_partition('p4', 'nid0006'))
        fp.write(_gen_partition('pdef', 'nid[0001-0004]', default=True))

    return part_file


@pytest.fixture
def slurm_commands(monkeypatch, slurm_nodes,
                   slurm_reservation, slurm_partitions):
    run_command = osext.run_command

    def _run_command_patched(cmd, *args, **kwargs):
        print(f'{cmd}')
        node_match = re.match(r'scontrol -a show -o nodes (\S+)', cmd)
        if cmd == 'scontrol -a show -o reservations dummy':
            cmd = f'cat {slurm_reservation}'
        elif cmd == 'scontrol -a show -o nodes':
            cmd = f'cat {slurm_nodes(None)}'
        elif node_match:
            cmd = f'cat {slurm_nodes(node_match.group(1))}'
        elif cmd == 'scontrol -a show -o partitions':
            cmd = f'cat {slurm_partitions}'

        print(f'-> {cmd}')
        return run_command(cmd, *args, **kwargs)

    import functools
    import reframe.core.schedulers.slurm as slurm
    monkeypatch.setattr(osext, 'run_command', _run_command_patched)
    monkeypatch.setattr(slurm, '_run_strict',
                        functools.partial(_run_command_patched, check=True))


@pytest.fixture
def make_flexible_job(tmp_path, slurm_commands):
    def _make_flexible_job(flex_type, **jobargs):
        ret = Job.create(
            getscheduler('slurm')(), getlauncher('local')(),
            name='testjob',
            workdir=tmp_path,
            script_filename=str(tmp_path / 'job.sh'),
            stdout=str(tmp_path / 'job.out'),
            stderr=str(tmp_path / 'job.err'),
            sched_flex_alloc_nodes=flex_type,
            **jobargs
        )
        ret.num_tasks = 0
        ret.num_tasks_per_node = 4
        return ret

    return _make_flexible_job


def test_flex_alloc_nodes_positive(make_flexible_job):
    job = make_flexible_job(12, sched_access=['--constraint=f1'])
    prepare_job(job)
    assert job.num_tasks == 48


def test_flex_alloc_nodes_zero(make_flexible_job):
    job = make_flexible_job(0, sched_access=['--constraint=f1'])
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_nodes_negative(make_flexible_job):
    job = make_flexible_job(-1, sched_access=['--constraint=f1'])
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_sched_access_idle(make_flexible_job):
    job = make_flexible_job('idle', sched_access=['--constraint=f1'])
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_sched_access_idle_sequence_view(make_flexible_job):
    # Here we simulate passing a readonly 'sched_access' as returned
    # by a 'SystemPartition' instance.

    from reframe.utility import SequenceView

    job = make_flexible_job('idle',
                            sched_access=SequenceView(['--constraint=f3']),
                            sched_options=['--partition=p3'])
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_sched_access_constraint_partition(make_flexible_job):
    job = make_flexible_job(
        'all', sched_access=['--constraint=f1', '--partition=p2']
    )
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_sched_access_partition(make_flexible_job):
    job = make_flexible_job('all', sched_access=['--partition=p1'])
    prepare_job(job)
    assert job.num_tasks == 16


def test_flex_alloc_default_partition_all(make_flexible_job):
    job = make_flexible_job('all')
    prepare_job(job)
    assert job.num_tasks == 16


def test_flex_alloc_constraint_idle(make_flexible_job):
    job = make_flexible_job('idle')
    job.options = ['--constraint=f1']
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_partition_idle(make_flexible_job):
    job = make_flexible_job('idle', sched_options=['--partition=p2'])
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_valid_constraint_opt(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C f1']
    prepare_job(job)
    assert job.num_tasks == 12


def test_flex_alloc_combines_access_and_job_constraints(make_flexible_job):
    job = make_flexible_job('idle', sched_access=['-C f3'])
    job.options = ['--constraint f1']
    prepare_job(job)

    # Both idle nodes have f1, but only nid0003 also has f3.
    assert job.num_tasks == job.num_tasks_per_node


def test_flex_alloc_valid_multiple_constraints(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C f1&f3']
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_valid_partition_cmd(make_flexible_job):
    job = make_flexible_job('all', sched_options=['--partition=p2'])
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_valid_partition_opt(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-p p2']
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_valid_multiple_partitions(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['--partition=p1,p2']
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_valid_constraint_partition(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C f1&f2', '--partition=p1,p2']
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_invalid_partition_cmd(make_flexible_job):
    job = make_flexible_job('all', sched_options=['--partition=invalid'])
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_invalid_partition_opt(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['--partition=invalid']
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_invalid_constraint(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['--constraint=invalid']
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_valid_reservation_cmd(make_flexible_job):
    job = make_flexible_job('all',
                            sched_access=['--constraint=f2'],
                            sched_options=['--reservation=dummy'])

    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_valid_reservation_option(make_flexible_job):
    job = make_flexible_job('all', sched_access=['--constraint=f2'])
    job.options = ['--reservation=dummy']
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_exclude_nodes_cmd(make_flexible_job):
    job = make_flexible_job('all',
                            sched_access=['--constraint=f1'],
                            sched_options=['--exclude=nid0001'])
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_exclude_nodes_opt(make_flexible_job):
    job = make_flexible_job('all', sched_access=['--constraint=f1'])
    job.options = ['-x nid0001']
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_no_num_tasks_per_node(make_flexible_job):
    job = make_flexible_job('all')
    job.num_tasks_per_node = None
    job.options = ['-C f1&f2', '--partition=p1,p2']
    prepare_job(job)
    assert job.num_tasks == 1


@pytest.fixture(params=['skip', 'error'])
def strict_flex(request):
    return request.param == 'error'


def test_flex_alloc_not_enough_idle_nodes(make_flexible_job, strict_flex):
    job = make_flexible_job('idle')
    job.num_tasks = -12
    with pytest.raises(JobError if strict_flex else SkipTestError):
        prepare_job(job, strict_flex=strict_flex)


def test_flex_alloc_maintenance_nodes(make_flexible_job):
    job = make_flexible_job('maintenance')
    job.options = ['--partition=p4']
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_not_enough_nodes_constraint_partition(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C f1&f2', '--partition=p1,p2']
    job.num_tasks = -8
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_enough_nodes_constraint_partition(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C f1&f2', '--partition=p1,p2']
    job.num_tasks = -4
    prepare_job(job)
    assert job.num_tasks == 4


def test_flex_alloc_enough_nodes_constraint_expr(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C "(f1|f2)&f3"']
    prepare_job(job)
    assert job.num_tasks == 8


def test_flex_alloc_nodes_unsupported_constraint(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C "[f1*2&f2*4]"']
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_nodes_invalid_constraint(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C "(f1|f2)&"']
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_not_enough_nodes_constraint_expr(make_flexible_job):
    job = make_flexible_job('all')
    job.options = ['-C "(f1|f2)&(f8|f9)"']
    with pytest.raises(JobError):
        prepare_job(job)


def test_flex_alloc_alloc_state_OR(make_flexible_job):
    job = make_flexible_job('allocated|idle')
    job.options = ['--partition=p3']
    prepare_job(job)
    assert job.num_tasks == 12

    job = make_flexible_job('maintenance*|idle')
    prepare_job(job)
    assert job.num_tasks == 16

    job = make_flexible_job('maintenance|avail')
    job.options = ['--partition=p1']
    prepare_job(job)
    assert job.num_tasks == 16

    job = make_flexible_job('all|idle')
    prepare_job(job)
    assert job.num_tasks == 16

    job = make_flexible_job('allocated|idle|maintenance')
    job.options = ['--partition=p1']
    prepare_job(job)
    assert job.num_tasks == 16


def test_flex_alloc_avail(make_flexible_job):
    job = make_flexible_job('avail')
    prepare_job(job)
    assert job.num_tasks == 8

    job = make_flexible_job('avail')
    job.options = ['--partition=p3']
    prepare_job(job)
    assert job.num_tasks == 12

    # `MAINTENANCE` state is treated as available for reservations with
    # Flags=MAINT
    job = make_flexible_job('avail')
    job.options = ['--reservation=dummy']
    prepare_job(job)
    assert job.num_tasks == 4

    job = make_flexible_job('avail')
    job.options = ['--reservation=dummy', '--partition=p4']
    prepare_job(job)
    assert job.num_tasks == 4


@pytest.fixture
def slurm_node_allocated():
    return _SlurmNode(
        'NodeName=nid0001 Arch=x86_64 CoresPerSocket=12 '
        'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
        'AvailableFeatures=f1,f2 ActiveFeatures=f1,f2 '
        'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0001 '
        'NodeHostName=nid0001 Version=10.00 OS=Linux '
        'RealMemory=32220 AllocMem=0 FreeMem=10000 '
        'Sockets=1 Boards=1 State=ALLOCATED '
        'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
        'MCS_label=N/A Partitions=p1,p2 '
        'BootTime=01 Jan 2018 '
        'SlurmdStartTime=01 Jan 2018 '
        'CfgTRES=cpu=24,mem=32220M '
        'AllocTRES= CapWatts=n/a CurrentWatts=100 '
        'LowestJoules=100000000 ConsumedJoules=0 '
        'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
        'ExtSensorsTemp=n/s Reason=Foo/ '
        'failed [reframe_user@01 Jan 2018]'
    )


@pytest.fixture
def slurm_node_idle():
    return _SlurmNode(
        'NodeName=nid0002 Arch=x86_64 CoresPerSocket=12 '
        'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
        'AvailableFeatures=f1,f2 ActiveFeatures=f1,f2 '
        'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0001 '
        'NodeHostName=nid0001 Version=10.00 OS=Linux '
        'RealMemory=32220 AllocMem=0 FreeMem=10000 '
        'Sockets=1 Boards=1 State=IDLE '
        'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
        'MCS_label=N/A Partitions=p1,p2 '
        'BootTime=01 Jan 2018 '
        'SlurmdStartTime=01 Jan 2018 '
        'CfgTRES=cpu=24,mem=32220M '
        'AllocTRES= CapWatts=n/a CurrentWatts=100 '
        'LowestJoules=100000000 ConsumedJoules=0 '
        'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
        'ExtSensorsTemp=n/s Reason=Foo/ '
        'failed [reframe_user@01 Jan 2018]'
    )


@pytest.fixture
def slurm_node_drained():
    return _SlurmNode(
        'NodeName=nid0003 Arch=x86_64 CoresPerSocket=12 '
        'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
        'AvailableFeatures=f1,f2 ActiveFeatures=f1,f2 '
        'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0001 '
        'NodeHostName=nid0001 Version=10.00 OS=Linux '
        'RealMemory=32220 AllocMem=0 FreeMem=10000 '
        'Sockets=1 Boards=1 State=IDLE+DRAIN '
        'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
        'MCS_label=N/A Partitions=p1,p2 '
        'BootTime=01 Jan 2018 '
        'SlurmdStartTime=01 Jan 2018 '
        'CfgTRES=cpu=24,mem=32220M '
        'AllocTRES= CapWatts=n/a CurrentWatts=100 '
        'LowestJoules=100000000 ConsumedJoules=0 '
        'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
        'ExtSensorsTemp=n/s Reason=Foo/ '
        'failed [reframe_user@01 Jan 2018]'
    )


@pytest.fixture
def slurm_node_nopart():
    return _SlurmNode(
        'NodeName=nid0004 Arch=x86_64 CoresPerSocket=12 '
        'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
        'AvailableFeatures=f1,f2 ActiveFeatures=f1,f2 '
        'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0001 '
        'NodeHostName=nid0001 Version=10.00 OS=Linux '
        'RealMemory=32220 AllocMem=0 FreeMem=10000 '
        'Sockets=1 Boards=1 State=IDLE+DRAIN '
        'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
        'MCS_label=N/A BootTime=01 Jan 2018 '
        'SlurmdStartTime=01 Jan 2018 '
        'CfgTRES=cpu=24,mem=32220M '
        'AllocTRES= CapWatts=n/a CurrentWatts=100 '
        'LowestJoules=100000000 ConsumedJoules=0 '
        'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
        'ExtSensorsTemp=n/s Reason=Foo/ '
        'failed [reframe_user@01 Jan 2018]'
    )


@pytest.fixture
def slurm_node_maintenance():
    return _SlurmNode(
        'NodeName=nid0006 Arch=x86_64 CoresPerSocket=12 '
        'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
        'AvailableFeatures=f6 ActiveFeatures=f6 '
        'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0006'
        'NodeHostName=nid0006 Version=10.00 OS=Linux '
        'RealMemory=32220 AllocMem=0 FreeMem=10000 '
        'Sockets=1 Boards=1 State=MAINTENANCE '
        'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
        'MCS_label=N/A Partitions=p4 '
        'BootTime=01 Jan 2018 '
        'SlurmdStartTime=01 Jan 2018 '
        'CfgTRES=cpu=24,mem=32220M '
        'AllocTRES= CapWatts=n/a CurrentWatts=100 '
        'LowestJoules=100000000 ConsumedJoules=0 '
        'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
        'ExtSensorsTemp=n/s Reason=Foo/ '
        'failed [reframe_user@01 Jan 2018]'
    )


def test_slurm_node_noname():
    with pytest.raises(JobSchedulerError):
        _SlurmNode(
            'Arch=x86_64 CoresPerSocket=12 '
            'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
            'AvailableFeatures=f1,f2 ActiveFeatures=f1,f2 '
            'Gres=gpu_mem:16280,gpu:1 NodeAddr=nid0001 '
            'NodeHostName=nid0001 Version=10.00 OS=Linux '
            'RealMemory=32220 AllocMem=0 FreeMem=10000 '
            'Sockets=1 Boards=1 State=IDLE+DRAIN '
            'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
            'MCS_label=N/A Partitions=p1,p2 '
            'BootTime=01 Jan 2018 '
            'SlurmdStartTime=01 Jan 2018 '
            'CfgTRES=cpu=24,mem=32220M '
            'AllocTRES= CapWatts=n/a CurrentWatts=100 '
            'LowestJoules=100000000 ConsumedJoules=0 '
            'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
            'ExtSensorsTemp=n/s Reason=Foo/ '
            'failed [reframe_user@01 Jan 2018]'
        )


def test_slurm_node_states(slurm_node_allocated,
                           slurm_node_idle,
                           slurm_node_drained):
    assert slurm_node_allocated.states == {'ALLOCATED'}
    assert slurm_node_idle.states == {'IDLE'}
    assert slurm_node_drained.states == {'IDLE', 'DRAIN'}


def test_slurm_node_equals(slurm_node_allocated, slurm_node_idle):
    assert slurm_node_allocated == _SlurmNode(slurm_node_allocated.descr)
    assert slurm_node_allocated != slurm_node_idle


def test_slurm_node_attributes(slurm_node_allocated, slurm_node_nopart):
    assert slurm_node_allocated.name == 'nid0001'
    assert slurm_node_allocated.partitions == {'p1', 'p2'}
    assert slurm_node_allocated.active_features == {'f1', 'f2'}
    assert slurm_node_nopart.name == 'nid0004'
    assert slurm_node_nopart.partitions == set()
    assert slurm_node_nopart.active_features == {'f1', 'f2'}


@pytest.fixture
def slurm_node_dotted_features():
    return _SlurmNode(
        'NodeName=nid00007 Arch=x86_64 CoresPerSocket=12 '
        'CPUAlloc=0 CPUErr=0 CPUTot=24 CPULoad=0.00 '
        'AvailableFeatures=f1.1,f2.2.3,f3 '
        'ActiveFeatures=f1.1,f2.2.3,f3 '
        'Gres=gpu:1 NodeAddr=nid00007 '
        'NodeHostName=nid00007 Version=10.00 OS=Linux '
        'RealMemory=32220 AllocMem=0 FreeMem=10000 '
        'Sockets=1 Boards=1 State=IDLE '
        'ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A '
        'MCS_label=N/A Partitions=p1 '
        'BootTime=01 Jan 2018 '
        'SlurmdStartTime=01 Jan 2018 '
        'CfgTRES=cpu=24,mem=32220M '
        'AllocTRES= CapWatts=n/a CurrentWatts=100 '
        'LowestJoules=100000000 ConsumedJoules=0 '
        'ExtSensorsJoules=n/s ExtSensorsWatts=0 '
        'ExtSensorsTemp=n/s Reason=Foo/ '
        'failed [reframe_user@01 Jan 2018]'
    )


def test_slurm_node_satisfies_dotted_features(slurm_node_dotted_features):
    node = slurm_node_dotted_features
    assert node.active_features == {'f1.1', 'f2.2.3', 'f3'}
    assert node.satisfies('f1.1')
    assert node.satisfies('f2.2.3')
    assert node.satisfies('f1.1&f3')
    assert node.satisfies('f1.1|f9.9')
    assert node.satisfies('(f1.1|f9)&f2.2.3')
    assert not node.satisfies('f9.9')
    assert not node.satisfies('f1.1&f9.9')
    assert not node.satisfies('f1.1;f3')
    assert not node.satisfies('f1.1 f3')


def test_hash(slurm_node_allocated):
    assert (hash(slurm_node_allocated) ==
            hash(_SlurmNode(slurm_node_allocated.descr)))


def test_str(slurm_node_allocated):
    assert 'nid0001' == str(slurm_node_allocated)


def test_slurm_node_in_state(slurm_node_allocated,
                             slurm_node_idle,
                             slurm_node_drained,
                             slurm_node_nopart):
    assert slurm_node_allocated.in_state('allocated')
    assert slurm_node_idle.in_state('Idle')
    assert slurm_node_drained.in_state('IDLE+Drain')
    assert slurm_node_drained.in_state('IDLE')
    assert slurm_node_drained.in_state('idle')
    assert slurm_node_drained.in_state('DRAIN')
    assert not slurm_node_nopart.in_state('IDLE')


def test_slurm_node_is_down(slurm_node_allocated,
                            slurm_node_idle,
                            slurm_node_nopart,
                            slurm_only):
    assert not slurm_only().is_node_down(slurm_node_allocated)
    assert not slurm_only().is_node_down(slurm_node_idle)
    assert slurm_only().is_node_down(slurm_node_nopart)


# HyperQueue backend tests that do not need HyperQueue

@pytest.fixture
def hq_server(tmp_path):
    server = create_autospec(hq._HQServer, instance=True)
    server.server_dir = tmp_path / 'server'
    server.alive = True
    server.start_error = None
    return server


@pytest.fixture
def hq_sched(make_exec_ctx, hq_server):
    make_exec_ctx(test_util.TEST_CONFIG_FILE, 'generic')

    class _Scheduler(hq.HyperQueueJobScheduler):
        def get_option(self, name):
            if name == 'hq_alloc_time_limit':
                return 3600

            return super().get_option(name)

    sched = _Scheduler()
    sched._server_type = Mock(return_value=hq_server)
    return sched


@pytest.fixture
def make_hq_job(hq_sched, hq_server, tmp_path):
    def _make_hq_job(jobid=None, state=None, **attrs):
        job = Job.create(hq_sched, getlauncher('local')(),
                         name=f'job{jobid}', workdir=tmp_path,
                         script_filename='job.sh', stdout='job.out',
                         stderr='job.err',
                         sched_access=['--constraint=c1', '-p part'],
                         sched_options=['--qos=high'])
        for attr, value in attrs.items():
            setattr(job, attr, value)

        if jobid is not None:
            job._hq_server = hq_server
            job._jobid = str(jobid)
            job._state = state
            job._submit_time = time.time()

        return job

    return _make_hq_job


@pytest.fixture
def hq_alloc_job(make_hq_job):
    return make_hq_job(num_tasks=16, num_tasks_per_node=2,
                       num_cpus_per_task=18, time_limit='5m',
                       use_smt=False,
                       options=['--constraint c2', '--account=acct'])


def test_hq_alloc_request(hq_alloc_job):
    request = hq._HQSlurmAllocRequest.from_job(hq_alloc_job)
    assert request.max_workers_per_alloc == 8

    # Only the options that select the nodes, with `--exclusive` always
    assert request.manager_args() == [
        '--exclusive',
        '--constraint=(c1)&(c2)',
        '-p part',
        '--account=acct',
        '--qos=high',
    ]


def test_hq_alloc_request_nodes_rounded_up(make_hq_job):
    job = make_hq_job(num_tasks=5, num_tasks_per_node=2)
    assert hq._HQSlurmAllocRequest.from_job(job).max_workers_per_alloc == 3

    # One node per task without `num_tasks_per_node`
    job = make_hq_job(num_tasks=5)
    assert hq._HQSlurmAllocRequest.from_job(job).max_workers_per_alloc == 5


def test_hq_alloc_request_shared(hq_alloc_job, make_hq_job):
    # Jobs that differ only in what does not go to the allocation share it
    other = make_hq_job(num_tasks=8, num_tasks_per_node=1,
                        num_cpus_per_task=4, time_limit='10m',
                        use_smt=True, exclusive_access=True,
                        options=['--constraint c2', '--account=acct'])
    assert (hq._HQSlurmAllocRequest.from_job(hq_alloc_job) ==
            hq._HQSlurmAllocRequest.from_job(other))

    # A different node count or node options do not
    other.num_tasks = 16
    assert (hq._HQSlurmAllocRequest.from_job(hq_alloc_job) !=
            hq._HQSlurmAllocRequest.from_job(other))

    other.num_tasks = 8
    other.options = ['--constraint c3', '--account=acct']
    assert (hq._HQSlurmAllocRequest.from_job(hq_alloc_job) !=
            hq._HQSlurmAllocRequest.from_job(other))


def test_hq_alloc_request_verbatim(make_hq_job):
    job = make_hq_job(options=['#SBATCH --mem=0'])
    assert '--mem=0' in hq._HQSlurmAllocRequest.from_job(job).manager_args()

    job.options = ['#DW jobdw capacity=100GB']
    request = hq._HQSlurmAllocRequest.from_job(job)
    with pytest.raises(JobSchedulerError, match='#DW jobdw'):
        request.manager_args()


@pytest.mark.parametrize('attrs', [
    {'options': ['--array=0-1']},
    {'pin_nodes': ['nid001']},
])
def test_hq_alloc_request_unsupported(make_hq_job, attrs):
    job = make_hq_job(**attrs)
    with pytest.raises(JobSchedulerError, match='not supported'):
        hq._HQSlurmAllocRequest.from_job(job)


def _hq_alloc_options(**kwargs):
    return hq._HQAllocOptions(**{
        'time_limit': 3600,
        'backlog': 1,
        'max_worker_count': None,
        'idle_timeout': None,
        'worker_launch_cmd': 'srun --external-launcher --ntasks-per-node=1',
        **kwargs
    })


def test_hq_alloc_add_args(hq_alloc_job):
    request = hq._HQSlurmAllocRequest.from_job(hq_alloc_job)
    common = [
        'slurm',
        '--time-limit=3600s',
        '--backlog=1',
        '--max-workers-per-alloc=8',
        '--worker-launch-cmd=srun --external-launcher --ntasks-per-node=1',
    ]
    manager_args = ['--', *request.manager_args()]
    assert _hq_alloc_options().alloc_add_args(request) == [*common,
                                                           *manager_args]

    options = _hq_alloc_options(max_worker_count=4, idle_timeout=30)
    assert options.alloc_add_args(request) == [
        *common, '--max-worker-count=4', '--idle-timeout=30s', *manager_args
    ]


@pytest.mark.parametrize('time_limit, fits', [
    (None, True), (3540, True), (3541, False), (3600, False),
])
def test_hq_alloc_options_check(make_hq_job, time_limit, fits):
    job = make_hq_job(time_limit=time_limit)
    if fits:
        _hq_alloc_options().check(job)
    else:
        with pytest.raises(JobError, match='at least 60s shorter'):
            _hq_alloc_options().check(job)


def test_hq_alloc_options_time_limit_required(make_exec_ctx):
    make_exec_ctx(test_util.TEST_CONFIG_FILE, 'generic')
    with pytest.raises(ConfigError, match='hq_alloc_time_limit'):
        hq._HQAllocOptions.from_scheduler(hq.HyperQueueJobScheduler())


@pytest.mark.parametrize('task, state, exitcode', [
    ({'state': 'waiting'}, 'WAITING', None),
    ({'state': 'running'}, 'RUNNING', None),
    ({'state': 'finished'}, 'FINISHED', 0),
    ({'state': 'canceled'}, 'CANCELLED', None),
    ({'state': 'failed',
      'error': 'Program terminated with exit code 3.'}, 'FAILED', 3),
    ({'state': 'failed',
      'error': 'Program terminated with exit code -9.'}, 'FAILED', -9),
    ({'state': 'failed', 'error': 'Time limit reached'}, 'TIMEOUT', -1),
    ({'state': 'failed', 'error': 'custom message'}, 'FAILED', -1),
    ({'state': 'failed'}, 'FAILED', -1),
])
def test_hq_job_update_state(make_hq_job, task, state, exitcode):
    job = make_hq_job(1, state='WAITING')
    job._update_state(task)
    assert job.state == state
    assert job.exitcode == exitcode
    assert job.scheduler.finished(job) == (state not in ('WAITING',
                                                         'RUNNING'))


def test_hq_job_submit_args(make_hq_job, tmp_path):
    job = make_hq_job()
    common = [
        '--name=jobNone',
        f'--cwd={tmp_path.resolve()}',
        f'--stdout={tmp_path.resolve() / "job.out"}',
        f'--stderr={tmp_path.resolve() / "job.err"}',
        '--nodes=2',
        '--crash-limit=never-restart',
    ]
    assert job._hq_submit_args(2) == common

    job.time_limit = '5m'
    assert job._hq_submit_args(2) == [
        *common, '--time-limit=300s', '--time-request=300s'
    ]


def test_hq_submit(hq_sched, hq_server, hq_alloc_job, tmp_path):
    hq_server.submit.return_value = '7'
    hq_alloc_job.submit()

    request = hq._HQSlurmAllocRequest.from_job(hq_alloc_job)
    alloc_add_args = hq_sched._alloc_options.alloc_add_args(request)
    hq_sched._server_type.assert_called_once_with(hq_sched._server_prefix,
                                                  alloc_add_args, host=None)
    hq_server.submit.assert_called_once_with(
        hq_alloc_job._hq_submit_args(8),
        str(tmp_path.resolve() / 'job.sh')
    )
    assert hq_alloc_job.jobid == '7'
    assert hq_alloc_job._hq_server is hq_server


def test_hq_submit_reuses_server(hq_sched, hq_alloc_job, make_hq_job):
    hq_alloc_job.submit()
    make_hq_job(num_tasks=16, num_tasks_per_node=2,
                options=['--constraint c2', '--account=acct']).submit()
    hq_sched._server_type.assert_called_once()


def test_hq_submit_time_limit(hq_sched, hq_server, make_hq_job):
    with pytest.raises(JobError, match='hq_alloc_time_limit'):
        make_hq_job(time_limit='1h').submit()

    hq_sched._server_type.assert_not_called()


def test_hq_submit_start_error(hq_sched, hq_server, make_hq_job):
    hq_server.start_error = JobSchedulerError('failed to start')
    for _ in range(2):
        with pytest.raises(JobSchedulerError, match='failed to start'):
            make_hq_job().submit()

    # A server that failed to start is not retried
    hq_sched._server_type.assert_called_once()
    hq_server.submit.assert_not_called()


def _hq_job_info(jobid, **task):
    return {'info': {'id': jobid}, 'tasks': [task]}


def test_hq_poll(hq_sched, hq_server, make_hq_job):
    jobs = [make_hq_job(1, 'RUNNING'), make_hq_job(2, 'RUNNING')]
    done = make_hq_job(3, 'FINISHED')
    hq_server.job_info.return_value = {
        '1': _hq_job_info(1, state='finished'),
        '2': _hq_job_info(2, state='running'),
    }
    hq_sched.poll(*jobs, done, None)

    # One query for the unfinished jobs of the server
    hq_server.job_info.assert_called_once_with(['1', '2'])
    assert jobs[0].state == 'FINISHED'
    assert jobs[1].state == 'RUNNING'


def test_hq_poll_server_died(hq_sched, hq_server, make_hq_job):
    job = make_hq_job(1, 'RUNNING')
    hq_server.alive = False
    hq_sched.poll(job)

    hq_server.job_info.assert_not_called()
    assert job.state == 'FAILED'
    with pytest.raises(JobError, match='HyperQueue server died'):
        job.finished()


def test_hq_poll_max_pending_time(hq_sched, hq_server, make_hq_job):
    waiting = make_hq_job(1, 'WAITING', max_pending_time=60)
    running = make_hq_job(2, 'RUNNING', max_pending_time=60)
    waiting._submit_time = running._submit_time = time.time() - 61
    hq_server.job_info.return_value = {
        '1': _hq_job_info(1, state='waiting'),
        '2': _hq_job_info(2, state='running'),
    }
    hq_sched.poll(waiting, running)

    # Only the job that is still waiting is cancelled
    hq_server.cancel.assert_called_once_with('1')
    hq_server.job_info.return_value['1'] = _hq_job_info(1, state='canceled')
    hq_sched.poll(waiting, running)
    assert waiting.state == 'CANCELLED'
    with pytest.raises(JobError, match='maximum pending time exceeded'):
        waiting.finished()

    assert not running.finished()


def test_hq_cancel(hq_sched, hq_server, make_hq_job):
    make_hq_job(1, 'RUNNING').cancel()
    make_hq_job(2, 'FINISHED').cancel()
    hq_server.alive = False
    make_hq_job(3, 'RUNNING').cancel()

    # Finished jobs and jobs of a dead server are not cancelled
    hq_server.cancel.assert_called_once_with('1')
