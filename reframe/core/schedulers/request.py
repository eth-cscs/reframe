# Copyright 2016-2024 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
#
# SPDX-License-Identifier: BSD-3-Clause

import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class JobRequest(ABC):
    sched_access: tuple[str, ...]
    options: tuple[str, ...]
    cli_options: tuple[str, ...]
    name: str
    stdout: str
    stderr: str
    workdir: str
    num_tasks: int | None
    num_tasks_per_node: int | None
    num_cpus_per_task: int | None
    exclusive_access: bool
    time_limit: float | None
    sched_access_in_submit: bool

    @classmethod
    def from_job(cls, job, *, sched_access_in_submit=False, **backend_fields):
        return cls(
            sched_access=tuple(job.sched_access), options=tuple(job.options),
            cli_options=tuple(job.cli_options), name=job.name,
            stdout=job.stdout, stderr=job.stderr, workdir=job.workdir,
            num_tasks=job.num_tasks, num_tasks_per_node=job.num_tasks_per_node,
            num_cpus_per_task=job.num_cpus_per_task, time_limit=job.time_limit,
            exclusive_access=job.exclusive_access,
            sched_access_in_submit=sched_access_in_submit, **backend_fields,
        )

    @property
    @abstractmethod
    def prefix(self) -> str: ...

    @abstractmethod
    def directives(self) -> list[str]: ...

    def _is_directive(self, option: str) -> bool:
        return option.startswith("#")

    def _as_directive(self, option: str) -> str:
        if self._is_directive(option):
            return option

        return f"{self.prefix} {option}"

    @property
    def effective_access(self):
        return self.sched_access

    @property
    def script_access(self):
        return () if self.sched_access_in_submit else self.effective_access

    def submit_args(self) -> list[str]:
        if self.sched_access_in_submit:
            return shlex.split(' '.join(self.effective_access))

        return []
