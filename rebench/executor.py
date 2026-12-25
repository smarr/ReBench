# Copyright (c) 2009-2014 Stefan Marr <http://www.stefan-marr.de/>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.
from collections import deque
from math import floor
from multiprocessing import cpu_count
import os
import random
import subprocess
from shlex import join as shlex_join, split as shlex_split
from threading import Thread, RLock
from time import time
from typing import TYPE_CHECKING, Optional, Tuple, Mapping

from . import subprocess_with_timeout as subprocess_timeout
from .denoise_client import (
    DenoiseInitialSettings,
    minimize_noise,
    restore_noise,
    construct_denoise_exec_prefix,
)
from .interop.adapter import (
    ExecutionDeliveredNoResults,
    instantiate_adapter,
    OutputNotParseable,
    ResultsIndicatedAsInvalid,
)
from .model.build_cmd import BuildCommand
from .ui import escape_braces

if TYPE_CHECKING:
    from .model.run_id import RunId
    from .model.denoise import Denoise
    from .ui import UI


class FailedBuilding(Exception):
    """The exception to be raised when building of the executor or suite failed."""

    def __init__(self, name, build_command):
        super(FailedBuilding, self).__init__()
        self._name = name
        self._build_command = build_command


class RunScheduler(object):

    def __init__(self, executor, ui, print_execution_plan):
        self._print_execution_plan = print_execution_plan
        self._executor = executor
        self.ui = ui
        self._runs_completed = 0
        self._start_time = time()
        self._total_num_runs = 0
        self._progress_label = self._get_progress_label("70")

    def _get_progress_label(self, num_chars):
        return "Running %" + num_chars + "s\t%10.1f%s\tleft: %02d:%02d:%02d"

    def _set_min_num_chars_for_run_strings(self, runs):
        max_len = 0
        for run in runs:
            run_str = self._run_string_for_progress(run)
            l = len(run_str)
            max_len = max(l, max_len)
        self._progress_label = self._get_progress_label(str(max_len))

    @staticmethod
    def _filter_out_completed_runs(runs, ui):
        return [run for run in runs if not run.is_completed(ui)]

    @staticmethod
    def number_of_uncompleted_runs(runs, ui):
        return len(RunScheduler._filter_out_completed_runs(runs, ui))

    def _process_remaining_runs(self, runs):
        """Abstract, to be implemented"""

    def _estimate_time_left(self):
        if self._runs_completed == 0:
            return 0, 0, 0

        current = time()
        time_per_invocation = (current - self._start_time) / self._runs_completed
        etl = time_per_invocation * (self._total_num_runs - self._runs_completed)
        sec = etl % 60
        minute = (etl - sec) / 60 % 60
        hour = (etl - sec - minute) / 60 / 60
        return floor(hour), floor(minute), floor(sec)

    @staticmethod
    def _run_string_for_progress(run):
        return run.as_simple_string().replace(" None", "")

    def _indicate_progress(self, completed_task, run):
        if not self.ui.spinner_initialized() or self._print_execution_plan:
            return

        if completed_task:
            self._runs_completed += 1

        art_mean = run.get_mean_of_totals()
        art_unit = run.total_unit
        if art_unit is None:
            art_unit = ""

        hour, minute, sec = self._estimate_time_left()

        run_details = self._run_string_for_progress(run)
        label = self._progress_label % (
            run_details,
            art_mean,
            art_unit,
            hour,
            minute,
            sec,
        )
        self.ui.step_spinner(self._runs_completed, label)

    def indicate_build(self, run_id):
        exe_name = run_id.benchmark.suite.executor.name
        suite_name = run_id.benchmark.suite.name
        self.ui.step_spinner(
            self._runs_completed, f"Run build for {exe_name} {suite_name}"
        )

    def execute(self):
        self._total_num_runs = len(self._executor.runs)
        runs = self._filter_out_completed_runs(self._executor.runs, self.ui)
        completed_runs = self._total_num_runs - len(runs)
        self._runs_completed = completed_runs

        with self.ui.init_spinner(self._total_num_runs):
            if not self._print_execution_plan:
                self.ui.step_spinner(completed_runs)
            self._process_remaining_runs(runs)


class BatchScheduler(RunScheduler):

    def _process_remaining_runs(self, runs):
        self._set_min_num_chars_for_run_strings(runs)
        remaining_runs = list(runs)
        while len(remaining_runs) > 0:
            run_id = remaining_runs.pop(0)
            try:
                completed = False
                while not completed:
                    completed = self._executor.execute_run(run_id)
                    if run_id.executable_missing:
                        num_runs = len(remaining_runs)
                        remaining_runs = self._executor.without_missing_binaries(
                            run_id, remaining_runs
                        )
                        self._runs_completed += num_runs - len(remaining_runs)
                    self._indicate_progress(completed, run_id)
            except FailedBuilding:
                pass


class RoundRobinScheduler(RunScheduler):

    def _process_remaining_runs(self, runs):
        self._set_min_num_chars_for_run_strings(runs)
        task_list = deque(runs)
        while task_list:
            try:
                run = task_list.popleft()
                completed = self._executor.execute_run(run)
                if not completed:
                    task_list.append(run)
                elif run.executable_missing:
                    num_runs = len(task_list)
                    task_list = deque(
                        self._executor.without_missing_binaries(run, task_list)
                    )
                    self._runs_completed += num_runs - len(task_list)
                self._indicate_progress(completed, run)
            except FailedBuilding:
                pass


class RandomScheduler(RunScheduler):

    def _process_remaining_runs(self, runs):
        self._set_min_num_chars_for_run_strings(runs)
        task_list = list(runs)
        while task_list:
            run = random.choice(task_list)
            try:
                completed = self._executor.execute_run(run)
                if completed:
                    task_list.remove(run)
                    if run.executable_missing:
                        num_runs = len(task_list)
                        task_list = self._executor.without_missing_binaries(
                            run, task_list
                        )
                        self._runs_completed += num_runs - len(task_list)
                self._indicate_progress(completed, run)

            except FailedBuilding:
                task_list.remove(run)


class BenchmarkThread(Thread):

    def __init__(self, par_scheduler, num):
        Thread.__init__(self, name="BenchmarkThread %d" % num)
        self._par_scheduler = par_scheduler
        self._id = num
        self.exception = None

    def run(self):
        try:
            scheduler = self._par_scheduler.get_local_scheduler()

            while True:
                work = self._par_scheduler.acquire_work()
                if work is None:
                    return
                scheduler._process_remaining_runs(work)
        except BaseException as exp:
            self.exception = exp


class BenchmarkThreadExceptions(Exception):

    def __init__(self, exceptions):
        super(BenchmarkThreadExceptions, self).__init__()
        self.exceptions = exceptions


class ParallelScheduler(RunScheduler):

    def __init__(self, executor, seq_scheduler_class, ui, print_execution_plan):
        RunScheduler.__init__(self, executor, ui, print_execution_plan)
        self._seq_scheduler_class = seq_scheduler_class
        self._lock = RLock()
        self._num_worker_threads = self._number_of_threads()
        self._remaining_work = None
        self._worker_threads = None

    def _number_of_threads(self):
        # TODO: read the configuration elements!
        non_interference_factor = float(2.5)
        return int(floor(cpu_count() / non_interference_factor))

    @staticmethod
    def _split_runs(runs):
        seq_runs = []
        par_runs = []
        for run in runs:
            if run.execute_exclusively:
                seq_runs.append(run)
            else:
                par_runs.append(run)
        return seq_runs, par_runs

    def _process_sequential_runs(self, runs):
        seq_runs, par_runs = self._split_runs(runs)

        scheduler = self._seq_scheduler_class(
            self._executor, self.ui, self._print_execution_plan
        )
        scheduler._process_remaining_runs(seq_runs)

        return par_runs

    def _process_remaining_runs(self, runs):
        self._remaining_work = self._process_sequential_runs(runs)

        self._worker_threads = [
            BenchmarkThread(self, i) for i in range(self._num_worker_threads)
        ]

        for thread in self._worker_threads:
            thread.start()

        exceptions = []
        for thread in self._worker_threads:
            thread.join()
            if thread.exception is not None:
                exceptions.append(thread.exception)

        if exceptions:
            if len(exceptions) == 1:
                raise exceptions[0]
            raise BenchmarkThreadExceptions(exceptions)

    def _determine_num_work_items_to_take(self):
        # use a simple and naive scheduling strategy that still allows for
        # different running times, without causing too much scheduling overhead
        k = len(self._remaining_work)
        per_thread = int(floor(float(k) / float(self._num_worker_threads)))
        per_thread = max(1, per_thread)  # take at least 1 run
        return per_thread

    def get_local_scheduler(self):
        return self._seq_scheduler_class(
            self._executor, self.ui, self._print_execution_plan
        )

    def acquire_work(self):
        with self._lock:
            if not self._remaining_work:
                return None

            num = self._determine_num_work_items_to_take()
            assert num <= len(self._remaining_work)
            work = []
            for _ in range(num):
                work.append(self._remaining_work.pop())
            return work


class Executor(object):

    def __init__(
        self,
        runs,
        do_builds,
        ui: "UI",
        include_faulty=False,
        debug=False,
        scheduler=BatchScheduler,
        build_log=None,
        artifact_review=False,
        initials_and_capabilities: Optional[DenoiseInitialSettings] = None,
        show_denoise_warnings: bool = False,
        print_execution_plan=False,
        config_dir=None,
        use_denoise=True,
    ):
        self.use_denoise = use_denoise
        self._runs = runs

        if initials_and_capabilities:
            self._denoise_initial = initials_and_capabilities
        else:
            self._denoise_initial = DenoiseInitialSettings.system_default()

        self._show_denoise_warnings = show_denoise_warnings
        self._active_denoise_cfg: Optional[Denoise] = None
        self._active_for_profiling: Optional[bool] = None

        # dict of the command that failed, the previous config and the config that failed
        self._failed_denoise_cfg: set[tuple[Optional[Denoise], Denoise]] = set()

        self._print_execution_plan = print_execution_plan

        self._do_builds = do_builds
        self.ui: "UI" = ui
        self._include_faulty = include_faulty
        self.debug = debug
        self._scheduler = self._create_scheduler(scheduler, print_execution_plan)
        self.build_log = build_log
        self._artifact_review = artifact_review
        self.config_dir = config_dir

        num_runs = RunScheduler.number_of_uncompleted_runs(runs, ui)
        for run in runs:
            run.set_total_number_of_runs(num_runs)

    def get_denoise_initial(self):
        return self._denoise_initial

    def _create_scheduler(self, scheduler, print_execution_plan):
        # figure out whether to use parallel scheduler
        if cpu_count() > 1:
            i = 0
            for run in self._runs:
                if not run.execute_exclusively:
                    i += 1
            if i > 1:
                return ParallelScheduler(self, scheduler, self.ui, print_execution_plan)

        return scheduler(self, self.ui, print_execution_plan)

    def _construct_clean_env(self, env: Mapping[str, str]) -> list[str]:
        clean_env = ["env", "-i"]

        for key, val in env.items():
            clean_env.append(f"{key}={val}")
        return clean_env

    def _construct_cmdline_and_env(
        self, run_id: "RunId", gauge_adapter
    ) -> Tuple[list[str], Mapping[str, str]]:
        possible_settings = run_id.denoise.possible_settings(self._denoise_initial)
        env = run_id.env
        cmd: list[str] = []
        if possible_settings.needs_denoise():
            cmd = construct_denoise_exec_prefix(
                run_id.is_profiling(), possible_settings
            )

        cmd += self._construct_clean_env(env)
        cmd += shlex_split(gauge_adapter.acquire_command(run_id))

        return cmd, env

    def _build_executor_and_suite(self, run_id: "RunId"):
        name = "E:" + run_id.benchmark.suite.executor.name
        build = run_id.benchmark.suite.executor.build
        self._process_builds(build, run_id.benchmark.suite.executor.path, name, run_id)

        name = "S:" + run_id.benchmark.suite.name
        build = run_id.benchmark.suite.build
        self._process_builds(build, run_id.benchmark.suite.location, name, run_id)

    def _process_builds(self, build: Optional[BuildCommand], location, name, run_id):
        if not build or build.is_built:
            return

        if build.build_failed:
            run_id.fail_immediately()
            raise FailedBuilding(name, build)
        self._execute_build_cmd(build, location, name, run_id)

    def _execute_build_cmd(
        self,
        build_command: BuildCommand,
        location: Optional[str],
        name: str,
        run_id: "RunId",
    ):
        assert build_command.location == location, (
            "The location of the BuildCommand is only used for equality. "
            "And should always be equal to the one coming from the suite or executor"
        )

        path = location
        if not path or path == ".":
            path = os.getcwd()

        script: str = build_command.command

        self._ensure_denoise_is_inactive()
        self._scheduler.indicate_build(run_id)
        self.ui.debug_output_info("Start build\n", None, [script], path)

        def _keep_alive(seconds):
            self.ui.warning(
                "Keep alive, current job runs for %dmin\n" % (seconds / 60),
                run_id,
                [script],
                path,
            )

        try:
            return_code, stdout_result, stderr_result = subprocess_timeout.run(
                ["/bin/sh"],
                run_id.env,
                path,
                False,
                True,
                stdin_input=str.encode(script),
                keep_alive_output=_keep_alive,
            )
        except OSError as err:
            build_command.mark_failed()
            run_id.fail_immediately()
            run_id.report_run_failed(
                [script], err.errno, "Build of " + name + " failed."
            )

            if err.errno == 2:
                msg = (
                    "{ind}Build of %s failed.\n"
                    + "{ind}{ind}It failed with: %s.\n"
                    + "{ind}{ind}File name: %s\n"
                ) % (name, err.strerror, err.filename)
            else:
                msg = str(err)
            self.ui.error(msg, run_id, [script], path)
            return

        if self.build_log:
            self.process_output(name, stdout_result, stderr_result)

        if return_code != 0:
            build_command.mark_failed()
            run_id.fail_immediately()
            run_id.report_run_failed(
                [script], return_code, "Build of " + name + " failed."
            )
            self.ui.error("{ind}Build of " + name + " failed.\n", None, [script], path)
            if stdout_result and stdout_result.strip():
                lines = escape_braces(stdout_result).split("\n")
                self.ui.error(
                    "{ind}stdout:\n\n{ind}{ind}" + "\n{ind}{ind}".join(lines) + "\n"
                )
            if stderr_result and stderr_result.strip():
                lines = escape_braces(stderr_result).split("\n")
                self.ui.error(
                    "{ind}stderr:\n\n{ind}{ind}" + "\n{ind}{ind}".join(lines) + "\n"
                )
            raise FailedBuilding(name, build_command)

        build_command.mark_succeeded()

    def process_output(self, name, stdout_result, stderr_result):
        with open(self.build_log, "a", encoding="utf-8") as log_file:
            if stdout_result:
                log_file.write(name + "|STD:")
                log_file.write(stdout_result)
            if stderr_result:
                log_file.write(name + "|ERR:")
                log_file.write(stderr_result)

    def without_missing_binaries(self, run_exe_missing, runs):
        is_first = True
        remaining_runs = []
        for run in runs:
            if run.has_same_executable(run_exe_missing):
                run.fail_immediately()
                run.report_run_failed(None, None, None)
                run.report_run_completed(None)
                if is_first:
                    self.ui.warning(
                        "{ind}Aborting remaining benchmarks using %s." % run.executable
                    )
                    is_first = False
            else:
                remaining_runs.append(run)
        return remaining_runs

    def execute_run(self, run_id):
        gauge_adapter = self._get_gauge_adapter_instance(run_id)
        if gauge_adapter is None:
            return True

        cmd, env = self._construct_cmdline_and_env(run_id, gauge_adapter)

        if self._print_execution_plan:
            if run_id.location:
                print("cd " + run_id.location)
            print(shlex_join(cmd))
            return True

        termination_check = run_id.get_termination_check(self.ui)

        run_id.report_start_run()

        terminate = self._check_termination_condition(run_id, termination_check, cmd)
        if not terminate and self._do_builds:
            self._build_executor_and_suite(run_id)

        # now start the actual execution
        if not terminate:
            terminate = self._generate_data_point(
                cmd, env, gauge_adapter, run_id, termination_check
            )

        mean_of_totals = run_id.get_mean_of_totals()
        if terminate:
            run_id.report_run_completed(cmd)
            if (
                not run_id.is_failed
                and not run_id.is_profiling()
                and run_id.min_iteration_time
                and mean_of_totals < run_id.min_iteration_time
                and not self._artifact_review
            ):
                self.ui.warning(
                    (
                        "{ind}Warning: Low mean run time.\n"
                        + "{ind}{ind}The mean (%.1f) is lower than min_iteration_time (%d)\n"
                    )
                    % (mean_of_totals, run_id.min_iteration_time),
                    run_id,
                    cmd,
                )

        return terminate

    def _get_gauge_adapter_instance(self, run_id):
        adapter_cfg = run_id.get_gauge_adapter()
        adapter = instantiate_adapter(adapter_cfg, self._include_faulty, self)

        if adapter is None:
            run_id.fail_immediately()
            msg = (
                "{ind}Couldn't find gauge adapter: %s\n"
                % run_id.get_gauge_adapter_name()
            )
            self.ui.error_once(msg, run_id)

        return adapter

    def _ensure_denoise_is_active(self, run_id: "RunId"):
        possible_settings = run_id.denoise.possible_settings(self._denoise_initial)
        for_profiling = run_id.is_profiling()

        if (
            self._active_denoise_cfg == possible_settings
            and self._active_for_profiling == for_profiling
        ):
            # denoise is already configured as required, and possible
            self.ui.debug_output_info(
                "Denoise: expected configuration already active\n"
            )
            return

        if (
            (self._active_denoise_cfg, possible_settings) in self._failed_denoise_cfg
            and self._active_for_profiling == for_profiling
        ):
            # we already tried this configuration, but it failed, so don't try again
            self.ui.debug_output_info(
                "Denoise: expected configuration already tried and failed\n"
            )
            return

        self.ui.debug_output_info("Denoise: setting requested configuration:\n")
        result = minimize_noise(
            possible_settings, for_profiling, self._show_denoise_warnings, self.ui
        )
        if result is None:
            self._failed_denoise_cfg.add((self._active_denoise_cfg, possible_settings))

        self._active_denoise_cfg = result
        self._active_for_profiling = for_profiling

    def _ensure_denoise_is_inactive(self):
        if self._active_denoise_cfg and not self._active_denoise_cfg.needs_denoise():
            return

        self._active_denoise_cfg = restore_noise(
            self._denoise_initial, self._show_denoise_warnings, self.ui
        )
        self._active_for_profiling = None

    def _generate_data_point(
        self,
        cmd: list[str],
        env: Mapping[str, str],
        gauge_adapter,
        run_id: "RunId",
        termination_check,
    ):
        self._ensure_denoise_is_active(run_id)
        assert not self._print_execution_plan
        output = ""

        try:
            location = run_id.location
            if location:
                location = os.path.expanduser(location)

            self.ui.debug_output_info("{ind}Starting run\n", run_id, cmd, location, env)

            def _keep_alive(seconds):
                self.ui.warning(
                    "Keep alive, current job runs for %dmin\n" % (seconds / 60),
                    run_id,
                    cmd,
                    location,
                    env,
                )

            return_code, output, _ = subprocess_timeout.run(
                cmd,
                env=env,
                cwd=location,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                shell=False,
                verbose=self.debug,
                timeout=run_id.max_invocation_time,
                keep_alive_output=_keep_alive,
                uses_sudo=self.use_denoise,
            )
        except OSError as err:
            run_id.fail_immediately()
            if err.errno == 2:
                msg = (
                    "{ind}Failed executing run\n"
                    + "{ind}{ind}It failed with: %s.\n"
                    + "{ind}{ind}File name: %s\n"
                ) % (err.strerror, err.filename)
            elif err.errno == 20:
                msg = (
                    "{ind}Failed executing run\n"
                    + "{ind}{ind}It failed because the location caused an error: %s.\n"
                    + "{ind}{ind}File name: %s\n"
                ) % (err.strerror, err.filename)
            else:
                msg = str(err)
            self.ui.error(msg, run_id, cmd, location, env)
            run_id.report_run_failed(cmd, 0, output)
            if err.filename in cmd or err.filename == location:
                run_id.executable_missing = True
            return True

        if return_code == 127:
            run_id.fail_immediately()
            msg = (
                "{ind}Error: Could not execute %s.\n"
                + "{ind}{ind}The command was not found.\n"
                + "{ind}Return code: %d\n"
                + "{ind}{ind}%s.\n"
            ) % (run_id.benchmark.suite.executor.name, return_code, output.strip())
            self.ui.error(msg, run_id, cmd, location, env)
            run_id.report_run_failed(cmd, return_code, output)
            run_id.executable_missing = True
            return True
        elif (
            return_code != 0
            and not self._include_faulty
            and not (
                return_code == subprocess_timeout.E_TIMEOUT and run_id.ignore_timeouts
            )
        ):
            run_id.indicate_failed_execution()
            run_id.report_run_failed(cmd, return_code, output)
            if return_code == 126:
                msg = (
                    "{ind}Error: Could not execute %s.\n"
                    + "{ind}{ind}The file may not be marked as executable.\n"
                    + "{ind}Return code: %d\n"
                ) % (run_id.benchmark.suite.executor.name, return_code)
            elif return_code == subprocess_timeout.E_TIMEOUT:
                msg = (
                    "{ind}Run timed out.\n"
                    + "{ind}{ind}Return code: %d\n"
                    + "{ind}{ind}max_invocation_time: %s\n"
                ) % (return_code, run_id.max_invocation_time)
            elif return_code is None:
                msg = "{ind}Run failed. Return code: None\n"
            else:
                msg = "{ind}Run failed. Return code: %d\n" % return_code

            self.ui.error(msg, run_id, cmd, location, env)

            if output and output.strip():
                lines = escape_braces(output).split("\n")
                self.ui.error(
                    "{ind}Output:\n\n{ind}{ind}" + "\n{ind}{ind}".join(lines) + "\n"
                )
        else:
            self._eval_output(output, run_id, gauge_adapter, cmd)

        return self._check_termination_condition(run_id, termination_check, cmd)

    def _eval_output(self, output, run_id: "RunId", gauge_adapter, cmd: list[str]):
        try:
            data_points = gauge_adapter.parse_data(
                output, run_id, run_id.completed_invocations + 1
            )

            warmup = run_id.warmup_iterations

            num_points_to_show = 20
            num_points = len(data_points)

            msg = "{ind}Completed invocation\n"

            if num_points > num_points_to_show:
                msg += (
                    "{ind}{ind}Recorded %d data points, show last 20...\n" % num_points
                )
            i = 0
            for data_point in data_points:
                if run_id.is_profiling():
                    run_id.add_data_point(data_point, False)
                elif warmup is not None and warmup > 0:
                    warmup -= 1
                    run_id.add_data_point(data_point, True)
                else:
                    run_id.add_data_point(data_point, False)
                    # only log the last num_points_to_show results
                    if i >= num_points - num_points_to_show:
                        msg += "{ind}{ind}%4d\t%s%s\n" % (
                            i + 1,
                            data_point.get_total_value(),
                            data_point.get_total_unit(),
                        )
                i += 1

            run_id.indicate_successful_execution()
            self.ui.verbose_output_info(msg, run_id, cmd)
        except ExecutionDeliveredNoResults as e:
            if isinstance(e, OutputNotParseable):
                self.ui.error("{ind}Output of run could not be parsed.\n", run_id, cmd)
            elif isinstance(e, ResultsIndicatedAsInvalid):
                self.ui.error("{ind}Results were marked as invalid.\n", run_id, cmd)
            else:
                self.ui.error("{ind}" + e.get_message() + "\n", run_id, cmd)
            run_id.indicate_failed_execution()
            run_id.report_run_failed(cmd, 0, output)

    @staticmethod
    def _check_termination_condition(run_id, termination_check, cmd: list[str]):
        return termination_check.should_terminate(
            run_id.get_number_of_data_points(), cmd
        )

    def execute(self):
        try:
            self._scheduler.execute()
            if self._print_execution_plan:
                return True

            successful = True
            for run in self._runs:
                run.report_job_completed(self._runs)
                # A run skipped because it already had enough saved data never
                # recorded a successful execution in this process.
                if run.is_failed and (
                    run.run_failed() or not run.is_completed(self.ui)
                ):
                    successful = False
            return successful or self._include_faulty
        finally:
            for run in self._runs:
                run.close_files()

    @property
    def runs(self):
        return self._runs
