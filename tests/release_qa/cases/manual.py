"""Check the manual examples, Python API, and Prometheus push against local fixtures."""

import asyncio
import json
import re
import shlex
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fixture_helpers import DOCS, HOST, PORT, WIKI, check_image, read_json, write_json

import pywrkr

posts = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(0.004)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        posts.append((self.path, self.rfile.read(int(self.headers.get("Content-Length", "0")))))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    checks = []

    try:
        for path, heading in [
            (DOCS / "ci.md", "## Thresholds\n"),
            (WIKI / "SLO-Thresholds-for-CI.md", "## Several thresholds\n"),
        ]:
            section = path.read_text().split(heading, 1)[1]
            cmd = shlex.split(
                section.split("```bash\n", 1)[1].split("```", 1)[0].replace("\\\n", " ")
            )
            transcript = section.split("```text\n", 1)[1].split("```", 1)[0]
            expected = re.findall(r"^ +(.+?) {2,}\S+ +(PASS|FAIL) *$", transcript, re.M)
            assert cmd[0] == "pywrkr" and cmd[1] == "http://localhost:8080/"
            cmd[cmd.index("-c") + 1] = "8"
            cmd[cmd.index("-d") + 1] = "2"
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            Path(f"thresholds-{path.stem}.log").write_text(p.stdout + p.stderr)
            actual = re.findall(r"^ +(.+?) {2,}\S+ +(PASS|FAIL) *$", p.stdout, re.M)
            assert "SLO Threshold Results (GET http://localhost:8080/):" in p.stdout
            assert actual == expected, (str(path), actual, expected, p.stdout, p.stderr)
            assert p.returncode == 2, (str(path), p.returncode, p.stdout, p.stderr)
            checks.append(
                {
                    "check": str(path),
                    "command": shlex.join(cmd),
                    "expected": expected,
                    "actual": actual,
                    "exit": p.returncode,
                    "stderr": p.stderr,
                }
            )

        result = pywrkr.run(
            "http://localhost:8080/",
            connections=3,
            num_requests=12,
            thresholds=["total_requests == 12", "error_rate < 1%"],
        )
        assert result.total_requests == 12 and result.total_errors == 0
        assert result.passed and result.exit_code == 0
        assert len(result.thresholds) == 2 and all(v.passed for v in result.thresholds)

        async def async_check():
            r = await pywrkr.arun("http://localhost:8080/", connections=2, num_requests=5)
            assert r.total_requests == 5 and r.total_errors == 0 and r.exit_code == 0
            return r

        async_result = asyncio.run(async_check())
        checks.append(
            {
                "check": "Python run/arun API",
                "run_requests": result.total_requests,
                "run_verdicts": [v.passed for v in result.thresholds],
                "arun_requests": async_result.total_requests,
                "exit": result.exit_code,
            }
        )

        output = Path("results.json")
        cli = subprocess.run(
            [
                "pywrkr",
                "http://localhost:8080/",
                "-n",
                "7",
                "-c",
                "2",
                "--json",
                str(output),
                "--prom-remote-write",
                "http://localhost:8080",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        Path("prometheus.log").write_text(cli.stdout + cli.stderr)
        assert cli.returncode == 0, (cli.returncode, cli.stdout, cli.stderr)
        data = read_json(output)
        assert data["total_requests"] == 7 and data["total_errors"] == 0, data
        assert len(posts) >= 1 and posts[-1][0] == "/metrics/job/pywrkr", posts
        payload = posts[-1][1].decode()
        assert "pywrkr_requests_total" in payload and "pywrkr_errors_total" in payload, payload
        checks.append(
            {
                "check": "JSON output and Prometheus Pushgateway",
                "json_requests": data["total_requests"],
                "post_path": posts[-1][0],
                "post_metrics": ["pywrkr_requests_total", "pywrkr_errors_total"],
                "exit": cli.returncode,
            }
        )
    finally:
        server.shutdown()
        server.server_close()

    report = {"package_version": pywrkr.__version__, "checks": checks}
    write_json("evidence.json", report)
    print(json.dumps(report, indent=2))
    print("PASS • published image manual/API/output QA")


if __name__ == "__main__":
    check_image()
    main()
