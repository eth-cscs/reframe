# Copyright 2016-2024 Swiss National Supercomputing Centre (CSCS/ETH Zurich)
# ReFrame Project Developers. See the top-level LICENSE file for details.
#
# SPDX-License-Identifier: BSD-3-Clause

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class JobRequest(ABC):
    sched_access: tuple[str, ...]
    options: tuple[str, ...]
    cli_options: tuple[str, ...]

    @property
    @abstractmethod
    def prefix(self) -> str: ...

    @abstractmethod
    def directives(self) -> list[str]: ...

    def submit_args(self) -> list[str]:
        return []

    def _is_directive(self, option: str) -> bool:
        return option.startswith("#")

    def _as_directive(self, option: str) -> str:
        if self._is_directive(option):
            return option

        return f"{self.prefix} {option}"
