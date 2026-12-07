# SPDX-License-Identifier: MIT

import glob
import json
import logging
import ntpath
import os
import os.path
import platform
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import clanganalyzer.analyze as sut
from clanganalyzer.clang import ClangCompilationError

IS_WINDOWS = os.getenv("WINDOWS")


class Spy:
    def __init__(self):
        self.arg = None
        self.success = 0

    def call(self, params):
        self.arg = params
        return self.success


class FilteringFlagsTest(unittest.TestCase):
    @staticmethod
    def classify_parameters(flags):
        spy = Spy()
        opts = {"flags": flags, "source": "/project/src/c.c", "directory": "/project"}
        sut.classify_parameters(opts, spy.call)
        return spy.arg

    def assertLanguage(self, expected, flags):
        self.assertEqual(expected, FilteringFlagsTest.classify_parameters(flags)["language"])

    def test_language_captured(self):
        self.assertLanguage(None, [])
        self.assertLanguage("c", ["-x", "c"])
        self.assertLanguage("cpp", ["-x", "cpp"])

    def assertArch(self, expected, flags):
        self.assertEqual(expected, FilteringFlagsTest.classify_parameters(flags)["arch_list"])

    def test_arch(self):
        self.assertArch([], [])
        self.assertArch(["mips"], ["-arch", "mips"])
        self.assertArch(["mips", "i386"], ["-arch", "mips", "-arch", "i386"])

    def assertFlagsChanged(self, expected, flags):
        self.assertEqual(expected, FilteringFlagsTest.classify_parameters(flags)["flags"])

    def assertFlagsUnchanged(self, flags):
        self.assertFlagsChanged(flags, flags)

    def assertFlagsFiltered(self, flags):
        self.assertFlagsChanged([], flags)

    def test_optimalizations_pass(self):
        self.assertFlagsUnchanged(["-O"])
        self.assertFlagsUnchanged(["-O1"])
        self.assertFlagsUnchanged(["-Os"])
        self.assertFlagsUnchanged(["-O2"])
        self.assertFlagsUnchanged(["-O3"])

    def test_include_pass(self):
        self.assertFlagsUnchanged([])
        self.assertFlagsUnchanged(["-include", "/usr/local/include"])
        self.assertFlagsUnchanged(["-I."])
        self.assertFlagsUnchanged(["-I", "."])
        self.assertFlagsUnchanged(["-I/usr/local/include"])
        self.assertFlagsUnchanged(["-I", "/usr/local/include"])
        self.assertFlagsUnchanged(["-I/opt", "-I", "/opt/otp/include"])
        self.assertFlagsUnchanged(["-isystem", "/path"])
        self.assertFlagsUnchanged(["-isystem=/path"])

    def test_define_pass(self):
        self.assertFlagsUnchanged(["-DNDEBUG"])
        self.assertFlagsUnchanged(["-UNDEBUG"])
        self.assertFlagsUnchanged(["-Dvar1=val1", "-Dvar2=val2"])
        self.assertFlagsUnchanged(['-Dvar="val ues"'])

    def test_output_filtered(self):
        self.assertFlagsFiltered(["-o", "source.o"])

    def test_some_warning_filtered(self):
        self.assertFlagsFiltered(["-Wall"])
        self.assertFlagsFiltered(["-Wnoexcept"])
        self.assertFlagsFiltered(["-Wreorder", "-Wunused", "-Wundef"])
        self.assertFlagsUnchanged(["-Wno-reorder", "-Wno-unused"])

    def test_compile_only_flags_pass(self):
        self.assertFlagsUnchanged(["-std=C99"])
        self.assertFlagsUnchanged(["-nostdinc"])
        self.assertFlagsUnchanged(["-isystem", "/image/debian"])
        self.assertFlagsUnchanged(["-iprefix", "/usr/local"])
        self.assertFlagsUnchanged(["-iquote=me"])
        self.assertFlagsUnchanged(["-iquote", "me"])

    def test_compile_and_link_flags_pass(self):
        self.assertFlagsUnchanged(["-fsinged-char"])
        self.assertFlagsUnchanged(["-fPIC"])
        self.assertFlagsUnchanged(["-stdlib=libc++"])
        self.assertFlagsUnchanged(["--sysroot", "/"])
        self.assertFlagsUnchanged(["-isysroot", "/"])

    def test_some_flags_filtered(self):
        self.assertFlagsFiltered(["-g"])
        self.assertFlagsFiltered(["-fsyntax-only"])
        self.assertFlagsFiltered(["-save-temps"])
        self.assertFlagsFiltered(["-init", "my_init"])
        self.assertFlagsFiltered(["-sectorder", "a", "b", "c"])

    def test_dependency_file_flags_filtered(self):
        # these would make the analyzer rewrite the build's dependency files
        self.assertFlagsFiltered(["-MD", "-MF", "src/c.d"])
        self.assertFlagsFiltered(["-MMD", "-MP", "-MT", "c.o", "-MQ", "$(OBJ)"])
        self.assertFlagsFiltered(["-M", "-MM", "-MG", "-MV"])
        self.assertFlagsFiltered(["-MJ", "c.json"])
        self.assertFlagsFiltered(["-MFsrc/c.d", "-MTc.o", "-MQc.o", "-MJc.json"])
        self.assertFlagsFiltered(["-E"])
        self.assertFlagsFiltered(["-S"])

    def test_source_file_filtered(self):
        # the analyzer adds the source file itself
        self.assertFlagsChanged(["-I."], ["-I.", "src/c.c"])
        self.assertFlagsChanged(["-I."], ["-I.", "./src/../src/c.c"])
        self.assertFlagsChanged(["-I."], ["-I.", "/project/src/c.c"])
        self.assertFlagsUnchanged(["-I.", "src/other.c"])

    def test_source_file_as_flag_argument_kept(self):
        self.assertFlagsChanged(["-include", "src/c.c"], ["-include", "src/c.c", "-c", "src/c.c"])
        self.assertFlagsFiltered(["-MF", "src/c.c", "-o", "src/c.c"])

    def test_truncated_flag_list_does_not_raise(self):
        # a flag expecting an argument at the end of the list shall not
        # raise StopIteration (which imap_unordered would swallow silently)
        self.assertFlagsFiltered(["-o"])
        self.assertFlagsChanged(["-I."], ["-I.", "-o"])
        self.assertArch([], ["-arch"])
        self.assertLanguage(None, ["-x"])
        self.assertFlagsFiltered(["-sectorder", "a"])


class RunAnalyzerTest(unittest.TestCase):
    @staticmethod
    def run_analyzer(content, failures_report):
        with tempfile.TemporaryDirectory() as tmpdir:
            filename = os.path.join(tmpdir, "test.cpp")
            with open(filename, "w") as handle:
                handle.write(content)

            opts = {
                "clang": "clang",
                "directory": os.getcwd(),
                "flags": [],
                "direct_args": [],
                "source": filename,
                "output_dir": tmpdir,
                "output_format": "plist",
                "output_failures": failures_report,
            }
            spy = Spy()
            result = sut.run_analyzer(opts, spy.call)
            return result, spy.arg

    def test_run_analyzer(self):
        content = "int div(int n, int d) { return n / d; }"
        (result, fwds) = RunAnalyzerTest.run_analyzer(content, False)
        self.assertEqual(None, fwds)
        self.assertEqual(0, result["exit_code"])

    def test_run_analyzer_crash(self):
        content = "int div(int n, int d) { return n / d }"
        (result, fwds) = RunAnalyzerTest.run_analyzer(content, False)
        self.assertEqual(None, fwds)
        self.assertEqual(1, result["exit_code"])

    def test_run_analyzer_crash_and_forwarded(self):
        content = "int div(int n, int d) { return n / d }"
        (_, fwds) = RunAnalyzerTest.run_analyzer(content, True)
        self.assertEqual(1, fwds["exit_code"])
        self.assertTrue(len(fwds["error_output"]) > 0)

    def test_run_analyzer_rejected_flags_reported_not_raised(self):
        # a compilation database entry with flags clang rejects shall not
        # blow up the run, but be reported as a failed analysis
        opts = {
            "clang": "clang",
            "directory": os.getcwd(),
            "flags": ["-fno-reorder-functions"],
            "direct_args": [],
            "source": "test.c",
            "output_dir": tempfile.gettempdir(),
            "output_format": "html",
            "output_failures": False,
        }
        spy = Spy()
        error = ClangCompilationError("clang: error: unknown argument: '-fno-reorder-functions'")
        with mock.patch.object(sut, "get_arguments", side_effect=error):
            result = sut.run_analyzer(opts, spy.call)
        self.assertEqual(None, spy.arg)
        self.assertEqual(1, result["exit_code"])
        self.assertTrue(len(result["error_output"]) > 0)


WINDOWS_OS = SimpleNamespace(path=ntpath, sep=ntpath.sep, pardir=ntpath.pardir)


class ExcludeTest(unittest.TestCase):
    @staticmethod
    def exclude(source, excludes):
        spy = Spy()
        spy.success = {"analyzed": True}
        return sut.exclude({"source": source, "excludes": excludes}, spy.call)

    @mock.patch.object(sut, "os", WINDOWS_OS)
    def test_source_in_excluded_dir_on_windows(self):
        self.assertEqual({}, self.exclude("c:\\ex\\a.c", ["c:\\ex"]))

    @mock.patch.object(sut, "os", WINDOWS_OS)
    def test_excluded_dir_on_other_drive_on_windows(self):
        self.assertEqual({"analyzed": True}, self.exclude("d:\\src\\a.c", ["c:\\ex"]))


class ReportFailureTest(unittest.TestCase):
    def assertUnderFailures(self, path):
        self.assertEqual("failures", os.path.basename(os.path.dirname(path)))

    def test_report_failure_create_files(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            # create input file
            filename = os.path.join(tmp_dir, "test.c")
            with open(filename, "w") as handle:
                handle.write("int main() { return 0")
            uname_msg = " ".join(platform.uname()).strip()
            error_lines = ["error: this is my error output", "note: with a second line"]
            # execute test
            opts = {
                "clang": "clang",
                "directory": os.getcwd(),
                "flags": [],
                "source": filename,
                "output_dir": tmp_dir,
                "language": "c",
                "error_output": error_lines,
                "exit_code": 13,
            }
            sut.report_failure(opts)
            # find the info file
            pp_files = glob.glob(os.path.join(tmp_dir, "failures", "*.i"))
            self.assertIsNot(pp_files, [])
            pp_file = pp_files[0]
            # info file generated and content dumped
            info_file = pp_file + ".info.txt"
            self.assertTrue(os.path.exists(info_file))
            with open(info_file) as info_handler:
                lines = [line.strip() for line in info_handler if line.strip()]
                self.assertEqual("Other Error", lines[1])
                self.assertEqual(uname_msg, lines[3])
            # error file generated and content dumped
            error_file = pp_file + ".stderr.txt"
            self.assertTrue(os.path.exists(error_file))
            with open(error_file) as error_handle:
                # each captured output line shall be a line in the file
                self.assertEqual([line + "\n" for line in error_lines], error_handle.readlines())

    def test_report_failure_when_failures_dir_created_concurrently(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            filename = os.path.join(tmp_dir, "test.c")
            with open(filename, "w") as handle:
                handle.write("int main() { return 0")
            opts = {
                "clang": "clang",
                "directory": tmp_dir,
                "flags": [],
                "source": filename,
                "output_dir": tmp_dir,
                "language": "c",
                "error_output": [],
                "exit_code": 13,
            }
            makedirs = os.makedirs

            def racing_makedirs(name, *args, **kwargs):
                # another worker creates the directory just before this one
                os.mkdir(name)
                return makedirs(name, *args, **kwargs)

            with mock.patch.object(sut.os, "makedirs", side_effect=racing_makedirs):
                sut.report_failure(opts)
            self.assertEqual(1, len(glob.glob(os.path.join(tmp_dir, "failures", "*.i"))))


class AnalyzerTest(unittest.TestCase):
    def test_nodebug_macros_appended(self):
        def test(flags):
            spy = Spy()
            opts = {"flags": flags, "force_debug": True}
            self.assertEqual(spy.success, sut.filter_debug_flags(opts, spy.call))
            return spy.arg["flags"]

        self.assertEqual(["-UNDEBUG"], test([]))
        self.assertEqual(["-DNDEBUG", "-UNDEBUG"], test(["-DNDEBUG"]))
        self.assertEqual(["-DSomething", "-UNDEBUG"], test(["-DSomething"]))

    def test_set_language_fall_through(self):
        def language(expected, input):
            spy = Spy()
            input.update({"compiler": "c", "source": "test.c"})
            self.assertEqual(spy.success, sut.language_check(input, spy.call))
            self.assertEqual(expected, spy.arg["language"])

        language("c", {"language": "c", "flags": []})
        language("c++", {"language": "c++", "flags": []})

    def test_set_language_stops_on_not_supported(self):
        spy = Spy()
        input = {"compiler": "c", "flags": [], "source": "test.java", "language": "java"}
        self.assertEqual({}, sut.language_check(input, spy.call))
        self.assertIsNone(spy.arg)

    def test_set_language_sets_flags(self):
        def flags(expected, input):
            spy = Spy()
            input.update({"compiler": "c", "source": "test.c"})
            self.assertEqual(spy.success, sut.language_check(input, spy.call))
            self.assertEqual(expected, spy.arg["flags"])

        flags(["-x", "c"], {"language": "c", "flags": []})
        flags(["-x", "c++"], {"language": "c++", "flags": []})

    def test_set_language_from_filename(self):
        def language(expected, input):
            spy = Spy()
            input.update({"language": None, "flags": []})
            self.assertEqual(spy.success, sut.language_check(input, spy.call))
            self.assertEqual(expected, spy.arg["language"])

        language("c", {"source": "file.c", "compiler": "c"})
        language("c++", {"source": "file.c", "compiler": "c++"})
        language("c++", {"source": "file.cxx", "compiler": "c"})
        language("c++", {"source": "file.cxx", "compiler": "c++"})
        language("c++", {"source": "file.cpp", "compiler": "c++"})
        language("c-cpp-output", {"source": "file.i", "compiler": "c"})
        language("c++-cpp-output", {"source": "file.i", "compiler": "c++"})

    def test_arch_loop_sets_flags(self):
        def flags(archs):
            spy = Spy()
            input = {"flags": [], "arch_list": archs}
            sut.arch_check(input, spy.call)
            return spy.arg["flags"]

        self.assertEqual([], flags([]))
        self.assertEqual(["-arch", "i386"], flags(["i386"]))
        self.assertEqual(["-arch", "i386"], flags(["i386", "ppc"]))
        self.assertEqual(["-arch", "sparc"], flags(["i386", "sparc"]))

    def test_arch_loop_stops_on_not_supported(self):
        def stop(archs):
            spy = Spy()
            input = {"flags": [], "arch_list": archs}
            self.assertEqual({}, sut.arch_check(input, spy.call))
            self.assertIsNone(spy.arg)

        stop(["ppc"])
        stop(["ppc64"])


@sut.require([])
def method_without_expecteds(_opts):
    return 0


@sut.require(["this", "that"])
def method_with_expecteds(_opts):
    return 0


class AnalyzerTestException(Exception):
    """Test-specific exception for testing exception handling."""


@sut.require([])
def method_exception_from_inside(_opts):
    raise AnalyzerTestException("here is one")


class RequireDecoratorTest(unittest.TestCase):
    def test_method_without_expecteds(self):
        self.assertEqual(method_without_expecteds({}), 0)
        self.assertEqual(method_without_expecteds({}), 0)
        self.assertEqual(method_without_expecteds({"this": 2}), 0)
        self.assertEqual(method_without_expecteds({"that": 3}), 0)

    def test_method_with_expecteds(self):
        self.assertRaises(AssertionError, method_with_expecteds, {})
        self.assertRaises(AssertionError, method_with_expecteds, {})
        self.assertRaises(AssertionError, method_with_expecteds, {"this": 2})
        self.assertRaises(AssertionError, method_with_expecteds, {"that": 3})
        self.assertEqual(method_with_expecteds({"this": 0, "that": 3}), 0)

    def test_method_exception_not_caught(self):
        self.assertRaises(AnalyzerTestException, method_exception_from_inside, {})


class ReportDirectoryTest(unittest.TestCase):
    # Test that successive report directory names ascend in lexicographic
    # order. This is required so that report directories from two runs of
    # clanganalyzer can be easily matched up to compare results.
    @unittest.skipIf(IS_WINDOWS, "windows has low resolution timer")
    def test_directory_name_comparison(self):
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            sut.report_directory(tmp_dir, False, True) as report_dir1,
            sut.report_directory(tmp_dir, False, True) as report_dir2,
            sut.report_directory(tmp_dir, False, True) as report_dir3,
        ):
            self.assertLess(report_dir1, report_dir2)
            self.assertLess(report_dir2, report_dir3)


class AnalyzerAvailabilityTest(unittest.TestCase):
    def run_entry_point(self, clang):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cdb = os.path.join(tmp_dir, "compile_commands.json")
            with open(cdb, "w") as handle:
                handle.write("[]")
            out = os.path.join(tmp_dir, "out")
            argv = ["analyze-build", "-o", out, "--status-bugs", "--cdb", cdb, "--use-analyzer", clang]
            with mock.patch("sys.argv", argv), self.assertLogs(level="ERROR") as logs:
                status = sut.analyze_build()
            self.assertFalse(os.path.exists(out))
            return status, "\n".join(logs.output)

    def test_missing_analyzer_fails(self):
        status, output = self.run_entry_point("/nonexistent/clang")
        self.assertEqual(2, status)
        self.assertIn("/nonexistent/clang", output)

    def test_not_executable_analyzer_fails(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            fake = os.path.join(tmp_dir, "clang")
            with open(fake, "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(fake, 0o644)
            status, _ = self.run_entry_point(fake)
        self.assertEqual(2, status)


class SilentAnalyzerTest(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "needs a shebang script")
    def test_analyzer_without_output_passes_startup_check(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            fake = os.path.join(tmp_dir, "clang")
            with open(fake, "w") as handle:
                handle.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake, 0o755)
            cdb = os.path.join(tmp_dir, "compile_commands.json")
            with open(cdb, "w") as handle:
                handle.write("[]")
            argv = ["analyze-build", "-o", os.path.join(tmp_dir, "out"), "--cdb", cdb, "--use-analyzer", fake]
            with mock.patch("sys.argv", argv):
                status = sut.analyze_build()
        self.assertNotEqual(2, status)


class ReportFailurePreprocessErrorTest(unittest.TestCase):
    def test_failure_reported_when_preprocessing_fails(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            filename = os.path.join(tmp_dir, "test.c")
            with open(filename, "w") as handle:
                handle.write("#include <nonexistent_header.h>\n")
            opts = {
                "clang": "clang",
                "directory": tmp_dir,
                "flags": [],
                "source": filename,
                "output_dir": tmp_dir,
                "language": "c",
                "error_output": ["fatal error: 'nonexistent_header.h' file not found"],
                "exit_code": 1,
            }
            sut.report_failure(opts)
            info_files = glob.glob(os.path.join(tmp_dir, "failures", "*.info.txt"))
            self.assertEqual(1, len(info_files))
            base = info_files[0][: -len(".info.txt")]
            self.assertTrue(os.path.exists(base + ".stderr.txt"))
            # the report links the preprocessed file, so it must exist
            self.assertTrue(os.path.exists(base))
            with open(info_files[0]) as handle:
                self.assertEqual(filename, handle.readline().strip())


class PlistReportDirectoryTest(unittest.TestCase):
    def run_entry_point(self, tmp_dir, code, *flags):
        source = os.path.join(tmp_dir, "test.c")
        with open(source, "w") as handle:
            handle.write(code)
        cdb = os.path.join(tmp_dir, "compile_commands.json")
        with open(cdb, "w") as handle:
            json.dump([{"directory": tmp_dir, "file": source, "command": "cc -c test.c"}], handle)
        out = os.path.join(tmp_dir, "out")
        argv = ["analyze-build", "-o", out, "--cdb", cdb, *flags]
        with mock.patch("sys.argv", argv), self.assertLogs(level="WARNING") as logs:
            sut.analyze_build()
        return os.listdir(out), "\n".join(logs.output)

    def test_clean_run_removes_report_directory(self):
        for output_format in ["--plist", "--plist-multi-file", "--plist-html"]:
            with self.subTest(output_format), tempfile.TemporaryDirectory() as tmp_dir:
                reports, output = self.run_entry_point(tmp_dir, "int main() { return 0; }\n", output_format)
                self.assertEqual([], reports)
                self.assertIn("because it contains no report", output)

    def test_clean_run_keeps_report_directory_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            reports, output = self.run_entry_point(tmp_dir, "int main() { return 0; }\n", "--plist", "--keep-empty")
            self.assertEqual(1, len(reports))
            self.assertNotIn("scan-view", output)

    def test_bugs_found_keeps_report_directory(self):
        code = "int f() { int *p = 0; return *p; }\n"
        with tempfile.TemporaryDirectory() as tmp_dir:
            reports, output = self.run_entry_point(tmp_dir, code, "--plist")
            self.assertEqual(1, len(reports))
            self.assertNotIn("scan-view", output)
            self.assertIn(reports[0], output)


class DeprecatedOptionsTest(unittest.TestCase):
    def parse(self, *flags):
        from clanganalyzer.arguments import create_parser, normalize_args

        args = create_parser().parse_args(list(flags))
        with self.assertLogs(level="WARNING") as logs:
            logging.getLogger().warning("sentinel")
            normalize_args(args)
        return args, "\n".join(logs.output)

    def test_store_is_ignored_with_warning(self):
        args, output = self.parse("--store", "region")
        self.assertNotIn("-analyzer-store=region", sut.analyze_parameters(args)["direct_args"])
        self.assertIn("--store is deprecated and ignored", output)

    def test_constraints_basic_is_ignored_with_warning(self):
        args, output = self.parse("--constraints", "basic")
        self.assertNotIn("-analyzer-constraints=basic", sut.analyze_parameters(args)["direct_args"])
        self.assertIn("--constraints is deprecated and ignored", output)

    def test_constraints_range_is_ignored_with_warning(self):
        args, output = self.parse("--constraints", "range")
        self.assertNotIn("-analyzer-constraints=range", sut.analyze_parameters(args)["direct_args"])
        self.assertIn("--constraints is deprecated and ignored", output)

    def test_no_warning_without_the_options(self):
        _, output = self.parse()
        self.assertNotIn("deprecated", output)
