import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from run_lease import (
    ExclusiveLockFile,
    LeaseBusyError,
    LeaseLostError,
    RunLease,
    process_alive,
    read_lease,
)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


class TestProcessAlive(unittest.TestCase):
    def test_reports_own_process_alive_and_exited_process_dead(self):
        self.assertTrue(process_alive(os.getpid()))
        self.assertFalse(process_alive(_dead_pid()))

    def test_invalid_pids_are_unknown(self):
        for value in (None, 0, -3, "12", True):
            with self.subTest(value=value):
                self.assertIsNone(process_alive(value))


class TestRunLease(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp_dir.name, "state", "engine_run.lock")

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_lock(self, **fields):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        record = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "token": "someone-else",
            "acquired_at": time.time(),
            "expires_at": time.time() + 3600,
        }
        record.update(fields)
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(record, handle)

    def test_lock_records_pid_hostname_token_and_times(self):
        with RunLease(self.path, owner="engine-1", ttl_seconds=60) as lease:
            info = read_lease(self.path)
            self.assertEqual(info["pid"], os.getpid())
            self.assertEqual(info["hostname"], socket.gethostname())
            self.assertEqual(info["token"], lease.token)
            self.assertEqual(info["owner"], "engine-1")
            self.assertAlmostEqual(info["expires_at"] - info["acquired_at"], 60, delta=1)
            lease.verify()
        self.assertIsNone(read_lease(self.path))

    def test_live_lease_excludes_a_second_owner(self):
        with RunLease(self.path, acquire_timeout_seconds=0):
            with self.assertRaises(LeaseBusyError):
                RunLease(self.path, acquire_timeout_seconds=0.05).acquire()

    def test_dead_pid_on_same_host_is_taken_over_immediately(self):
        self.write_lock(pid=_dead_pid())
        started = time.monotonic()
        lease = RunLease(self.path, acquire_timeout_seconds=0).acquire()
        try:
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual(read_lease(self.path)["token"], lease.token)
        finally:
            lease.release()

    def test_expired_and_corrupt_leases_are_taken_over(self):
        self.write_lock(hostname="other-host", expires_at=time.time() - 1)
        RunLease(self.path, acquire_timeout_seconds=0).acquire().release()
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        RunLease(self.path, acquire_timeout_seconds=0).acquire().release()

    def test_live_lease_from_another_host_waits_for_expiry(self):
        self.write_lock(hostname="other-host", pid=_dead_pid())
        with self.assertRaises(LeaseBusyError):
            RunLease(self.path, acquire_timeout_seconds=0).acquire()

    def test_verify_detects_a_takeover_and_release_keeps_the_new_owner(self):
        lease = RunLease(self.path, acquire_timeout_seconds=0).acquire()
        self.write_lock(token="newer-owner")
        with self.assertRaises(LeaseLostError):
            lease.verify()
        with self.assertRaises(LeaseLostError):
            lease.refresh()
        self.assertTrue(lease.lost)
        lease.release()
        self.assertEqual(read_lease(self.path)["token"], "newer-owner")

    def test_verify_detects_a_removed_lease_file(self):
        lease = RunLease(self.path, acquire_timeout_seconds=0).acquire()
        os.remove(self.path)
        with self.assertRaises(LeaseLostError):
            lease.verify()
        lease.release()

    def test_refresher_extends_expiry_and_stops_after_takeover(self):
        with RunLease(self.path, ttl_seconds=0.6, refresh_interval_seconds=0.05) as lease:
            first = read_lease(self.path)["expires_at"]
            deadline = time.monotonic() + 3
            while read_lease(self.path)["expires_at"] <= first and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreater(read_lease(self.path)["expires_at"], first)
            self.write_lock(token="thief")
            deadline = time.monotonic() + 3
            while not lease.lost and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(lease.lost)
        self.assertEqual(read_lease(self.path)["token"], "thief")

    def test_expired_but_still_owned_lease_is_refreshed_by_verify(self):
        lease = RunLease(self.path, ttl_seconds=0.05, acquire_timeout_seconds=0).acquire()
        try:
            time.sleep(0.1)
            lease.verify()
            self.assertGreater(read_lease(self.path)["expires_at"], time.time())
        finally:
            lease.release()

    def test_lease_held_by_another_process_and_recovered_after_sigkill(self):
        script = textwrap.dedent(
            """
            import sys, time
            sys.path.insert(0, sys.argv[1])
            from run_lease import RunLease
            lease = RunLease(sys.argv[2], ttl_seconds=600).acquire()
            print("held", flush=True)
            time.sleep(60)
            """
        )
        child = subprocess.Popen(
            [sys.executable, "-c", script, ROOT, self.path],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "held")
            with self.assertRaises(LeaseBusyError):
                RunLease(self.path, acquire_timeout_seconds=0.1).acquire()
            child.kill()
            child.wait(timeout=10)
            started = time.monotonic()
            lease = RunLease(self.path, acquire_timeout_seconds=1).acquire()
            self.assertLess(time.monotonic() - started, 1.0)
            lease.release()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            child.stdout.close()


class TestExclusiveLockFile(unittest.TestCase):
    def test_two_processes_never_interleave_a_read_modify_write(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            counter = os.path.join(temp_dir, "counter.txt")
            lock = os.path.join(temp_dir, "counter.lock")
            with open(counter, "w", encoding="utf-8") as handle:
                handle.write("0")
            script = textwrap.dedent(
                """
                import sys
                sys.path.insert(0, sys.argv[1])
                from run_lease import ExclusiveLockFile
                for _ in range(150):
                    with ExclusiveLockFile(sys.argv[2], timeout_seconds=30):
                        with open(sys.argv[3], "r", encoding="utf-8") as handle:
                            value = int(handle.read())
                        with open(sys.argv[3], "w", encoding="utf-8") as handle:
                            handle.write(str(value + 1))
                """
            )
            workers = [
                subprocess.Popen([sys.executable, "-c", script, ROOT, lock, counter])
                for _ in range(2)
            ]
            for worker in workers:
                self.assertEqual(worker.wait(timeout=120), 0)
            with open(counter, "r", encoding="utf-8") as handle:
                self.assertEqual(int(handle.read()), 300)
            self.assertFalse(os.path.exists(lock))

    def test_stale_lock_of_dead_process_is_recovered(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            lock = os.path.join(temp_dir, "x.lock")
            with open(lock, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "pid": _dead_pid(),
                        "hostname": socket.gethostname(),
                        "token": "dead",
                        "acquired_at": time.time(),
                    },
                    handle,
                )
            with ExclusiveLockFile(lock, timeout_seconds=1, stale_seconds=600):
                self.assertNotEqual(read_lease(lock)["token"], "dead")

    def test_live_lock_times_out(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            lock = os.path.join(temp_dir, "x.lock")
            with ExclusiveLockFile(lock, timeout_seconds=1):
                with self.assertRaises(TimeoutError):
                    ExclusiveLockFile(lock, timeout_seconds=0.05).acquire()


if __name__ == "__main__":
    unittest.main()
