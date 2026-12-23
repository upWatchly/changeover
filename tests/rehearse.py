#!/usr/bin/env python3
"""Rehearse releases against real Docker, Compose and Traefik while requests keep coming.

    tests/rehearse.py [SCENARIO ...]

JOBS sets how many run at once (5), TRAEFIK_LOG names a file for the log of Traefik.
Everything it creates is named crtest-* and removed at the end.
"""
import concurrent.futures
import contextlib
import datetime
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback

TOOL = str(Path(__file__).resolve().parent.parent / "changeover")
APP = Path(__file__).resolve().parent / "app"
TRAEFIK = os.environ.get("TRAEFIK_IMAGE", "traefik:v3.6")
RUN = f"crtest-{os.getpid()}"
IMAGES = {"1": "fine", "1-rebuilt": "fine", "2": "fine", "3": "fine", "broken": "broken", "dying": "dying",
          "hasty": "hasty"}
SCENARIOS = {}
PORTS = {}
SIGNALS = {}  # When each container was first asked to stop.


def sh(*args, check=True, **options):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                            stdin=subprocess.DEVNULL, **options)
    if check and result.returncode:
        raise AssertionError(f"{' '.join(args)} failed:\n{result.stdout}")
    return result


def scenario(function):
    SCENARIOS[function.__name__] = function
    return function


class Load:
    """Requests from four clients, each on a new connection."""

    def __init__(self, host):
        self.host, self.failures, self.seen, self.count = host, [], [], 0
        self.stop, self.lock = threading.Event(), threading.Lock()
        self.threads = [threading.Thread(target=self.client) for _ in range(4)]

    def ask(self, path="/", timeout=10):
        connection = http.client.HTTPConnection("127.0.0.1", PORTS["web"], timeout=timeout)
        try:
            connection.request("GET", path, headers={"Host": self.host})
            answer = connection.getresponse()
            return answer.status, answer.read().decode()
        except (OSError, http.client.HTTPException) as error:
            return 0, repr(error)
        finally:
            connection.close()

    def client(self):
        while not self.stop.is_set():
            status, body = self.ask()
            with self.lock:
                self.count += 1
                if status != 200:
                    self.failures.append((round(time.monotonic() - self.started, 1), status, body[:80]))
                elif body not in self.seen:
                    self.seen.append(body)
            time.sleep(0.03)

    def __enter__(self):
        deadline = time.monotonic() + 30
        while self.ask()[0] != 200:
            assert time.monotonic() < deadline, "Traefik never routed to the service"
            time.sleep(0.2)
        self.started = time.monotonic()
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *_):
        time.sleep(1)
        self.stop.set()
        for thread in self.threads:
            thread.join()

    def expect_none_lost(self):
        assert self.count > 50, f"only {self.count} requests"
        assert not self.failures, f"{len(self.failures)} of {self.count} requests failed: {self.failures[:5]}"


class Project:
    def __init__(self, name):
        self.name = f"{RUN}-{name.replace('_', '-')}"
        self.directory = tempfile.TemporaryDirectory(prefix="crtest-")
        self.path = Path(self.directory.name).resolve()
        self.host = f"{self.name}.test"
        self.group = {"version": "TAG", "services": ["web"]}
        self.check = "test ! -e /tmp/draining && wget -qO /dev/null http://127.0.0.1:8000/"
        self.web = {
            "image": f"{RUN}-app:${{TAG:-1}}", "networks": ["edge"], "stop_grace_period": "5s",
            "healthcheck": {"test": ["CMD-SHELL", self.check], "interval": "1s", "timeout": "3s", "retries": 2,
                            "start_period": "10s"},
            "labels": {"traefik.enable": "true", "crtest": RUN,
                       f"traefik.http.routers.{self.name}.rule": f"Host(`{self.host}`)",
                       f"traefik.http.services.{self.name}.loadbalancer.server.port": "8000"}}
        self.services = {"web": self.web}
        self.write()

    def write(self):
        # JSON is YAML too.
        (self.path / "docker-compose.yml").write_text(json.dumps({
            "name": self.name, "services": self.services,
            "networks": {"edge": {"external": True, "name": RUN}},
            # On a busy machine Traefik has taken 3.5 s to notice a change.
            "x-changeover": {"proxy_delay": 10, "health_timeout": 30, "groups": {"app": self.group}}}))

    def tool(self, *args, code=0):
        result = sh(sys.executable, TOOL, *args, check=False, cwd=self.path)
        assert result.returncode == code, f"{args} exited with {result.returncode}:\n{result.stdout}"
        return result.stdout

    def deploy(self, version, *args, code=0):
        return self.tool("deploy", version, "--no-pull", *args, code=code)

    def start(self, version, *args):
        return subprocess.Popen([sys.executable, TOOL, "deploy", version, "--no-pull", *args], cwd=self.path,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)

    def ids(self, service="web"):
        return set(sh("docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={self.name}",
                      "--filter", f"label=com.docker.compose.service={service}").stdout.split())

    def close(self):
        sh("docker", "compose", "--profile", "*", "down", "-v", "-t", "1", check=False, cwd=self.path)
        self.directory.cleanup()


def last_routed(address, path="/"):
    """When Traefik last sent a request to this container, by its access log."""
    times = []
    for line in sh("docker", "logs", f"{RUN}-traefik").stdout.splitlines():
        if line.startswith("{"):
            entry = json.loads(line)
            if entry.get("ServiceAddr") == address and entry["RequestPath"] == path:
                times.append(moment(entry["StartUTC"]))
    return max(times)


def moment(text):
    """Docker and Traefik print nanoseconds, more than fromisoformat takes."""
    whole, _, fraction = text.rstrip("Z").partition(".")
    whole = datetime.datetime.fromisoformat(whole).replace(tzinfo=datetime.timezone.utc)
    return whole.timestamp() + float(f"0.{fraction or 0}")


@contextlib.contextmanager
def watch_signals():
    """Docker remembers only its last 256 events, so take them down as they come."""
    command = ["docker", "events", "--filter", f"label=crtest={RUN}", "--filter", "event=kill", "--format", "{{json .}}"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, universal_newlines=True) as process:
        def read():
            for line in process.stdout:
                event = json.loads(line)
                SIGNALS.setdefault(event["Actor"]["ID"][:12], event["timeNano"] / 1e9)
        threading.Thread(target=read, daemon=True).start()
        try:
            yield
        finally:
            process.terminate()


def deploy_over_a_long_request(project, seconds, grace):
    """Start a request of this length, then release. Returns its answer and what happened when."""
    project.web["stop_grace_period"] = f"{grace}s"
    project.write()
    project.deploy("1")
    old, = project.ids()
    address = sh("docker", "inspect", "--format", f"{{{{(index .NetworkSettings.Networks \"{RUN}\").IPAddress}}}}",
                 old).stdout.strip() + ":8000"
    with Load(project.host) as load, concurrent.futures.ThreadPoolExecutor(1) as pool:
        slow = pool.submit(lambda: (*load.ask(f"/slow/{seconds}", timeout=seconds + 30), time.time()))
        time.sleep(0.5)
        project.deploy("2")
        status, body, ended = slow.result()
    load.expect_none_lost()
    assert load.seen == ["1", "2"], load.seen
    stop, last = SIGNALS[old], last_routed(address)
    assert last < stop, f"Traefik used the old container {last - stop:.1f} s after SIGTERM"
    return status, body, ended - stop, (f"last short request to the old container {stop - last:.1f} s before SIGTERM, "
                                        f"0 of {load.count} lost")


def deploy_over_a_job(project, version):
    """Start a 30 s job while the old container drains, then see whether it was finished."""
    project.web.update(stop_grace_period="60s", volumes=[f"{project.path}:/w"])
    project.write()
    project.deploy(version)
    with Load(project.host) as load:
        process = project.start("2")
        wait_for_line(process, "starting")
        time.sleep(8)  # The old container gets SIGTERM about 15 s from now.
        journal = project.path / "journal"
        while not journal.exists() or f"{version} started" not in journal.read_text():
            assert load.ask("/job/30")[0] == 200
            time.sleep(0.3)
        output = process.communicate()[0]
        assert process.returncode == 0, output
    load.expect_none_lost()
    text = journal.read_text()
    return text.count(f"{version} started"), text.count(f"{version} finished"), load.count


def wait_for_line(process, text):
    lines = []
    for line in process.stdout:
        lines.append(line)
        if text in line:
            return
    raise AssertionError(f"never printed {text!r}:\n{''.join(lines)}")


@scenario
def release_and_rollback(project):
    project.deploy("1")
    first = project.ids()
    assert "nothing" in project.deploy("1") and project.ids() == first, "an unchanged service was replaced"
    with Load(project.host) as load:
        project.deploy("2")
        project.tool("status")
        project.tool("rollback")
    load.expect_none_lost()
    assert load.seen == ["1", "2"] and load.ask() == (200, "1"), load.seen
    assert len(project.ids()) == 1


@scenario
def same_code_in_a_new_image(project):
    project.group["services"] = [{"name": "web", "fingerprint": "crtest.code"}]
    project.write()
    project.deploy("1")
    first = project.ids()
    assert "nothing" in project.deploy("1-rebuilt") and project.ids() == first
    assert "app: 1-rebuilt" in project.tool("status")
    project.deploy("2")
    assert project.ids() != first
    project.tool("rollback")
    # The previous release is the rebuilt image, although it never had to start before.
    with Load(project.host) as load:
        rebuilt = project.ids()
        assert "nothing" in project.deploy("1") and project.ids() == rebuilt
        project.group["services"][0]["fingerprint"] = "crtest.missing"
        project.write()
        assert load.ask() == (200, "1-rebuilt")
        project.deploy("1")
        assert project.ids() != rebuilt, "images without the label count as different"
    load.expect_none_lost()


@scenario
def broken_release(project):
    project.deploy("1")
    before = project.ids()
    with Load(project.host) as load:
        output = project.deploy("broken", code=1)
    load.expect_none_lost()
    assert "broken on purpose" in output and "was undone" in output, output
    assert project.ids() == before and load.seen == ["1"]
    project.tool("status")


@scenario
def new_one_dies_while_old_one_drains(project):
    # Slow to notice the drain, so that the old container is certainly there when the new one dies.
    project.web["healthcheck"].update(interval="2s", retries=4)
    project.write()
    project.deploy("1")
    before = project.ids()
    with Load(project.host) as load:
        output = project.deploy("dying", code=1)
    assert project.ids() == before, output
    # Requests in the hands of the dying container are lost whatever anyone does.
    assert len(load.failures) < load.count / 10, f"{len(load.failures)} of {load.count}"
    project.tool("status")


@scenario
def killed_while_draining(project):
    project.deploy("1")
    before = project.ids()
    with Load(project.host) as load:
        process = project.start("2")
        wait_for_line(process, "draining")
        process.send_signal(signal.SIGKILL)
        process.wait()
        time.sleep(1)  # A child that is still finishing holds the lock.
        assert "recover" in project.deploy("2", code=1)
        project.tool("recover")
        assert project.ids() == before
        project.deploy("2")
    load.expect_none_lost()
    project.tool("status")


@scenario
def killed_while_stopping(project):
    project.deploy("1")
    with Load(project.host) as load:
        process = project.start("2")
        wait_for_line(process, "stopping")
        time.sleep(0.3)
        process.send_signal(signal.SIGKILL)
        process.wait()
        time.sleep(1)
        project.tool("recover")
    load.expect_none_lost()
    assert len(project.ids()) == 1 and load.ask() == (200, "1")
    project.tool("status")


@scenario
def interrupted_and_hung_up(project):
    project.deploy("1")
    before = project.ids()
    with Load(project.host) as load:
        process = project.start("2")
        wait_for_line(process, "starting")
        process.send_signal(signal.SIGHUP)  # Ignored.
        process.send_signal(signal.SIGTERM)
        output = process.communicate()[0]
        assert process.returncode == 1 and project.ids() == before, output
        process = project.start("2")
        wait_for_line(process, "starting")
        process.stdout.close()  # Nobody reads the output any more.
        assert process.wait() == 0
    load.expect_none_lost()
    assert load.ask() == (200, "2")


@scenario
def three_replicas(project):
    project.web["deploy"] = {"replicas": 3}
    project.write()
    project.deploy("1")
    assert len(project.ids()) == 3
    with Load(project.host) as load:
        project.deploy("2")
        project.deploy("broken", code=1)
    load.expect_none_lost()
    assert len(project.ids()) == 3 and load.ask() == (200, "2")


@scenario
def adopts_a_running_project(project):
    project.web["healthcheck"]["test"][1] = "wget -qO /dev/null http://127.0.0.1:8000/"
    project.write()
    sh("docker", "compose", "up", "-d", "--wait", cwd=project.path)
    before = project.ids()
    assert "has to fail while" in project.deploy("2", code=1)
    project.web["healthcheck"]["test"][1] = project.check
    project.write()
    project.deploy("broken", code=1)
    assert project.ids() == before
    assert "without drain support" in project.deploy("2")
    time.sleep(10)  # Only this release may lose requests, until Traefik has noticed that the old one is gone.
    with Load(project.host) as load:
        project.deploy("3")
        project.tool("rollback")
    load.expect_none_lost()
    assert load.ask() == (200, "2")


@scenario
def changed_labels(project):
    project.deploy("1")
    before = project.ids()
    project.web["labels"][f"traefik.http.routers.{project.name}.priority"] = "7"
    project.write()
    assert "--recreate" in project.deploy("2", code=1) and project.ids() == before
    project.deploy("2", "--recreate")
    with Load(project.host) as load:
        project.deploy("3")
    load.expect_none_lost()


@scenario
def worker_finishes_its_work(project):
    project.services["worker"] = {
        "image": f"{RUN}-app:${{TAG:-1}}", "container_name": f"{project.name}-worker", "stop_grace_period": "20s",
        "volumes": [f"{project.path}:/w"], "init": True,
        # Needs 12 s to finish its work, more than Docker grants by default.
        "command": ["sh", "-c", "trap 'sleep 12; echo finished >> /w/journal; exit 0' TERM; "
                                "[ $$BEHAVIOUR = fine ] || exit 1; while :; do sleep 0.2; done"],
        "healthcheck": {"test": ["CMD", "true"], "interval": "1s"}}
    project.group["services"] = [{"name": "worker", "mode": "recreate"}, "web"]
    project.write()
    project.deploy("1")
    web = project.ids()
    project.deploy("broken", code=1)
    assert (project.path / "journal").read_text() == "finished\n"
    assert project.ids() == web and len(project.ids("worker")) == 1
    project.tool("status")


@scenario
def hooks(project):
    project.services["job"] = {"image": f"{RUN}-app:${{TAG:-1}}", "volumes": [f"{project.path}:/w"],
                               "profiles": ["tools"]}
    project.group.update(
        services=[{"name": "web", "before_start": "echo $$TAG before_start >> journal"}],
        before_deploy=[{"service": "job", "command": ["sh", "-c", "echo migrate $$APP_VERSION >> /w/journal"]}],
        after_deploy=[{"service": "job", "command": "sh -c 'echo after $$APP_VERSION >> /w/journal; "
                                                    "test ! -e /w/fail'"}])
    project.write()
    # Both the container (root) and the host write to it.
    journal = project.path / "journal"
    journal.touch()
    journal.chmod(0o666)
    project.deploy("1")
    journal.write_text("")
    (project.path / "fail").touch()
    with Load(project.host) as load:
        assert "after_deploy step failed" in project.deploy("2", code=1)
        assert "after_deploy has not finished" in project.tool("status", code=1)
        (project.path / "fail").unlink()
        project.deploy("2")
        assert journal.read_text().split("\n") == [
            "migrate 2", "2 before_start", "after 2", "after 2", ""], journal.read_text()
        assert "--force" in project.tool("rollback", code=1)
        project.tool("rollback", "--force")
    load.expect_none_lost()
    assert load.ask() == (200, "1")


@scenario
def registry_brings_back_a_pruned_image(project):
    remote = f"127.0.0.1:{PORTS['registry']}/{RUN}"
    for version in ("1", "2"):
        sh("docker", "tag", f"{RUN}-app:{version}", f"{remote}:{version}")
        sh("docker", "push", f"{remote}:{version}")
        sh("docker", "rmi", f"{remote}:{version}")
    project.web["image"] = f"{remote}:${{TAG:-1}}"
    project.web["depends_on"] = ["other"]
    project.services["other"] = {"image": "not-started-yet", "environment": {"PASSWORD": "hunter2"}}
    project.write()
    project.tool("deploy", "1")
    # A service of the same project that no group mentions must be left alone, and not be called an orphan.
    project.services["other"].update(image=f"{RUN}-app:1")
    project.write()
    sh("docker", "compose", "up", "-d", "--no-deps", "other", cwd=project.path)
    other = project.ids("other")
    assert "orphan" not in project.tool("deploy", "2") and project.ids("other") == other
    state = json.loads((project.path / ".changeover/state.json").read_text())
    pins = [state["groups"]["app"][key]["images"]["web"]["pin"] for key in ("previous", "current")]
    assert [pin.split("@sha256:")[0] for pin in pins] == [f"{remote}:1", f"{remote}:2"], pins
    running = sh("docker", "inspect", "--format", "{{.Config.Image}}", *project.ids()).stdout.strip()
    assert running == pins[1], running
    assert not any("hunter2" in path.read_text() for path in (project.path / ".changeover").iterdir())
    # The tag moves: a rollback must not care.
    sh("docker", "tag", f"{RUN}-app:3", f"{remote}:1")
    sh("docker", "push", f"{remote}:1")
    for name in (f"{remote}:1", pins[0]):
        sh("docker", "rmi", name, check=False)
    with Load(project.host) as load:
        project.tool("rollback")
    load.expect_none_lost()
    assert load.ask() == (200, "1")


@scenario
def long_request_is_answered(project):
    status, body, after, report = deploy_over_a_long_request(project, 45, grace=60)
    assert (status, body) == (200, "1") and after > 3, f"{status} {body}, {after:.1f} s after SIGTERM"
    return f"answered {after:.1f} s after SIGTERM; {report}"


@scenario
def long_request_outlasts_the_grace_period(project):
    # The limit, shown rather than promised away: Docker kills what takes longer than stop_grace_period.
    status, _, after, report = deploy_over_a_long_request(project, 60, grace=3)
    assert status == 502, status
    return f"lost with {status} {after:.1f} s after SIGTERM, as expected; {report}"


@scenario
def background_job_is_finished(project):
    started, finished, count = deploy_over_a_job(project, "1")
    assert started == finished > 0, f"{finished} of {started} jobs finished"
    return f"{finished} of {started} jobs finished, 0 of {count} requests lost"


@scenario
def background_job_of_a_hasty_app(project):
    # No failed request, and yet work is lost: only the application can wait for its own jobs.
    started, finished, count = deploy_over_a_job(project, "hasty")
    assert started > 0 and finished == 0, f"{finished} of {started} jobs finished"
    return f"{finished} of {started} jobs finished, as expected, although 0 of {count} requests were lost"


@scenario
def two_at_once(project):
    project.deploy("1")
    process = project.start("2")
    wait_for_line(process, "starting")
    assert "Another release is running" in project.deploy("3", code=1)
    process.communicate()
    assert process.returncode == 0


def published(name, port):
    return int(sh("docker", "port", name, port).stdout.split("\n")[0].rsplit(":", 1)[1])


def wait_for_registry():
    deadline = time.monotonic() + 30
    while True:
        connection = http.client.HTTPConnection("127.0.0.1", PORTS["registry"], timeout=5)
        try:
            connection.request("GET", "/v2/")
            if connection.getresponse().status == 200:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        assert time.monotonic() < deadline, "The registry did not start"
        time.sleep(0.2)


def run(name):
    started, project = time.monotonic(), Project(name)
    try:
        report = SCENARIOS[name](project)
        return name, None, report, time.monotonic() - started
    except Exception:
        return name, traceback.format_exc(), None, time.monotonic() - started
    finally:
        project.close()


def set_up(images):
    for version in images:
        sh("docker", "build", "-q", "-t", f"{RUN}-app:{version}", "--build-arg", f"APP_VERSION={version}",
           "--build-arg", f"BEHAVIOUR={IMAGES[version]}", "--label", f"crtest.code={version.split('-')[0]}", str(APP))
    sh("docker", "network", "create", RUN)
    sh("docker", "run", "-d", "--name", f"{RUN}-traefik", "--network", RUN, "-p", "127.0.0.1::80",
       "-v", "/var/run/docker.sock:/var/run/docker.sock:ro", TRAEFIK, "--entrypoints.web.address=:80",
       "--providers.docker.exposedbydefault=false", f"--providers.docker.network={RUN}",
       f"--providers.docker.constraints=Label(`crtest`,`{RUN}`)", "--providers.providersthrottleduration=500ms",
       "--log.level=DEBUG", "--accesslog=true", "--accesslog.format=json")
    PORTS["web"] = published(f"{RUN}-traefik", "80")


def tear_down():
    sh("docker", "rm", "-f", "-v", f"{RUN}-traefik", f"{RUN}-registry", check=False)
    sh("docker", "network", "rm", RUN, check=False)
    images = sh("docker", "images", "--format", "{{.Repository}}:{{.Tag}}", check=False).stdout.split()
    ours = [image for image in images if RUN in image]
    if ours:
        sh("docker", "rmi", *ours, check=False)


def main():
    chosen = sys.argv[1:] or list(SCENARIOS)
    edge, registry = f"{RUN}-traefik", f"{RUN}-registry"
    try:
        set_up(IMAGES)
        if "registry_brings_back_a_pruned_image" in chosen:
            # A port chosen here: Docker Desktop gives a random one another number inside its VM.
            with socket.create_server(("127.0.0.1", 0)) as free:
                PORTS["registry"] = free.getsockname()[1]
            sh("docker", "run", "-d", "--name", registry, "-p", f"127.0.0.1:{PORTS['registry']}:5000", "registry:2")
            wait_for_registry()
        failed = 0
        with watch_signals(), concurrent.futures.ThreadPoolExecutor(int(os.environ.get("JOBS", "5"))) as pool:
            for name, problem, report, seconds in pool.map(run, chosen):
                print(f"{'FAIL' if problem else 'ok':4} {name} ({seconds:.0f} s)", flush=True)
                if report:
                    print(f"     {report}", flush=True)
                if problem:
                    failed += 1
                    print(problem, flush=True)
        return 1 if failed else 0
    finally:
        if os.environ.get("TRAEFIK_LOG"):
            log = sh("docker", "logs", "--timestamps", edge, check=False).stdout
            Path(os.environ["TRAEFIK_LOG"]).write_text(log)
        tear_down()


if __name__ == "__main__":
    sys.exit(main())
