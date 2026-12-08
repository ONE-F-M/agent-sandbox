"""The entrypoint waits for MariaDB's socket, and starts MariaDB once more if it never shows."""
import os
import re
import socket
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = open(os.path.join(HERE, "entrypoint.sh")).read()


def _wait_function(socket_path):
	"""The wait function from the script, pointed at a temp socket path and with no real sleeping."""
	body = re.search(r"wait_for_mysql_socket\(\) \{.*?\n\}\n", SCRIPT, re.S).group(0)
	return body.replace("/run/mysqld/mysqld.sock", socket_path).replace("sleep 1", ":")


def _run(socket_path):
	code = _wait_function(socket_path) + "\nwait_for_mysql_socket"
	return subprocess.run(["bash", "-c", code], capture_output=True, text=True).returncode


class TestEntrypointMariaDB(unittest.TestCase):
	def test_script_parses(self):
		self.assertEqual(subprocess.run(["bash", "-n", os.path.join(HERE, "entrypoint.sh")]).returncode, 0)

	def test_wait_returns_when_socket_exists(self):
		with tempfile.TemporaryDirectory() as d:
			path = os.path.join(d, "m.sock")
			s = socket.socket(socket.AF_UNIX)
			s.bind(path)
			try:
				self.assertEqual(_run(path), 0)
			finally:
				s.close()

	def test_wait_gives_up_when_socket_is_missing(self):
		with tempfile.TemporaryDirectory() as d:
			self.assertEqual(_run(os.path.join(d, "none.sock")), 1)

	def test_one_restart_follows_a_failed_wait(self):
		# the two normal start paths plus the single restart
		self.assertEqual(SCRIPT.count("mysqld_safe --datadir=/var/lib/mysql &"), 3)


if __name__ == "__main__":
	unittest.main()
